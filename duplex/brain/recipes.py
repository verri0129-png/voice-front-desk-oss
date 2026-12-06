"""Recipes = keyword args for smallwrap.make. Copied from a tuning bench and trimmed to what the
counter runs; the bench grammar is kept so a recipe name tested there means the same thing here.
Name grammar:  <prompt>[+fs<v>][+dualr][+bc][+cg][+S<temp>][@free]
  prompt: shortpq = the new persona (shortp) + the stay_silent rule; prompts/<prompt>_system.txt + prompts/tools_<prompt>.json
  +fs<v>: few-shot examples (prompts/fewshot<v>.json) as real turns in the cached prefix, closed by a system line
  +dualr: two prefixes: the example prefix decides and writes tool calls, the same prompt WITHOUT examples writes what she
          says; right after a tool result the example prefix also reads the result out. Calls carrying a value found only
          in the examples are dropped (smallwrap.DualLLM)
  +bc   : with +dualr: when the example prefix says "no tool", the plain prefix may still call one (either decides).
          Must ship with the addressee gate v2 (without it she acts on more side talk)
  +cg   : confirm guard: right after a tool result with needs_confirm=true no tool call is allowed (she must ask)
  +S0.7 : sample only the words she says at 0.7; tool decision, name and arguments stay greedy
  @free : she decides freely whether to call a tool"""
import json, os
D = os.path.dirname(os.path.abspath(__file__))
AFTER_FS = "（以上是示範，不是真的對話，不要當成使用者說過的話或你做過的事。下面才是使用者本人。）"


def _sentinels(fewshot, skip=("model", "confirm")):
    """Values that exist only in the examples: every text argument of the example calls and the ids the example tool
    results return. A real call carrying one of them, while the real conversation never mentioned it, was copied from
    the examples (smallwrap.DualLLM drops it)."""
    out = []
    for m in fewshot:
        for c in m.get("tool_calls") or []:
            for k, v in c["function"]["arguments"].items():
                if isinstance(v, str) and len(v) >= 2 and k not in skip and v not in out:
                    out.append(v)
        if m["role"] == "tool":
            try:
                d = json.loads(m["content"])
            except ValueError:
                continue
            if isinstance(d, dict) and isinstance(d.get("id"), str) and d["id"] not in out:
                out.append(d["id"])
    return out


def get(name):
    base, _, route = name.partition("@")
    parts = base.split("+")
    p = parts[0]
    system = open(f"{D}/prompts/{p}_system.txt").read().strip()
    tools = json.load(open(f"{D}/prompts/tools_{p}.json"))
    rc = dict(system=system, tools=tools, thinking=False)
    for x in parts[1:]:
        if x.startswith("fs"):
            rc.update(fewshot=json.load(open(f"{D}/prompts/fewshot{x[2:]}.json")), after_fewshot=AFTER_FS)
    samp = {}
    for x in parts[1:]:
        if len(x) > 1 and x[0] == "S" and x[1].isdigit():
            samp = dict(temp=float(x[1:]), temp_speech_only=True)
    rc.update(samp)
    if "cg" in parts:
        rc.update(confirm_guard=True)
    if "dualr" in parts:
        rc.update(speak=dict(system=system, tools=tools, thinking=False, confirm_guard="cg" in parts, **samp),
                  sentinels=_sentinels(rc.get("fewshot") or []), relay_a=True, b_may_call="bc" in parts)
    if (route or "free") != "free":
        raise KeyError(f"route {route!r}: only @free ships")
    rc.update(route="free")
    return rc
