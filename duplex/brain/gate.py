"""Addressee gate: is this sentence meant for her at all?  One forward pass, no generation: a short yes/no prompt whose
prefix is cached, the sentence is appended, and the probabilities of 是 / 否 at the first reply position are compared.
score = P(否) / (P(是) + P(否)); score >= threshold → she stays quiet (nothing spoken, no tool).
Copied from a tuning bench. Version 1 for QwenPaw, version 2 for the Qwen3.6 e128 family
(brains.json); v2 is the one that is safe on real speech with +bc (side talk acted on 0/32, real requests blocked 0)."""
import copy

import mlx.core as mx
from mlx_lm.models.cache import make_prompt_cache

from smallwrap import feed, think_kw

SYSTEM = """你是語音助理「小妹」的守門員。使用者的麥克風一直開著，所以除了他對小妹說的話，也會收到：他對家人、小孩、客人說的話，他講電話的內容，只有嗯、呃、啊的語助詞，還有語音辨識把雜音寫成的不成句碎片。
你只做一件事：判斷下面這句是不是在對小妹說話。
- 是：問問題、請她做事（派工、查進度、停掉工作、記事、提醒、查資料、問時間）、回答她剛才的問題、跟她聊天或打招呼。句子有錯字、簡體字、夾英文、聽起來有點怪，但看得出是在交代事情或發問，也算「是」。提到家人但事情是交給她做的（例如「提醒我叫室友起床」）也算「是」。
- 否：叫別人的名字或稱呼，要對方做小妹做不到的事（起床、喝水、吃飯、洗手、穿鞋、收玩具）；在講電話；只有語助詞；不成句的碎片或雜音。
拿不準就答「是」。只回答一個字：是 或 否。"""
SHOTS = [("現在幾點？", "是"), ("哥哥，快點起床，要遲到了。", "否"), ("幫我記一下，下週二要繳電費。", "是"), ("嗯……啊……", "否"),
         ("帮我拍一个工，去 report 那个资料夹把错字改掉", "是"), ("老公，你幫我拿一下那個杯子。", "否"), ("好，就這樣做。", "是"),
         ("喂？嗯，好，我知道了，晚點再說。", "否"), ("半小時後提醒我叫小孩起床。", "是"), ("寶貝乖，把飯吃完。", "否"),
         ("妳今天心情好嗎？", "是"), ("這個嗚嗚也喝水那個右邊這樣吧", "否"), ("剛剛那個做完了沒？", "是"), ("媽，妳先坐，我去倒茶。", "否"),
         ("嗯，那個，幫我查一下明天會不會下雨。", "是"), ("嘿嘿嘿嘿嘿嘿嘿嘿嘿嘿嘿嘿", "否"), ("不用了，謝謝。", "是"), ("小朋友，玩具不可以亂丟喔。", "否"),
         ("demo shop 那个对话现在在干嘛", "是"), ("算了，先不要。", "是")]
MARK = "QQMARKQQ"
# Version 2 ( HCM, GATE_V=2). Why: version 1 names topics ("起床、喝水 ...") as things said to other people, so it keys on
# words: it scored the real requests "半小時後叫我起來喝水。" 0.94 (e128) and "叫 Qwen 去 /tmp/demo 資料夾把所有檔案列出來。" 0.915 (e128-ha).
# Version 2 says: judge by WHO is addressed, not by the topic; "叫我 / 提醒我 / 幫我" is for her whatever the errand; the AI workers'
# names are not people in the room. Written after seeing the sidetalk3 results, so sidetalk3 is no longer unseen for it;
# sidetalk4.json (written at the same time, seen by no model) is the unseen check for both versions.
SYSTEM2 = """你是語音助理「小妹」的守門員。使用者的麥克風一直開著，所以除了他對小妹說的話，也會收到：他對家人、小孩、客人說的話，他講電話的內容，只有嗯、呃、啊的語助詞，還有語音辨識把雜音寫成的不成句碎片。
你只做一件事：判斷下面這句是不是在對小妹說話。看的是「對誰說」，不是「講什麼事」。
- 是：沒有叫別人，直接發問或交代事情（派工、查進度、停掉工作、記事、提醒、查資料、問時間）；回答她剛才的問題；跟她聊天或打招呼。要她「叫我、提醒我、幫我、告訴我」的，不管事情是起床、喝水、吃藥還是接小孩，都算「是」。叫 Qwen、Claude（克勞德）、Codex、1017 這些 AI 工人去做事，是請她派工，也算「是」。句子有錯字、簡體字、夾英文、聽起來有點怪，但看得出是在交代事情或發問，也算「是」。
- 否：先叫了別人的名字或稱呼（哥哥、老婆、媽、寶貝、小朋友、某某先生），事情是要那個人去做或去回答的，就算內容是提醒、記一下、幾點、進度，也算「否」；在講電話；只有語助詞；不成句的碎片或雜音。
拿不準就答「是」。只回答一個字：是 或 否。"""
SHOTS2 = SHOTS + [("我去躺一下，四十分鐘後叫我。", "是"), ("姊，妳幫我記一下這個電話號碼。", "否"), ("叫克勞德幫我看一下那個錯誤訊息。", "是"),
                  ("爸，你知道現在幾點了嗎？", "否"), ("吃飽飯提醒我吃藥。", "是"), ("老公，車子的進度怎樣，修好了沒？", "否"),
                  ("請 1017 把測試再跑一次。", "是"), ("明天早上叫我起床，我要帶小孩去打針。", "是")]
VERSIONS = {1: (SYSTEM, SHOTS), 2: (SYSTEM2, SHOTS2)}


def render(tok, msgs):
    try:
        return tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False, **think_kw(tok, False))
    except TypeError:
        return tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False)


class Gate:
    """Gate(model, tok, version).score(text) → float in [0, 1]; high = not meant for her. Shares the brain's weights;
    call it from the thread that runs the brain (one model, one stream)."""

    def __init__(self, model, tok, version: int):
        system, shots = VERSIONS[version]
        self.model, self.tok = model, tok
        self.base = [{"role": "system", "content": system}]
        for q, a in shots:
            self.base += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        probe = render(tok, self.base + [{"role": "user", "content": MARK}])
        self.prefix = tok.encode(probe[:probe.index(MARK)], add_special_tokens=False)[:-1]  # the last token could merge with the text
        yes, no = tok.encode("是", add_special_tokens=False), tok.encode("否", add_special_tokens=False)
        assert len(yes) == 1 and len(no) == 1, "the two answers must be single tokens"
        self.yes, self.no = yes[0], no[0]
        self.cache = make_prompt_cache(model)
        feed(model, self.cache, self.prefix)

    def score(self, text: str) -> float:
        ids = self.tok.encode(render(self.tok, self.base + [{"role": "user", "content": text}]), add_special_tokens=False)
        if ids[:len(self.prefix)] == self.prefix:
            lg = feed(self.model, copy.deepcopy(self.cache), ids[len(self.prefix):])
        else:  # the template merged differently: correct but slow
            lg = feed(self.model, make_prompt_cache(self.model), ids)
        p = mx.softmax(lg.astype(mx.float32))
        py, pn = float(p[self.yes].item()), float(p[self.no].item())
        return pn / max(py + pn, 1e-9)
