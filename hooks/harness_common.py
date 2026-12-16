"""harness_common — フックどうしで共有する小さな部品。

- kind_of(text): UserPromptSubmit の prompt や会話記録の user 行が「誰の発言か」を見分ける。
  UserPromptSubmit は人間の発言だけでなく、子エージェントの報告・通知・別セッションからの依頼文でも届く。
  これを人間の発言と取り違えると、子の報告の文面に入っていた語で許可の印が付いたり、上限が書き換わったりする
  （実際に起きた: 子の報告の文面で、子の合計の上限が 5 から 8 に上がった）。
- line_text(d): 会話記録（transcript の jsonl）の1行から user の本文を取り出す。tool_result の行は空。
- state_dir(name): フックの状態を置くフォルダ。環境変数 CLAUDE_HARNESS_HOME（既定 ~/.claude/harness）の下。
- 読み込んだ時点で、標準出力と標準エラーを UTF-8 にする。Windows はパイプに既定のコードページ（日本語版は cp932、
  英語版は cp1252）を使うので、そのままだと日本語の理由を書けずに例外になり、フックが黙って素通りする。
"""
import os
import sys


def utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass


utf8_stdio()

HARNESS_HOME = os.environ.get("CLAUDE_HARNESS_HOME") or os.path.expanduser("~/.claude/harness")

# 人間の発言ではないものの頭の印（Claude Code デスクトップアプリで観測したもの）
TASK_HEADS = ("Task (from the session", "Background (from the session")
NOTE_HEADS = ("<system-reminder>", "<side-sessions-event", "<task-notification", "<ci-monitor-event", "<agent-message")


def state_dir(name):
    d = os.path.join(HARNESS_HOME, name)
    os.makedirs(d, exist_ok=True)
    return d


def kind_of(text):
    """-> "human"（人間の発言）・"task"（別セッションからの依頼文）・"cross"（別セッションの文）・
    "note"（子の報告・通知・差し込みだけ）・None（ターンの始まりではない行）。"""
    t = (text or "").lstrip()
    if t.startswith(("Stop hook feedback:", "<local-command")):
        return None
    # アプリは人間の発言の頭にも system-reminder を差し込むことがある。頭の差し込みを外した残りで見分ける。
    rest = t
    while rest.startswith("<system-reminder>"):
        end = rest.find("</system-reminder>")
        rest = "" if end < 0 else rest[end + len("</system-reminder>"):].lstrip()
    if not rest:
        return "note" if t else None
    if rest.startswith(TASK_HEADS):
        return "task"
    if rest.startswith("Another Claude session sent a message") or "<cross-session-message" in rest[:200]:
        return "cross"
    if rest.startswith(NOTE_HEADS):
        return "note"
    if rest.startswith("This session is being continued"):     # 自動要約の続き
        return "note"
    return "human"


def line_text(d):
    """会話記録の1行（dict）の user の本文。tool_result の行は空。"""
    c = (d.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
            return ""
        return "".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    return ""
