"""ctx_now — 今のセッションの文脈の大きさを、会話記録（transcript の jsonl）の最後の usage から機械的に出す。

なぜ要るのか（実測）: 子エージェントのチームを組んだセッションでは、費用の約6割が親（指示を出す側のセッション）で、親の費用の90%は
  「文脈20万トークン超の往復」で使われていた。モデルは自分の文脈の大きさを正確に知らないので、ここで測る。

使い方:
  python ctx_now.py --session <session-id>
  python ctx_now.py --transcript <path.jsonl>
  python ctx_now.py                            # cwd のプロジェクトで最も新しい記録（並行セッションがあると外れうる）
終了コード: 0=知らせの線未満 / 1=知らせの線以上 / 2=子を止める線以上 / 3=測れなかった

線は「土台からの増分」で引く:
  土台 = そのセッションの最初の応答の文脈量（システム・ツール定義・CLAUDE.md など。実測で約12万トークン）。
  知らせの線 = 土台 + 40万。子・Workflow を止める線 = 土台 + 45万。
  合計で線を引くと、土台の大きさがセッションごとに違うぶんだけずれ、土台が育つと起動直後から鳴ってしまう。
  spawn_gate.py もここの ctx_lines() を使う（線を1か所に置く）。
"""
import argparse, glob, json, os, re, sys

BASE_DEFAULT = 120_000          # 土台を記録から取れないときの代わり
NOTICE_OVER_BASE = 400_000      # 土台からこれだけ増えたら知らせる
BLOCK_OVER_BASE = 450_000       # 土台からこれだけ増えたら子・Workflow を止める
# キャッシュ読みの単価（USD / 100万トークン）。目安の表示にだけ使う。最新の値は公式の料金表で確かめること
READ_USD_PER_MTOK = {"claude-opus-5-5": 0.2, "claude-opus-5": 0.5, "claude-sonnet-5-5": 0.1, "claude-sonnet-5": 0.2,
                     "claude-haiku-5-5": 0.01}


# 会話の記録の置き場。CLAUDE_CONFIG_DIR を設定していればその下
PROJECTS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "projects")

def project_dir(cwd):
    return os.path.join(PROJECTS, re.sub(r"[^A-Za-z0-9-]", "-", cwd))


def _ctx_of(u):
    return sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))


def _scan(path, tail_bytes):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - tail_bytes))
        # splitlines() は U+2028 / U+0085 でも割るので、本文に生で入っていると行が壊れる。改行だけで割る。
        lines = f.read().split(b"\n")
    for raw in reversed(lines):
        if b'"compact_boundary"' in raw:
            return "stale", None  # 圧縮の後に usage がまだ無い＝手前の値は圧縮前のもので信用できない
        if b'"usage"' not in raw:
            continue
        try:
            d = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        m = d.get("message") or {}
        u = m.get("usage")
        if d.get("type") != "assistant" or not u or m.get("model") == "<synthetic>":
            continue
        ctx = _ctx_of(u)
        if ctx == 0:
            continue  # 圧縮後の複製行などで usage が全部0のことがある
        return ctx, m.get("model")
    return None, None


def last_usage(path):
    """末尾から読んで、最後の assistant の usage を (ctx, model) で返す。
    圧縮直後で値が無いときは ("stale", None)、見つからなければ (None, None)。
    記録は非同期に書かれるので、直前の1応答ぶん遅れうる。"""
    for tail in (4_000_000, 32_000_000):
        ctx, model = _scan(path, tail)
        if ctx is not None:
            return ctx, model
    return None, None


def first_usage(path, max_lines=20_000):
    """先頭から読んで、最初の assistant の usage の文脈量（＝土台）を返す。見つからなければ None。"""
    try:
        with open(path, "rb") as f:
            for i, raw in enumerate(f):
                if i >= max_lines:
                    break
                if b'"usage"' not in raw:
                    continue
                try:
                    d = json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                m = d.get("message") or {}
                u = m.get("usage")
                if d.get("type") != "assistant" or not u or m.get("model") == "<synthetic>":
                    continue
                ctx = _ctx_of(u)
                if ctx > 0:
                    return ctx
    except OSError:
        pass
    return None


def ctx_lines(path, notice_over=NOTICE_OVER_BASE, block_over=BLOCK_OVER_BASE, base_default=BASE_DEFAULT):
    """(土台, 知らせの線, 子を止める線) を返す。"""
    base = (first_usage(path) if path else None) or base_default
    return base, base + notice_over, base + block_over


def find_transcript(session, transcript, cwd):
    if transcript:
        return transcript
    if session:
        hits = glob.glob(os.path.join(PROJECTS, "*", session + ".jsonl"))
        return hits[0] if hits else None
    files = glob.glob(os.path.join(project_dir(cwd), "*.jsonl"))
    return max(files, key=os.path.getmtime) if files else None


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="今のセッションの文脈の大きさを、会話記録から測る")
    ap.add_argument("--session")
    ap.add_argument("--transcript")
    a = ap.parse_args()
    path = find_transcript(a.session, a.transcript, os.getcwd())
    ctx, model = last_usage(path) if path and os.path.exists(path) else (None, None)
    if ctx is None or ctx == "stale":
        print("文脈の大きさを測れなかった（記録が見つからない、または圧縮直後でまだ応答が無い）")
        sys.exit(3)
    per_req = ctx * READ_USD_PER_MTOK.get(model, 0.5) / 1e6
    base, notice, block = ctx_lines(path)
    level = "HIGH" if ctx >= block else "WARN" if ctx >= notice else "OK"
    print(f"{level} ctx={ctx:,} base={base:,} over={ctx - base:,} notice={notice:,} block={block:,} model={model} "
          f"1往復の読み直し≈${per_req:.2f}（100往復で≈${per_req*100:.0f}） transcript={os.path.basename(path)}")
    sys.exit(2 if level == "HIGH" else 1 if level == "WARN" else 0)


if __name__ == "__main__":
    main()
