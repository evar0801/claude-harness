"""PreToolUse(Bash|PowerShell|Monitor|update_plan) / PostToolUse(.*) / UserPromptSubmit hook:
アプリのタスク一覧（Claude Code デスクトップアプリの mcp__ccd_turn__update_plan）の段の進め忘れを知らせる。

なぜ: 一覧は「段が進むときに advance を添える」約束だけで動いていて、Claude が添え忘れると1段目のまま止まる。
  人間は一覧を見て「止まっている」と判断し、動いている作業を取り消してしまう。
  実例: 6段の一覧が1段目「調べる」のまま、4段目の試験を28分待っていた。文章の決まりは破られた前例があるので、機械で知らせる。
流れ:
  post    update_plan を見て、段の数・今の段・段の名前を覚える（items / advance / done・start）。wrap_up で一覧は終わり。
          ほかのツールを呼ぶたびに数え、一覧を触らずに NUDGE 回たまったら「段が進んだなら advance を」と1行差し込む（NUDGE 回ごと）。
  pre     長い待ち（run_in_background・timeout が LONG_MS 以上・Monitor）に入る前に、一覧を触らずに PRE_MIN 回以上
          ツールを呼んでいたら1回だけ deny して、一覧を今の段に合わせさせる。合っているなら同じ呼び出しを送り直せば通る。
  prompt  人間の発言で新しいターンが始まったら、覚えた一覧を消す（ターンごとに新しい一覧を出すので）。
止める: <CLAUDE_HARNESS_HOME>/plan_gate.off を置く。台帳: <CLAUDE_HARNESS_HOME>/plan_gate/log.tsv。
"""
import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness_common import HARNESS_HOME, kind_of  # noqa: E402

DIR = os.path.join(HARNESS_HOME, "plan_gate")
LOG = os.path.join(DIR, "log.tsv")
OFF = os.path.join(HARNESS_HOME, "plan_gate.off")
PLAN = "mcp__ccd_turn__update_plan"
WRAP = "mcp__ccd_turn__wrap_up"
NUDGE = 10        # 一覧を触らずにこの回数ツールを呼んだら知らせる
PRE_MIN = 3       # 長い待ちの前に、一覧を触らずにこの回数以上呼んでいたら止める
LONG_MS = 300000  # これ以上の timeout は長い待ち


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(*cols):
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("\t".join([now()] + [str(c).replace("\t", " ").replace("\n", " ")[:200] for c in cols]) + "\n")
    except OSError:
        pass


def path(sid):
    return os.path.join(DIR, f"{sid}.json")


def load(sid):
    try:
        with open(path(sid), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"active": False}


