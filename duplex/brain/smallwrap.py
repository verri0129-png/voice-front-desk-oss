"""Small-model tool-calling wrapper for 櫃檯小妹 (mlx-lm).

What it does (each piece is a recipe switch, so each can be measured on its own):
  * keeps the system+tools(+few-shot) prefix in a KV cache; a session is a copy of it, turns are appended
    (works for plain KV caches, for Qwen3.5-style hybrids whose recurrent layers cannot be trimmed, and for Gemma-family
    models whose sliding-window layers keep a rotating cache: the last two kinds are rewound through marks = snapshots)
  * first-token routing: at the first token of the assistant turn, read P(tool-call token);
    route="free"    -> plain greedy generation
    route="thresh"  -> if P(call) >= tau, force the call opener; else generate freely
    route="force"   -> always force the call opener; the tool list has an extra pseudo tool (CHAT_TOOL);
                       if the constrained name is CHAT_TOOL, roll the cache back and answer in words
  * whenever a call is opened (forced or not) the tool name is decoded under a trie of the valid names,
    so the name is always one of the declared tools
  * stops at the end of the first complete call

Model-family differences live in SYNTAX (call opener tokens / name terminator / parser).
Run with python -I. No trust_remote_code.
"""
import copy, json, re, time
import mlx.core as mx
from mlx_lm import load
from mlx_lm.models.cache import make_prompt_cache, RotatingKVCache

CHAT_TOOL = "just_reply"

# ---------- tool-call syntaxes ----------
def _parse_minicpm(text):
    m = re.search(r'<function name="([A-Za-z_]+)">(.*?)(</function>|$)', text, re.S)
    if not m: return None
    args = {}
    for k, v in re.findall(r'<param name="([A-Za-z_]+)">(.*?)(?:</param>|$)', m.group(2), re.S):
        v = v.strip()
        c = re.fullmatch(r"<!\[CDATA\[(.*?)\]\]>", v, re.S)
        args[k] = c.group(1) if c else v
    return m.group(1), args

def _parse_qwen_xml(text):
    m = re.search(r"<function=([A-Za-z_]+)>(.*?)(</function>|$)", text, re.S)
    if not m: return None
    args = {k: v.strip() for k, v in re.findall(r"<parameter=([A-Za-z_]+)>(.*?)(?:</parameter>|$)", m.group(2), re.S)}
    return m.group(1), args

def _parse_qwen_json(text):
    m = re.search(r'<tool_call>\s*(\{.*?)(</tool_call>|$)', text, re.S)
    if not m: return None
    body = m.group(1).strip()
    try:
        d = json.loads(body); return d.get("name"), d.get("arguments") or {}
    except Exception:
        n = re.search(r'"name"\s*:\s*"([A-Za-z_]+)"', body)
        if not n: return None
        args = dict(re.findall(r'"([A-Za-z_]+)"\s*:\s*"((?:[^"\\]|\\.)*)"', body[n.end():]))
        args.update({k: v for k, v in re.findall(r'"([A-Za-z_]+)"\s*:\s*(true|false|[0-9.]+)', body[n.end():])})
        return n.group(1), args

def _parse_glm47(text):
    m = re.search(r"<tool_call>\s*([A-Za-z_]+)(.*?)(</tool_call>|$)", text, re.S)
    if not m: return None
    args = {k.strip(): v.strip() for k, v in
            re.findall(r"<arg_key>(.*?)</arg_key>\s*<arg_value>(.*?)(?:</arg_value>|$)", m.group(2), re.S)}
    return m.group(1), args

def _parse_gemma4(text):
    m = re.search(r"<\|tool_call>call:([A-Za-z_]+)\{(.*)", text, re.S)
    if not m: return None
    body = m.group(2).split("<tool_call|>")[0].rstrip()
    if body.endswith("}"): body = body[:-1]
    args, i, Q = {}, 0, '<|"|>'
    while i < len(body):
        k = re.match(r"\s*,?\s*([A-Za-z_][A-Za-z0-9_]*)\s*:", body[i:])
        if not k: break
        i += k.end()
        if body.startswith(Q, i):
            j = body.find(Q, i + len(Q))
            val = body[i + len(Q): j if j >= 0 else len(body)]; i = j + len(Q) if j >= 0 else len(body)
        else:
            j, depth = i, 0
            while j < len(body) and not (body[j] == "," and depth == 0):
                depth += (body[j] in "{[") - (body[j] in "}]"); j += 1
            raw = body[i:j].strip(); i = j
            val = True if raw == "true" else False if raw == "false" else int(raw) if re.fullmatch(r"-?\d+", raw) \
                else float(raw) if re.fullmatch(r"-?\d+\.\d+", raw) else raw
        args[k.group(1)] = val
    return m.group(1), args

