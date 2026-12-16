"""Stop hook: 最後の報告の進捗が100%未満なのに、止める理由が書かれていなければ、ターンを終わらせない。

なぜ: 残りが全部 Claude にできる仕事なのに「残りは次回へ」「進捗 約65%」と書いて止まったことがある。
  「頼まれたら最後までやる」「勝手に範囲を狭めない」は CLAUDE.md の文章にしか無く、終わり方を見る仕組みが無かった。
何を見るか: このターン（最後の人間の発言から後）で、行の頭に「進捗 … N%」（英語なら "Progress … N%"）がある最後の発言を報告とみなす。
  N < 100 で、その発言かそれより後の発言に「止める理由:」（"Stop reason:"）の1行か「SECURITY-HALT」が無ければ block する。
  止めてよい理由の例: 人間の許可待ち（他人に影響する操作）・SECURITY-HALT・他のセッションが実行中・
  人間にしかできない操作（決済・資格情報の入力など）・外の出来事の待ち。
  最後の発言だけを見ないのは、報告の後に記録の書き込みや別の Stop フックの差し戻しが続き、報告が最後の発言にならないから。
  行の頭だけを見るのは、説明の文中の「前回は進捗 約65%で…」を報告と取り違えないため。
しないこと: 進捗の行が無いターンは見ない（短い答え）。同じターンで block するのは2回まで（止まれない輪を作らない）。
  子（agent_id あり）は見ない。
状態: <CLAUDE_HARNESS_HOME>/completion_gate/<session>.json（tmp に書いてから置き換える）。
"""
import json
import os
import re
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness_common import kind_of, line_text, state_dir  # noqa: E402

MAX_BLOCKS = 2
# 行の頭（箇条書き・番号・太字・「未解決（」の後まで）にある「進捗 … N%」。例: 「進捗: 最初の目標の約80%」「- 未解決（進捗 約65%）」
PROGRESS_RE = re.compile(
    r"^[\s>*+\-・#\d.、)）]*(?:(?:未解決|Unresolved)\s*[:：（(]?[\s*]*)?[（(]?\s*(?:進捗|Progress)[^\d\n]{0,30}?(\d{1,3})\s*[%％]",
    re.M | re.I)
# 「進捗 65% で止まっていた」「進捗 40% → 100%」のような、過去や変化を語る行は今の進捗ではない
PAST_RE = re.compile(r"^\s*(で止まって|で止めて|だった|でした|から|まで進|→|->|=>|was\b|had\b|before\b)", re.I)


def progress(text):
    """text の中の「今の進捗」の値（数）の一覧。過去や変化を語る行は除く。"""
    return [int(m.group(1)) for m in PROGRESS_RE.finditer(text) if not PAST_RE.match(text[m.end():m.end() + 20])]


REASON_RE = re.compile(r"止める理由\s*[:：]|Stop reason\s*:|SECURITY-HALT", re.I)


def log(line):
    try:
        with open(os.path.join(state_dir("completion_gate"), "completion_gate.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\t" + line + "\n")
    except OSError:
        pass


def last_turn(path):
    """-> (turn_key, [発言の文章, …]): このターン（最後の人間の発言より後）の Claude の文章を順に。"""
    rows = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    start, key = 0, ""
    for i, d in enumerate(rows):
        if d.get("type") == "user" and not d.get("isMeta") and kind_of(line_text(d)) == "human":
            start, key = i, d.get("uuid") or d.get("timestamp") or str(i)
    texts = []
    for d in rows[start + 1:]:
        if d.get("type") != "assistant":
            continue
        for c in (d.get("message") or {}).get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text" and c.get("text"):
                texts.append(c["text"])
    return key, texts


def bump(sid, key):
    """このターンで block した回数を1つ足して返す。"""
    p = os.path.join(state_dir("completion_gate"), re.sub(r"[^\w.-]", "_", sid) + ".json")
    try:
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    n = st.get("n", 0) + 1 if st.get("turn") == key else 1
    tmp = p + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"turn": key, "n": n}, f)
    os.replace(tmp, p)
    return n


def main():
    j = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
    if j.get("agent_id"):
        return 0
    sid = j.get("session_id") or ""
    tp = j.get("transcript_path") or ""
    if not sid or not os.path.exists(tp):
        return 0
    key, texts = last_turn(tp)
    at = max((i for i, t in enumerate(texts) if progress(t)), default=None)
    if at is None:
        return 0
    pct = progress(texts[at])[-1]
    if pct >= 100 or any(REASON_RE.search(t) for t in texts[at:]):
        log(f"{sid}\tPASS\tpct={pct}")
        return 0
    n = bump(sid, key)
    if n > MAX_BLOCKS:
        log(f"{sid}\tGIVEUP\tpct={pct}\tn={n}")
        return 0
    log(f"{sid}\tBLOCK\tpct={pct}\tn={n}")
    print(json.dumps({"decision": "block", "reason": (
        f"[completion] 最後の報告の進捗が {pct}% で、止める理由が書かれていません。残りが Claude にできる仕事なら、"
        "次回へ回さず、このターンで続けて実行し、終えたら進捗の行を書き直してください。"
        "止めてよいときは、報告に「止める理由: 〜」の1行を書いてください（人間の許可待ち・SECURITY-HALT・"
        "他のセッションが実行中・人間にしかできない操作や確認〈決済・資格情報・実機での確認〉・時間や外の出来事の待ち）。"
        "「次回やる」は、頼まれた範囲の残りについては理由になりません。")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(__doc__)
        sys.exit(0)
    try:
        sys.exit(main())
    except Exception:
        log("ERROR\t" + traceback.format_exc().replace("\n", " | "))
        sys.exit(0)
