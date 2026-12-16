"""brief_gate — 並行セッションを起動する道具（start_session）の依頼文に、ユーザーの逐語の節が無ければ差し戻す関門（PreToolUse）。

なぜ: 依頼文を Claude が書き直すたびに、ユーザーの最初の要求から離れていった。
  「依頼文の先頭に逐語を置く」は文章の決まりなので、spawn_gate と同じく道具の呼び出しで機械的に縛る。
  対象の道具は Claude Code デスクトップアプリの mcp__ccd_session__start_session。

判定:
  model が無い・親より上                               -> 差し戻す（fork・offer・proposal_id・cloud は見ない）
     model を省くと親のモデルを引き継ぎ（上位モデルの親から5本起動して、全部が上位モデルで立ち利用枠の上限に当たった）、
     親より上を渡すと道具がエラーを出さずに無視する（実際に起きた）。
  いま起動する呼び出し（initiation が user_asked・proposal_id で提案を始める）で、このターン（最後の人間の発言から後）に
  起動できたセッションが既に CAP 個                    -> 差し戻す（数を縛るものが無かったころ、5つ同時に走った）。
     人間がそのターンで「5つのセッションで」のように数を言ったときは、その数まで通す
  prompt が空                                          -> 通す（提案の開始・題だけのカード）
  prompt あり                                          -> tools/brief_check.py で確かめる
     errors があれば差し戻す（exit 2 + stderr）。warnings だけなら通して知らせる（additionalContext）
型は templates/brief-template.md。記録は <CLAUDE_HARNESS_HOME>/brief_gate/brief_gate.log。
このフックが壊れても道具の呼び出しは止めない（例外は記録して exit 0）。
"""
import json, os, re, sys, time, traceback, unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
from harness_common import kind_of, line_text, state_dir  # noqa: E402

CAP = 3
SAID_RE = re.compile(r"(\d+)\s*(?:つ|個|本)?\s*の?\s*(?:セッション|並行|並列)|(\d+)\s+(?:parallel\s+)?sessions", re.I)
SAID_AFTER_RE = re.compile(r"(?:セッション|並行|並列)\s*を?\s*(\d+)\s*(?:つ|個|本)")
RANK = (("haiku", 1), ("sonnet", 2), ("opus", 3), ("fable", 4))


def log(line):
    try:
        with open(os.path.join(state_dir("brief_gate"), "brief_gate.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\t" + line + "\n")
    except OSError:
        pass


def _nums(text):
    norm = unicodedata.normalize("NFKC", text)
    vals = []
    for m in SAID_RE.finditer(norm):
        vals += [int(g) for g in m.groups() if g]
    vals += [int(n) for n in SAID_AFTER_RE.findall(norm)]
    return [n for n in vals if 0 < n <= 10]


def started_this_turn(transcript, current_id):
    """このターンに起動できた start_session の数と、上限（人間がそのターンで言った数か CAP）。
    結果がまだ無い呼び出し（同じ応答に並べたもの）も数える。人間の発言で始まったターンでなければ (None, CAP)。"""
    if not transcript or not os.path.isfile(transcript):
        return None, CAP
    with open(transcript, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    started, answered, uses = set(), set(), set()
    for line in reversed(lines):
        try:
            j = json.loads(line)
        except ValueError:
            continue
        c = (j.get("message") or {}).get("content")
        if j.get("type") == "user" and not j.get("isMeta"):
            text = "" if j.get("isCompactSummary") else line_text(j)     # 自動要約の行はターンの始まりではない
            if text:
                kind = kind_of(text)
                if kind == "human":
                    return len(started) + len(uses - answered), max([CAP] + _nums(text))
                if kind is not None:
                    return None, CAP      # 子の報告・通知・依頼文で始まったターン
            for x in c if isinstance(c, list) else []:
                if isinstance(x, dict) and x.get("type") == "tool_result":
                    answered.add(x.get("tool_use_id"))
                    body = x.get("content")
                    body = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
                    if not x.get("is_error") and "Started session" in body:
                        started.add(x.get("tool_use_id"))
        elif j.get("type") == "assistant":
            for x in c if isinstance(c, list) else []:
                if (isinstance(x, dict) and x.get("type") == "tool_use" and (x.get("name") or "").endswith("start_session")
                        and x.get("id") != current_id):
                    ti = x.get("input") or {}
                    if ti.get("initiation") == "user_asked" or ti.get("proposal_id"):
                        uses.add(x.get("id"))
    return None, CAP


def rank(model):
    m = (model or "").lower()
    return next((r for k, r in RANK if k in m), 0)


def parent_model(transcript):
    """会話の記録の最後の応答のモデル（このセッション自身のモデル）。"""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400000))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
        for line in reversed(lines):
            if '"type":"assistant"' not in line:
                continue
            try:
                m = (json.loads(line).get("message") or {}).get("model")
            except Exception:
                continue
            if m and not m.startswith("<"):
                return m
    except Exception:
        pass
    return None


