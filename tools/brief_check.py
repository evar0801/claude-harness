"""brief_check — 並行セッションへの依頼文（start_session の prompt）が型どおりかを確かめる。

なぜ: 依頼文を Claude が書き直すたびに、人間の最初の要求から離れていく（言い換え・要約・順番の入れ替えが積み重なり、
  受け取った側は書き直された指示だけを見て進める）。そこで、依頼文の先頭に人間の発言を「逐語」で置かせ、
  その逐語が本当に会話の中の人間の発言どおりかを機械で照合する。型は templates/brief-template.md。
  PreToolUse フック brief_gate.py がこれを呼ぶ。

見ること（errors は差し戻す・warnings は知らせるだけ）:
  E 逐語の節（「ユーザーの言葉（逐語…）」）が無い
  E 逐語の節が先頭にない（前に別の節がある・前置きが4行以上）
  E 逐語の中身が空・型の〈〉が残っている
  E 逐語が「なし」なのに initiation が own_initiative ではない
  E 「Claude が足したこと」の節が無い
  W 「」の中身が、この会話の人間の発言にも「出典:」のファイルにも見つからない（空白・改行・全角半角の違いは見ない。
    … で切った片ごとに見る）。人間の発言として数えるのは kind_of が human の行と、依頼文（task）の逐語の節だけ。
    子の報告・知らせ・別セッションの文・依頼文の「Claude が足したこと」は数えない
  W 完了の判定・書いてよい／書かないファイル・「食い違えば逐語」の指示が無い
  W 会話の記録も出典も無く、逐語を照合できなかった

使い方:
  python brief_check.py <依頼文のファイル | ->  [--transcript <jsonl>] [--initiation user_asked|own_initiative|offer] [--json]
  終了コード: 0＝通る / 1＝差し戻し相当 / 2＝使い方の誤り / 3＝確かめられない（読めない・内部の例外）
"""
import argparse, hashlib, json, os, re, sys, time, unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "hooks"))
from harness_common import HARNESS_HOME, kind_of, line_text  # noqa: E402

_PFX = r"^[ \t>*#\-]*"
# 見出しの語は日本語と英語の両方を受ける
H_VERB = re.compile(_PFX + r"\**(?:ユーザーの言葉|User'?s words)\s*[（(][^）)\n]*(?:逐語|verbatim)[^）)\n]*[）)]\**\s*[:：]?", re.M | re.I)
H_ADDED = re.compile(_PFX + r"\**(?:Claude\s*が足したこと|Added by Claude)", re.M | re.I)
H_DONE = re.compile(_PFX + r"\**(?:完了の判定|Done when)", re.M | re.I)
H_FILES = re.compile(_PFX + r"\**(?:書(いてよい|かない)(ファイル)?|Files? (?:you may|not to) (?:write|touch))", re.M | re.I)
OTHER_HEADS = [H_ADDED, H_DONE, H_FILES]
SOURCE = re.compile(_PFX + r"(?:出典|Source)\s*[:：]\s*(.+)$", re.M)
# 人間の発言ではないもの（照合の母集団から除く）
_STRIP_TAGS = ["system-reminder", "side-sessions-event", "cross-session-message", "task-notification", "ci-monitor-event"]
_STRIP = re.compile(r"<(%s)\b[^>]*>.*?</\1>" % "|".join(_STRIP_TAGS), re.S)
_ELLIPSIS = re.compile(r"\(?中略\)?|\.{2,}|‥+|…+")
MIN_PIECE = 2
RE_CODE = re.compile(r"\.(?:cs|java|py|ps1|js|ts|kt|lua|go|rs)\b")


def norm(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or ""))


def speaker_kind(text):
    return kind_of(text)


def verbatim_sections(text):
    """文の中の「ユーザーの言葉（逐語…）」の節（次の節の見出しまで）を返す。"""
    text = (text or "").replace("\r\n", "\n")
    res, pos = [], 0
    while True:
        m = H_VERB.search(text, pos)
        if not m:
            return res
        end = _next_head(text, m.end())
        nxt = H_VERB.search(text, m.end())
        if nxt and nxt.start() < end:
            end = nxt.start()
        res.append(text[m.end():end])
        pos = max(end, m.end())