SYNTAX = {
    # opener = text forced once a call starts; name_end = text right after the name; stop = end of a call
    "minicpm":   dict(opener='<function name="', name_end='">', stop="</function>", parse=_parse_minicpm),
    "qwen_xml":  dict(opener="<tool_call>\n<function=", name_end=">\n", stop="</tool_call>", parse=_parse_qwen_xml),
    # MiMo: no newlines. Nothing is forced after the name: its tokenizer merges the ">" with what follows ("><parameter", "></function"),
    # and after a lone forced ">" the model often just ended the turn (calls without arguments).
    "qwen_xml_c": dict(opener="<tool_call><function=", name_end="", stop="</tool_call>", parse=_parse_qwen_xml),
    "qwen_json": dict(opener='<tool_call>\n{"name": "', name_end='", "arguments": ', stop="</tool_call>", parse=_parse_qwen_json),
    # GLM-4.7 style (Spark, Ling): <tool_call>name<arg_key>k</arg_key><arg_value>v</arg_value></tool_call>. After the name comes
    # <arg_key> or </tool_call> (both special tokens), so there is no fixed text after the name.
    "glm47":     dict(opener="<tool_call>", name_end="", stop="</tool_call>", parse=_parse_glm47),
    "glm47_nl":  dict(opener="<tool_call>", name_end="\n", stop="</tool_call>", parse=_parse_glm47),     # Ling: a newline after the name
    # Gemma 4 style: <|tool_call>call:name{k:<|"|>v<|"|>,n:3}<tool_call|>. Its template only renders tool results that follow
    # a structured tool_calls message, so history is converted back to that form before rendering (structured=True).
    "gemma4":    dict(opener="<|tool_call>call:", name_end="{", stop="<tool_call|>", parse=_parse_gemma4, structured=True),
}
CALL_START = r"<tool_call>|<function|<\|tool_call>"      # where the text of a call starts, in any syntax

def detect_syntax(tok, tools):
    """Render one assistant tool call through the model's own template and see which syntax comes out."""
    msgs = [{"role": "user", "content": "x"},
            {"role": "assistant", "content": "", "tool_calls": [{"type": "function", "function": {"name": "check_time", "arguments": {"a": "b"}}}]}]
    s = tok.apply_chat_template(msgs, tools=tools, tokenize=False)
    if '<function name="check_time">' in s: return "minicpm"
    if "<tool_call><function=check_time>" in s: return "qwen_xml_c"
    if "<function=check_time>" in s: return "qwen_xml"
    if "<tool_call>check_time<arg_key>" in s: return "glm47"
    if "<tool_call>check_time\n<arg_key>" in s: return "glm47_nl"
    if "<|tool_call>call:check_time{" in s: return "gemma4"
    if '{"name": "check_time"' in s: return "qwen_json"      # last: the tool list itself can contain this text
    raise ValueError("unknown tool-call syntax in chat template:\n" + s[-400:])


def think_kw(tok, thinking: bool) -> dict:
    """How this template is told to think or not. Qwen: enable_thinking. Templates without that switch but with
    reasoning_effort (Nex-N2.5): 'none' prefills an empty think block; leaving it out lets the model think."""
    t = getattr(tok, "chat_template", None)
    if isinstance(t, str) and "enable_thinking" not in t and "reasoning_effort" in t:
        return {} if thinking else {"reasoning_effort": "none"}
    return {"enable_thinking": thinking}


def feed(model, cache, toks):
    """Run toks through the model into cache, 512 at a time; the last position's logits (None for no tokens)."""
    logits = None
    for i in range(0, len(toks), 512):
        logits = model(mx.array(toks[i:i + 512])[None], cache=cache)
        mx.eval(logits, [c.state for c in cache])
    return logits[0, -1] if logits is not None else None


def cache_can_trim(cache):
    """True when every layer can be rewound by trimming. A RotatingKVCache (sliding-window layers of Gemma-family models)
    answers is_trimmable == True while it is still shorter than the window, but once it has wrapped the old entries
    are overwritten and trim only moves a pointer, leaving entries of the removed tokens in place. Such a layer is
    rewound from a snapshot instead. (Past bug: this used to be asked of the EMPTY prefix cache, so
    Nemotron-E4B was treated as trimmable.)"""
    return all(c.is_trimmable() and not isinstance(c, RotatingKVCache) for c in cache)

