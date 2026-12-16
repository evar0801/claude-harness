"""PreToolUse (Bash|PowerShell): Claude が Windows PowerShell 5.1 (powershell.exe) を起動するのを止め、pwsh.exe（7）を使わせる。

なぜ: 5.1 は BOM の無い UTF-8 の .ps1 を既定のコードページ（日本語環境なら Shift-JIS）として読み、日本語の文字列や
  パスが化けて黙って落ちる。実際に、隠し窓で起動したスクリプトがログを1行も書かずに消えた（構文エラー6件）。
  5.1 は OS の部品で消せないので、フックで止める。

止めるのは「起動」だけ: 行頭・; | & ( の直後・Start-Process / start / cmd /c の対象・$変数 = の右辺としての
powershell / powershell.exe。ヒアドキュメントの本文（書く中身の文字）は見ない。
プロセス名の検索（Get-Process powershell・Name='powershell.exe'）や WindowsPowerShell のパスは止めない。
わざと 5.1 で試すときは、コマンドに `# allow-ps51` を書けば通る。
"""
import json
import re
import sys

LAUNCH = re.compile(
    # 「= の後」は PowerShell の代入（$r = powershell.exe …）だけ。--grep=powershell のようなオプションの値や、
    # 引用符つき（Name='powershell.exe'）は検索なので通す。
    r"""(?:(?:^|[;&|(\n]|\bStart-Process\s+(?:-FilePath\s+)?|\bstart\s+|\bcmd(?:\.exe)?\s+/[ck]\s+)\s*['"]?|\$\w+\s*=\s*)(?:[A-Za-z]:[\\/][^'"\s]*[\\/])?powershell(?:\.exe)?['"]?(?=\s|$|['"])""",
    re.IGNORECASE,
)
HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(\n|$)", re.S)
PS_HERESTRING_RE = re.compile(r"@(['\"])\r?\n.*?\r?\n\1@", re.S)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):   # Windows の既定のコードページでも理由を UTF-8 で返す
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(__doc__)
        return 0
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
    except Exception:
        return 0
    if data.get("tool_name") not in ("Bash", "PowerShell"):
        return 0
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if "allow-ps51" in cmd:
        return 0
    body = PS_HERESTRING_RE.sub("\n", HEREDOC_RE.sub("\n", cmd))   # 書く中身の文字は命令ではない
    if LAUNCH.search(body):
        sys.stderr.write(
            "[ps51_gate] powershell.exe（Windows PowerShell 5.1）を起動しようとしています。pwsh.exe（7）に書き換えてやり直してください。\n"
            "5.1 は BOM の無い UTF-8 の .ps1 の非 ASCII 文字を化かして黙って落ちます。\n"
            "わざと 5.1 で試すときだけ、コマンドに `# allow-ps51` を書けば通ります。\n"
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
