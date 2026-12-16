"""PreToolUse hook (matcher Workflow): make Claude declare a one-line preflight in every workflow script BEFORE it runs,
covering the largest token sinks measured in past runs, and cap the number of child agents by the parent's effort.

Measured over every Workflow run on disk (4 runs, 67 child agents; cost-weighted shares):
  readonly=  each child starts with ~66k-95k tokens (CLAUDE.md chain + memory + skill list + tool names) and re-reads it
             every turn = 37% of cost. Read-only stages as a read-only agent type that skips the CLAUDE.md injection
             start at ~46k instead of ~89k (N=5).
  shared=    prompts told every child to read the same big files = 12%.
  5h=/week=  a plan-limit hit killed 10 children ~20 min into a run; what they had spent = 9.4%, and
  ckpt=      resume re-runs a dead child from scratch unless it left its partial result on disk.

Why a declaration instead of detection: regex over JavaScript missed the heaviest real run (children fanned out via
TASKS.map -> only 2 agent( in the text), flagged negations, and "use a read-only agent" is harmful for stages that must
write files. Requiring the author to state each decision catches every script and costs one line.

Why it DENIES: a Workflow runs in the background once accepted, so a warning lands after the waste is committed.
Deny costs one main-loop turn, returns the reason to Claude (exit 2 + stderr), and needs no human.

Preflight line (anywhere in the script, one line):
  // preflight: at=2026-01-01T05:10 5h=21% week=17% agents=6 readonly=Explore ckpt=<scratch>/wf/ shared=none
Usage over the limits is refused unless:   // workflow-lint-ok: usage <reason>
at= must be within FRESH_MIN minutes: a saved script re-launched via scriptPath / resumeFromRunId would otherwise pass
with hours-old usage numbers.

Hardening (each bypass was actually run against an earlier lint()):
  - MAX_PARALLEL was read from its FIRST match, comments included: "// MAX_PARALLEL = 2" above "const MAX_PARALLEL = 20"
    passed. Now comments and string contents are blanked first and EVERY assignment counts (the largest decides).
  - agents= was taken on trust: agents=4 with 30 agent() calls passed. Now the script is counted statically (agent( calls,
    times the bound of numeric for-loops, Array.from({length: N}), and literal arrays or arrays in the Workflow's args
    mapped over) and the count must not exceed agents= nor the tier cap. An agent( inside a loop whose count cannot be
    known statically (a for with a variable bound, while/do, .map over an unknown array) is denied.
  - "workflow-lint-ok: agents <words>" is accepted only when <words> appear in the user's own utterances in this
    session's transcript (brief_check.user_texts: not child reports, not Claude's additions).
  - a scriptPath that cannot be read, or any error after the input was parsed, denies instead of exiting 0.
Not covered: named workflows (the script is resolved after the hook). If python cannot start or the hook times out,
the call proceeds.
"""
import json, os, re, sys, tempfile, traceback
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
from harness_common import HARNESS_HOME, state_dir  # noqa: E402

try:
    LOG = os.path.join(state_dir("workflow_lint"), "workflow_lint.log")
except OSError:   # 状態の置き場を作れなくても、lint 自体は止めずに動かす（ログだけ一時フォルダへ）
    LOG = os.path.join(tempfile.gettempdir(), "workflow_lint.log")
LIMIT_5H, LIMIT_WEEK = 70, 90  # 初期値（根拠のある閾値ではない。空振り・見逃しを見て動かす）
FRESH_MIN = 30
# 親の effort ごとの上限（同時数, 1回の台本の子の数）。Workflow の中の子は関門を通らないので、上限は台本が持つ。
# Workflow は「費用より速さ」の最上位の手段で、どこまで使うかは親の effort で決める。
# ultracode が一番上。数字は見積もりで、5時間枠をどれだけ速く減らすかは未検証。
TIERS = {"low": (2, 4), "medium": (3, 8), "high": (4, 10), "xhigh": (4, 12), "max": (5, 14), "ultracode": (6, 16)}
TIER_UNKNOWN = "medium"  # effort が読めないときは、これまでの上限（同時3）と同じ段に置く
FIELDS = ("readonly", "ckpt", "shared")
GATE_STATE = os.path.join(HARNESS_HOME, "spawn_gate")
MUST = r"必読|必ず(最初に)?読|最初に読|先に読|目を通して|全件を読|must[- ]read|read (the following |these )?(files )?(first|before)"

