"""spawn_gate — 子（サブエージェント）と Workflow を「出してよいときだけ」通す関門。

なぜ（実測）: 1セッションで調査役26体＋レビュー役4体が出て、5時間の利用枠を使い切った。
  直前に CLAUDE.md へ書いた「合計6体まで」は、モデル自身が「上限を大きく超えています」と書いたうえで破られた。
  文章の決まりでは止まらないので、子を出す道具が呼ばれた時点で機械的に差し戻す。

1本で複数のイベントを受ける（stdin の hook_event_name で分ける）:
  UserPromptSubmit            人間の発言に合図があれば、このセッションに許可の印を付ける（solo_signals の語があれば付けない）
  PreToolUse  Skill           子を使う手順のスキルが呼ばれたら、その型だけ決まった数まで出せる枠を付ける
  PreToolUse  Agent|Task      関門本体。通すか、理由を付けて差し戻す（exit 2 + stderr）
  PreToolUse  Workflow        合図があるセッションだけ通す。親の文脈と5時間枠、起動の回数も見る（中の子は止められないので入口で見る）
  PostToolUse get_usage       5時間枠・週の使用率を控える（関門がこの値を見る）
  PostToolUse AskUserQuestion 選択式の答えに合図の語があれば許可の印を付ける
  PostToolUse Agent|Task      前面で走らせた子が終わったら「走行中」から外す
  PostToolUse Workflow        起動した回数を数える
  PostToolUse その他          文脈量を見て、土台+40万・土台+45万で Claude に知らせる（止めない。線は ctx_now.ctx_lines）
  PostToolUse（子の中）       その子の「走行中」の時刻を書き直す（生存の印）
  SubagentStart / SubagentStop 走行中の子を数える（Workflow の中の子もここで数える。ここでは止められない）

関門が見る順（Agent|Task）:
  1. 子の中から呼ばれた（agent_id あり）        -> 差し戻す（子から子を出さない）
  2. always_allowed_types                        -> 通す
  3. 許可の印が無い                              -> 差し戻す（既定は子0体）。読むだけの型は同時1体まで例外
  4. 型が許可の範囲外                            -> 差し戻す
  5. 親の文脈が 土台+ctx_block_over_base 以上   -> 差し戻す（区切って次のセッションへ）
  6. このセッションの合計が上限以上             -> 差し戻す（人間が「合計N体まで」と言えば上がる）
  7. team の印のとき: 使用率の控えが無い／古い   -> 差し戻す（先に get_usage）
                     5時間枠が usage_block_5h 以上 -> 差し戻す
  8. 同時に走っている子が上限以上                -> 差し戻す（完了を待つ）
  9. 探索役の同時数・レビュー役の累計が上限以上  -> 差し戻す

数字と合図の語は spawn_gate.json（CLAUDE_HARNESS_HOME の下）で変えられる。無ければ下の DEFAULTS。
状態は <CLAUDE_HARNESS_HOME>/spawn_gate/<session>.json、記録は同じフォルダの spawn_gate.log。
関門（PreToolUse の Agent|Task|Workflow）の中で例外が出たとき・状態の鍵が2秒で取れないときは、差し戻して
やり直させる（数えられないまま通すと、込んでいるときほど合計・同時数の縛りが黙って外れる。Windows で
PermissionError が実際に出ていた）。それ以外のイベントの例外は道具の呼び出しを止めない（記録して exit 0）。

確かめたこと（実地）:
  - SubagentStart / SubagentStop の入力には agent_id と agent_type が入る（Agent で出した子も、Workflow の中の子も）。
  - Workflow の中の子は PreToolUse を通らない（関門で止められない）。SubagentStart / Stop は来るので走行中には数える。
    累計（関門の判定に使う数）には足さず、「関門の外」に数える。
  - 同時に出した子の SubagentStart と PostToolUse は、別々のプロセスで同時に走る。
    状態の「読む→変える→書く」は locked() の中で行う（鍵なしでは書き込みが衝突し、更新が落ちた）。
  - 子ではないエージェントの SubagentStop も来る（agent_id あり・agent_type は空・Start は来ない）。走行中の数に触らない。
走行中の印は、Stop が届かなくても、最後の生存の印（子の中の PostToolUse）から running_ttl_min で時間切れになる。

今の状態: python spawn_gate.py status --session <UUID>
"""
import contextlib, json, os, re, sys, time, traceback, unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
from harness_common import HARNESS_HOME, kind_of  # noqa: E402

CONF = os.environ.get("SPAWN_GATE_CONF") or os.path.join(HARNESS_HOME, "spawn_gate.json")
STATE_DIR = os.path.join(HARNESS_HOME, "spawn_gate")
LOG = os.path.join(STATE_DIR, "spawn_gate.log")

