"""PreToolUse / PostToolUse(Bash|PowerShell) / UserPromptSubmit hook: 重い試験の起動が3回続けて通らなかったら、4回目を止める。

なぜ: 1回7〜20分かかる起動の試験（サーバーとクライアントを立ち上げる試験）を4回回し、3回は起動しなくても分かる食い違い
  （版・組み合わせ・フォルダ）で落ちたセッションがあった。1回ごとに1つずつ直して起動し直す形で、止まって全体を見直す点が
  無く、約2時間迷走した。文章の決まりは破られた前例があるので、機械で止める。
流れ:
  pre     コマンドが重い起動（trial_gate.json の patterns / exe_names）に当たれば、1回の「試験」として数える
          （前の起動から WINDOW 秒以内は同じ試験）。通った記録（pass）の後、通らない試験が LIMIT 回たまっていたら、
          次の試験の起動を deny する。deny の文で、控え（分かったこと／残る仮説／次の1回でまとめて確かめること）を書かせる。
  note    `trial_gate.py note --session <UUID> <控え>`: 控えの3つの見出しを確かめ、次の1回を許す。
          依頼文に RELAY_MARK のある並行セッションは、親へ「trial_gate: <控え>」を送って答えを待つ（親が別の目で見る）。
  pass    `trial_gate.py pass --session <UUID> "<何が通ったか>"`: 試験が期待どおりだったら数を0に戻す。
  post    重い起動のあとに、今が何回目かと pass の打ち方を1行で知らせる。
  prompt  人間の発言か、親の「trial_gate の答え」が届いたら数を0に戻す（人か親が見たので）。
          親の側では「trial_gate: <控え>」の中身を差し込む（読みに行く往復を省く）。
止める: <CLAUDE_HARNESS_HOME>/trial_gate.off を置く。台帳: <CLAUDE_HARNESS_HOME>/trial_gate/log.tsv。
設定: <CLAUDE_HARNESS_HOME>/trial_gate.json（例は examples/trial_gate.json）。
"""
import json
import os
import re
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness_common import HARNESS_HOME, kind_of  # noqa: E402

DIR = os.path.join(HARNESS_HOME, "trial_gate")
NOTES = os.path.join(DIR, "notes")
LOG = os.path.join(DIR, "log.tsv")
OFF = os.path.join(HARNESS_HOME, "trial_gate.off")
CONF = os.path.join(HARNESS_HOME, "trial_gate.json")
LIMIT = 3
WINDOW = 8 * 60  # 1回の試験＝最初の起動から8分以内の起動（サーバー＋クライアント・起動のやり直し）
RELAY_MARK = os.environ.get("TRIAL_GATE_RELAY_MARK", "[ask-parent]")  # 依頼文にこの印がある並行セッションは、見直しを親に回す
STARTED_RE = re.compile(r"(Background|Task) \(from the session that started this one\)")
HEADS = ("分かったこと", "残る仮説", "次の1回")
NOTE_RE = re.compile(r"trial_gate:\s*(\S+?\.md)")
ANSWER_RE = re.compile(r"trial_gate の答え")

# 重い起動＝アプリ・サーバー・ゲームを立ち上げて数分待つもの。読むだけ（cat/grep/sed/head）は数えない。
DEFAULT_PATTERNS = [
    r"\b(run|launch|start|boot)_(client|server|game|app)\.(py|ps1|bat|sh)\b(?![^\n|;&]*\s(stop|kill|status)\b)",
    r"\bdocker\s+compose\s+up\b",
    r"\b(playwright\s+test|cypress\s+run)\b",
]
DEFAULT_EXE_NAMES = []   # 例: ["my_game", "my_game_server"]（起動の形のときだけ数える）


# 差し戻しの文で案内するコマンド。作業フォルダはプロジェクトなので、このファイルの絶対パスで書く
TOOL = '"' + (sys.executable or "python").replace("\\", "/") + '" "' + os.path.abspath(__file__).replace("\\", "/") + '"'


def _conf():
    try:
        with open(CONF, encoding="utf-8-sig") as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    return c.get("patterns") or DEFAULT_PATTERNS, c.get("exe_names") or DEFAULT_EXE_NAMES


_PATTERNS, _EXES = _conf()
LAUNCH_RE = re.compile("|".join(_PATTERNS), re.I)
EXE_RE = re.compile(r"\b(" + "|".join(re.escape(e) for e in _EXES) + r")\.exe\b", re.I) if _EXES else None
EXE_LAUNCH_RE = re.compile(r"(Start-Process|\bstart\b|-batchmode|-nographics|-port\b|[-+]connect|^\s*(&\s*)?[\"']?[^\s\"']*\.exe[\"']?(\s|$))", re.I)
SKIP_RE = re.compile(r"(Stop-Process|taskkill|tasklist|Get-Process|pgrep|kill\s|^\s*(for\s|cp|mv|rm|robocopy|xcopy|Copy-Item|Remove-Item|Move-Item)\b)", re.I)
READ_ONLY = re.compile(r"^\s*(cat|grep|rg|sed|head|tail|less|ls|wc|awk|find|echo|printf|Write-Host|Write-Output|git\s+(log|show|diff|grep|add|commit))\b", re.I)


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(*cols):
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("\t".join([now()] + [str(c).replace("\t", " ").replace("\n", " ")[:300] for c in cols]) + "\n")
    except OSError:
        pass