def cache_mark(cache):
    """Remember where a cache is so it can be rolled back later.
    Plain KV caches just get trimmed; recurrent ones (ArraysCache in Qwen3.5-style hybrids) keep their old arrays;
    rotating ones get a copy of their buffer (it is written in place, so a reference is not a snapshot)."""
    out = []
    for c in cache:
        if isinstance(c, RotatingKVCache):
            k, v, *rest = c.state
            k, v = (None if k is None else mx.array(k)), (None if v is None else mx.array(v))
            mx.eval([a for a in (k, v) if a is not None])
            out.append(("rot", k, v) + tuple(rest))
        elif c.is_trimmable(): out.append(None)
        else: out.append((list(c.state[0]),) + tuple(c.state[1:]))
    return out

def cache_rollback(cache, mark, n_tokens):
    for c, m in zip(cache, mark):
        if m is None: c.trim(n_tokens)
        elif isinstance(m[0], str) and m[0] == "rot":      # a fresh copy each time: the mark itself must stay untouched
            c.state = ((None if m[1] is None else mx.array(m[1])), (None if m[2] is None else mx.array(m[2]))) + tuple(m[3:])
        else: c.state = (list(m[0]),) + tuple(m[1:])


class Session:
    def __init__(self, cache, tokens, messages):
        self.cache, self.tokens, self.messages = cache, tokens, messages
        self.marks = []     # [(n_tokens, cache_mark)] rollback points; only used when the cache cannot be trimmed
        self.rebuilt = 0    # times the cache had to be rebuilt from the prefix (should stay 0)