DEFAULTS = {
    # 人間の発言にこの語があれば team の印（子を出してよい）
    "team_signals": ["エージェントチームで", "サブエージェントで", "サブエージェントを使って", "子を使って",
                     "use subagents", "agent team", "fan out", "ultracode"],
    # この語があれば workflow の印
    "workflow_signals": ["workflow で", "workflowで", "ワークフローで", "use a workflow", "run a workflow", "ultracode"],
    # 合図と同じ句（、, ; : で区切った範囲。合図が句の終わりにあるときは次の句まで）にこの語があれば、合図として扱わない
    "negations": ["使わない", "使わず", "使うな", "なしで", "無しで", "禁止", "やめて", "出さない", "出さず", "出すな", "しない",
                  "don't use", "do not use", "don't spawn", "do not spawn", "without subagents", "without agents",
                  "no subagent", "no agents", "instead of"],
    # 発言にこの語があれば、その発言では印を付けない。スキルの呼び出しでも team の印を付けない（次に合図が来るまで）
    "solo_signals": ["単騎", "子を出さない", "子は出さない", "子0体", "solo", "no subagents"],
    # 依頼文で起動されたセッションには人間の発言が無いので、合図の印が付かない。brief_gate が照合を通した逐語に
    # 合図か「（この語）…N体…許可」があれば、その許可と合計の上限（N の和）を引き継ぐ
    "grant_subjects": ["エージェント", "サブエージェント", "子"],
    # 呼ばれたら team の印が付くスキル。既定は空: Claude が自分で Skill を呼ぶだけで縛りを外せてしまうため
    "team_skills": [],
    # 呼ばれたら、その型だけ決まった数まで出せるスキル（敵対レビューが手順に入っているもの）。例は examples/spawn_gate.json
    "skill_types": {},
    "always_allowed_types": ["claude-code-guide", "statusline-setup"],
    # 読むだけの子は、合図の印が無くても同時にこの数まで通す。セッションの合計と文脈量の線はこの道にも効く。
    # solo_signals の語が出たセッションでは通さない
    "readonly_free_types": ["Explore"],
    "readonly_free_concurrent": 1,
    # 合図の後に出してよい型。既定は Claude Code に組み込みの型。自作のエージェントはここに足す（examples/spawn_gate.json）
    "team_types": ["general-purpose", "Explore", "Plan"],
    "scout_types": ["Explore"],
    "reviewer_types": [],
    "max_total_per_session": 5,     # Agent で出した子の合計。Workflow の中の子は別枠で workflow_lint.py が effort で縛る
    "total_cap_pattern": r"(?:合計|全部で|子[をは])\s*(\d+)\s*体|up to (\d+) (?:sub)?agents",   # 「合計8体まで」で上限を変える
    # Workflow を起動してよい回数（1セッション）。1回の子の数は workflow_lint が縛るが、回数を数えないと何回でも出せる
    "max_workflows_per_session": 3,
    "workflow_cap_pattern": r"(?:Workflow|workflow|ワークフロー)\s*を?\s*(\d+)\s*回",
    "max_concurrent": 3,
    "max_concurrent_usage_mid": 2,   # 5時間枠が usage_mid_5h 以上のとき
    "usage_mid_5h": 50,
    "usage_block_5h": 80,
    "usage_fresh_min": 30,
    # true: 使用率の控え（usage_tool_suffix の道具の結果）が無いと子と Workflow を差し戻す。
    # 既定 false: 控えが無い・古いときは使用率を見ずに通す（CLI には使用率を返す道具が無い）。控えがあれば上限は効く
    "require_usage": False,
    "max_concurrent_scouts": 3,
    "reviewer_total_per_session": 3,  # 「観点1つに1体」で、外へ出す直前の観点（秘匿・他人への影響・戻せない箇所）3つ分
    "ctx_notice_over_base": 400_000,  # 土台（最初の応答の文脈量）からの増分
    "ctx_block_over_base": 450_000,   # 子・Workflow を止める線（知らせの5万先）
    "ctx_base_default": 120_000,      # 土台を記録から取れないとき
    "ctx_check_interval_sec": 45,
    "running_ttl_min": 30,          # 最後の生存の印からこの分数で時間切れ
    "pre_ttl_sec": 180,             # 関門を通したのに始まらなかった子（SubagentStart が来ない）の印を消すまでの秒数
    "beat_interval_sec": 60,        # 生存の印で時刻を書き直す間隔
    "model_override_ok": [],        # team の型へ渡してよい model（呼び出し側の model は定義を上書きするので、ほかは差し戻す）
    "usage_tool_suffix": "get_usage",  # 使用率を返す道具の名前の末尾（Claude Code デスクトップアプリのセッション管理の道具）
}


def log(line):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
            os.replace(LOG, LOG + ".old")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\t" + line.rstrip("\n") + "\n")
    except Exception:
        pass


def conf():
    """DEFAULTS に spawn_gate.json を重ねる。数の欄は文字列で書かれても数に直す。読めない・型が違う欄は既定値のまま、
    次の知らせ（additionalContext）で一度だけ伝える（黙って既定値に戻らない）。"""
    c = dict(DEFAULTS)
    try:
        if os.path.exists(CONF):
            with open(CONF, encoding="utf-8-sig") as f:
                user = json.load(f)
            if not isinstance(user, dict):
                raise ValueError("JSON の一番外側がオブジェクト（{...}）ではありません")
            bad = []
            for k, v in user.items():
                d = DEFAULTS.get(k)
                if isinstance(d, bool) or d is None:
                    c[k] = v
                elif isinstance(d, (int, float)):
                    try:
                        c[k] = type(d)(v)
                    except (TypeError, ValueError):
                        bad.append(k)
                elif isinstance(d, (list, dict, str)) and not isinstance(v, type(d)):
                    bad.append(k)
                else:
                    c[k] = v
            if bad:
                _conf_warn(f"{CONF} の {', '.join(bad)} は型が違うので既定値を使っています。")
    except Exception as e:
        log("ERROR\tconf\t" + traceback.format_exc().replace("\n", " | "))
        _conf_warn(f"{CONF} を読めないので既定値で動いています（{type(e).__name__}: {str(e)[:120]}）。")
    return c


def _conf_warn(text):
    msg = "[spawn_gate] " + text
    if msg not in _EXTRA:
        _EXTRA.append(msg)


def sid_of(j):
    return (j.get("session_id") or "unknown").replace("/", "_").replace("\\", "_")


def spath(sid):
    return os.path.join(STATE_DIR, sid + ".json")


