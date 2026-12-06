"""櫃檯小妹「文字管線」：本機聽（能量 VAD＋三道噪音檢查＋Qwen3-ASR）→ 文字模型串流 → 回覆文字交給 Breeze 念。做法：`TextSession` 假裝是一條 Gemini Live session（同樣的
send_realtime_input / send_client_content / send_tool_response / receive），所以 server.py 的 handle、
工具、打字、附件、ask_context、通知全部照舊，只是 Live 那頭換成「VAD → ASR → generate_content_stream」。

  麥克風 PCM ─ Vad（音量門檻、穩定噪音、突波）─ 講完 ─ AsrClient（邊講邊 append，講完只補尾巴）─ 文字
  文字／打字／附件 ─ 對話歷史 ─ generate_content_stream（gemini-3.5-flash-lite，首字逾時改 gemini-3.5-flash）
  ─ 串流文字（output_transcription）＋函式呼叫（tool_call）＋turn_complete，格式同 Live 的訊息
"""
from __future__ import annotations

import asyncio
import difflib
import base64
import json
import os
import sys
import re
import time
import uuid
from collections import deque
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
from google.genai import types

import asrfix
import claudellm
import eargate
from brain.breaker import Breaker
from clauses import clean, fix_terms, tighten_cjk

# --- 聽：VAD（做法參考其他聽寫工具） ----------------------------------------------------------------------------------------------------------
SR = 16000
BLOCK = 800  # 0.05 s of 16 kHz samples: the unit of the noise checks
BLOCK_S = BLOCK / SR
VAD_RMS = float(os.environ.get("DUPLEX_VAD_RMS", "0.012"))  # a block at least this loud counts as voice (≈ -38 dBFS)
# Tools that take seconds (status scans, reading a transcript): say this first so she is not silent meanwhile.
SLOW_TOOLS = {"check_status", "read_session"}
LOOKING = "我看一下喔～"
VAD_END_S = float(os.environ.get("DUPLEX_VAD_END_S", "1.5"))  # this much silence after voice = the user finished talking (0.4 cut them off mid-sentence; 1.0 still too short)
START_BLOCKS = 3  # 0.15 s of voice in a row starts an utterance
PREROLL_BLOCKS = 6  # the 0.3 s before it is kept (the first syllable)
MIN_SPEECH_S = 0.25  # less voiced sound than this is a click, not speech
MAX_UTTERANCE_S = 30.0
SPIKE_MIN_RMS = 0.25  # a block this loud AND 4x its neighbours is a pop, not a voice
SPIKE_RATIO = 4.0
STEADY_MIN_S = 0.5  # over 0.5 s, 0.05 s pieces whose loudness varies < 12% = fan / air-conditioner noise
STEADY_VARIATION = 0.12


def steady_noise(rms: list[float]) -> bool:
    """穩定噪音：每段（0.05 s）音量幾乎一樣（最大減最小 < 平均的 12%）就是冷氣／風扇，不是人聲。"""
    if len(rms) * BLOCK_S <= STEADY_MIN_S:
        return False
    m = sum(rms) / len(rms)
    return m > 0 and (max(rms) - min(rms)) / m < STEADY_VARIATION


class Vad:
    """Energy VAD over 16 kHz int16 mono PCM. feed returns events:
    ("start",)                         an utterance began
    ("end", pcm, reject, voiced_s)     it ended; reject = None | "short" | "steady_noise" | "too_long"
    Block judgement runs one block late (50 ms) so that a pop can be told from speech by looking at both neighbours."""

    def __init__(self, rms: float = VAD_RMS, end_s: float = VAD_END_S) -> None:
        self.thr, self.end_blocks = rms, max(1, round(end_s / BLOCK_S))
        self.carry = bytearray()
        zero = bytes(BLOCK * 2)
        self.win: deque = deque([(0.0, zero)], maxlen=3)  # (rms, raw) of the last 3 blocks
        self.ring: deque = deque(maxlen=START_BLOCKS + PREROLL_BLOCKS)
        self.suppress = 0
        self._reset()

    def _reset(self) -> None:
        self.speaking = False
        self.utt, self.rms_list = bytearray(), []
        self.run = self.silence = self.voiced = self.first = 0
        self.ring.clear()

    def feed(self, pcm: bytes) -> list[tuple]:
        ev: list[tuple] = []
        self.carry += pcm
        size = BLOCK * 2
        n = len(self.carry) // size
        for i in range(n):
            raw = bytes(self.carry[i * size:(i + 1) * size])
            x = np.frombuffer(raw, "<i2").astype("float32") / 32768
            self._push(float(np.sqrt(np.mean(x * x))), raw, ev)
        del self.carry[:n * size]
        return ev

    def _push(self, r: float, raw: bytes, ev: list) -> None:
        self.win.append((r, raw))
        if len(self.win) < 3:
            return
        (rp, _), (rm, raw_m), (rn, _) = self.win
        spike = rm >= SPIKE_MIN_RMS and rm > SPIKE_RATIO * max(rp, rn)
        if spike:
            self.suppress = 1  # the block after the pop is cleared too
        voiced = rm >= self.thr and not spike and not (self.suppress and self.suppress < 1)
        if not spike and self.suppress:
            voiced, self.suppress = False, 0
        self._step(rm, raw_m, voiced, ev)

    def _step(self, r: float, raw: bytes, voiced: bool, ev: list) -> None:
        if not self.speaking:
            self.ring.append((r, raw))
            self.run = self.run + 1 if voiced else 0
            if self.run >= START_BLOCKS:
                blocks = list(self.ring)
                self.speaking = True
                self.utt = bytearray(b"".join(b for _, b in blocks))
                self.rms_list = [x for x, _ in blocks]
                self.first, self.voiced, self.silence = len(blocks) - self.run, self.run, 0
                ev.append(("start",))
            return
        self.utt += raw
        self.rms_list.append(r)
        if voiced:
            self.voiced, self.silence = self.voiced + 1, 0
        else:
            self.silence += 1
        too_long = len(self.utt) >= MAX_UTTERANCE_S * SR * 2
        if self.silence >= self.end_blocks or too_long:
            ev.append(self._finish(too_long))

    def _finish(self, too_long: bool) -> tuple:
        pcm, voiced_s = bytes(self.utt), self.voiced * BLOCK_S
        core = self.rms_list[self.first:len(self.rms_list) - self.silence]  # first to last voiced block
        reject = None
        if voiced_s < MIN_SPEECH_S:
            reject = "short"
        elif steady_noise(core):
            reject = "steady_noise"
        elif too_long:
            reject = "too_long"
        self._reset()
        return ("end", pcm, reject, voiced_s)