def model_check(ti, transcript):
    if ti.get("proposal_id") or ti.get("context") == "fork" or ti.get("initiation") == "offer" or ti.get("target") == "cloud":
        return None
    want, mine = ti.get("model"), parent_model(transcript) if transcript else None
    if not want:
        return (f"[brief_gate] 差し戻しました: model が書いてありません。省くと親のモデル（{mine or '不明'}）をそのまま引き継ぎ、"
                "全部の子セッションが同じ重さで立ちます。model と effort を書いてやり直してください。")
    if mine and rank(want) > rank(mine):
        return (f"[brief_gate] 差し戻しました: model={want} は親（{mine}）より上です。道具は親より上のモデルをエラーも出さずに無視し、"
                f"親のモデルで立てます。model={mine} で起動してから、セッションのモデルを切り替える道具で {want} に替えてください。")
    return None


def hook(j):
    if not (j.get("tool_name") or "").endswith("start_session"):
        return 0
    sid = (j.get("session_id") or "")[:8]
    ti = j.get("tool_input") or {}
    prompt = ti.get("prompt") or ""
    ini = ti.get("initiation")
    mc = model_check(ti, j.get("transcript_path"))
    if mc:
        log(f"{sid}\tDENY\tmodel want={ti.get('model')}")
        sys.stderr.buffer.write(mc.encode("utf-8"))
        return 2
    if ini == "user_asked" or ti.get("proposal_id"):
        n, cap = started_this_turn(j.get("transcript_path"), j.get("tool_use_id"))
        if n is not None and n >= cap:
            log(f"{sid}\tDENY\tover-cap started={n} cap={cap}")
            msg = (f"[brief_gate] 差し戻しました: このターンで既に {n} つのセッションを起動しています。並行の担当は {cap} つまでです。\n"
                   "残りの仕事は、手の空いたセッションに順に渡してください。ユーザーがこのターンで「5つのセッションで」のように数を言ったときは、その数まで通ります。")
            sys.stderr.buffer.write(msg.encode("utf-8"))
            return 2
    if not prompt.strip():
        log(f"{sid}\tPASS\tno-prompt initiation={ini} proposal={bool(ti.get('proposal_id'))}")
        return 0
    from brief_check import check
    r = check(prompt, ini, j.get("transcript_path"), base_dir=j.get("cwd"))
    if r["errors"]:
        log(f"{sid}\tDENY\tinitiation={ini} errors={len(r['errors'])} unmatched={len(r['unmatched'])}")
        msg = ("[brief_gate] 差し戻しました: 依頼文がユーザーの逐語を運んでいません。\n"
               + "\n".join("- " + e for e in r["errors"])
               + "\n型: templates/brief-template.md。直して同じ呼び出しをやり直してください（ユーザーに合図を求めない）。")
        sys.stderr.buffer.write(msg.encode("utf-8"))
        return 2
    log(f"{sid}\tPASS\tinitiation={ini} checked={r['checked']} warnings={len(r['warnings'])}")
    if r["checked"] and not r["unmatched"]:     # 照合を通した逐語だけ控える（起動されたセッションの spawn_gate が許可の引き継ぎに使う）
        try:
            from brief_check import attest
            attest(prompt, sid, ini, r.get("grantable"))
        except Exception:
            log("ERROR\tattest\t" + traceback.format_exc().replace("\n", " | "))
    if r["warnings"]:
        text = "[brief_gate] 通しましたが、依頼文に足りないものがあります:\n" + "\n".join("- " + w for w in r["warnings"])
        sys.stdout.buffer.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}},
                                           ensure_ascii=False).encode("utf-8"))
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(__doc__)
        sys.exit(0)
    try:
        sys.exit(hook(json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")))
    except SystemExit:
        raise
    except Exception:
        log("ERROR\t" + traceback.format_exc().replace("\n", " | "))
        sys.exit(0)