def state_path(sid):
    return os.path.join(DIR, f"{sid}.json")


def load(sid):
    try:
        with open(state_path(sid), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"trials": 0, "last": 0, "allow": 0, "waiting": ""}


def save(sid, st):
    os.makedirs(DIR, exist_ok=True)
    tmp = state_path(sid) + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, state_path(sid))


def find_sid(prefix):
    if not prefix:
        return None
    if os.path.isdir(DIR):
        for f in os.listdir(DIR):
            if f.endswith(".json") and f.startswith(prefix):
                return f[:-5]
    return prefix


def strip_heredocs(cmd):
    """ヒアドキュメントの本文（<<'EOF' … EOF）を外す。記録の文に道具の名前が書いてあるだけで数えないため。"""
    res, lines, i = [], (cmd or "").split("\n"), 0
    while i < len(lines):
        res.append(lines[i])
        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", lines[i])
        i += 1
        if m:
            end = m.group(1)
            while i < len(lines) and lines[i].strip() != end:
                i += 1
            i += 1
    return "\n".join(res)


def is_launch(cmd):
    """-> 当たった部分（無ければ None）。行ごとに見て、読むだけの行とヒアドキュメントの本文は外す。"""
    for line in re.split(r"[\n;]|&&|\|\|", strip_heredocs(cmd)):
        if READ_ONLY.match(line) or "trial_gate.py" in line:
            continue
        if SKIP_RE.search(line):
            continue
        m = LAUNCH_RE.search(line)
        if m:
            return m.group(0)
        if EXE_RE:
            m = EXE_RE.search(line)
            if m and EXE_LAUNCH_RE.search(line):
                return m.group(0)
    return None


def relay_session(tp):
    first = None
    try:
        with open(tp, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if d.get("type") != "user" or d.get("isMeta"):
                    continue
                c = (d.get("message") or {}).get("content")
                if isinstance(c, list):
                    if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
                        continue
                    c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
                if isinstance(c, str) and c.strip():
                    first = c
                    break
    except OSError:
        return False
    return bool(first and STARTED_RE.search(first[:20000]) and RELAY_MARK in first)


def pre(j):
    if os.path.exists(OFF):
        return 0
    cmd = (j.get("tool_input") or {}).get("command") or ""
    hit = is_launch(cmd)
    if not hit:
        return 0
    sid = j.get("session_id") or "unknown"
    st = load(sid)
    t = time.time()
    same_trial = t - st.get("last", 0) < WINDOW and st.get("trials", 0) > 0
    if not same_trial and st.get("trials", 0) >= LIMIT and st.get("allow", 0) <= 0:
        relay = relay_session(j.get("transcript_path") or "")
        os.makedirs(NOTES, exist_ok=True)
        note = os.path.join(NOTES, f"{sid[:8]}-{time.strftime('%Y%m%d-%H%M%S')}.md").replace("\\", "/")
        st["waiting"] = "parent" if relay else "note"
        save(sid, st)
        log(sid, "BLOCK", st["trials"], hit)
        after = ("親セッションへ「trial_gate: " + note + "」の1行だけを送り、最後の発言に「親の見立て待ち（trial_gate）」と書いて止まる。"
                 "親から「trial_gate の答え」が届いたら次の1回が開く。" if relay else "次の1回が開く。")
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"[trial_gate] 重い試験の起動が {st['trials']} 回続けて通っていません（通った記録＝trial_gate.py pass の後から数えて）。"
                "4回目を起動する前に、止まって全体を見直します。次の順でしてください:\n"
                f"①控えを {note} に書く。見出しは3つ: 「## 分かったこと」（これまでの試験で何が分かったか。落ちた理由を1回ずつ）"
                "「## 残る仮説」（まだ確かめていない原因の候補を全部。それぞれ、起動せずに確かめる方法があるか）"
                "「## 次の1回」（次の起動1回で、何をまとめて確かめるか。起動の前に済ませる点検）。\n"
                "見直すときの問い: 落ちた理由は起動しなくても分かるものではなかったか（版・組み合わせ・フォルダ・ポート）／"
                "同じ手法の先行例を読んだか／もっと小さい構成で確かめられないか。\n"
                f"②`{TOOL} note --session {sid} {note}` を回す。\n③" + after)}},
            ensure_ascii=False))
        return 0
    if not same_trial:
        st["trials"] = st.get("trials", 0) + 1
        st["last"] = t  # 試験の始まりの時刻（同じ試験の起動では動かさない）
        if st.get("allow", 0) > 0:
            st["allow"] -= 1
        log(sid, "TRIAL", st["trials"], hit)
    save(sid, st)
    return 0