# --- 聽：ASR（asr-service 的 asr_server.py，stdin／stdout JSON）-----------------------------------------------------
ASR_REPO = Path(os.environ.get("DUPLEX_ASR_REPO", Path(__file__).resolve().parents[1] / "asr"))
ASR_BACKEND = os.environ.get("DUPLEX_ASR_BACKEND", "qwen")  # the bundled asr/ server runs Qwen3-ASR 1.7B
ASR_FALLBACK = "qwen"  # qwen = Qwen3-ASR 1.7B (0.16 s after the stop), qwen06 = 0.6B
ASR_TERMS = ["Claude", "Claude Code", "Claude App", "Fable", "Usage Meter", "Orca"]  # without them "Claude" is heard as "Cloud"; 11-18 "Fable" → "Favorable", "Usage Meter" → "user meter"
APPEND_EVERY_BYTES = 16000  # 0.5 s of int16 PCM: append to the ASR while she is still talking
# --listen: the same asr_server also serves asr-service (⌘E on 主機, 遠端機 over ssh) on a Unix socket, so 主機 holds one
# OctoASR. It never takes over a socket another live server holds (a private-port test counter).
ASR_SHARE = os.environ.get("DUPLEX_ASR_SHARE", "1") == "1"




class AsrClient:
    """One resident asr_server.py (Qwen3-ASR). Requests are serialized (the server holds one append buffer)."""

    def __init__(self, log, backend: str = ASR_BACKEND) -> None:
        self.log, self.backend = log, backend
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = asyncio.Event()
        self.lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._err: asyncio.Task | None = None

    async def start(self) -> None:
        async with self._start_lock:  # startup and a first call can race: never two asr_server processes
            if self.proc is not None and self.proc.returncode is None:
                return
            own = ASR_REPO / ".venv/bin/python"
            py = own if own.exists() else Path(sys.executable)
            env = {**os.environ, "VOICE_ASR_BACKENDS": self.backend, "VOICE_ASR_BACKEND": self.backend}
            self.ready.clear()
            self.proc = await asyncio.create_subprocess_exec(
                str(py), str(ASR_REPO / "asr_server.py"), *(["--listen"] if ASR_SHARE else []),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env, cwd=str(ASR_REPO), limit=8 * 1024 * 1024)
            self._err = asyncio.create_task(self._watch_stderr(self.proc))

    async def _watch_stderr(self, proc) -> None:
        while line := await proc.stderr.readline():
            text = line.decode(errors="replace").strip()
            if "就緒" in text:
                self.ready.set()
                self.log("asr_ready", backend=self.backend)
            elif "失敗" in text:
                self.log("asr_error_line", text=text[:200])

    async def call(self, req: dict, timeout: float = 30.0) -> dict:
        """Send one request, return the JSON reply; a dead / hung server is restarted and raises."""
        async with self.lock:
            if self.proc is None or self.proc.returncode is not None:
                await self.start()
            try:
                await asyncio.wait_for(self.ready.wait(), 180)
                self.proc.stdin.write((json.dumps({**req, "backend": self.backend}) + "\n").encode())
                await self.proc.stdin.drain()
                line = await asyncio.wait_for(self.proc.stdout.readline(), timeout)
                if not line:
                    raise RuntimeError("asr_server closed")
                return json.loads(line)
            except BaseException:  # incl. CancelledError: a cancelled call leaves the reply unread → every later reply off by one
                if self.proc is not None and self.proc.returncode is None:
                    self.proc.kill()
                self.proc = None
                raise

    async def stop(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            self.proc.kill()

    async def start_or_fall_back(self, fallback: str = ASR_FALLBACK, ready_s: float = 180) -> None:
        """Start with self.backend; if it does not come up, run `fallback` instead (never a service without ears)."""
        await self.start()
        if self.backend == fallback:
            return
        try:
            await self._wait_ready(ready_s)
        except Exception as e:  # noqa: BLE001
            self.log("asr_start_failed", backend=self.backend, error=repr(e)[:200], back_to=fallback)
            async with self.lock:
                await self._restart(fallback)

    async def _restart(self, backend: str) -> None:
        old = self.proc
        if old is not None and old.returncode is None:
            old.kill()
            await old.wait()
        self.proc, self.backend = None, backend
        await self.start()

    async def _wait_ready(self, ready_s: float) -> None:
        """Ready, or raise when the server exits first (asr_server rejecting the backend) or ready_s passes."""
        proc = self.proc
        ready = asyncio.ensure_future(self.ready.wait())
        died = asyncio.ensure_future(proc.wait())
        try:
            await asyncio.wait({ready, died}, timeout=ready_s, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (ready, died):
                t.cancel()
        if not self.ready.is_set():
            raise RuntimeError(f"asr_server ({self.backend}) " + ("exited" if proc.returncode is not None else "not ready in time"))


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def fix_text(text: str) -> str:
    """ASR text → what she hears: Traditional (Taiwan phrasing, via clean), tight CJK spacing, product names right.
    clean converts with OpenCC s2twp when the text has simplified characters; it raises (never passes simplified
    through) if OpenCC cannot load — asr-service's「大聲失敗」rule."""
    return asrfix.fix_user_terms(asrfix.fix_context(fix_terms(tighten_cjk(clean(text))))).strip()


# --- 想：文字模型 -----------------------------------------------------------------------------------------------------
MODEL = os.environ.get("DUPLEX_TEXT_MODEL", "gemini-3.5-flash-lite")
FIRST_TOKEN_S = float(os.environ.get("DUPLEX_TEXT_FIRST_S", "3.0"))  # no first chunk by then → the same model once more, unhurried
# 大腦選「…」時 server.py 設 True：不先問本機大腦（每一句都先被它回 503 才換 Gemini，log 記成 switching）
LOCAL_OFF = False
BREAKER = Breaker()  # 跳電：本機逾時／錯誤／不在 → 之後的句子直接問 Gemini，背景試探好了才切回；整個程序一份
ON_DUTY = lambda: None  # noqa: E731  server.py sets it: who answers changed (tell the App)
FAIL_LINE = "我現在判斷不了，請直接說『接 X』或打字。"  # 本機與 Gemini 都失敗時她說的固定句
# 大腦選「Claude 雲端」時 server.py 設 True：Claude 先答，失敗才換 Gemini；本機大腦不問
CLAUDE_ON = False
CLAUDE = claudellm.MODEL
CLAUDE_FIRST_S = float(os.environ.get("DUPLEX_CLAUDE_FIRST_S", "10"))
_CLAUDE: list = []  # one ClaudeClient for the whole process, made on the first Claude turn


def claude_client() -> claudellm.ClaudeClient:
    if not _CLAUDE:
        _CLAUDE.append(claudellm.ClaudeClient())
    return _CLAUDE[0]


LOCAL = "local"  # the model name a turn answered by the local brain logs (DUPLEX_TEXT_BACKEND=local, localllm.py)
SILENT_MARK = "（沒出聲）"  # the history's model turn when she stayed quiet (= localllm.SILENT_MARK)


def _answers_confirm_question(hist: list) -> bool:
    """The user is answering her "…，這樣可以嗎？" (her last model turn came right after a needs_confirm tool result).
    That turn goes to Gemini: the local brain heard "好。" there and chatted instead of dispatching."""
    k = max((i for i, c in enumerate(hist) if c.role == "model"), default=-1)
    if k < 1:
        return False
    return any(p.function_response and (p.function_response.response or {}).get("needs_confirm") is True
               for p in hist[k - 1].parts or [])


def _signed(p):
    """A function call the local brain wrote has no thought_signature; Gemini 3 answers 400 to one in the current turn
    (QwenPaw called look_at_screen, Gemini read the screenshot). The documented placeholder lets it through."""
    if not p.function_call or p.thought_signature:
        return p
    return p.model_copy(update={"thought_signature": b"skip_thought_signature_validator"})


def _has_new_image(hist: list) -> bool:
    """Something since her last turn carries an image (a pasted picture). The local brain
    cannot see images: on 7870 QwenPaw answered 「看我的螢幕」 from check_status instead."""
    for c in reversed(hist):
        if c.role == "model":
            return False
        for p in c.parts or []:
            if p.inline_data or p.function_response and any(q.inline_data for q in p.function_response.parts or []):
                return True
    return False


OPEN_QUESTION = "（他前一句「{}」你叫了工具、還沒回答：這次兩句都要回答，先答前一句）"


def _left_open(hist: list) -> str | None:
    """His last words, if she called a tool for them and has not answered yet (only 「我看一下喔～」 or nothing).
     the next question came while check_status ran and flash-lite answered only the new one, although
    the prompt says to answer the earlier one first."""
    called = False
    for c in reversed(hist):
        texts = [p.text for p in c.parts or [] if p.text and not p.thought]
        if c.role == "model":
            if any(t not in (LOOKING,) for t in texts):
                return None
            called = called or any(p.function_call for p in c.parts or [])
        elif texts:
            words = [t for t in texts if not t.startswith("（")]
            return words[-1] if called and words else None
    return None


def _spoke_since_user(hist: list) -> bool:
    """She already said something real since the user's last words (tool results do not count as his words).
     she answered in full, then called check_status, and the 「我看一下喔～」 put before that call was
    spoken after her answer with nothing following it."""
    for c in reversed(hist):
        texts = [p.text for p in c.parts or [] if p.text and not p.thought]
        if c.role == "model" and any(t not in (LOOKING, SILENT_MARK) for t in texts):
            return True
        if c.role == "user" and texts:
            return False
    return False


LOCAL_FIRST_S = float(os.environ.get("DUPLEX_LOCAL_FIRST_S", "6"))  # local brain: no first chunk by then → Gemini (: 15 s left him waiting 17 s while QwenPaw warmed up)
STALL_S = 20.0  # no chunk for this long after the first one → the reply failed (then: llm_failed + a notice)
MAX_CONTENTS = 80 # the oldest turns are dropped past this (never between a call and its result)
KEEP_IMAGES = 8  # images older than the last 8 turns are replaced by a note
LATE_RESULT = ("[系統通知] 剛剛你先前呼叫的工具 {name} 的結果現在才到：{result}。請照這個結果回答使用者剛剛的問題。")
STILL_RUNNING = {"ok": None, "status": "還在執行，結果出來時系統會再通知你；先照使用者現在說的話回答。"}


def _shape(contents: list, n: int = 6) -> str:
    """Last few turns as "user[text,fr] model[call]" — enough to see how a rejected request was built."""
    def kind(p):
        return "fr" if p.function_response else "call" if p.function_call else "img" if p.inline_data else "text"
    return " ".join(f"{c.role}[{','.join(kind(p) for p in c.parts or [])}]" for c in contents[-n:])


def _msg(*, text: str | None = None, you: str | None = None, turn_complete: bool = False, interrupted: bool = False,
         tool_call=None, usage=None, grounding=None):
    """A Gemini Live–shaped message (only the fields server.handle reads)."""
    if usage is not None:  # generate_content's usage_metadata → the Live field names server.send_usage reads
        usage = NS(prompt_token_count=usage.prompt_token_count, response_token_count=usage.candidates_token_count,
                   thoughts_token_count=usage.thoughts_token_count, total_token_count=usage.total_token_count)
    sc = NS(model_turn=None, output_transcription=NS(text=text) if text else None,
            input_transcription=NS(text=you) if you else None, interrupted=interrupted,
            turn_complete=turn_complete, grounding_metadata=grounding)
    empty = not (text or you or turn_complete or interrupted or grounding)
    return NS(session_resumption_update=None, go_away=None, usage_metadata=usage, tool_call=tool_call,
              tool_call_cancellation=None, server_content=None if empty else sc)


def _brain_reason(e: BaseException) -> str:
    """Why the local brain could not take a turn: down (not listening), timeout (no first word in time), switching
    (it answered 503 while changing models) or error (anything else)."""
    if isinstance(e, asyncio.TimeoutError):
        return "timeout"
    if getattr(e, "status", None) == 503:
        return "switching"
    if isinstance(e, (ConnectionError, OSError)) or type(e).__name__.startswith("ClientConnector"):
        return "down"
    return "error"


# : he said 「…」, then 「…」 got 「…」 at once.
# A sentence that ends like this is not finished: wait HOLD_S for the rest (more speech joins it), then answer anyway.
UNFINISHED = re.compile(r"(……|…|\.\.\.|然後|還有|就是|那個|我想一下|想一下|等一下|等等|所以|而且|但是|可是|改成|修改成|接下來|再來|第[一二三四五六七八九十\d]+(個|項|點)?)[，,。.、\s]*$")
HOLD_S = float(os.environ.get("DUPLEX_HOLD_S", "4"))


class TextSession:
    """Stands in for a Gemini Live session (see module docstring). `hist` is the conversation, owned by the
    Activation so an App reconnect (?resume=1) continues it."""

    def __init__(self, *, client, hist: list, system: str, tools: list, asr: AsrClient, log, notify, turn: dict,
                 lat: dict | None = None, local=None, clock=None, echo=None, switchboard=None, speaker=None) -> None:
        """local: the local brain's client (localllm.LocalClient); it answers first and `client` (Gemini) takes over a
        turn it cannot start. DUPLEX_TEXT_BACKEND=local makes one. echo → her recent sentences as (text, start,
        end): the ear gate drops her own voice heard back."""
        if local is None and os.environ.get("DUPLEX_TEXT_BACKEND") == "local":
            from localllm import LocalClient
            local = LocalClient()
        self.client, self.local, self.hist, self.system, self.tools = client, local, hist, system, tools
        # clock → a line with the time now, appended to the system prompt on every reply:  flash-lite
        # called check_time before every answer (a wasted round each time, and a sentence spoken in that gap took over)
        self.clock, self.echo = clock, echo or (lambda: [])
        # speaker(audio) → (ok, score) or None (no voiceprint): only the user's voice becomes a turn (the room's
        # noise and other voices were heard as his words and answered)
        self.speaker = speaker
        self.held, self.hold_task = "", None  # an unfinished sentence waiting for its rest (UNFINISHED)
        self.gate_next = False  # the next reply answers speech: the local brain may gate it
        self.asr, self.log, self.notify = asr, log, notify
        self.switchboard = switchboard  # server-level 總機：接通中由它接走，大腦不被呼叫
        self.turn = turn  # the Activation's turn dict (sentence_mode switches handle to whole sentences)
        self.lat = lat if lat is not None else {}
        self.vad = Vad()
        self.out: asyncio.Queue = asyncio.Queue()
        self.gen: asyncio.Task | None = None
        self.mu = asyncio.Lock()  # history changes happen one at a time
        self.u_q: asyncio.Queue | None = None  # chunks of the utterance being heard
        self.u_task: asyncio.Task | None = None
        self.u_sent = 0  # bytes of vad.utt already handed to u_q
        self.asr_busy = 0  # utterances ended but not yet answered by the ASR
        self.pending: dict[str, tuple] = {}  # call id → (name, original call id): sent, no result yet
        self.results: dict[str, dict] = {}
        self.result_parts: dict[str, list] = {}  # call id → images returned with its result (no tool returns one since the tool cut)
        self.order: list[str] = []
        self.late: dict[str, str] = {}  # call id → name: the user spoke on before its result came
        self.deferred: list[types.Part] = []
        self.needs_gen = False
        self.usage = None
        self.closed = False
        self.turn["sentence_mode"] = True

    # ---- Live-session interface used by server.py --------------------------------------------------------------
    async def receive(self):
        while True:
            yield await self.out.get()

    async def send_realtime_input(self, audio=None, text=None, **_kw) -> None:
        if audio is not None:
            self._on_audio(audio.data)
        elif text is not None:
            await self._add_input([types.Part(text=text)], interrupt="text")

    async def send_client_content(self, turns=None, turn_complete: bool = True, **_kw) -> None:
        parts = [p for c in (turns or []) for p in (c.parts or [])]
        if not parts:
            return
        if turn_complete:
            await self._add_input(parts, interrupt="text")
        else:  # context only (ask_context, attachment without a question): no reply
            async with self.mu:
                await self._settle_calls()
                self._add_user(parts)

    async def send_tool_response(self, function_responses=None, **_kw) -> None:
        async with self.mu:
            for fr in function_responses or []:
                sid = fr.id
                if sid in self.pending:
                    self.results[sid] = fr.response if isinstance(fr.response, dict) else {"result": fr.response}
                    if fr.parts:  # a tool result with images (none since the tool cut)
                        self.result_parts[sid] = fr.parts
                    del self.pending[sid]
                elif sid in self.late:
                    name = self.late.pop(sid)
                    self.deferred.append(types.Part(text=LATE_RESULT.format(
                        name=name, result=json.dumps(fr.response, ensure_ascii=False)[:1500])))
                    self.deferred += [types.Part(inline_data=types.Blob(mime_type=p.inline_data.mime_type, data=p.inline_data.data))
                                      for p in fr.parts or [] if p.inline_data]
                    self.needs_gen = True
                else:
                    self.log("tool_response_unknown", id=str(sid)[:40])
            if self.order and not self.pending:
                parts = [types.Part(function_response=types.FunctionResponse(
                    id=self._orig[sid], name=self._names[sid], response=self.results.get(sid, STILL_RUNNING),
                    parts=self.result_parts.get(sid)))
                    for sid in self.order]
                self.order, self.results, self.result_parts = [], {}, {}
                self._add_user(parts)
                self.needs_gen = True
        self._kick()

    async def aclose(self) -> None:
        self.closed = True
        await self._cancel_gen()
        if getattr(self, "warm_task", None) is not None:
            self.warm_task.cancel()
        if self.u_task is not None:
            self.u_task.cancel()
            await asyncio.gather(self.u_task, return_exceptions=True)

    # ---- hearing -------------------------------------------------------------------------------------------------
    def user_speaking(self) -> bool:
        return self.vad.speaking or self.asr_busy > 0

    def _on_audio(self, pcm: bytes) -> None:
        for ev in self.vad.feed(pcm):
            if ev[0] == "start":
                self.u_q, self.u_sent = asyncio.Queue(), 0
                self.u_task = asyncio.create_task(self._asr_run(self.u_q))
                self.asr_busy += 1
                self.log("vad_start")
            else:
                _, full, reject, voiced_s = ev
                q, self.u_q = self.u_q, None
                if q is None:
                    continue
                if reject:
                    self.log("vad_reject", reason=reject, voiced_s=round(voiced_s, 2))
                    q.put_nowait(("drop",))
                else:
                    t_end = time.time()
                    self.log("vad_end", voiced_s=round(voiced_s, 2), audio_s=round(len(full) / (SR * 2), 2))
                    q.put_nowait(("end", full[self.u_sent:], full, t_end))
        if self.u_q is not None and len(self.vad.utt) - self.u_sent >= APPEND_EVERY_BYTES:
            self.u_q.put_nowait(bytes(self.vad.utt[self.u_sent:]))
            self.u_sent = len(self.vad.utt)

    async def _asr_run(self, q: asyncio.Queue) -> None:
        """Append the utterance to the ASR as it comes in; at its end send only the tail."""
        sent_samples, pending, broken = 0, bytearray(), False
        try:
            while True:
                item = await q.get()
                if isinstance(item, tuple) and item[0] == "drop":
                    return
                if isinstance(item, tuple):  # ("end", tail, full, t_end)
                    _, tail, full, t_end = item
                    t0 = time.time()
                    text = await self._final(sent_samples, bytes(pending) + tail, full, broken)
                    self.log("asr_done", text=text, asr_s=round(time.time() - t0, 3), appended_samples=sent_samples,
                             broken=broken)
                    await self._heard(text, t_end, time.time(), asrfix.peak_rms(full), t_end - len(full) / (SR * 2),
                                      audio=full)
                    return
                pending += item
                if not broken and len(pending) >= APPEND_EVERY_BYTES:
                    try:
                        r = await self.asr.call({"op": "append", "offset": sent_samples, "audio": _b64(bytes(pending)),
                                                 "fmt": "i2"})
                        if r.get("error"):
                            broken = True
                            self.log("asr_append_error", error=str(r["error"])[:80])
                        else:
                            sent_samples, pending = sent_samples + len(pending) // 2, bytearray()
                    except Exception as e:  # noqa: BLE001  fall back to sending everything at the end
                        broken = True
                        self.log("asr_append_error", error=repr(e)[:120])
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.log("asr_failed", error=repr(e)[:200])
            self.notify("主機 的語音辨識（ASR）沒有回應，這句話沒聽到，請再說一次。")
        finally:
            self.asr_busy = max(0, self.asr_busy - 1)
            # a tool result that came in while this was heard waited for it; a sentence the gates dropped starts no
            # reply of its own, so answer that result now (cancel_worker's answer was never spoken)
            self._kick()

    async def _final(self, sent_samples: int, tail: bytes, full: bytes, broken: bool) -> str:
        base = {"fmt": "i2", "language": "zh", "terms": ASR_TERMS}
        if not broken:
            r = await self.asr.call({**base, "op": "final", "offset": sent_samples, "audio": _b64(tail)})
            if not r.get("error"):
                return r.get("text") or ""
            self.log("asr_final_fallback", error=str(r["error"])[:80])
        r = await self.asr.call({**base, "audio": _b64(full)})
        if r.get("error"):
            raise RuntimeError(f"asr: {r['error']}")
        return r.get("text") or ""

    async def _heard(self, text: str, t_end: float, t_asr: float, peak: float | None = None,
                     t_start: float | None = None, audio: bytes | None = None) -> None:
        raw = text
        text = asrfix.drop_phantom(fix_text(text), peak).strip()  # after fix_text: ASR writes Simplified, lists are Traditional
        if not any(c.isalnum() for c in text):  # nothing but punctuation / empty / phantom text: noise
            self.log("asr_empty", raw=raw[:60], peak=None if peak is None else round(peak, 4))
            return
        if not eargate.screen(text, t_end if t_start is None else t_start, self.echo(), asrfix.hotwords(),
                              self.log, self.notify):  # 耳朵硬閘門，Gemini Live 在 server.handle 用同一個
            return
        if self.speaker is not None and audio:
            try:
                r = await self.speaker(audio)
            except Exception as e:  # noqa: BLE001  a broken voiceprint must not swallow his sentence
                self.log("speaker_check_error", error=repr(e)[:160])
                r = None
            if r is not None:
                ok, score = r
                self.log("speaker_check", ok=ok, score=round(score, 3), text=text[:40])
                if not ok:
                    self.log("ear_gate_drop", reason="not_user", text=text[:120])
                    return
        if self.held:  # the rest of a sentence he had not finished
            text, self.held = self.held + text, ""
            if self.hold_task is not None:
                self.hold_task.cancel()
        if UNFINISHED.search(text):
            self.held = text
            self.log("hold_unfinished", text=text[-40:])
            self.hold_task = asyncio.create_task(self._release_held(t_end, t_asr))
            return
        await self._deliver_heard(text, t_end, t_asr, audio=audio, t_start=t_start)

    async def _release_held(self, t_end: float, t_asr: float) -> None:
        """No more speech came within HOLD_S (or what came is still being heard, which joins it): answer what we have."""
        await asyncio.sleep(HOLD_S)
        while self.user_speaking():  # he went on: that utterance's _heard takes the held text and cancels this
            await asyncio.sleep(0.2)
        text, self.held = self.held, ""
        if text:
            await self._deliver_heard(text, t_end, t_asr)

    async def _deliver_heard(self, text: str, t_end: float, t_asr: float, audio: bytes | None = None,
                             t_start: float | None = None) -> None:
        """硬閘門後、大腦前：先問總機這句要不要接走；待命才交給大腦。"""
        if self.switchboard is not None:
            try:
                if await self.switchboard.handle_heard(text, audio=audio, t_start=t_start, t_end=t_end):
                    self.log("switchboard_took", chars=len(text))
                    # the user's line still shows in the App and goes into the history (a turn with no reply of hers)
                    await self.out.put(_msg(you=text))
                    await self.out.put(_msg(turn_complete=True))
                    return
            except Exception as e:  # noqa: BLE001  總機壞了不能讓整條語音路死掉：退回大腦
                self.log("switchboard_failed", error=repr(e)[:200])
            else:
                # 問小妹（ask）：總機留下一句「目前接通 X」，接在原話前面再交給大腦；取一次就清掉。
                if note := self.switchboard.take_note():
                    text = f"{note}{text}"
        await self._answer_heard(text, t_end, t_asr)

    async def _answer_heard(self, text: str, t_end: float, t_asr: float) -> None:
        lat = {"t_end": t_end, "t_asr": t_asr}
        self.lat.clear()
        self.lat.update(lat)
        self.asr_busy += 1  # keep "speaking" true until this turn is in the history
        try:
            await self._add_input([types.Part(text=text)], interrupt="speech", heard=text)
        finally:
            self.asr_busy = max(0, self.asr_busy - 1)

    # ---- history and turns ---------------------------------------------------------------------------------------
    def _add_user(self, parts: list) -> None:
        if self.hist and self.hist[-1].role == "user":
            self.hist[-1] = types.Content(role="user", parts=list(self.hist[-1].parts or []) + parts)
        else:
            self.hist.append(types.Content(role="user", parts=parts))

    async def _settle_calls(self) -> None:
        """A new user input arrives while tools are still running: give each call a placeholder result now (the
        model turn must be followed by its results); the real result comes later as a [系統通知]."""
        if not self.order:
            return
        parts = []
        for sid in self.order:
            if sid in self.results:
                resp = self.results[sid]
            else:
                resp = STILL_RUNNING
                self.late[sid] = self._names[sid]
                self.pending.pop(sid, None)
            parts.append(types.Part(function_response=types.FunctionResponse(
                id=self._orig[sid], name=self._names[sid], response=resp, parts=self.result_parts.get(sid))))
        self.order, self.results, self.result_parts = [], {}, {}
        self._add_user(parts)

    async def _add_input(self, parts: list, interrupt: str, heard: str | None = None) -> None:
        """A new user input: put it in the history and answer. "speech": heard by the local VAD/ASR. Like the Live
        path under NO_INTERRUPTION it does NOT cut the reply in progress (a TV or a cough must not stop her; only the
        stop words and the voiceprint do, in server.py) — it waits for that reply to finish, then is answered.
        "text": typed text / attachment — server.typed has already stopped her audio, so the reply in progress is
        cancelled and its turn ended."""
        if interrupt == "speech" and self.gen is not None and not self.gen.done():
            await asyncio.wait({self.gen})
        async with self.mu:
            if await self._cancel_gen():
                await self.out.put(_msg(turn_complete=True))
            await self._settle_calls()
            if heard is not None:
                await self.out.put(_msg(you=heard))
            # the local brain's addressee gate judges speech only: typed text, attachments and notices always get an answer
            self.gate_next = interrupt == "speech" and not self.deferred
            if any(p.text for p in parts) and (left := _left_open(self.hist)):
                parts = parts + [types.Part(text=OPEN_QUESTION.format(left))]
            self._add_user(self.deferred + parts)
            self.deferred = []
            self._trim()
            self.needs_gen = False
            self._start_gen()

    def _kick(self) -> None:
        """Answer something that arrived while she was busy (a tool result, a late notice) once nobody is talking."""
        if self.closed or not self.needs_gen or self.mu.locked():  # mu held: _add_input is starting the next reply itself
            return
        if (self.gen is not None and not self.gen.done()) or self.user_speaking() or self.pending:
            return
        if self.deferred:
            self._add_user(self.deferred)
            self.deferred = []
        if self.hist and self.hist[-1].role == "user":
            self.needs_gen = False
            self.gate_next = False  # a tool result or notice: always answered
            self._start_gen()

    def _sendable(self) -> list:
        """The history as sent to the model. flash-lite answered 400 "Requests ending with a model
        turn" to a last user turn that mixed a tool result with the user's next sentence (user[fr,text]; flash
        accepts it), so two replies waited 4–10 s on the fallback model. Such a turn is split in two. A history that
        really ends with a model turn gets the user turn it lacks: a placeholder result per call, or a plain nudge."""
        contents = []
        for c in self.hist:  # flash-lite rejects ONE user turn holding tool results AND text: two turns
            fr = [p for p in c.parts or [] if p.function_response]
            rest = [p for p in c.parts or [] if not p.function_response]
            if fr and rest:
                contents += [types.Content(role="user", parts=fr), types.Content(role="user", parts=rest)]
            elif c.role == "model" and any(p.function_call and not p.thought_signature for p in c.parts or []):
                contents.append(types.Content(role="model", parts=[_signed(p) for p in c.parts]))
            else:
                contents.append(c)
        if contents and contents[-1].role == "model":
            self.log("hist_ends_model", shape=_shape(contents))
            calls = [p.function_call for p in contents[-1].parts or [] if p.function_call]
            contents.append(types.Content(role="user", parts=[
                types.Part(function_response=types.FunctionResponse(id=c.id, name=c.name, response=STILL_RUNNING))
                for c in calls] or [types.Part(text="（請接著上一句回答）")]))
        return contents

    def _start_gen(self) -> None:
        self.gen = asyncio.create_task(self._run_gen())

    async def _cancel_gen(self) -> bool:
        t = self.gen
        if t is None or t.done():
            return False
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        return True

    def _trim(self) -> None:
        """Keep the history bounded: old images become a note, the oldest turns go (from a plain user turn on)."""
        for i, c in enumerate(self.hist[:-KEEP_IMAGES]):
            if any(p.inline_data for p in c.parts or []):
                self.hist[i] = types.Content(role=c.role, parts=[
                    types.Part(text="[圖片已省略]") if p.inline_data else p for p in c.parts])
        extra = len(self.hist) - MAX_CONTENTS
        if extra > 0:
            cut = extra
            while cut < len(self.hist) - 1 and not (
                    self.hist[cut].role == "user" and not any(p.function_response for p in self.hist[cut].parts or [])):
                cut += 1
            del self.hist[:cut]

    # ---- thinking ------------------------------------------------------------------------------------------------
    def _config(self, force_tool: bool = False) -> types.GenerateContentConfig:
        """force_tool: this reply must be a function call (mode ANY; measured with google_search in the
        tools: flash-lite and flash both accept it and return only the call)."""
        return types.GenerateContentConfig(
            system_instruction=self.system + (self.clock() if self.clock else ""), tools=self.tools,
            thinking_config=types.ThinkingConfig(thinking_budget=0),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tool_config=types.ToolConfig(function_calling_config=types.FunctionCallingConfig(mode="ANY"))
            if force_tool else None)

    async def warm(self) -> None:
        """A brand-new client's first request pays ~0.5 s of connection set-up (measured : first token 1.3–1.85 s
        cold, 0.8–0.9 s after a 1-token call). Pay it now, while the user is still talking. Errors don't matter."""
        t0 = time.time()
        try:
            s = await self.client.aio.models.generate_content_stream(
                model=MODEL, contents=[types.Content(role="user", parts=[types.Part(text="hi")])],
                config=types.GenerateContentConfig(max_output_tokens=1,
                                                   thinking_config=types.ThinkingConfig(thinking_budget=0)))
            async for _ in s:
                pass
            self.log("llm_warm", warm_s=round(time.time() - t0, 2))
        except Exception as e:  # noqa: BLE001
            self.log("llm_warm_failed", error=repr(e)[:120])

    async def _chunks(self, model: str, contents: list, first_timeout: float | None, force_tool: bool = False,
                      gate: bool = False):
        """The model's streamed chunks; the first one must come within first_timeout. gate: the local brain may judge
        the new speech as not meant for her and stay quiet (Gemini has no gate)."""
        if model == LOCAL:
            client, kw = self.local, {"gate": gate}
        elif model == CLAUDE:
            client, kw = claude_client(), {"force_tool": force_tool}
        else:
            client, kw = self.client, {}
        stream = await asyncio.wait_for(
            client.aio.models.generate_content_stream(model=model, contents=contents, config=self._config(force_tool), **kw),
            first_timeout)
        it = stream.__aiter__()
        first = True
        while True:
            try:
                ch = await asyncio.wait_for(it.__anext__(), first_timeout if first else STALL_S)  # a stream that stalls mid-reply must end, not hang the chat
            except StopAsyncIteration:
                return
            first = False
            yield ch

    @staticmethod
    def _loop_cut(text: str) -> int | None:
        """Where a reply that keeps saying the same clause should end, or None. The local brain (greedy)
        said 「我來查看/檢查/看看工作欄的對話：」 40+ times in a row; that history then primed the next reply into the same
        loop. A loop = the newest clause and 3 of the 5 before it are near-copies; the cut keeps the first copy."""
        spans, start = [], 0
        for m in re.finditer(r"[：:。！？!?\n]", text):
            if m.end() - start >= 4:
                spans.append((start, m.end()))
            start = m.end()
        if len(spans) < 4:
            return None
        clause = lambda sp: text[sp[0]:sp[1]].strip()
        last = clause(spans[-1])
        similar = [sp for sp in spans[-6:-1] if difflib.SequenceMatcher(None, clause(sp), last).ratio() >= 0.6]
        return similar[0][1] if len(similar) >= 3 else None

    async def _run_gen(self) -> None:
        text_out: list[str] = []
        parts: list = []
        calls: list = []
        usage = None
        emitted = False
        t0 = time.time()
        self.lat["t_gen"] = t0
        force_tool = bool(self.turn.pop("force_tool", False))  # server.py: the reply to UNGROUNDED must call a tool
        silent = None  # the local brain chose to stay quiet (gate | tool)
        cut = None
        gate, self.gate_next = self.gate_next and not force_tool, False
        try:
            contents = self._sendable()
            # one Gemini model, the same one retried once unhurried (: a second model timed out, then 429)
            chain = [(MODEL, FIRST_TOKEN_S), (MODEL, None)]
            # force_tool: Gemini honours mode ANY; the local brain ignores tool_config (told to look it up,
            # it answered in words again and looped 「我來查看一下工作欄的實際狀態：」)
            if CLAUDE_ON:
                chain = [(CLAUDE, CLAUDE_FIRST_S), (MODEL, None)]
            elif (self.local is not None and not LOCAL_OFF and BREAKER.use_local() and not _answers_confirm_question(self.hist)
                    and not _has_new_image(self.hist) and not force_tool):
                chain.insert(0, (LOCAL, LOCAL_FIRST_S))
            for attempt, (model, first_s) in enumerate(chain):
                try:
                    async for ch in self._chunks(model, contents, first_s, force_tool, gate):
                        usage = ch.usage_metadata or usage
                        silent = getattr(ch, "silent", None) or silent
                        cand = ch.candidates[0] if ch.candidates else None
                        if cand is None or cand.content is None:
                            continue
                        if cand.grounding_metadata is not None and getattr(cand.grounding_metadata, "web_search_queries", None):
                            await self.out.put(_msg(grounding=cand.grounding_metadata))
                        for p in cand.content.parts or []:
                            parts.append(p)
                            if p.function_call:
                                calls.append(p.function_call)
                            elif p.text and not p.thought:
                                if not emitted:
                                    emitted = True
                                    self.lat["t_first"] = time.time()
                                    self.log("llm_first", model=model, first_s=round(time.time() - t0, 3))
                                text_out.append(p.text)
                                await self.out.put(_msg(text=p.text))
                                cut = self._loop_cut("".join(text_out))
                                if cut is not None:
                                    break
                        else:
                            continue
                        break  # looping: stop listening; only the first copy goes into the conversation
                    if cut is not None:
                        kept = "".join(text_out)[:cut]
                        self.log("llm_loop", model=model, said=sum(map(len, text_out)), kept=len(kept))
                        parts, calls, text_out = [types.Part(text=kept)], [], [kept]
                    break
                except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001
                    if isinstance(e, asyncio.CancelledError):
                        raise
                    if emitted or attempt == len(chain) - 1:
                        raise
                    nxt = chain[attempt + 1][0]
                    if model == LOCAL:
                        reason = _brain_reason(e)
                        self.log("brain_fallback", reason=reason, error=repr(e)[:160], then=nxt)
                        if reason != "switching" and BREAKER.trip(reason):  # 503 = loading, not broken
                            self.log("brain_trip", reason=reason)
                            ON_DUTY()  # server.py: the App's brain title shows Gemini on duty
                    else:
                        self.log("llm_fallback", model=model, error=repr(e)[:160], then=nxt, shape=_shape(contents))
                    parts, calls, usage, silent = [], [], None, None
            if silent and not text_out and not calls:  # she said nothing: a model turn still closes this user turn
                parts = [types.Part(text=SILENT_MARK)]
                self.log("llm_silent", reason=silent)
            if calls and not text_out and any(c.name in SLOW_TOOLS for c in calls) and not _spoke_since_user(self.hist):
                parts.insert(0, types.Part(text=LOOKING))  # it is in the conversation too: she said it
                text_out.append(LOOKING)
                await self.out.put(_msg(text=LOOKING))
            if parts:
                self.hist.append(types.Content(role="model", parts=parts))
            if calls:
                await self._emit_calls(calls)
            await self.out.put(_msg(turn_complete=True, usage=usage))
            self.log("llm_done", chars=sum(map(len, text_out)), calls=[c.name for c in calls],
                     total_s=round(time.time() - t0, 3))
        except asyncio.CancelledError:
            if text_out:  # what was said before the user cut in stays in the conversation
                self.hist.append(types.Content(role="model", parts=[types.Part(text="".join(text_out))]))
            raise
        except Exception as e:  # noqa: BLE001  both models failed: say so, never go silent
            self.log("llm_failed", error=repr(e)[:300])
            if text_out:  # cut off mid-reply: keep what she said
                self.hist.append(types.Content(role="model", parts=[types.Part(text="".join(text_out))]))
            else:
                self.hist.append(types.Content(role="model", parts=[types.Part(text=FAIL_LINE)]))
                await self.out.put(_msg(text=FAIL_LINE))
            await self.out.put(_msg(turn_complete=True))
        finally:
            asyncio.get_running_loop().call_soon(self._kick)

    async def _emit_calls(self, calls: list) -> None:
        self._orig, self._names = getattr(self, "_orig", {}), getattr(self, "_names", {})
        fcs = []
        for c in calls:
            sid = f"c{uuid.uuid4().hex[:10]}"
            self.pending[sid], self._orig[sid], self._names[sid] = (c.name, c.id), c.id, c.name
            self.order.append(sid)
            fcs.append(NS(id=sid, name=c.name, args=dict(c.args or {})))
        await self.out.put(_msg(tool_call=NS(function_calls=fcs)))


class TextLive:
    """`async with TextLive(...) as session` — drop-in for client.aio.live.connect(...) in run_live."""

    def __init__(self, **kw) -> None:
        self.kw, self.session = kw, None

    async def __aenter__(self) -> TextSession:
        self.session = TextSession(**self.kw)
        self.session.warm_task = asyncio.create_task(self.session.warm())
        return self.session

    async def __aexit__(self, *exc) -> None:
        await self.session.aclose()