HELP = (
    "台本に次の1行を足してから再投入してください（値は自分の判断を書く。空欄不可）:\n"
    "  // preflight: at=YYYY-MM-DDTHH:MM 5h=NN% week=NN% agents=N readonly=<...> ckpt=<...> shared=<...>\n"
    "- agents: この台本が出す子の数の見込み（周回の出し直しも含めた最大）。親の effort ごとの上限は "
    + " / ".join(f"{k} {v[1]}体" for k, v in TIERS.items()) + "。"
    "ユーザーが体数を言ったときだけ `// workflow-lint-ok: agents <ユーザーの言葉>`。\n"
    "- at: いまの現地時刻（`date +%FT%H:%M`）。5h/week: 起動直前に mcp__ccd_session_mgmt__get_usage を呼んだ値"
    "（呼べない環境なら 5h=不明(理由)）。子は run の途中で上限に当たると、"
    "それまでの支払いが丸ごと無駄になる（過去に起動約20分後に10体停止）。"
    f"5h≥{LIMIT_5H}% か week≥{LIMIT_WEEK}% なら体数・往復を減らすか、リセット後に回す。\n"
    "- readonly: 読むだけ・引用で終わる段を、CLAUDE.md を読まない読み取り専用の型（例 agentType:'Explore'）にしたか。"
    "🔴 その型はファイルを作れず CLAUDE.md も入らない。書く段・安全規範が要る段は書ける型のまま。"
    "全段が書く段なら readonly=なし(全段書き込み)。\n"
    "- ckpt: 長い子（30往復超の見込み）に途中結果を追記させるファイルの場所。"
    "prompt に「このファイルがあれば続きから」と書く（resume は途中死した子を一から払い直す）。短い子だけなら ckpt=なし(短い)。\n"
    "- shared: 複数の子が同じ大きいファイルを読む指示を消したか。CLAUDE.md は既定の子には自動注入済み。"
    "引き継ぎ・判断ログ・索引など大きいファイルは、親がすでに持っている事実だけ args/prompt に数行で渡すか、"
    "先頭の要約役1体の出力を後段へ渡す。該当なしなら shared=なし。\n"
    "- 同時数: 台本に `const MAX_PARALLEL = N` を置き、子を並べる所でその値を使う。N の上限は親の effort で決まる（"
    + " / ".join(f"{k} {v[0]}" for k, v in TIERS.items()) + "。effort が読めなければ medium）。"
    "Workflow の中の子は関門（spawn_gate）を通らない。直列だけの台本・ユーザーが上限を言った台本は `// workflow-lint-ok: parallel 理由`。"
)


def usage_ok(src):
    return re.search(r"workflow-lint-ok:\s*usage\s+[^\s<]", src, re.I) is not None


def effort_of(transcript_path, tail_bytes=400_000):
    """セッションの記録の最後の assistant 行の "effort" を返す（例 "high"）。読めなければ None。
    デスクトップアプリの記録の assistant 行に "effort":"high" が入っているのを確かめた。"""
    try:
        with open(os.path.expanduser(transcript_path), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail_bytes))
            tail = f.read().decode("utf-8", errors="replace")
    except (OSError, TypeError):
        return None
    for line in reversed(tail.splitlines()):
        if '"type":"assistant"' in line:
            m = re.search(r'"effort"\s*:\s*"([A-Za-z]+)"', line)
            if m:
                return m.group(1).lower()
    return None