def user_texts(transcript):
    """会話の記録（jsonl）から、人間の発言として扱う文を返す。読めなければ None。
    human の行は全文（頭の差し込みのタグは外す）。依頼文（task）は逐語の節だけ（前のセッションから受け継いだ発言）。
    子の報告・通知・別セッションの文・tool_result・isMeta は入れない。"""
    res = []
    if not transcript or not os.path.isfile(transcript):
        return None
    with open(transcript, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                j = json.loads(line)
            except ValueError:
                continue
            att = j.get("attachment") or {}
            if att.get("type") == "queued_command":      # 作業中に届いた人間の発言
                pr = att.get("prompt")
                text = pr if isinstance(pr, str) else "".join(x.get("text", "") for x in (pr or []) if isinstance(x, dict))
                if kind_of(text) == "human":
                    res.append(_STRIP.sub("", text))
                continue
            if j.get("type") != "user" or j.get("isMeta"):
                continue
            text = line_text(j)
            kind = kind_of(text)
            if kind == "human":
                parts = [_STRIP.sub("", text)]
            elif kind == "task":
                parts = verbatim_sections(text)
            else:
                continue
            res += [p for p in parts if p.strip()]
    return res


def source_texts(src, base_dir):
    """「出典:」のファイルから、人間の発言として扱う文。会話の記録なら user_texts、ほかは逐語の節だけ
    （Claude が自分で書いたファイルを出典にして、言い換えを逐語として通さない）。"""
    p = src.strip().strip("`\"'")
    if base_dir and not os.path.isabs(p):
        p = os.path.join(base_dir, p)
    p = os.path.expanduser(p)
    if p.lower().endswith(".jsonl"):
        return user_texts(p)
    t = _read(p, None)
    if t is None:
        return None
    return verbatim_sections(t)


def quotes(body):
    """逐語の節から、照合する文を取り出す。「」があれば一番外側の中身、無ければ各行。"""
    got, depth, buf = [], 0, []
    for ch in body:
        if ch == "「":
            if depth:
                buf.append(ch)
            depth += 1
        elif ch == "」" and depth:
            depth -= 1
            if depth:
                buf.append(ch)
            else:
                got.append("".join(buf))
                buf = []
        elif depth:
            buf.append(ch)
    if got:
        return got
    return [re.sub(r"^[ \t>*\-・]+", "", l) for l in body.splitlines() if l.strip()]


def _next_head(text, start):
    ends = [m.start() for h in OTHER_HEADS for m in [h.search(text, start)] if m]
    return min(ends) if ends else len(text)


def _read(path, base):
    p = path.strip().strip("`\"'")
    if base and not os.path.isabs(p):
        p = os.path.join(base, p)
    try:
        with open(os.path.expanduser(p), encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def check(prompt, initiation=None, transcript=None, base_dir=None, said=None):
    """依頼文を確かめる。said を渡せば transcript の代わりにそれを「人間の発言」として使う（試験用）。"""
    errors, warnings = [], []
    r = {"errors": errors, "warnings": warnings, "unmatched": [], "checked": 0, "grantable": []}
    text = (prompt or "").replace("\r\n", "\n")
    m = H_VERB.search(text)
    if not m:
        errors.append("「ユーザーの言葉（逐語）:」の節がありません。依頼文の先頭に、ユーザーの発言をそのまま「」で置いてください。")
        if not H_ADDED.search(text):
            errors.append("「Claude が足したこと（逐語と食い違えば逐語が勝つ）:」の節がありません。")
        return r
    pre = text[:m.start()]
    if any(h.search(pre) for h in OTHER_HEADS):
        errors.append("逐語の節より前に別の節があります。逐語の節を依頼文の最初に置いてください。")
    elif len([l for l in pre.splitlines() if l.strip()]) > 3:
        errors.append("逐語の節の前に4行以上あります。逐語の節を依頼文の最初に置いてください（前に置けるのは題の1行くらい）。")

    end = _next_head(text, m.end())
    body = text[m.end():end]
    sources = [s.group(1) for s in SOURCE.finditer(body)]
    body = SOURCE.sub("", body)
    nb = norm(body)
    if not nb:
        errors.append("逐語の節が空です。ユーザーの発言をそのまま「」で写してください。")
    elif "〈" in body and "〉" in body:
        errors.append("逐語の節に型の〈〉が残っています。ユーザーの発言に置き換えてください。")
    elif nb.startswith("なし") or nb.lower().startswith("none"):
        if initiation != "own_initiative":
            errors.append("逐語が「なし」になっています。「なし」にできるのは Claude が自分で見つけた仕事の提案"
                          "（initiation: own_initiative）だけです。ユーザーが頼んだ仕事なら、その発言をそのまま写してください。")
    else:
        said = user_texts(transcript) if said is None else said
        corpus = [norm(s) for s in (said or [])]
        for src in sources:
            t = source_texts(src, base_dir)
            if t is None:
                errors.append(f"出典のファイルが読めません: {src.strip()}")
            else:
                corpus += [norm(x) for x in t]
        if not corpus:
            warnings.append("この会話の記録も出典も無く、逐語がユーザーの発言どおりかを照合できませんでした。")
        else:
            for q in quotes(body):
                pieces = _ELLIPSIS.split(norm(q))
                for piece in pieces:
                    piece = piece.strip("「」『』\"")
                    if len(piece) < MIN_PIECE:
                        continue
                    r["checked"] += 1
                    hit = next((c for c in corpus if piece in c), None)
                    if hit is None:
                        r["unmatched"].append(piece)
                    elif len(pieces) == 1:
                        # 切り貼りしていない逐語だけ、許可の引き継ぎに使える。打ち消しは元の発言の文で見るので、その文も残す
                        r["grantable"].append({"quote": piece, "context": sentence_around(hit, piece)})
            if r["unmatched"]:
                shown = "\n".join("  - 「" + (u if len(u) <= 60 else u[:60] + "…") + "」" for u in r["unmatched"])
                warnings.append("逐語のうち、この会話のユーザーの発言にも出典にも見つからない文があります（言い換え・要約・誤字直しは通りません）。"
                                "発言をそのまま写すか、この会話にない発言なら「出典: <パス>」を逐語の節に書いてください:\n" + shown)

    if not H_ADDED.search(text, m.end()):
        errors.append("「Claude が足したこと（逐語と食い違えば逐語が勝つ）:」の節がありません。"
                      "足したことが無くても見出しを置いて「なし」と書いてください。")
    elif "食い違" not in text and "conflict" not in text.lower():
        warnings.append("受け取った側への「逐語と食い違えば逐語が勝つ。着手前に1行で確かめること」がありません。")
    if not H_DONE.search(text):
        warnings.append("「完了の判定」の節がありません（書けないなら分解が終わっていない信号）。")
    if not H_FILES.search(text):
        warnings.append("「書いてよいファイル／書かないファイル」がありません（ほかのセッションと重ならないように）。")
    return r


def sentence_around(text, piece):
    """text の中の piece を含む文（。！？!?. で区切った範囲）を返す。piece が文をまたぐなら、またいだ文を全部。"""
    i = text.find(piece)
    if i < 0:
        return piece
    j = i + len(piece)
    a = max(text.rfind(c, 0, i) for c in "。！？!?.") + 1
    ends = [e for e in (text.find(c, j) for c in "。！？!?.") if e >= 0]
    return text[a:(min(ends) if ends else len(text))]


def verbatim_quotes(text):
    """依頼文の最初の逐語の節から、照合する文を返す（出典の行は除く）。"""
    text = (text or "").replace("\r\n", "\n")
    m = H_VERB.search(text)
    if not m:
        return []
    body = SOURCE.sub("", text[m.end():_next_head(text, m.end())])
    return [q for q in quotes(body) if norm(q)]


def verbatim_key(text):
    """逐語の鍵。照合する文を norm してつないだものの sha256。同じ逐語を運ぶ依頼文は同じ鍵になる。"""
    qs = [norm(q) for q in verbatim_quotes(text)]
    return hashlib.sha256("\n".join(qs).encode("utf-8")).hexdigest()[:32] if qs else None


def attest_dir():
    return os.environ.get("BRIEF_ATTEST_DIR") or os.path.join(HARNESS_HOME, "verbatim")


def attest(text, sid="", initiation=None, grantable=None):
    """照合を通した逐語を控える（brief_gate が通すときに呼ぶ）。起動されたセッションの関門（spawn_gate）は親の会話の
    記録を持たないので、自分の依頼文の逐語が人間の発言どおりかをこの控えで確かめる。"""
    key = verbatim_key(text)
    if not key:
        return None
    d = attest_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, key + ".json")
    tmp = path + ".%d.tmp" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"ts": time.time(), "from": sid, "initiation": initiation, "quotes": verbatim_quotes(text),
                   "grantable": grantable or []},
                  f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return path


