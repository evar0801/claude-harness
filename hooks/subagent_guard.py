"""PreToolUse hook: 子（agent_id あり）に、他人に影響する操作（push・公開・外への送信・守りたい場所への書き込み）をさせない。

なぜ: 「子は試すところまで。push・公開・送信は親だけが実行する」という決まりは、スキルとエージェント定義の
  文章にしか無く、子の道具も絞っていなかった。破られても機械が止めなかった。
何を止めるか（子だけ。親＝agent_id なしは素通り）:
  ① Bash／PowerShell: git push・gh の書き込み（pr/release/repo/issue の作成や変更・GET でない書き込みの gh api）・
     npm publish などの公開・通知やメールの宛先（Slack／Discord の webhook・メールの API 等）への送信。ヒアドキュメントの本文は見ない
  ② Write／Edit／MultiEdit／NotebookEdit: subagent_guard.json の protected_paths（正規表現）に当たるパス
     （例: 本番のデータのフォルダ）
  ③ MCP の道具（Claude Code アプリの mcp__ccd_* を除く）のうち、名前を語に分けて、送る・公開する・push・マージする類の語か、
     「作る・変える・消す」＋「PR・ファイル・ページ・予定・メッセージ…」の組を含むもの
しないこと: 読むだけの操作は止めない。外への POST 全般も止めない（読むための POST を使う公開 API がある）。
限界: 事故を防ぐための関所で、悪意のある回避を防ぐ守りではない。変数に入れた宛先・一覧に無い宛先への送信・
  シェルの別名やスクリプトの中からの push は見えない。
  過去の子の道具の呼び出し 39,895 件に当てて、止めすぎを直した。止める理由は子に返す。
"""
import json
import os
import re
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness_common import HARNESS_HOME, state_dir  # noqa: E402

CONF = os.path.join(HARNESS_HOME, "subagent_guard.json")

_ARG = r"(\"[^\"]*\"|'[^']*'|\S+)"
# git の呼び方: git・git.exe・フルパス（引用符つきの "C:/Program Files/Git/bin/git.exe" も）
_GIT = r"(^|[\s;&|(`])(\"[^\"]*[\\/]|'[^']*[\\/]|[^\s\"';&|()`]*[\\/])?git(\.exe)?[\"']?"
# push の前に来てよいオプション: -C <dir>・-c <k=v>・--git-dir <dir>（= でも空白でも）・そのほかの --xxx[=v]
_GIT_OPTS = r"(\s+(-C\s+" + _ARG + r"|-c\s+\S+|--(git-dir|work-tree|namespace|exec-path|super-prefix)(\s+|=)" + _ARG + r"|--[\w-]+(=\S+)?))*"
SHELL_DENY = [
    # サブコマンドが push のときだけ（git -C <dir> push は止め、git stash push・git commit -m "push" は通す）
    (re.compile(_GIT + _GIT_OPTS + r"\s+push\b"), "git push"),
    (re.compile(r"\bgh\s+(pr\s+(create|merge|edit|comment|review|close|reopen|ready)|release\s+(create|upload|edit|delete)"
                r"|repo\s+(create|edit|delete|rename|archive|fork|sync)|issue\s+(create|comment|edit|close|reopen|delete)"
                r"|gist\s+(create|edit|delete)|workflow\s+(run|enable|disable)|run\s+(rerun|cancel)"
                r"|(secret|variable)\s+(set|delete|remove)|label\s+(create|edit|delete))\b"), "gh の書き込み"),
    (re.compile(r"\b(npm|pnpm|yarn|bun)\s+publish\b|\btwine\s+upload\b|\bnuget\s+push\b|\bcargo\s+publish\b"
                r"|\b(poetry|uv|hatch|flit|pdm)\s+publish\b|\bgem\s+push\b|\b(docker|podman|buildah)\s+(image\s+)?push\b"
                r"|\bmvn\b[^;&|\n]*\sdeploy\b|\bgradlew?\b[^;&|\n]*\spublish\b"), "パッケージ・イメージの公開"),
]
GH_API_RE = re.compile(r"\bgh\s+api\b[^|;&\n]*")
GH_WRITE_RE = re.compile(r"\s(-X\s*|--method[\s=]+)(POST|PUT|PATCH|DELETE)\b|\s-[fF]\s|\s--(raw-)?field\b|\s--input\b", re.I)
GH_GET_RE = re.compile(r"\s(-X\s*|--method[\s=]+)GET\b", re.I)
SEND_HOSTS_RE = re.compile(r"hooks\.slack\.com|slack\.com/api/chat\.|discord(app)?\.com/api/webhooks|api\.telegram\.org/bot"
                           r"|gmail\.googleapis\.com/.*/send|graph\.microsoft\.com/.*/sendMail|api\.sendgrid\.com|api\.mailgun\.net"
                           r"|\bsmtp[s]?://|Send-MailMessage", re.I)