class ToolLLM:
    def __init__(self, repo, system, tools, fewshot=None, thinking=False, route="free", tau=0.5,
                 syntax=None, after_fewshot=None, model_tok=None, wired=True, fewshot_mode="turns", force_user_only=False,
                 confirm_guard=False, temp=0.0, temp_speech_only=False):
        t = time.time()
        self.model, self.tok = model_tok or load(repo)
        self.load_s = time.time() - t
        if wired:   # same as mlx_lm.server at startup: keep the weights wired, ~15% faster per token here
            try: mx.set_wired_limit(mx.device_info()["max_recommended_working_set_size"])
            except Exception: pass
        self.route, self.tau, self.thinking = route, tau, thinking
        # force_user_only: a call is forced only in reply to something the user said, not after a tool result or a
        # system notice (there she normally has to speak; forcing a call there makes her call tools in a loop)
        self.force_user_only = force_user_only
        # confirm_guard: right after a tool result that says needs_confirm she has to ask the user, so a tool call is not
        # allowed in that turn (stops "call again with confirm=true" without the user having said yes)
        self.confirm_guard = confirm_guard
        # temp > 0: sample instead of greedy. temp_speech_only: the tool decision, the tool name and the arguments stay
        # greedy (a call starts only when the call token is the most likely one); only the words she says are sampled.
        self.temp, self.temp_speech_only = float(temp), temp_speech_only
        self.tools = list(tools)
        if route == "force":
            self.tools.append({"type": "function", "function": {"name": CHAT_TOOL,
                "description": "上面的工具都不需要時用這個：直接用說的回答使用者（聊天、介紹自己、說明你有什麼功能、簡單常識）。",
                "parameters": {"type": "object", "properties": {}}}})
        self.names = [x["function"]["name"] for x in self.tools]
        self.syn_name = syntax or detect_syntax(self.tok, self.tools)
        self.syn = SYNTAX[self.syn_name]
        enc = lambda s: self.tok.encode(s, add_special_tokens=False)
        # Token sequence of "opener + name + name_end" for every tool. The forced opener is what they all share
        # (a tokenizer may merge the end of the opener with the start of a name, e.g. "=open" in Qwen's vocabulary).
        full = {n: enc(self.syn["opener"] + n + self.syn["name_end"]) for n in self.names}
        k = min(len(v) for v in full.values()); first = next(iter(full.values()))
        while k and any(v[:k] != first[:k] for v in full.values()): k -= 1
        k = min(k, len(enc(self.syn["opener"])))
        assert k >= 1, "tool calls do not start with a common token"
        self.opener = first[:k]
        self.call_tok = self.opener[0]
        self.name_seqs = {n: tuple(v[k:]) for n, v in full.items()}
        self.trie = {}
        for n, seq in self.name_seqs.items():
            for i in range(len(seq)):
                self.trie.setdefault(seq[:i], set()).add(seq[i])
        self.seq2name = {v: k for k, v in self.name_seqs.items()}
        assert not any(a != b and b[:len(a)] == a for a in self.seq2name for b in self.seq2name), "a tool name is a token prefix of another"
        self.stop_ids = set(self.tok.eos_token_ids)
        one = lambda s: (enc(s)[0] if len(enc(s)) == 1 else None)
        self.call_end_tok, self.think_end_tok = one(self.syn["stop"]), one("</think>")
        self.nl2 = enc("\n\n")
        self.ban_vec = None   # set after the first forward (needs the vocab size)
        if fewshot and fewshot_mode == "system":      # examples as a transcript inside the system prompt (no fake history)
            system, fewshot = system + "\n\n" + self._fewshot_transcript(fewshot), None
        self.base_msgs = [{"role": "system", "content": system}] + list(fewshot or [])
        if after_fewshot and fewshot:
            note = [{"role": "system", "content": after_fewshot}]
            try: self._render(self.base_msgs + note + [{"role": "user", "content": "x"}])
            except Exception:   # template allows a system message only at the start (Qwen): close the examples with a turn pair
                note = [{"role": "user", "content": after_fewshot}, {"role": "assistant", "content": "知道了，示範裡的事都不算。"}]
            self.base_msgs += note
        # prefix = everything rendered before the first real user turn (minus one token: the last one could merge with the user's text)
        self.prefix_tokens = self._upto_next_user(self.base_msgs)
        self.prefix_cache = make_prompt_cache(self.model)
        self.trimmable = cache_can_trim(self.prefix_cache)
        self.rotating = any(isinstance(c, RotatingKVCache) for c in self.prefix_cache)
        t = time.time()
        lg = self._feed(self.prefix_cache, self.prefix_tokens)
        ban = [0.0] * lg.shape[-1]; ban[self.call_tok] = -1e9
        self.ban_vec = mx.array(ban)                  # added to the logits when a tool call is not allowed
        self.prefill_s = time.time() - t

    def _call_text(self, m):
        """An assistant tool-call message as the text this model family writes for it (via its own template)."""
        s = self.tok.apply_chat_template([{"role": "user", "content": "x"}, m], tokenize=False)
        if "<|im_start|>assistant" in s:
            s = s[s.rindex("<|im_start|>assistant") + len("<|im_start|>assistant"):]
            return s.split("</think>")[-1].replace("<|im_end|>", "").strip()
        s = s[re.search(CALL_START, s).start():]            # other templates: from the call opener to the end of the call
        j = s.find(self.syn["stop"])
        return s[:j + len(self.syn["stop"])] if j >= 0 else s.strip()

    def _fewshot_transcript(self, fewshot):
        lines = ["# 示範", "下面是幾段示範，不是真的對話，裡面的名字和事情都是假的。照這個方式回應；該呼叫工具時，你的回覆就只有工具呼叫："]
        for m in fewshot:
            if m["role"] == "user": lines.append("使用者：" + m["content"])
            elif m["role"] == "tool": lines.append("工具結果：" + m["content"])
            elif m.get("tool_calls"): lines.append("你：" + self._call_text(m))
            else: lines.append("你：" + m["content"])
        return "\n".join(lines)

    # ---------- low level ----------
    def _think_kw(self):
        return think_kw(self.tok, self.thinking)

    def _structured(self, msgs):
        """History in the form a template with structured tool calls needs: a reply that is a call becomes a tool_calls
        message, and a tool result gets the name of the call it answers."""
        out, last = [], None
        for m in msgs:
            if m["role"] == "assistant" and not m.get("tool_calls") and isinstance(m.get("content"), str):
                c = self.syn["parse"](m["content"])
                if c and c[0]:
                    m = {"role": "assistant", "content": re.split(CALL_START, m["content"])[0].strip(),
                         "tool_calls": [{"type": "function", "function": {"name": c[0], "arguments": c[1]}}]}
            if m["role"] == "assistant" and m.get("tool_calls"): last = m["tool_calls"][-1]["function"]["name"]
            if m["role"] == "tool" and not m.get("name") and last: m = dict(m, name=last)
            out.append(m)
        return out

    def _apply(self, msgs, gen):
        if self.syn.get("structured"): msgs = self._structured(msgs)
        kw = dict(tools=self.tools, add_generation_prompt=gen, tokenize=False)
        try: return self.tok.apply_chat_template(msgs, **self._think_kw(), **kw)
        except TypeError: return self.tok.apply_chat_template(msgs, **kw)

    def _render(self, msgs):
        return self._apply(msgs, True)

    def _feed(self, cache, toks):
        return feed(self.model, cache, toks)

    def _upto_next_user(self, msgs):
        """Tokens of everything that is already certain before the next user message arrives."""
        probe = self._render(msgs + [{"role": "user", "content": "QQMARKQQ"}])
        return self.tok.encode(probe[:probe.index("QQMARKQQ")], add_special_tokens=False)[:-1]

    def new_session(self):
        s = Session(copy.deepcopy(self.prefix_cache), list(self.prefix_tokens), list(self.base_msgs))
        mx.eval([c.state for c in s.cache])
        if not self.trimmable: s.marks.append((len(s.tokens), cache_mark(s.cache)))
        return s

    def trim_history(self, sess, keep_turns):
        """Sliding window: forget everything before the last `keep_turns` user turns. Call in idle time and follow it with
        idle_sync, which rewinds the cache to the fixed prefix and feeds the kept turns again. Returns messages dropped."""
        nb = len(self.base_msgs); body = sess.messages[nb:]
        users = [i for i, m in enumerate(body) if m["role"] == "user"]
        if len(users) <= keep_turns: return 0
        cut = users[-keep_turns] if keep_turns > 0 else len(body)
        sess.messages = sess.messages[:nb] + body[cut:]
        return cut

    def idle_sync(self, sess):
        """Call when the assistant has finished a turn and nothing is pending (server idle time).
        Brings the cache to the form the template gives the history once a new user message arrives
        (Qwen's template drops the empty <think> block of earlier turns), so that work is off the next turn's clock."""
        t = time.time()
        if sess.messages and sess.messages[-1]["role"] == "user":      # a turn was cut before she said anything: nothing to prepare
            return {"fed": 0, "s": 0.0}
        _, fed = self._sync_tokens(sess, self._upto_next_user(sess.messages), need_logits=False)
        return {"fed": fed, "s": time.time() - t}

    def _sync_tokens(self, sess, want, mark_at=None, need_logits=True):
        """Make the session cache hold exactly `want`, reusing the longest common prefix with what it holds now.
        sess.tokens is always exactly what is in sess.cache. Returns (last logits, tokens fed)."""
        have = sess.tokens
        n, m = 0, min(len(want), len(have))
        while n < m and want[n] == have[n]: n += 1
        if n == len(want) and need_logits: n -= 1      # need at least one token to get logits
        if n < len(have):
            if self.trimmable:
                for c in sess.cache: c.trim(len(have) - n)
            else:                                      # recurrent state cannot rewind: go back to the last mark at or before n
                while sess.marks and sess.marks[-1][0] > n: sess.marks.pop()
                if sess.marks:
                    k, mk = sess.marks[-1]
                    cache_rollback(sess.cache, mk, len(have) - k); n = k
                else:
                    assert want[:len(self.prefix_tokens)] == self.prefix_tokens
                    sess.cache = copy.deepcopy(self.prefix_cache); n = len(self.prefix_tokens); sess.rebuilt += 1
        sess.tokens = list(want)
        if mark_at is not None and not self.trimmable and n <= mark_at < len(want):
            if mark_at > n: self._feed(sess.cache, want[n:mark_at])
            if not (sess.marks and sess.marks[-1][0] == mark_at): sess.marks.append((mark_at, cache_mark(sess.cache)))
            if self.rotating and len(sess.marks) > 5: del sess.marks[1:-4]      # snapshots cost memory: keep the prefix and the last four
            return self._feed(sess.cache, want[mark_at:]), len(want) - n
        return self._feed(sess.cache, want[n:]), len(want) - n

    def _sync(self, sess, msgs):
        """Bring the session cache up to the rendered prompt for msgs (ending with the generation prompt)."""
        enc = lambda s: self.tok.encode(s, add_special_tokens=False)
        full = self._render(msgs)
        want = enc(full); mark_at = None
        if not self.trimmable:                         # rollback point right before the generation prompt
            head = self._apply(msgs, False)
            if full.startswith(head):
                h = enc(head)
                if want[:len(h)] == h: mark_at = len(h)
        sess.messages = list(msgs)
        return self._sync_tokens(sess, want, mark_at)

    @staticmethod
    def _is_user_speech(new_messages):
        m = new_messages[-1]
        return m["role"] == "user" and not str(m["content"]).startswith("[系統通知]")

    @staticmethod
    def _needs_confirm(new_messages):
        m = new_messages[-1]
        if m["role"] != "tool": return False
        try: d = json.loads(m["content"])
        except (ValueError, TypeError): return False
        return isinstance(d, dict) and d.get("needs_confirm") is True

    # ---------- one assistant turn ----------
    def turn(self, sess, new_messages, max_tokens=200, on_text=None, call_only=False, no_call=False, should_stop=None):
        """Append new_messages (user turn or tool results) and generate one assistant turn (greedy unless self.temp > 0).
        Returns dict: text, visible, call=(name,args)|None, p_call, forced, first_s, name_s, total_s, ...
        Every emitted token is fed to the cache right away, so sess.tokens == cache contents at all times.
        call_only: stop right after the decision when it is "no tool" (nothing generated, no assistant message added).
        no_call:   a tool call is not allowed in this turn (she can only speak).
        should_stop(n_tokens_so_far) -> True: the user interrupted. Generation stops before the next token; what she
                   had said so far stays in the history as her (cut) reply, an unfinished tool call is dropped.
                   result["cancelled"] is True, result["call"] is None."""
        t0 = time.time()
        if self.confirm_guard and self._needs_confirm(new_messages): no_call = True
        new_messages = list(new_messages)
        if new_messages and new_messages[0]["role"] == "user" and sess.messages and sess.messages[-1]["role"] == "user":
            # the last turn was interrupted before she said anything: the user is still talking -> one user message
            new_messages[0] = {"role": "user", "content": sess.messages[-1]["content"] + "\n" + new_messages[0]["content"]}
            sess.messages = sess.messages[:-1]
        logits, fed = self._sync(sess, sess.messages + list(new_messages))
        sync_s = time.time() - t0
        f32 = lambda x: x.astype(mx.float32)
        out = []
        info = {"fed": fed, "p_call": None, "forced": False, "name": None, "name_lp": None, "first_s": None, "name_s": None}
        detok = self.tok.detokenizer; detok.reset()
        st = {"thinking": self.thinking, "in_call": False, "ban": no_call}
        T, speech_only = self.temp, self.temp_speech_only

        def pick(lg):
            """Next token: greedy, or sampled at temperature T (see temp_speech_only in __init__)."""
            if T <= 0 or (speech_only and st["in_call"]):
                return mx.argmax(f32(lg) + self.ban_vec) if st["ban"] else mx.argmax(lg)
            if st["ban"] or not speech_only:
                return mx.random.categorical((f32(lg) + self.ban_vec if st["ban"] else f32(lg)) * (1.0 / T))
            a = mx.argmax(lg)       # words are sampled, but a call starts only when the call token is the most likely one
            return mx.where(a == self.call_tok, a, mx.random.categorical((f32(lg) + self.ban_vec) * (1.0 / T)))

        def emit(ids):
            if info["first_s"] is None: info["first_s"] = time.time() - t0
            for x in ids:
                out.append(x); detok.add_token(x)
                if on_text:
                    seg = detok.last_segment        # reading it consumes it: read once per token, pass on only spoken text
                    if seg and x != self.call_tok and not st["in_call"] and not st["thinking"]: on_text(seg)

        def feed(ids):
            lg = self.model(mx.array(ids)[None], cache=sess.cache)[0, -1]; mx.eval(lg)
            sess.tokens.extend(ids); return lg

        def open_call(lg, rest):
            """Force the rest of the call opener, then decode the tool name under the trie of valid names.
            Tokens that leave no choice are fed together in one forward pass."""
            st["in_call"] = True
            if rest: emit(rest); lg = feed(rest)
            pos = ()
            while pos not in self.seq2name:
                allowed = sorted(self.trie[pos])
                if len(allowed) == 1: t = allowed[0]
                else:
                    lp = f32(lg) - mx.logsumexp(f32(lg))
                    sub = lp[mx.array(allowed)]
                    if T > 0 and not speech_only: j = int(mx.random.categorical(sub * (1.0 / T)).item())
                    else: j = int(mx.argmax(sub).item())
                    t = allowed[j]
                    info["name_lp"] = round((info["name_lp"] or 0.0) + float(sub[j].item()), 3)
                run = [t]; pos = pos + (t,)
                while pos not in self.seq2name and len(self.trie[pos]) == 1:
                    (u,) = self.trie[pos]; run.append(u); pos = pos + (u,)
                emit(run); lg = feed(run)
            info["name"], info["name_s"] = self.seq2name[pos], time.time() - t0
            return lg

        decided = False
        y = None      # next token, already submitted for evaluation; None when `logits` is all we have
        while len(out) < max_tokens:
            if should_stop is not None and should_stop(len(out)):
                info["cancelled"] = True; break
            if not decided and not st["thinking"]:
                decided = True
                info["p_call"] = round(float(mx.softmax(f32(logits), axis=-1)[self.call_tok].item()), 5)
                if no_call:
                    st["ban"] = True
                elif (self.route == "force" and not (self.force_user_only and not self._is_user_speech(new_messages))) \
                        or (self.route == "thresh" and info["p_call"] >= self.tau):
                    info["forced"] = True
                    saved = (logits, len(out), cache_mark(sess.cache))
                    logits = open_call(logits, list(self.opener))
                    if info["name"] == CHAT_TOOL:
                        # the router chose "no tool": roll the forced call back and answer in words
                        back = len(out) - saved[1]
                        cache_rollback(sess.cache, saved[2], back)
                        del sess.tokens[len(sess.tokens) - back:]
                        del out[saved[1]:]
                        logits = saved[0]
                        st["ban"] = True
                        st["in_call"], info["forced"] = False, "chat"
                        detok.reset()
                        for x in out: detok.add_token(x)
                        if call_only: info["deferred"] = True; break
                    continue
                elif call_only:
                    y = pick(logits); mx.eval(y)        # the decision token
                    if int(y.item()) != self.call_tok:
                        info["deferred"] = True; break
            # Free greedy step, pipelined like mlx-lm: the forward pass for token k and the choice of token k+1
            # are submitted before we block on token k, so the GPU never waits for Python.
            if y is None:
                y = pick(logits); mx.async_eval(y)
            nxt = self.model(y.reshape(1, 1), cache=sess.cache)[0, -1]
            y2 = pick(nxt)
            mx.async_eval(nxt, y2)
            t = int(y.item()); sess.tokens.append(t)
            if t in self.stop_ids:
                if info["first_s"] is None: info["first_s"] = time.time() - t0
                break
            emit([t])
            if t == self.call_tok and info["name"] is None:
                logits = open_call(nxt, list(self.opener[1:])); y = None
                continue
            if st["thinking"] and (t == self.think_end_tok or (self.think_end_tok is None and "</think>" in detok.text)):
                st["thinking"] = False
                emit(self.nl2); logits = feed(self.nl2); y = None       # same layout as the no-thinking prefill
                continue
            if st["in_call"] and (t == self.call_end_tok or (self.call_end_tok is None and self.syn["stop"] in detok.text)): break
            y, logits = y2, nxt
        detok.finalize(); text = detok.text
        total = time.time() - t0
        visible = text.split("</think>")[-1].strip()
        call = self.syn["parse"](visible)
        info["appended"] = False
        if info.get("cancelled"):
            # interrupted: keep the words she got out (before any call text), drop an unfinished call or unfinished thinking
            call = None
            visible = "" if st["thinking"] else re.split(CALL_START, visible)[0].strip()
            if info["first_s"] is None: info["first_s"] = total
            if visible:
                sess.messages = sess.messages + [{"role": "assistant", "content": visible}]; info["appended"] = True
        elif info.get("deferred"): info["first_s"] = total      # nothing said yet: someone else writes this turn
        else:
            sess.messages = sess.messages + [{"role": "assistant", "content": visible}]; info["appended"] = True
        info.update(text=text, visible=visible, call=call, total_s=total, n_tokens=len(out), sync_s=sync_s,
                    tps=(len(out) - 1) / max(total - info["first_s"], 1e-6) if len(out) > 1 else 0.0)
        return info