def load(sid):
    st = {}
    for i in range(10):
        try:
            with open(spath(sid), encoding="utf-8") as f:
                st = json.load(f)
            break
        except PermissionError:     # Windows: 置き換えの最中。空の状態で上書きしないよう、読めるまで待つ
            if i == 9:
                raise
            time.sleep(0.02)
        except Exception:
            break
    st.setdefault("permits", {})
    st.setdefault("types", {})      # スキルが付けた型ごとの枠
    st.setdefault("running", {})    # 走行中の子  key -> {"type","ts"}
    st.setdefault("spawned", {})    # 型ごとの累計（関門を通した分）
    st.setdefault("direct", {})     # 型ごとの累計（関門を通らずに始まった分＝Workflow の中の子）
    st.setdefault("usage", {})
    return st


def save(sid, st):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = spath(sid) + ".%d.tmp" % os.getpid()   # プロセスごとに別名（同じ名前だと同時の書き込みが衝突する）
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    for i in range(20):
        try:
            os.replace(tmp, spath(sid))
            return
        except PermissionError:     # Windows: 読み手が開いている間は置き換えられない
            if i == 19:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            time.sleep(0.02)


def _flock(fd, on):
    os.lseek(fd, 0, 0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if on else fcntl.LOCK_UN)


class LockTimeout(Exception):
    pass


@contextlib.contextmanager
def locked(sid, wait=5.0, strict=False):
    """状態の「読む→変える→書く」を1本ずつ通す。プロセスが落ちれば OS が鍵を外す。
    取れなければ記録して鍵なしで進む（道具の呼び出しは止めない）。strict（関門）なら LockTimeout を投げ、関門は差し戻す。"""
    fd = None
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        fd = os.open(spath(sid) + ".lock", os.O_RDWR | os.O_CREAT)
        end = time.time() + wait
        while True:
            try:
                _flock(fd, True)
                break
            except OSError:
                if time.time() >= end:
                    log(f"{sid}\tLOCK-TIMEOUT")
                    os.close(fd)
                    fd = None
                    if strict:
                        raise LockTimeout(f"{wait}s")
                    break
                time.sleep(0.02)
    except LockTimeout:
        raise
    except Exception:
        log("ERROR\tlock\t" + traceback.format_exc().replace("\n", " | "))
        if strict:
            raise
        fd = None
    try:
        yield
    finally:
        if fd is not None:
            try:
                _flock(fd, False)
            except Exception:
                pass
            os.close(fd)


_WROTE = []


def out(obj):
    _WROTE.append(1)
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


_EXTRA = []     # 同じ PostToolUse で一緒に知らせる文。出力は1回しか書けないので context() でまとめる