SEND_CMD_RE = re.compile(r"\b(curl|wget|Invoke-WebRequest|Invoke-RestMethod|iwr|irm)\b|requests\.(post|put)|httpx\.(post|put)|urlopen", re.I)
HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(\n|$)", re.S)
# MCP の道具の名前を語に分けて見る（push_files・create_pull_request・chat_postMessage・notion-create-pages など）
MCP_SEND_VERBS = {"send", "forward", "reply", "publish", "deploy", "share", "post", "upload", "comment", "transition",
                  "push", "merge", "invite", "notify", "broadcast", "tweet", "dm"}
MCP_WRITE_VERBS = {"create", "update", "delete", "edit", "add", "write", "remove", "fork", "close", "reopen"}
MCP_WRITE_OBJS = {"event", "events", "draft", "drafts", "page", "pages", "issue", "issues", "website", "project", "pull",
                  "request", "file", "files", "repository", "repo", "branch", "release", "message", "messages",
                  "comment", "comments", "review", "gist", "label", "milestone", "webhook", "secret"}


def mcp_words(name):
    """'chat_postMessage' -> ['chat', 'post', 'message']。区切りは _ - . と小文字→大文字の境目。"""
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    return [w for w in re.split(r"[_\-.\s]+", name.lower()) if w]


def mcp_sends(name):
    words = mcp_words(name)
    if MCP_SEND_VERBS & set(words):
        return True
    return any(w in MCP_WRITE_VERBS and MCP_WRITE_OBJS & set(words[i + 1:]) for i, w in enumerate(words))


def path_deny():
    """subagent_guard.json の {"protected_paths": [{"pattern": "<正規表現>", "label": "<名前>"}]}。"""
    try:
        with open(CONF, encoding="utf-8-sig") as f:
            items = json.load(f).get("protected_paths") or []
        return [(re.compile(i["pattern"], re.I), i.get("label") or i["pattern"]) for i in items]
    except (OSError, ValueError, KeyError, re.error):
        return []


def log(line):
    try:
        with open(os.path.join(state_dir("subagent_guard"), "subagent_guard.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\t" + line + "\n")
    except OSError:
        pass


def why(tool, inp):
    """-> 止める理由（止めないなら None）。"""
    if tool in ("Bash", "PowerShell"):
        cmd = HEREDOC_RE.sub("\n", str(inp.get("command") or ""))   # ヒアドキュメントの本文（書く中身の文字）は命令ではない
        for rx, what in SHELL_DENY:
            if rx.search(cmd):
                return what
        for m in GH_API_RE.finditer(cmd):
            if GH_WRITE_RE.search(m.group(0)) and not GH_GET_RE.search(m.group(0)):
                return "書き込みの gh api"
        for part in re.split(r"[;\n|]|&&", cmd):   # 宛先を grep で探すだけの命令は送信ではない
            if SEND_HOSTS_RE.search(part) and (SEND_CMD_RE.search(part) or "Send-MailMessage" in part):
                return "通知・メールの宛先への送信"
        return None
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = str(inp.get("file_path") or inp.get("notebook_path") or "")
        for rx, what in path_deny():
            if rx.search(p):
                return what + "への書き込み"
        return None
    if tool.startswith("mcp__") and not tool.startswith("mcp__ccd_"):
        name = tool.split("__")[-1]
        if mcp_sends(name):
            return f"外へ送る MCP の道具（{name}）"
    return None


def main():
    j = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace") or "{}")
    if not j.get("agent_id"):
        return 0
    tool = j.get("tool_name") or ""
    w = why(tool, j.get("tool_input") or {})
    if not w:
        return 0
    log(f"{j.get('session_id', '')}\t{j.get('agent_id')}\tDENY\t{tool}\t{w}")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"[subagent_guard] 子は他人に影響する操作をしません（{w}）。"
        "push・公開・送信・守りたい場所への書き込みは親だけが実行します。必要なら報告の「判断事項」に書いて返してください。"}},
        ensure_ascii=False))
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
