"""auto_worktree — 同じ作業フォルダ（同じ git リポジトリの本流）で別のセッションが既に動いていたら、新しいセッションを worktree へ逃がす。

なぜ: 並行セッションが同じ作業ツリーとインデックスを共有すると、片方の書きかけをもう片方がコミットに混ぜる・同じファイルを
  同時に書く、が起きる。アプリの設定には「先客がいたら worktree で始める」という項目が無いので、フックで塞ぐ。
2つの道:
  start   (SessionStart): 起動したばかり（source=startup）のセッションの作業フォルダが本流で、同じリポジトリの本流に
          生きている別のセッションがいたら、worktree <repo>/.claude/worktrees/auto-<sid8>（ブランチ <BRANCH_PREFIX>auto-<sid8>・
          本流の HEAD から）を作り、「最初に EnterWorktree(path=…) で入れ」と伝える。
  gate    (PreToolUse): そのセッションが worktree へ入るまで、本流での書き込み（Edit/Write/NotebookEdit・Bash/PowerShell）を
          止める。入った後も、本流のファイルへの Edit/Write は止める（worktree の中の同じパスへ書かせる）。
「動いている」= ~/.claude/sessions/<pid>.json があり、その pid のプロセスが生きていて、作業フォルダが同じリポジトリの本流
（worktree の中ではない）。開いたままの待機中も数える（いつ書き始めるか分からないため）。git 管理外のフォルダは何もしない。
worktree に写らないファイル（ignore 済み・今ある未追跡のファイル）は、gate は Edit/Write を通す。追跡外のフォルダで始まったセッションは、
そのフォルダにいる間シェルも通す（シェルの書く先までは見ない）。
worktree のブランチを本流へ戻すのは、このフックの仕事ではない（自分でマージするか、別の仕組みに任せる）。
止めるときは <CLAUDE_HARNESS_HOME>/auto_worktree.off を置く。
"""
import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness_common import HARNESS_HOME  # noqa: E402

CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
STATE = Path(HARNESS_HOME) / "auto_worktree"
BRANCH_PREFIX = os.environ.get("AUTO_WORKTREE_BRANCH_PREFIX", "claude/")
KEEP = 7 * 24 * 3600
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}


def emit(obj):
    sys.stdout.buffer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def norm(p):
    return os.path.normcase(os.path.abspath(str(p))).rstrip("\\/")


def under(p, root):
    p, root = norm(p), norm(root)
    return p == root or p.startswith(root + os.sep)


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=20)


def main_checkout(cwd):
    """-> 本流の作業ツリーの根（cwd が本流の中にあるとき）。worktree の中・git 管理外なら None。"""
    try:
        r = git(cwd, "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir")
    except Exception:
        return None
    if r.returncode != 0:
        return None
    top, gdir, common = (r.stdout.splitlines() + ["", "", ""])[:3]
    gdir = Path(cwd, gdir) if not os.path.isabs(gdir) else Path(gdir)
    common = Path(cwd, common) if not os.path.isabs(common) else Path(common)
    if norm(gdir) != norm(common):  # linked worktree
        return None
    return os.path.abspath(top)  # 大文字・小文字は git のまま（EnterWorktree が git worktree list と突き合わせる）


def ignored_in(root, p):
    """p が root の本流そのものに属し、worktree に写らないファイル（ignore 済み、または今ある未追跡のファイル）か。
    判定できなければ False（止める側に倒す）。そういうファイルは本流にしか無いので、gate はそれだけを通す。
    まだ無いファイル（新しく作る）は追跡するかもしれないので、worktree の中に作らせる。
    配下の独立したリポジトリは root からは ignore に見えるので、p の属するリポジトリが root であることも確かめる。"""
    try:
        p = os.path.realpath(p)
        root = os.path.realpath(root)
        if not under(p, root) or norm(p) == norm(root):
            return False
        rel = os.path.relpath(p, root)
        if {".git", ".claude"} & {x.lower() for x in Path(rel).parts}:
            return False
        d = p
        while not os.path.isdir(d):
            d = os.path.dirname(d)
        top = main_checkout(d)
        if not top or norm(os.path.realpath(top)) != norm(root):
            return False
        if git(root, "check-ignore", "-q", "--", rel).returncode == 0:
            return True
        return os.path.isfile(p) and git(root, "ls-files", "--error-unmatch", "--", rel).returncode != 0
    except Exception:
        return False