def post(j):
    if os.path.exists(OFF):
        return 0
    cmd = (j.get("tool_input") or {}).get("command") or ""
    if not is_launch(cmd):
        return 0
    sid = j.get("session_id") or "unknown"
    st = load(sid)
    n = st.get("trials", 0)
    msg = (f"[trial_gate] 重い試験 {n} 回目（通った記録の後から）。結果が期待どおりなら "
           f"`{TOOL} pass --session {sid} \"<何が通ったか>\"` を回す。"
           f"通らない試験が {LIMIT} 回たまると、次の起動の前に見直しの控えを求めます。")
    if n >= LIMIT - 1:
        msg += " 次の起動の前に、起動しなくても分かる食い違い（版・組み合わせ・フォルダ・ポート）を先に点検してください。"
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}, ensure_ascii=False))
    return 0


def prompt(j):
    text = j.get("prompt") or ""
    sid = j.get("session_id") or "unknown"
    notes = [m for m in NOTE_RE.findall(text) if os.path.isfile(m)]
    if notes and not ANSWER_RE.search(text):
        with open(notes[-1], encoding="utf-8") as f:
            body = f.read()[:6000]
        ctx = ("[trial_gate] 子のセッションが重い試験を3回続けて通せず、見直しの控えを送ってきました。別の目で見て、次の3つだけをしてください: "
               "①控えを読み、見立てを決める（このまま次の1回へ進んでよいか／起動の前に確かめること・読むべき先行例・小さくできる構成は何か） "
               "②送り主へ「trial_gate の答え（親）: <見立てを3行以内>」を返す ③「子へ返しました」と1行で締める。\n控え（" + notes[-1] + "）:\n" + body)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}}, ensure_ascii=False))
        return 0
    human = kind_of(text) == "human"
    if not (human or ANSWER_RE.search(text)):
        return 0
    if not os.path.exists(state_path(sid)):
        return 0
    st = load(sid)
    if st.get("trials", 0) or st.get("waiting"):
        log(sid, "RESET", "human" if human else "parent", st.get("trials", 0))
        save(sid, {"trials": 0, "last": 0, "allow": 0, "waiting": ""})
    return 0


def cli(argv):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    if not argv or argv[0] not in ("pass", "note", "status", "reset"):
        print("使い方: trial_gate.py pass|note|status|reset --session <UUID> [<控え>|<何が通ったか>]")
        return 2
    cmd, rest = argv[0], argv[1:]
    sid = None
    if "--session" in rest:
        i = rest.index("--session")
        sid = find_sid(rest[i + 1] if i + 1 < len(rest) else "")
        rest = rest[:i] + rest[i + 2:]
    if not sid:
        print("--session <UUID> が要ります")
        return 2
    st = load(sid)
    if cmd == "status":
        print(json.dumps(st, ensure_ascii=False))
        return 0
    if cmd in ("pass", "reset"):
        log(sid, cmd.upper(), st.get("trials", 0), " ".join(rest))
        save(sid, {"trials": 0, "last": 0, "allow": 0, "waiting": ""})
        print(f"[trial_gate] 数を0に戻しました（{' '.join(rest) or cmd}）")
        return 0
    # note
    p = rest[0] if rest else ""
    if not os.path.isfile(p):
        print(f"控えが見つかりません: {p}")
        return 1
    with open(p, encoding="utf-8") as f:
        body = f.read()
    missing = [h for h in HEADS if not re.search(r"^#+\s*" + re.escape(h), body, re.M)]
    if missing or len(body.strip()) < 200:
        print(f"控えが足りません（無い見出し: {'・'.join(missing) or 'なし'}／{len(body.strip())} 字）。3つの見出しに中身を書いてください。")
        return 1
    log(sid, "NOTE", st.get("trials", 0), p)
    if st.get("waiting") == "parent":
        print(f"[trial_gate] 控えを受け取りました。親へ「trial_gate: {p}」の1行だけを送り、"
              "最後の発言に「親の見立て待ち（trial_gate）」と書いて止まってください。親の答えが届くと次の1回が開きます。")
        return 0
    st["allow"] = 1
    st["waiting"] = ""
    save(sid, st)
    print("[trial_gate] 控えを受け取りました。次の1回の試験を開けました（通ったら pass を回す）。")
    return 0


if __name__ == "__main__":
    mode = (sys.argv[1:] or [""])[0]
    if mode in ("--help", "-h"):
        print(__doc__)
        sys.exit(0)
    if mode in ("pass", "note", "status", "reset"):
        sys.exit(cli(sys.argv[1:]))
    try:
        j = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
        sys.exit({"post": post, "prompt": prompt}.get(mode, pre)(j))
    except Exception:
        log("ERROR", traceback.format_exc().replace("\n", " | "))
        sys.exit(0)