def save(sid, st):
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(path(sid), "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
    except OSError:
        pass


def apply_plan(st, inp):
    """update_plan の入力から、段の名前・今の段（1始まり）・一覧が生きているかを更新する。"""
    items = inp.get("items")
    if isinstance(items, list) and items:
        st["names"] = [str(i.get("content", "")) for i in items]
        st["status"] = [str(i.get("status", "pending")) for i in items]
    names = st.get("names") or []
    status = st.get("status") or []
    if inp.get("advance"):
        cur = next((k for k, s in enumerate(status) if s == "in_progress"), None)
        if cur is not None:
            status[cur] = "completed"
            nxt = next((k for k in range(cur + 1, len(status)) if status[k] == "pending"), None)
            if nxt is not None:
                status[nxt] = "in_progress"
    for d in inp.get("done") or []:
        if isinstance(d, int) and 1 <= d <= len(status):
            status[d - 1] = "completed"
    s = inp.get("start")
    if isinstance(s, int) and 1 <= s <= len(status):
        status = ["completed" if x == "in_progress" else x for x in status]
        status[s - 1] = "in_progress"
    st["names"], st["status"] = names, status
    st["active"] = any(x != "completed" for x in status)
    st["since"] = 0
    st["denied"] = False
    return st


def current(st):
    status = st.get("status") or []
    names = st.get("names") or []
    k = next((k for k, s in enumerate(status) if s == "in_progress"), None)
    if k is None:
        return "（進行中の段なし）"
    return f"{k + 1}/{len(status)}段目「{names[k] if k < len(names) else ''}」"


def is_long_wait(name, inp):
    if name == "Monitor":
        return True
    if name in ("Bash", "PowerShell"):
        if inp.get("run_in_background"):
            return True
        try:
            return int(inp.get("timeout") or 0) >= LONG_MS
        except (TypeError, ValueError):
            return False
    return False


def post(j):
    if j.get("agent_id"):   # 子の道具の呼び出し。一覧（update_plan）は親のもので、子は持たない
        return
    sid = j.get("session_id") or "unknown"
    name = j.get("tool_name") or ""
    inp = j.get("tool_input") or {}
    st = load(sid)
    if name == PLAN:
        save(sid, apply_plan(st, inp))
        return
    if name == WRAP:
        st["active"] = False
        save(sid, st)
        return
    if not st.get("active"):
        return
    st["since"] = int(st.get("since", 0)) + 1
    save(sid, st)
    if st["since"] % NUDGE == 0:
        log(sid, "nudge", st["since"], current(st))
        msg = (f"plan_gate: タスク一覧は、この {st['since']} 回のツール呼び出しの間 {current(st)} のままです。"
               "段が進んでいるなら、次のツール呼び出しと同じメッセージで update_plan に {\"advance\": true}"
               "（飛んだなら {\"done\": [...], \"start\": n}、計画が変わったなら items の出し直し）を送ってください。"
               "ユーザーは一覧で進み具合を見ていて、動かないと止まっていると思って作業を取り消してしまいます。"
               "まだ同じ段なら、そのまま続けてかまいません。")
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}, ensure_ascii=False))


def pre(j):
    if j.get("agent_id"):   # 子の道具の呼び出し。一覧（update_plan）は親のもので、子は持たない
        return
    sid = j.get("session_id") or "unknown"
    name = j.get("tool_name") or ""
    inp = j.get("tool_input") or {}
    st = load(sid)
    if name == PLAN:  # 同じメッセージで並べた待ちより先に数を戻す（段の動きは post で1回だけ反映する）
        st["since"], st["denied"] = 0, False
        save(sid, st)
        return
    if not is_long_wait(name, inp):
        return
    if not st.get("active") or st.get("denied") or int(st.get("since", 0)) < PRE_MIN:
        return
    st["denied"] = True
    save(sid, st)
    log(sid, "deny", st.get("since"), current(st), name)
    reason = (f"plan_gate: 長い待ちに入る前に、タスク一覧を今の段に合わせてください。一覧は今 {current(st)} で、"
              f"そのあと一覧を触らずに {st.get('since')} 回ツールを呼んでいます。待っている間、ユーザーは一覧だけを見ています。"
              "段が進んでいるなら update_plan（advance など）をこの呼び出しと同じメッセージで送り直してください。"
              "今の段で合っているなら、同じ呼び出しをそのまま送り直せば通ります。")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}, ensure_ascii=False))


def prompt(j):
    sid = j.get("session_id") or "unknown"
    if kind_of(str(j.get("prompt") or "")) != "human":  # 別セッションの知らせ・自動の出来事は、ターンの一覧を消さない
        return
    save(sid, {"active": False})


def main():
    if os.path.exists(OFF):
        return
    try:
        j = json.loads(sys.stdin.buffer.read().decode("utf-8-sig") or "{}")
    except ValueError:
        return
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    {"pre": pre, "post": post, "prompt": prompt}.get(mode, lambda _j: None)(j)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(__doc__)
        sys.exit(0)
    try:
        main()
    except Exception:  # フックの失敗で作業を止めない
        log("error", traceback.format_exc().replace("\n", " | "))