def alive(pid):
    """pid のプロセスが生きているか。Windows では os.kill(pid, 0) がプロセスを終了させてしまうので、OpenProcess で見る。"""
    pid = int(pid)
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def image_name(pid):
    """pid のプロセスの実行ファイルの名前（小文字）。読めなければ None。"""
    pid = int(pid)
    try:
        if os.name == "nt":
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, pid)
            if not h:
                return None
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = ctypes.c_ulong(len(buf))
                if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return None
                return os.path.basename(buf.value).lower()
            finally:
                k.CloseHandle(h)
        if os.path.exists(f"/proc/{pid}/cmdline"):
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().replace(b"\0", b" ").decode("utf-8", "replace").lower()
        r = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=5)
        return r.stdout.strip().lower() or None
    except Exception:
        return None


def is_claude(pid):
    """生きていて、Claude Code のプロセスらしいか。落ちたセッションの記録の pid が別のプロセスに再利用されたのを
    先客と取り違えないため、名前に claude か node（CLI の実体）が無ければ数えない。名前が読めなければ生きているかだけで見る。"""
    if not alive(pid):
        return False
    name = image_name(pid)
    return name is None or "claude" in name or "node" in name


def live_sessions():
    res = []
    for f in (CLAUDE_HOME / "sessions").glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if d.get("cwd") and d.get("pid") and is_claude(d["pid"]):
                res.append(d)
        except Exception:
            continue
    return res


def occupied_roots(exclude_sid=None):
    """-> {本流の根: [先客の名前…]}（worktree の中のセッションは数えない）。"""
    roots = {}
    for d in live_sessions():
        if exclude_sid and d.get("sessionId") == exclude_sid:
            continue
        root = main_checkout(d["cwd"])
        if root:
            roots.setdefault(norm(root), []).append(d.get("name") or d.get("sessionId", "")[:8])
    return roots


def state_path(sid):
    return STATE / f"{sid[:8]}.json"


def read_state(sid):
    try:
        return json.loads(state_path(sid).read_text(encoding="utf-8"))
    except Exception:
        return None


def write_json(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def gc_state():
    now = time.time()
    for f in STATE.glob("*.json"):
        try:
            if now - f.stat().st_mtime > KEEP:
                f.unlink()
        except Exception:
            pass


def exclude_worktrees(root):
    """本流の中に作った worktree が、先客の `git add -A` で入れ子のリポジトリとして入らないように、
    リポジトリの手元だけの除外（.git/info/exclude。コミットされない）に足す。"""
    try:
        if git(root, "check-ignore", "-q", "--", ".claude/worktrees/x").returncode == 0:
            return
        common = git(root, "rev-parse", "--git-common-dir").stdout.strip()
        ex = Path(root, common) / "info" / "exclude" if not os.path.isabs(common) else Path(common) / "info" / "exclude"
        ex.parent.mkdir(parents=True, exist_ok=True)
        old = ex.read_text(encoding="utf-8") if ex.exists() else ""
        with open(ex, "a", encoding="utf-8") as f:
            f.write(("" if old.endswith("\n") or not old else "\n") + "/.claude/worktrees/\n")
    except Exception:
        pass


def start(j):
    sid = j.get("session_id") or ""
    cwd = j.get("cwd") or os.getcwd()
    gc_state()
    if j.get("source") not in (None, "startup") or not sid:
        return
    roots = occupied_roots(exclude_sid=sid)
    root = main_checkout(cwd)
    if not root or norm(root) not in roots:
        return
    name = f"auto-{sid[:8]}"
    wt = Path(root) / ".claude" / "worktrees" / name
    branch = f"{BRANCH_PREFIX}{name}"
    if not wt.exists():
        r = git(root, "worktree", "add", "-b", branch, str(wt), "HEAD")
        if r.returncode != 0:
            r = git(root, "worktree", "add", str(wt), branch)  # ブランチだけ残っていた
        if r.returncode != 0:
            emit({"systemMessage": f"[auto_worktree] worktree を作れませんでした（{r.stderr.strip()[:200]}）。本流のまま始まります。"})
            return
        exclude_worktrees(root)
    home = os.path.abspath(cwd) if ignored_in(root, cwd) else None
    write_json(state_path(sid), {"root": root, "worktree": str(wt), "branch": branch,
                                 "others": roots[norm(root)], "at": time.time(), "home": home})
    who = "・".join(roots[norm(root)][:3])
    if home:
        emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext":
              f"[auto_worktree] この作業フォルダの本流では別のセッション（{who}）が動いていますが、このフォルダ（{cwd}）は git の追跡外なので、"
              f"ここで作業してかまいません。git が追跡している本流のファイルは Edit/Write では止めます。シェルでも書かないでください。"
              f"追跡しているファイルを書くときは、先に EnterWorktree を path=\"{wt.as_posix()}\" で呼んでください。"}})
        return
    msg = (f"[auto_worktree] この作業フォルダの本流では、別のセッション（{who}）が既に動いています。"
           f"ぶつからないように worktree を用意しました（ブランチ {branch}）。\n"
           f"最初の一手で EnterWorktree を path=\"{wt.as_posix()}\" で呼び、その中で作業してください。"
           "入るまで本流での書き込みとシェルは止めます。本流のコミットしていない変更は worktree には入っていません。")
    emit({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg},
          "systemMessage": f"[auto_worktree] 同じフォルダで {who} が動いているので、worktree（{branch}）で始めます。"})