def context(event, text):
    text = "\n".join([t for t in [text] + _EXTRA if t])
    _EXTRA.clear()
    out({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


def deny(sid, why, text):
    log(f"{sid}\tDENY\t{why}")
    extra = "".join("\n" + t for t in _EXTRA)
    _EXTRA.clear()
    sys.stderr.buffer.write(("[spawn_gate] 差し戻しました: " + text + extra).encode("utf-8"))
    return 2


# ---------------------------------------------------------------- 合図
SENT_END = "。\n！？!?."
CLAUSE_END = SENT_END + "、，,;；:："


def _span(low, i, j, ends):
    """low[i:j] を含む区切り（ends のどれかで切った範囲）の (始め, 終わり)。"""
    a = max(low.rfind(c, 0, i) for c in ends) + 1
    found = [e for e in (low.find(c, j) for c in ends) if e >= 0]
    return a, (min(found) if found else len(low))


def negated(low, i, j, negations):
    """low[i:j]（合図）が打ち消されているか。見る範囲は合図を含む句。合図が句の終わりにあるとき
    （「エージェントチームで、やらないで」）は、同じ文の次の句まで広げる。"""
    a, b = _span(low, i, j, CLAUSE_END)
    if low[j:b].strip() == "":
        sa, sb = _span(low, i, j, SENT_END)
        nb = [e for e in (low.find(c, b + 1) for c in CLAUSE_END) if e >= 0]
        b = min([sb] + nb)
    return any(n.lower() in low[a:b] for n in negations)


def find_signals(text, words, negations):
    """合図の語を含み、同じ句に打ち消しの語が無いものを返す。"""
    hits = []
    low = text.lower()
    for w in words:
        start = 0
        wl = w.lower()
        while True:
            i = low.find(wl, start)
            if i < 0:
                break
            if not negated(low, i, i + len(wl), negations):
                hits.append(w)
                break
            start = i + len(wl)
    return hits


def cap_of(pattern, text):
    m = re.search(pattern, text, re.I)
    if not m:
        return None
    nums = [g for g in m.groups() if g]
    return int(nums[0]) if nums else None


def is_human(text):
    """人間の発言か。子の報告・依頼文・別セッションの知らせ・通知でも UserPromptSubmit は来る。それで印や上限を動かさない。"""
    return kind_of(text) == "human"


def first_brief(transcript):
    """会話の最初の user の文が依頼文（task）なら、その文を返す。"""
    from harness_common import line_text
    try:
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 200:
                    return None
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get("type") != "user" or j.get("isMeta"):
                    continue
                text = line_text(j)
                if text:
                    return text if kind_of(text) == "task" else None
    except OSError:
        pass
    return None


def inherited_permit(j, cf):
    """依頼文で起動されたセッションが、依頼文の逐語にある人間の許可を引き継ぐ。(理由, 合計の上限 or None) か None。
    逐語が本物かは、brief_gate が起動のときに照合して残した控え（brief_check.attested）で確かめる。"""
    text = first_brief(j.get("transcript_path") or "")
    if not text:
        return None
    from brief_check import attested
    rec = attested(text)
    if not rec:
        return None
    # 使うのは「…」で切っていない逐語だけで、打ち消しは元の発言の文（context）で見る。切り取り（「…やめて」の前だけ）や
    # つなぎ（「子を…3体…許可」）で、人間が言っていない許可を作らせない
    grant = rec.get("grantable") or []
    ctx_all = unicodedata.normalize("NFKC", "\n".join(g.get("context", "") for g in grant))
    if not grant or any(w.lower() in ctx_all.lower() for w in cf["solo_signals"]):
        return None
    why, cap = None, None
    for g in grant:
        ctx = unicodedata.normalize("NFKC", g.get("context") or "")
        q = unicodedata.normalize("NFKC", g.get("quote") or "")
        low = ctx.lower()
        for w in cf["team_signals"]:
            i = q.lower().find(w.lower())
            k = low.find(q.lower()) if i >= 0 else -1
            if k >= 0 and not negated(low, k + i, k + i + len(w), cf["negations"]):
                why = why or "合図: " + w
        c = cap_of(cf["total_cap_pattern"], q)
        if c:
            cap = max(cap or 0, c)
        for sent in re.split(r"[。\n！？!?]", q):
            if "許可" not in sent or not any(w in sent for w in cf["grant_subjects"]) or any(n in ctx for n in cf["negations"]):
                continue
            nums = [int(n) for n in re.findall(r"(\d+)\s*体", sent)]
            if nums:
                why = why or "許可: " + sent.strip()[:40]
                cap = max(cap or 0, sum(nums))
    return (why, cap) if why else None


def on_prompt(j, cf):
    sid = sid_of(j)
    text = j.get("prompt") or ""
    if not isinstance(text, str) or not text:
        return 0
    if not is_human(text):
        return 0
    solo = [w for w in cf["solo_signals"] if w.lower() in text.lower()]
    if solo:    # 文をまたいで効く（合図の語と solo_signals の語が別の文にあり、印が付いた実例がある）
        with locked(sid):
            st = load(sid)
            st["solo"] = {"ts": time.time(), "why": solo[0]}
            save(sid, st)
        log(f"{sid}\tSOLO\t{solo[0]}")
        return 0
    cap = cap_of(cf["total_cap_pattern"], text)
    if cap:
        with locked(sid):
            st = load(sid)
            st["total_cap"] = cap
            save(sid, st)
        log(f"{sid}\tCAP\ttotal={cap}")
    wcap = cap_of(cf["workflow_cap_pattern"], text)
    if wcap:
        with locked(sid):
            st = load(sid)
            st["workflow_cap"] = wcap
            save(sid, st)
        log(f"{sid}\tCAP\tworkflows={wcap}")
    team = find_signals(text, cf["team_signals"], cf["negations"])
    wf = find_signals(text, cf["workflow_signals"], cf["negations"])
    # 「サブエージェントを1体許可する」のような、数を言った許可も合図にする。合計の上限は「今までに出した数 ＋ 許可した数」
    for s in re.split(r"[。\n！？!?]", unicodedata.normalize("NFKC", text)):
        if "許可" not in s or not any(w in s for w in cf["grant_subjects"]) or any(n in s for n in cf["negations"]):
            continue
        nums = [int(n) for n in re.findall(r"(\d+)\s*体", s)]
        if not nums:
            continue
        team = team or ["許可: " + s.strip()[:40]]
        with locked(sid):
            st = load(sid)
            used = sum(st.get("spawned", {}).values())
            st["total_cap"] = max(st.get("total_cap") or 0, used + sum(nums))
            save(sid, st)
        log(f"{sid}\tCAP\tgrant total={used + sum(nums)}")
    if not team and not wf:
        return 0
    new = []
    with locked(sid):
        st = load(sid)
        cleared = st.pop("solo", None) is not None
        if team and "team" not in st["permits"]:
            st["permits"]["team"] = {"ts": time.time(), "why": "合図: " + team[0]}
            new.append("子を出してよい（合図「%s」）" % team[0])
        if wf and "workflow" not in st["permits"]:
            st["permits"]["workflow"] = {"ts": time.time(), "why": "合図: " + wf[0]}
            new.append("Workflow を使ってよい（合図「%s」）" % wf[0])
        if new or cleared:
            save(sid, st)
    if new:
        log(f"{sid}\tPERMIT\t" + " / ".join(new))
        context("UserPromptSubmit", "[spawn_gate] このセッションに許可の印を付けました: " + "、".join(new) +
                "。同時に走らせる数・型・使用率・文脈量の上限は引き続き関門が見ます。")
    return 0


def answers_of(j):
    """選択式（AskUserQuestion）で人間が選んだ答えの文字列だけを返す（問いの文は見ない＝問いに合図の語があっても印を付けない）。"""
    res = []
    ti = j.get("tool_input") or {}
    a = ti.get("answers") if isinstance(ti, dict) else None
    if isinstance(a, dict):
        res += [str(v) for v in a.values()]
    if not res:
        tr = j.get("tool_response")
        if isinstance(tr, dict) and isinstance(tr.get("answers"), dict):
            res += [str(v) for v in tr["answers"].values()]
        elif isinstance(tr, str):
            res += re.findall(r'="([^"]*)"', tr)
    return res


def on_answer(j, cf):
    """選択式の答えで「サブエージェントで」を選んだら、発言の合図と同じく team の印を付ける（答えは UserPromptSubmit に来ないため）。"""
    sid = sid_of(j)
    text = "\n".join(answers_of(j))
    if not text:
        return 0
    team = find_signals(text, cf["team_signals"], cf["negations"])
    if not team:
        return 0
    with locked(sid):
        st = load(sid)
        if "team" in st["permits"]:
            return 0
        st.pop("solo", None)
        st["permits"]["team"] = {"ts": time.time(), "why": "選択式の答え: " + team[0]}
        save(sid, st)
    log(f"{sid}\tPERMIT\t子を出してよい（選択式の答え「{team[0]}」）")
    _EXTRA.append("[spawn_gate] 選択式の答えで、このセッションに子を出してよい印を付けました（「%s」）。" % team[0])
    return 0


def on_skill(j, cf):
    sid = sid_of(j)
    name = str((j.get("tool_input") or {}).get("skill") or "").split(":")[-1]
    if not name or j.get("agent_id"):
        return 0
    with locked(sid):
        st = load(sid)
        changed = False
        if name in cf["team_skills"] and "team" not in st["permits"] and not st.get("solo"):
            st["permits"]["team"] = {"ts": time.time(), "why": "スキル: " + name}
            changed = True
        for t, n in (cf["skill_types"].get(name) or {}).items():
            if st["types"].get(t, 0) < n:
                st["types"][t] = n
                changed = True
        if changed:
            save(sid, st)
            log(f"{sid}\tPERMIT\tskill={name}\tteam={'team' in st['permits']}\ttypes={st['types']}")
    return 0


# ---------------------------------------------------------------- 関門
def prune(st, cf):
    now = time.time()
    limit = now - cf["running_ttl_min"] * 60
    pre_limit = now - cf["pre_ttl_sec"]   # 関門を通したまま始まらなかった子（型の名前の誤りで道具が失敗した等）
    st["running"] = {k: v for k, v in st["running"].items()
                     if v.get("ts", 0) >= (pre_limit if k.startswith("pre:") else limit)}


def ctx_of(j):
    try:
        from ctx_now import last_usage
        ctx, _model = last_usage(j.get("transcript_path") or "")
        return ctx if isinstance(ctx, int) else None
    except Exception:
        return None


def lines_of(j, cf):
    """(土台, 知らせの線, 子を止める線)。土台は記録の最初の応答から取る（ctx_now.ctx_lines）。"""
    try:
        from ctx_now import ctx_lines
        return ctx_lines(j.get("transcript_path") or "", cf["ctx_notice_over_base"], cf["ctx_block_over_base"], cf["ctx_base_default"])
    except Exception:
        b = cf["ctx_base_default"]
        return b, b + cf["ctx_notice_over_base"], b + cf["ctx_block_over_base"]


def on_agent(j, cf):
    sid = sid_of(j)
    ti = j.get("tool_input") or {}
    t = str(ti.get("subagent_type") or "general-purpose")
    if j.get("agent_id"):
        return deny(sid, f"nested type={t}",
                    "子から子は出せません。任された範囲を自分で終え、足りない分は報告の「判断事項」に書いて返してください。")
    if t in cf["always_allowed_types"]:
        return 0
    ctx = ctx_of(j)     # 記録を読むのは鍵の外（遅いので、ほかのフックを待たせない）
    inh = None
    st0 = load(sid)
    if "team" not in st0["permits"] and not st0.get("solo"):
        try:
            inh = inherited_permit(j, cf)       # 同じく記録を読むので鍵の外
        except Exception:
            log(f"{sid}\tERROR\tinherit\t" + traceback.format_exc().replace("\n", " | "))
    with locked(sid, wait=2.0, strict=True):    # 登録の timeout 10秒の内に収める
        return gate(j, cf, sid, t, ctx, inh)


def total_gate(st, cf, sid):
    """このセッションで Agent で出した子の合計を見る。差し戻すなら 2、通すなら None。"""
    total = sum(st["spawned"].values())
    cap = st.get("total_cap") or cf["max_total_per_session"]
    if total < cap:
        return None
    return deny(sid, f"total={total} cap={cap}",
                f"このセッションで Agent で出した子は合計 {total} 体で、上限（{cap} 体。Workflow の中の子は別枠）に達しています。"
                "これ以上出せるのは、ユーザーが「合計N体まで」と言ったときだけです。残りは自分で1件ずつ進めてください。"
                "上限を上げる合図をユーザーに求めず、最後の報告に残りを書きます。")


def usage_gate(st, cf, sid):
    """5時間枠の控えを見る。差し戻すなら (2, None)、通すなら (None, 同時に出せる上限)。"""
    u = st.get("usage") or {}
    age = (time.time() - u.get("ts", 0)) / 60
    h5 = u.get("h5")
    stale = not u or age > cf["usage_fresh_min"]
    if (stale or not isinstance(h5, (int, float))) and not cf.get("require_usage"):
        return None, cf["max_concurrent"]   # 使用率の道具が無い環境（CLI など）では見ない
    if stale or not isinstance(h5, (int, float)):
        return deny(sid, "usage-stale" if stale else "usage-unreadable",
                    f"5時間枠の使用率の控えがありません（{cf['usage_fresh_min']} 分より古い、または値を読み取れなかった）。"
                    f"先に使用率の道具（名前の末尾が {cf['usage_tool_suffix']}）を1回呼んでから、同じ呼び出しをやり直してください。"
                    "（その道具が無い環境、呼び直しても同じ結果のときは、子を出さずに自分で進めます。）"), None
    if h5 >= cf["usage_block_5h"]:
        return deny(sid, f"usage h5={h5}",
                    f"5時間枠の使用率が {h5}% です（上限 {cf['usage_block_5h']}%）。子を出さず、残りは自分で1件ずつ進めるか、引き継ぎに回してください。"), None
    return None, cf["max_concurrent_usage_mid"] if h5 >= cf["usage_mid_5h"] else cf["max_concurrent"]


def gate(j, cf, sid, t, ctx, inh=None):
    st = load(sid)
    prune(st, cf)
    if inh and "team" not in st["permits"] and not st.get("solo"):
        st["permits"]["team"] = {"ts": time.time(), "why": "依頼文の逐語の" + inh[0]}
        if inh[1]:
            st["total_cap"] = max(st.get("total_cap") or 0, inh[1])
        save(sid, st)
        log(f"{sid}\tPERMIT\tinherited\t{inh[0]}\tcap={inh[1]}")
    team = "team" in st["permits"]
    quota = st["types"].get(t, 0)
    done = st["spawned"].get(t, 0)
    by_team = team and t in cf["team_types"]
    by_skill = quota > done
    by_free = t in cf.get("readonly_free_types", []) and not st.get("solo") and not by_team and not by_skill
    if by_free:
        free_run = sum(1 for v in st["running"].values() if v.get("type") in cf["readonly_free_types"])
        if free_run >= cf.get("readonly_free_concurrent", 1):
            return deny(sid, f"readonly-free running={free_run}",
                        f"読むだけの子は、合図の印が無いセッションでは同時に {cf.get('readonly_free_concurrent', 1)} 体までです。走っている子の結果を待ってから次を出してください。")
    if not team and not quota and not by_free:
        return deny(sid, f"no-permit type={t}",
                    "既定は子0体（親だけで進める）です。子を出せるのは、ユーザーが合図を言ったセッション（「エージェントチームで」「use subagents」等。"
                    "語は spawn_gate.json の team_signals）か、子を使う手順のスキルが呼ばれたときだけです。この作業は自分で進めてください。"
                    "広い調査は Grep・範囲指定の Read で自分で読み、文脈が重くなったらタスクの区切りで引き継ぎを書いて締めます。"
                    "ユーザーに合図を求めないでください。")
    if not by_team and not by_skill and not by_free:
        allowed = sorted(set((cf["team_types"] if team else []) + [k for k, n in st["types"].items() if n > st["spawned"].get(k, 0)]))
        return deny(sid, f"type={t} quota={quota} done={done}",
                    f"型「{t}」はこのセッションでは出せません（出せる型: {', '.join(allowed) or 'なし'}）。")
    model = (j.get("tool_input") or {}).get("model")
    if model and t in cf["team_types"] and model not in cf["model_override_ok"]:
        return deny(sid, f"model={model} type={t}",
                    f"型「{t}」に model を渡さないでください（呼び出し側の model は、定義ファイルで決めたモデルを上書きします）。model を外して、同じ呼び出しをやり直してください。")
    _base, _notice, block = lines_of(j, cf)
    if ctx is not None and ctx >= block:
        return deny(sid, f"ctx={ctx}",
                    f"親の文脈が約{ctx // 1000}k トークンで、上限 {block // 1000}k（土台 {_base // 1000}k ＋ {cf['ctx_block_over_base'] // 1000}k）を超えています。"
                    "子を出すたびに報告がここへ積み上がり、1往復ごとに全部を払い直します。"
                    "走っている子の完了を待ち、残りのタスクを引き継ぎファイルに書いて締め、最後の報告の先頭に「残りは新しいセッションで続けます」と1行で伝えてください。")
    rc = total_gate(st, cf, sid)
    if rc:
        return rc
    cap = cf["max_concurrent"]
    if by_team:
        rc, cap = usage_gate(st, cf, sid)
        if rc:
            return rc
    running = len(st["running"])
    if running >= cap:
        return deny(sid, f"concurrent running={running} cap={cap}",
                    f"いま走っている子が {running} 体で、同時に出せる上限（{cap} 体）に達しています。完了の通知を待ってから次を出してください。"
                    "待つ間は、届いた結果を機械で確かめる（差分・判定コマンド）か、次の波の指示を書きます。ポーリングはしません。")
    if t in cf["scout_types"]:
        scouts = sum(1 for v in st["running"].values() if v.get("type") in cf["scout_types"])
        if scouts >= cf["max_concurrent_scouts"]:
            return deny(sid, f"scouts={scouts}",
                        f"探索役は同時に {cf['max_concurrent_scouts']} 体までです。結果を見てから、次の回の範囲を決めてください。同じ題材を複数の体に割りません。")
    if t in cf["reviewer_types"] and by_team:
        total = sum(st["spawned"].get(k, 0) for k in cf["reviewer_types"])
        if total >= cf["reviewer_total_per_session"]:
            return deny(sid, f"reviewers={total}",
                        f"レビュー役はこのセッションで {cf['reviewer_total_per_session']} 体までです。タスクどうしの食い違いは、親が差分と判定コマンドで突き合わせてください。"
                        "別の体のレビューが要るのは、外へ出す直前（公開・他人に影響する配備）だけです。")
    key = "pre:" + str(j.get("tool_use_id") or time.time())
    st["running"][key] = {"type": t, "ts": time.time()}
    st["spawned"][t] = done + 1
    save(sid, st)
    log(f"{sid}\tALLOW\ttype={t}\trunning={len(st['running'])}\tcap={cap}\tctx={ctx}\tby={'team' if by_team else ('skill' if by_skill else 'readonly-free')}")
    return 0


def on_workflow(j, cf):
    """Workflow の中の子は PreToolUse を通らない（関門で止められない）。入口で、許可の印・親の文脈・使用率・起動の回数を見る。"""
    sid = sid_of(j)
    if j.get("agent_id"):
        return deny(sid, "workflow nested",
                    "子の中から Workflow は出せません。任された範囲を自分で終え、足りない分は報告の「判断事項」に書いて返してください。")
    ctx = ctx_of(j)     # 記録を読むのは鍵の外
    with locked(sid, wait=2.0, strict=True):
        return workflow_gate(j, cf, sid, ctx)


def workflow_gate(j, cf, sid, ctx):
    st = load(sid)
    if "workflow" not in st["permits"]:
        return deny(sid, "workflow no-permit",
                    "Workflow は、ユーザーが合図（spawn_gate.json の workflow_signals）を言ったセッションだけで使えます。"
                    "10件未満なら子を出さずに進めてください。ユーザーに合図を求めないでください。")
    _base, _notice, block = lines_of(j, cf)
    if ctx is not None and ctx >= block:
        return deny(sid, f"workflow ctx={ctx}",
                    f"親の文脈が約{ctx // 1000}k トークンで、上限 {block // 1000}k（土台 {_base // 1000}k ＋ {cf['ctx_block_over_base'] // 1000}k）を超えています。Workflow へ逃がさず、"
                    "残りのタスクを引き継ぎファイルに書いて締め、最後の報告の先頭に「残りは新しいセッションで続けます」と1行で伝えてください。")
    rc, _cap = usage_gate(st, cf, sid)
    if rc:
        return rc
    runs = len(st.get("workflows") or [])
    cap = st.get("workflow_cap") or cf["max_workflows_per_session"]
    if runs >= cap:
        return deny(sid, f"workflow runs={runs} cap={cap}",
                    f"このセッションで起動した Workflow は {runs} 回で、上限（{cap} 回）に達しています。1回の子の数は台本の上限で縛っていますが、"
                    "回数を重ねると同じだけ費用が重なります。残りは子を出さずに進め、最後の報告に残りを書いてください。"
                    "上げられるのは、ユーザーが「Workflow をN回まで」と言ったときだけです（ユーザーに合図を求めないでください）。")
    log(f"{sid}\tALLOW\tworkflow\tctx={ctx}\truns={runs}\tcap={cap}")
    return 0


def on_workflow_done(j, cf):
    """Workflow が起動した（PostToolUse が来た＝lint・関門に止められていない）回を数える。"""
    if j.get("agent_id"):
        return 0
    sid = sid_of(j)
    with locked(sid):
        st = load(sid)
        st.setdefault("workflows", []).append({"ts": time.time(), "tool_use_id": j.get("tool_use_id")})
        save(sid, st)
        n = len(st["workflows"])
    log(f"{sid}\tWORKFLOW\truns={n}")
    return 0


# ---------------------------------------------------------------- 使用率・文脈・走行中
def on_usage(j):
    sid = sid_of(j)
    raw = json.dumps(j.get("tool_response"), ensure_ascii=False).replace("\\", "")

    def pct(label):
        m = re.search(r'"label":\s*"' + label + r'[^"]*".{0,80}?"percentUsed":\s*(\d+)', raw, re.S)
        return int(m.group(1)) if m else None
    h5, week = pct("5-hour"), pct("Weekly")
    with locked(sid):
        st = load(sid)
        st["usage"] = {"h5": h5, "week": week, "ts": time.time()}
        save(sid, st)
    log(f"{sid}\tUSAGE\th5={h5}\tweek={week}")
    return 0


def on_agent_done(j, cf):
    """前面で走らせた子（run_in_background: false）は、道具が返った時点で終わっている。"""
    ti = j.get("tool_input") or {}
    if ti.get("run_in_background") is not False:
        return 0
    sid = sid_of(j)
    with locked(sid):
        st = load(sid)
        key = "pre:" + str(j.get("tool_use_id") or "")
        if key in st["running"]:
            del st["running"][key]
            save(sid, st)
    return 0


def on_subagent(j, cf, started):
    """走行中の子を数える。印は「pre:<tool_use_id>」（関門を通した直後）から「ag:<agent_id>」（始まった後）へ引き継ぐ。"""
    sid = sid_of(j)
    aid = str(j.get("agent_id") or "")
    at = str(j.get("agent_type") or "")
    with locked(sid):
        st = load(sid)
        run = st["running"]
        pres = sorted((k for k in run if k.startswith("pre:")), key=lambda k: run[k].get("ts", 0))
        same = [k for k in pres if run[k].get("type") == at]
        if started:
            # 同じ型の「関門を通した分」を引き継ぐ。無ければ、関門を通らずに始まった子（Workflow の中の子）として足す。
            hand = same[0] if same else (pres[0] if pres and not at else None)
            if hand:
                typ, how = run.pop(hand)["type"], "gate"
            else:
                typ, how = at or "?", "direct"
                st["direct"][typ] = st["direct"].get(typ, 0) + 1
            run["ag:" + (aid or str(time.time()))] = {"type": typ, "ts": time.time()}
        elif aid and ("ag:" + aid) in run:
            del run["ag:" + aid]
            how = "id"
        elif at and same:
            del run[same[0]]    # Start が届かなかった子
            how = "pending"
        else:
            how = "unmatched"   # 子ではないエージェント（型が空）。ここで減らすと、走っている子の数が実際より少なくなる
        if how != "unmatched":
            save(sid, st)
        n = len(run)
    log(f"{sid}\t{'START' if started else 'STOP'}\tagent_id={aid}\tagent_type={at}\tby={how}\trunning={n}")
    return 0


def on_beat(j, cf):
    """子の中で道具が返った＝その子は生きている。走行中の印の時刻を書き直す（長く走る子が時間切れで数から落ちないように）。"""
    sid = sid_of(j)
    key = "ag:" + str(j.get("agent_id"))
    now = time.time()
    v = load(sid)["running"].get(key)     # 鍵なしで見る。書き直すのは間隔が空いたときだけ
    if not v or now - v.get("ts", 0) < cf["beat_interval_sec"]:
        return 0
    with locked(sid):
        st = load(sid)
        if key not in st["running"]:
            return 0
        st["running"][key]["ts"] = now
        save(sid, st)
    log(f"{sid}\tBEAT\tagent_id={j.get('agent_id')}\tagent_type={j.get('agent_type') or ''}")
    return 0


def on_ctx_watch(j, cf):
    if j.get("agent_id"):
        return 0
    sid = sid_of(j)
    now = time.time()
    with locked(sid):
        st = load(sid)
        if now - st.get("ctx_checked", 0) < cf["ctx_check_interval_sec"]:
            return 0
        st["ctx_checked"] = now
        save(sid, st)
    ctx = ctx_of(j)     # 記録を読むのは鍵の外。読んでいる間にほかのフックが書いた分を、古い状態で上書きしない
    if ctx is None:
        return 0
    base, notice, block = lines_of(j, cf)
    band = 0 if ctx < notice else 1 if ctx < block else 2 + (ctx - block) // 100_000
    with locked(sid):
        st = load(sid)
        prev = st.get("ctx_band", 0)
        st["ctx_band"] = band
        save(sid, st)
    if band <= prev:
        return 0
    log(f"{sid}\tCTX\tctx={ctx}\tband={band}")
    k = ctx // 1000
    if band == 1:
        context("PostToolUse", f"[ctx_watch] 文脈が約{k}k トークンです（土台 {base // 1000}k から +{(ctx - base) // 1000}k。目安 {notice // 1000}k を超えました）。"
                "今のタスクが終わった時点を区切りにして、引き継ぎを書いて締め、残りは新しいセッションで続けてください。"
                f"{block // 1000}k を超えると子を出せなくなり、1往復ごとに全文脈を払い直します。タスクの途中では切りません。")
    else:
        context("PostToolUse", f"[ctx_watch] 文脈が約{k}k トークンです（上限 {block // 1000}k を超えています）。新しいタスクに入らないでください。"
                "今のタスクを終えたら引き継ぎを書き、最後の報告の先頭に「残りは新しいセッションで続けます」と1行で伝えてください。")
    return 0


# ---------------------------------------------------------------- 入口
def hook():
    j = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
    rc = _hook(j)
    ev = j.get("hook_event_name") or ""
    if rc == 0 and _EXTRA and not _WROTE and ev in ("PreToolUse", "PostToolUse", "UserPromptSubmit"):
        context(ev, "")    # 設定の書き損じなど、まだ伝えていない知らせ
    return rc


def _hook(j):
    cf = conf()
    ev = j.get("hook_event_name") or ""
    tool = j.get("tool_name") or ""
    if ev == "UserPromptSubmit":
        return on_prompt(j, cf)
    if ev == "SubagentStart":
        return on_subagent(j, cf, True)
    if ev == "SubagentStop":
        return on_subagent(j, cf, False)
    if ev == "PreToolUse":
        if tool == "Skill":
            return on_skill(j, cf)
        if tool in ("Agent", "Task", "Workflow"):
            try:
                return on_workflow(j, cf) if tool == "Workflow" else on_agent(j, cf)
            except Exception:
                log("ERROR\tgate\t" + traceback.format_exc().replace("\n", " | "))
                return deny(sid_of(j), f"gate-error {sys.exc_info()[0].__name__}",
                            "関門の中で例外が出たため、数えられないまま通さずに止めました（状態のファイルが他のフックに開かれていた等）。"
                            "同じ呼び出しを1回だけやり直してください。続けて止まるなら子・Workflow を出さずに自分で進め、"
                            "最後の報告に「spawn_gate の例外」と1行書いてください（中身は spawn_gate.log の ERROR 行）。")
        return 0
    if ev == "PostToolUse":
        if j.get("agent_id"):
            return on_beat(j, cf)
        if tool == "AskUserQuestion":
            try:
                on_answer(j, cf)
            except Exception:
                log("ERROR\tanswer\t" + traceback.format_exc().replace("\n", " | "))
        if tool.endswith(cf["usage_tool_suffix"]):
            rc = on_usage(j)
        else:
            if tool in ("Agent", "Task"):
                on_agent_done(j, cf)
            elif tool == "Workflow":
                on_workflow_done(j, cf)
            rc = on_ctx_watch(j, cf)
        if _EXTRA:
            context("PostToolUse", "")
        return rc
    return 0


def status(argv):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    sid = argv[argv.index("--session") + 1] if "--session" in argv and argv.index("--session") + 1 < len(argv) else None
    if not sid:
        print("usage: spawn_gate.py status --session <UUID>")
        return 1
    cf, st = conf(), load(sid)
    prune(st, cf)
    print("許可の印 :", {k: v.get("why") for k, v in st["permits"].items()} or "なし（子0体）")
    print("solo の印:", (st.get("solo") or {}).get("why") or "なし")
    print("型ごとの枠:", st["types"] or "なし")
    print("走行中   :", [v["type"] for v in st["running"].values()], f"（上限 {cf['max_concurrent']}）")
    print("累計     :", st["spawned"] or "0",
          f"（合計 {sum(st['spawned'].values()) + sum(st['direct'].values())} / 上限 {st.get('total_cap') or cf['max_total_per_session']}）")
    print("関門の外 :", st["direct"] or "0", "（Workflow の中の子。走行中には数えるが、止められない）")
    print("Workflow :", f"{len(st.get('workflows') or [])} 回 / 上限 {st.get('workflow_cap') or cf['max_workflows_per_session']} 回")
    u = st.get("usage") or {}
    print("使用率   :", f"5時間 {u.get('h5')}% / 週 {u.get('week')}%（{int((time.time() - u['ts']) / 60)}分前）" if u else "控えなし")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("status", "--help", "-h"):
        if sys.argv[1] != "status":
            print(__doc__)
            sys.exit(0)
        sys.exit(status(sys.argv))
    try:
        sys.exit(hook() or 0)
    except Exception:
        log("ERROR\t" + traceback.format_exc().replace("\n", " | "))
        sys.exit(0)