def attested(text):
    """依頼文の逐語が照合を通ったものなら、その控えを返す。無ければ None。"""
    key = verbatim_key(text)
    if not key:
        return None
    try:
        with open(os.path.join(attest_dir(), key + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def main(argv=None):
    ap = argparse.ArgumentParser(description="並行セッションへの依頼文が型どおりかを確かめる")
    ap.add_argument("file", help="依頼文のファイル。- なら標準入力")
    ap.add_argument("--transcript", help="ユーザーの発言と照合する会話の jsonl")
    ap.add_argument("--initiation", choices=["user_asked", "own_initiative", "offer"])
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.file == "-":
        prompt = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    else:
        with open(a.file, encoding="utf-8") as f:
            prompt = f.read()
    r = check(prompt, a.initiation, a.transcript, base_dir=os.getcwd())
    if a.json:
        sys.stdout.buffer.write(json.dumps(r, ensure_ascii=False, indent=1).encode("utf-8"))
    else:
        lines = ["通る" if not r["errors"] else "差し戻し"]
        lines += ["✗ " + e for e in r["errors"]] + ["△ " + w for w in r["warnings"]]
        lines.append(f"（照合した片: {r['checked']}・見つからない片: {len(r['unmatched'])}）")
        sys.stdout.buffer.write(("\n".join(lines) + "\n").encode("utf-8"))
    return 1 if r["errors"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:   # 読めないファイルなど。差し戻し（1）と見分けられるように 3 で返す
        sys.stderr.buffer.write(f"brief_check: 確かめられませんでした（{type(e).__name__}: {e}）\n".encode("utf-8"))
        sys.exit(3)