def gate(j):
    sid = j.get("session_id") or ""
    st = read_state(sid) if sid else None
    if not st:
        return
    try:
        os.utime(state_path(sid))   # 使っている間は時刻を新しくする（gc_state の7日で、開いたままのセッションの関門が外れない）
    except OSError:
        pass
    tool = j.get("tool_name") or ""
    cwd = j.get("cwd") or ""
    root, wt = st["root"], st["worktree"]
    in_wt = bool(cwd) and under(cwd, wt)
    why = None
    if tool in WRITE_TOOLS:
        ti = j.get("tool_input") or {}
        fp = ti.get("file_path") or ti.get("notebook_path") or ""
        if fp and ignored_in(root, os.path.join(cwd, fp)):
            return  # 追跡外: worktree には無く、本流にしか書けない
    elif tool in SHELL_TOOLS and st.get("home") and cwd and under(cwd, st["home"]):
        return  # 追跡外のフォルダで始まったセッション（シェルの書く先までは見ない）
    if not in_wt and (tool in WRITE_TOOLS or tool in SHELL_TOOLS):
        why = (f"[auto_worktree] このセッションはまだ worktree に入っていません。先に EnterWorktree を path=\"{Path(wt).as_posix()}\" で呼んでください。"
               "同じフォルダの本流では別のセッションが動いています。")
    elif in_wt and tool in WRITE_TOOLS:
        fp = (j.get("tool_input") or {}).get("file_path") or (j.get("tool_input") or {}).get("notebook_path") or ""
        if fp and under(fp, root) and not under(fp, Path(root) / ".claude" / "worktrees"):
            rel = os.path.relpath(norm(fp), norm(root))
            why = (f"[auto_worktree] 本流のファイルには書かず、worktree の中の同じパスへ書いてください: "
                   f"{(Path(wt) / rel).as_posix()}（Edit なら先に Read）")
    if why:
        emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                     "permissionDecisionReason": why}})


def status(_j):
    roots = occupied_roots()
    print(json.dumps({"occupied_main_checkouts": roots, "state_dir": str(STATE)}, ensure_ascii=False, indent=1))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode in ("--help", "-h", ""):
        print(__doc__)
        print("usage: auto_worktree.py start|gate|status   (start/gate read the hook JSON on stdin)")
        return
    if (Path(HARNESS_HOME) / "auto_worktree.off").exists():
        return
    if mode == "status":
        status({})
        return
    try:
        j = json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}")
    except Exception:
        j = {}
    try:
        {"start": start, "gate": gate}[mode](j)
    except KeyError:
        print(f"auto_worktree: unknown mode {mode!r}", file=sys.stderr)
    except Exception as e:  # フックの失敗でセッションを止めない
        print(f"auto_worktree: {mode}: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