class DualSession:
    def __init__(self, a, b): self.a, self.b = a, b
    rebuilt = property(lambda self: self.a.rebuilt + self.b.rebuilt)
    messages = property(lambda self: self.b.messages)


class DualLLM:
    """Two cached prefixes on one model.
      A = system + tools + few-shot examples: decides whether a tool is called and writes the call.
      B = system + tools, no examples:        writes everything she says.
    The examples make the small model pick tools much better, but as fake history they also show up in what she says
    ("you asked me to remember ..."). With B doing the talking they cannot. A call whose arguments carry a name that
    exists only in the examples (sentinels) is dropped and B answers instead."""
    def __init__(self, repo, speak, sentinels=(), relay_a=False, model_tok=None, b_may_call=False, **route_kw):
        self.a = ToolLLM(repo, model_tok=model_tok, **route_kw)
        assert not self.a.thinking, "dual prefix is not implemented for thinking mode"
        self.b = ToolLLM(repo, model_tok=(self.a.model, self.a.tok), wired=False, **speak)
        self.sentinels = list(sentinels)
        self.relay_a = relay_a      # True: after a tool result A also does the talking (it is reading the result out, not recalling)
        # b_may_call: when A says "no tool", B is still allowed to call one (A or B decides). Without it B cannot call, and a
        # B that wants a tool says "let me check ..." and then makes the result up.
        self.b_may_call = b_may_call
        self.model, self.tok, self.syn_name, self.trimmable = self.a.model, self.a.tok, self.a.syn_name, self.a.trimmable
        self.prefix_tokens = self.a.prefix_tokens          # the longer of the two (reported as "prefix tokens")
        self.prefill_s = self.a.prefill_s + self.b.prefill_s
        self.load_s = self.a.load_s

    def new_session(self):
        return DualSession(self.a.new_session(), self.b.new_session())

    def trim_history(self, sess, keep_turns):
        return max(self.a.trim_history(sess.a, keep_turns), self.b.trim_history(sess.b, keep_turns))

    def idle_sync(self, sess):
        ra, rb = self.a.idle_sync(sess.a), self.b.idle_sync(sess.b)
        return {"fed": ra["fed"] + rb["fed"], "s": ra["s"] + rb["s"]}

    @staticmethod
    def _mirror(dst, src, new_messages, appended):
        """Give dst the same new turn src just took (used when a turn was cut short in one of the two prefixes)."""
        new_messages = list(new_messages)
        if new_messages and new_messages[0]["role"] == "user" and dst.messages and dst.messages[-1]["role"] == "user":
            new_messages[0] = {"role": "user", "content": dst.messages[-1]["content"] + "\n" + new_messages[0]["content"]}
            dst.messages = dst.messages[:-1]
        dst.messages = dst.messages + new_messages + ([src.messages[-1]] if appended else [])

    def _from_examples(self, sess, call, new_messages):
        real = "\n".join(str(m.get("content", "")) for m in sess.b.messages[len(self.b.base_msgs):] + list(new_messages))
        vals = " ".join(str(v) for v in call[1].values())
        word = lambda s, text: re.search(r"(?<![A-Za-z0-9_-])" + re.escape(s) + r"(?![A-Za-z0-9_-])", text, re.I) is not None
        return any(word(s, vals) and not word(s, real) for s in self.sentinels)

    def turn(self, sess, new_messages, max_tokens=200, on_text=None, should_stop=None):
        t0 = time.time()
        relay = self.relay_a and new_messages[-1]["role"] == "tool"
        # on_text goes to A as well: A hands on words only when it is the one speaking (reading a result out, or the
        # confirm guard made it ask); a tool call or a deferred decision passes nothing
        r = self.a.turn(sess.a, new_messages, max_tokens, on_text=on_text, call_only=not relay,
                        should_stop=should_stop)
        guard = False
        if r.get("cancelled"):          # interrupted while A was deciding / writing a call / reading a result out
            self._mirror(sess.b, sess.a, new_messages, r["appended"])
            r.update(path="A", guard=False)
            return r
        if not r.get("deferred"):
            if r["call"] is not None and self._from_examples(sess, r["call"], new_messages):
                guard = True
                sess.a.messages = sess.a.messages[:-1]      # drop it; A's cache is put right at its next sync
            else:                                           # a tool call, or A reading a tool result out: keep it
                self._mirror(sess.b, sess.a, new_messages, True)
                r.update(path="A", guard=False)
                return r
        off = time.time() - t0
        # A said "no tool" -> B speaks (cannot call). A's call was dropped by the guard -> B decides on its own.
        rb = self.b.turn(sess.b, new_messages, max_tokens, on_text=on_text, no_call=not (guard or self.b_may_call), should_stop=should_stop)
        if rb["appended"]: sess.a.messages = sess.a.messages + [sess.b.messages[-1]]
        rb.update(first_s=rb["first_s"] + off, total_s=time.time() - t0, sync_s=r["sync_s"] + rb["sync_s"], fed=r["fed"] + rb["fed"],
                  p_call=r["p_call"], decide_s=off, path="B", guard=guard)
        return rb


def make(repo, model_tok=None, **rc):
    """ToolLLM, or DualLLM when the recipe has a separate speaking prefix (rc["speak"])."""
    if rc.get("speak"): return DualLLM(repo, model_tok=model_tok, **rc)
    rc.pop("speak", None); rc.pop("sentinels", None)
    return ToolLLM(repo, model_tok=model_tok, **rc)