def ultra_mode_of(transcript_path):
    """記録の中の最後の ultracode の印がオン（ultra_effort_enter）なら True。
    ultracode はアプリの Effort スライダーの最上段で、オンにしても assistant 行の "effort" は xhigh のまま。
    オン／オフは attachment の type（ultra_effort_enter / ultra_effort_exit）でだけ分かる（過去の記録で確かめた）。
    印は会話の前の方にあることがあるので全体を見る。1行ずつ読むと大きい記録で登録の timeout（10秒）を越えうるので、
    末尾から探す（mmap.rfind）。"""
    import mmap
    try:
        with open(os.path.expanduser(transcript_path), "rb") as f:
            try:
                mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            except ValueError:      # 空のファイル
                return False
            with mm:
                on = mm.rfind(b'"type":"ultra_effort_enter"')
                off = mm.rfind(b'"type":"ultra_effort_exit"')
    except (OSError, TypeError):
        return False
    return on > off


def ultracode_on(session_id):
    """ユーザーの発言で ultracode の印が付いたか（spawn_gate が控える印の理由を見る）。"""
    try:
        with open(os.path.join(GATE_STATE, f"{session_id}.json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError, TypeError):
        return False
    return any("ultracode" in str((p or {}).get("why", "")).lower() for p in (st.get("permits") or {}).values())


def tier_of(effort, ultracode=False):
    """上限の段を決める。ultracode は effort の最上段より上に置く。"""
    if ultracode or (effort and "ultra" in effort):
        return "ultracode"
    return effort if effort in TIERS else TIER_UNKNOWN


def blank_js(src):
    """コメントを消し、文字列・テンプレートの中身を空白にした台本（引用符と改行は残す）。数え物はこれで見る。"""
    out, i, n = [], 0, len(src)
    while i < n:
        c = src[i]
        if c == "/" and src.startswith("//", i):
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif c == "/" and src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(re.sub(r"[^\n]", " ", src[i:j]))
            i = j
        elif c in "'\"`":
            j = i + 1
            while j < n and src[j] != c and not (c != "`" and src[j] == "\n"):
                j += 2 if src[j] == "\\" else 1
            j = min(j, n - 1)
            out.append(c + re.sub(r"[^\n]", " ", src[i + 1:j]) + src[j])
            i = j + 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _close(code, i):
    """code[i] の括弧（( [ {）に対応する閉じ括弧の位置。無ければ末尾。"""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = []
    for k in range(i, len(code)):
        ch = code[k]
        if ch in pairs:
            stack.append(pairs[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
            if not stack:
                return k
    return len(code) - 1


def _resolve_args(expr, args):
    """'args' / 'args.tasks' / 'args.a.b' を Workflow の args から引き、配列ならその長さ。引けなければ None。"""
    if args is None or not re.fullmatch(r"args(\.\w+)*", expr or ""):
        return None
    v = args
    for k in expr.split(".")[1:]:
        if not isinstance(v, dict) or k not in v:
            return None
        v = v[k]
    return len(v) if isinstance(v, (list, dict)) else None


def _body_after(code, head_end):
    """for (…) / while (…) の頭の閉じ括弧の位置から、本体の終わり。"""
    k = head_end + 1
    while k < len(code) and code[k].isspace():
        k += 1
    end = _close(code, k) if k < len(code) and code[k] == "{" else code.find(";", k)
    return end if end >= 0 else len(code)


def count_agents(code, args=None, detail=False):
    """台本が出す子の数の静的な下限: agent( の呼び出しごとに、囲んでいる繰り返しの回数を掛けて足す。
    数えられる繰り返し: for (let i = A; i < B; …) / Array.from({ length: N }…) / Array(N)・new Array(N) に続く .map 等 /
    台本の中で書いた配列（const T = [ … ]）か Workflow の args の配列に対する T.map・T.forEach・for (… of T)・pipeline(T, …)。
    数えられない繰り返し（上限が変数の for・while・do・中身の分からない配列の map）の中の agent( は、回数を決められない。
    detail=True なら (数, 数えられない繰り返しの中の agent( の数) を返す。"""
    spans = []      # (始まり, 終わり, 回数)  回数 None = 数えられない
    numeric_for = set()
    for m in re.finditer(r"\bfor\s*\(\s*(?:let|var|const)?\s*(\w+)\s*=\s*(\d+)\s*;\s*\1\s*(<=?)\s*(\d+)\s*;", code):
        times = int(m.group(4)) - int(m.group(2)) + (1 if m.group(3) == "<=" else 0)
        head_end = _close(code, code.index("(", m.start()))
        numeric_for.add(m.start())
        spans.append((head_end, _body_after(code, head_end), max(times, 0)))
    for m in re.finditer(r"\bArray\.from\s*\(\s*\{\s*length\s*:\s*(\d+)\s*\}|\b(?:new\s+)?Array\s*\(\s*(\d+)\s*\)", code):
        n = int(m.group(1) or m.group(2))
        # この式の続き（.fill(…).map(…) / Array.from の第2引数）の範囲
        start = m.start()
        k = code.index("(", start)
        end = _close(code, k)
        while True:
            t = re.match(r"\s*\.\s*\w+\s*\(", code[end + 1:])
            if not t:
                break
            end = _close(code, end + t.end())
        spans.append((start, end, n))
    arrays = {}
    for m in re.finditer(r"\b(?:const|let|var)\s+(\w+)\s*=\s*\[", code):
        b = m.end() - 1
        e = _close(code, b)
        body = code[b + 1:e]
        depth, items, seen = 0, 0, False
        for ch in body:
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
            elif ch == "," and depth == 0:
                items += 1 if seen else 0
                seen = False
                continue
            if not ch.isspace():
                seen = True
        arrays[m.group(1)] = items + (1 if seen else 0)
    def size_of(expr):
        if expr in arrays:
            return arrays[expr]
        return _resolve_args(expr, args)

    # 配列に対する繰り返し（.map 等・pipeline・for … of）。中身の数が分からなければ None
    for m in re.finditer(r"(?<![\w$.])([\w$]+(?:\.[\w$]+)*)\s*\.\s*(?:map|forEach|flatMap|filter)\s*\(", code):
        spans.append((m.start(), _close(code, m.end() - 1), size_of(m.group(1))))
    for m in re.finditer(r"(?<![\w$.])pipeline\s*\(\s*([\w$]+(?:\.[\w$]+)*)\s*,", code):
        spans.append((m.start(), _close(code, code.index("(", m.start())), size_of(m.group(1))))
    for m in re.finditer(r"\bfor\s*\(", code):
        if m.start() in numeric_for:
            continue
        head_end = _close(code, m.end() - 1)
        of = re.match(r"\s*(?:const|let|var)\s+[\w$\[\]{},\s]+\s+of\s+([\w$]+(?:\.[\w$]+)*)\s*$", code[m.end():head_end])
        spans.append((head_end, _body_after(code, head_end), size_of(of.group(1)) if of else None))
    for m in re.finditer(r"\bwhile\s*\(", code):
        head_end = _close(code, m.end() - 1)
        if not re.match(r"\s*;", code[head_end + 1:head_end + 3]):      # do { … } while (…); の後ろの while は除く
            spans.append((head_end, _body_after(code, head_end), None))
    for m in re.finditer(r"\bdo\s*\{", code):
        spans.append((m.end() - 1, _close(code, m.end() - 1), None))
    total, unknown = 0, 0
    for m in re.finditer(r"(?<![\w.$])agent\s*\(", code):
        if re.search(r"function\s*$", code[max(0, m.start() - 12):m.start()]):
            continue
        times, unk = 1, False
        for a, b, n in spans:
            if a <= m.start() <= b:
                if n is None:
                    unk = True
                else:
                    times *= n
        total += times
        unknown += unk
    return (total, unknown) if detail else total


def said_by_user(words, said):
    """words がユーザーの発言（said）にあるか。空白・全角半角の違いは見ない。said が None（記録が読めない）なら確かめない。"""
    if said is None:
        return True
    import unicodedata
    def norm(s):
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or ""))
    w = norm(words)
    return bool(w) and any(w in norm(s) for s in said)


def lint(src, tier=TIER_UNKNOWN, said=None, args=None):
    """said: ユーザーの発言の一覧（brief_check.user_texts）。渡せば workflow-lint-ok: agents の言葉と照合する。
    args: Workflow に渡す args（配列の長さで繰り返しの回数を数える）。"""
    problems, hints = [], []
    max_parallel, max_agents = TIERS[tier]
    code = blank_js(src)
    ok_agents = re.search(r"workflow-lint-ok:\s*agents\s+([^\s<][^\n]*)", src, re.I)
    if ok_agents and not said_by_user(ok_agents.group(1).replace("*/", "").strip(), said):
        problems.append(f"workflow-lint-ok: agents の「{ok_agents.group(1).strip()[:60]}」が、この会話のユーザーの発言に見つかりません。"
                        "体数の上書きはユーザーが体数を言ったときだけです（その言葉をそのまま書く）。")
        ok_agents = None
    counted, unknown = count_agents(code, args, detail=True)
    if unknown and not ok_agents:
        problems.append(f"子を出す agent() のうち {unknown} か所が、回数を台本から数えられない繰り返し（上限が変数の for・while・"
                        "中身の分からない配列の map 等）の中にあります。上限を数字で書く（for (let i = 0; i < 6; i++)）、配列を台本の中に"
                        "書くか args で渡す、のどれかにしてください。ユーザーが体数を言ったときだけ `// workflow-lint-ok: agents <その言葉>` で通ります。")
    m = re.search(r"preflight:(.*)", src)
    if len(re.findall(r"preflight:", src)) > 1:
        problems.append("preflight 行が2つ以上あります。どちらの値を信じるか決まらないので、1行にしてください。")
    if not m:
        problems.append("preflight 行がありません。")
    else:
        line = m.group(1)
        vals = {k: v for k, v in re.findall(r"(\w+)\s*=\s*(\S+)", line)}
        missing = [k for k in ("at", "5h", "week", "agents") + FIELDS if not vals.get(k) or vals[k].startswith("<")]
        if "agents" not in missing:
            na = re.match(r"(\d+)$", vals["agents"])
            if not na:
                problems.append("agents= は子の数を整数で書いてください（例 agents=6）。")
            else:
                if counted > int(na.group(1)):
                    problems.append(f"台本には agent() が少なくとも {counted} 回あります（繰り返しの回数を掛けた数）が、agents={na.group(1)} です。"
                                    "agents= は周回の出し直しも含めた最大を書いてください。")
                if not ok_agents and max(int(na.group(1)), counted) > max_agents:
                    problems.append(f"agents={max(int(na.group(1)), counted)} は、親の effort（{tier}）の上限 {max_agents} 体を超えています。"
                                    "台本を波に分けるか、タスクを減らしてください。")
        if missing:
            problems.append("preflight に値の無い項目があります: " + ", ".join(missing))
        if "at" not in missing:
            try:
                at = datetime.fromisoformat(vals["at"])
                age = (datetime.now(at.tzinfo) - at).total_seconds() / 60   # 時差つき（+09:00）でも引き算できるように
                if not -5 <= age <= FRESH_MIN:
                    problems.append(f"at={vals['at']} は{age:.0f}分前です（{FRESH_MIN}分以内）。保存した台本の再投入・resume でも"
                                    "使用率は今の値を get_usage で取り直し、preflight 行だけ書き換える（resume のキャッシュは消えない）。")
            except ValueError:
                problems.append("at= は ISO 形式の現地時刻で書いてください（例 at=2026-01-01T05:10。`date +%FT%H:%M` で取れる）。")
        for key, limit in (("5h", LIMIT_5H), ("week", LIMIT_WEEK)):
            n = re.match(r"(\d+(?:\.\d+)?)%?$", vals.get(key, ""))
            if vals.get(key, "").startswith("不明("):
                continue  # get_usage が使えない環境（claude -p 等）。理由付きなら通す
            if vals.get(key) and not n:
                problems.append(f"{key}= は数値で書いてください（例 {key}=21%。取れない環境なら {key}=不明(理由)）。")
            elif n and float(n.group(1)) >= limit and not usage_ok(src):
                problems.append(f"{key}={n.group(1)}% は閾値{limit}%以上です。子が途中で上限に当たると払った分が消えます。"
                                "体数・往復を減らすかリセット後に回す。承知で走らせるなら `// workflow-lint-ok: usage 理由`。")
    if not re.search(r"workflow-lint-ok:\s*parallel\s+[^\s<]", src, re.I):
        # コメントの中は数えず、代入は全部見る（最初の1つだけ見ていたので、後ろの大きい値が通った）
        sets = re.findall(r"\bMAX_PARALLEL\s*=(?!=)\s*([^\s;,)]+)", code)
        nums = [int(v) for v in sets if v.isdigit()]
        if not sets:
            problems.append("`const MAX_PARALLEL = N` がありません（Workflow の中の子は関門を通らないので、同時数の上限は台本が持つ）。")
        elif len(nums) < len(sets):
            problems.append("MAX_PARALLEL には数字をそのまま書いてください（式や変数では上限を確かめられません）: "
                            + ", ".join(v for v in sets if not v.isdigit()))
        elif max(nums) > max_parallel:
            problems.append(f"MAX_PARALLEL={max(nums)} は、親の effort（{tier}）の上限 {max_parallel} を超えています。")
        elif len(re.findall(r"\bMAX_PARALLEL\b", code)) - len(sets) < 1:
            problems.append("MAX_PARALLEL を宣言しただけで、子を並べる所で使っていません。")
    # ヒントのみ（止める根拠にはしない。正規表現では意図を判定できないため）
    for mm in re.finditer(MUST, src, re.I):
        hints.append("「" + src[max(0, mm.start() - 40): mm.end() + 60].replace("\n", " ") + "」")
        if len(hints) >= 3:
            break
    return problems, hints


def user_said(transcript_path):
    """この会話のユーザーの発言（brief_check.user_texts）。読めなければ None。"""
    try:
        from brief_check import user_texts
        return user_texts(os.path.expanduser(transcript_path)) if transcript_path else None
    except Exception:
        log("ERROR\tuser_said\t" + traceback.format_exc().replace("\n", " | "))
        return None


def deny(text):
    sys.stderr.buffer.write(("[workflow_lint] 起動前に止めました。\n- " + text).encode("utf-8"))
    return 2


def main():
    j = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
    if j.get("tool_name") != "Workflow":
        return 0
    try:
        return check(j)
    except Exception:
        log("ERROR\t" + traceback.format_exc().replace("\n", " | "))
        return deny("lint の中で例外が出たため、確かめられないまま通さずに止めました。同じ呼び出しを1回だけやり直し、"
                    "続けて止まるなら Workflow を使わず子を出さずに進めてください（中身は workflow_lint.log の ERROR 行）。")


def check(j):
    ti = j.get("tool_input") or {}
    src = ""
    if ti.get("scriptPath"):  # ランタイムは scriptPath を script/name より優先する（agent-sdk の Workflow 入力表）
        p = os.path.expanduser(ti["scriptPath"])
        if not os.path.isabs(p) and j.get("cwd"):
            p = os.path.join(j["cwd"], p)
        try:
            raw = open(p, "rb").read()
        except OSError as e:
            return deny(f"scriptPath の台本を開けません（{p}: {e.strerror or e}）。開けない台本は確かめられないので通しません。"
                        "絶対パスで渡すか、script に中身を入れてください。")
        try:
            src = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            src = raw.decode("cp932", errors="replace")  # PS 5.1 の Set-Content 既定
    elif ti.get("script"):
        src = ti["script"]
    if not src:
        return 0  # 保存済みの名前付き workflow は中身を見ない
    effort = effort_of(j.get("transcript_path"))
    tier = tier_of(effort, ultra_mode_of(j.get("transcript_path")) or ultracode_on(j.get("session_id")))
    problems, hints = lint(src, tier, user_said(j.get("transcript_path")), ti.get("args"))
    log(f"{j.get('session_id')}\teffort={effort}\ttier={tier}\tproblems={len(problems)}\thints={len(hints)}")
    if not problems:
        return 0
    msg = "[workflow_lint] 起動前に止めました。\n- " + "\n- ".join(problems) + "\n\n" + HELP
    if hints:
        msg += "\n\n参考: 全員に同じファイルを読ませていそうな箇所（誤検出もある）: " + " / ".join(hints)
    sys.stderr.buffer.write(msg.encode("utf-8"))
    return 2


def log(line):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")
    except Exception:
        pass


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(__doc__)
        sys.exit(0)
    try:
        sys.exit(main())
    except Exception:
        log("ERROR\t" + traceback.format_exc().replace("\n", " | "))
        sys.exit(0)
