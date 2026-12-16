"""smoke_test — 各フックを、偽の会話記録と偽のフック入力で1回ずつ起動し、期待どおり通す／止めるかを確かめる。

状態は一時フォルダ（CLAUDE_HARNESS_HOME）に書くので、本物の設定や状態には触らない。
  python tests/smoke_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

# Windows の既定の出力（cp1252 等）でも、この台本の日本語の結果行を書けるようにする
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(ROOT, "hooks")
TOOLS = os.path.join(ROOT, "tools")
TMP = tempfile.mkdtemp(prefix="claude-harness-test-")
# 文字コードはわざと英語版の Windows と同じ cp1252 にする（フックが自分で UTF-8 に直せているかを確かめるため）
ENV = dict(os.environ, CLAUDE_HARNESS_HOME=os.path.join(TMP, "state"), PYTHONIOENCODING="cp1252")
ENV.pop("PYTHONUTF8", None)
SH = "Power" + "Shell"
RESULTS = []


def transcript(lines):
    p = os.path.join(TMP, f"t{len(RESULTS)}.jsonl")
    with open(p, "w", encoding="utf-8") as f:
        for d in lines:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    return p


def user(text):
    return {"type": "user", "message": {"role": "user", "content": text}, "uuid": text[:8]}


def assistant(text, ctx=130_000):
    return {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": text}],
                                             "usage": {"input_tokens": ctx, "cache_creation_input_tokens": 0,
                                                       "cache_read_input_tokens": 0}}}


def run(name, script, payload, args=(), expect_block=False, env=None, expect_text=None):
    p = subprocess.run([sys.executable, os.path.join(HOOKS, script), *args], input=json.dumps(payload).encode("utf-8"),
                       capture_output=True, env=dict(ENV, **(env or {})), timeout=60)
    out = p.stdout.decode("utf-8", "replace")
    err = p.stderr.decode("utf-8", "replace")
    blocked = p.returncode == 2 or '"deny"' in out or '"block"' in out
    ok = blocked == expect_block and p.returncode in (0, 2) and (not expect_text or expect_text in out + err)
    RESULTS.append((ok, name, p.returncode, (err or out)[:160].replace("\n", " ")))


def cli(name, path, args, expect_rc=0, env=None):
    p = subprocess.run([sys.executable, path, *args], capture_output=True, env=dict(ENV, **(env or {})), timeout=60)
    RESULTS.append((p.returncode == expect_rc, name, p.returncode, p.stdout.decode("utf-8", "replace")[:100].replace("\n", " ")))


def conf_file(name, text):
    p = os.path.join(TMP, name)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)
    return p


def git_repo(path):
    os.makedirs(os.path.join(path, "ign"), exist_ok=True)
    g = ["git", "-C", path]
    subprocess.run(g + ["init", "-q"], check=True)
    with open(os.path.join(path, ".gitignore"), "w") as f:
        f.write("ign/\n")
    for name in ("tracked.txt", "scratch.md"):
        with open(os.path.join(path, name), "w") as f:
            f.write("x\n")
    subprocess.run(g + ["add", ".gitignore", "tracked.txt"], check=True)
    subprocess.run(g + ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init"], check=True)


def more_cases():
    """通す側の試験と、公開前の敵対性評価（2026-12）で見つかった壊れ方の再現。"""
    say = lambda s, text: run(f"spawn_gate: 発言「{text[:24]}」", "spawn_gate.py",
                              {"hook_event_name": "UserPromptSubmit", "session_id": s, "prompt": text})
    agent = lambda s, t="general-purpose", tp=None: {"hook_event_name": "PreToolUse", "tool_name": "Agent", "session_id": s,
                                                     "transcript_path": tp or "", "tool_use_id": f"tu-{s}-{time.time()}",
                                                     "tool_input": {"subagent_type": t, "prompt": "x"}}
    # spawn_gate: 合図の後は組み込みの型を通す（CLI のように使用率の道具が無くても）
    say("sg-pass", "エージェントチームで進めて")
    run("spawn_gate: 合図の後の general-purpose は通す", "spawn_gate.py", agent("sg-pass"))
    run("spawn_gate: 合図の後でも出せる型に無い型は止める", "spawn_gate.py", agent("sg-pass", "my-custom-type"), expect_block=True)
    strict = conf_file("strict.json", '{"require_usage": true}')
    run("spawn_gate: require_usage なら控えの無い子は止める", "spawn_gate.py", agent("sg-pass"),
        env={"SPAWN_GATE_CONF": strict}, expect_block=True)
    # 打ち消しは合図を含む句で見る
    say("sg-neg1", "エージェントチームでやるのはやめて、1人で丁寧に。")
    run("spawn_gate: 「…はやめて」は合図にしない", "spawn_gate.py", agent("sg-neg1"), expect_block=True)
    say("sg-neg2", "抜け漏れしないように、エージェントチームで調べて")
    run("spawn_gate: 別の句の「しない」では打ち消さない", "spawn_gate.py", agent("sg-neg2"))
    say("sg-neg3", "use subagents, and don't stop until everything is done")
    run("spawn_gate: 別の句の don't では打ち消さない", "spawn_gate.py", agent("sg-neg3"))
    # 設定の書き損じは知らせる・数の文字列は数に直す
    broken = conf_file("broken.json", '{"max_concurrent": 3,}')
    run("spawn_gate: 読めない設定は知らせて既定値で動く", "spawn_gate.py", agent("sg-pass"),
        env={"SPAWN_GATE_CONF": broken}, expect_text="既定値")
    strnum = conf_file("strnum.json", '{"max_total_per_session": "8"}')
    run("spawn_gate: 数を文字列で書いても読める", "spawn_gate.py", agent("sg-pass"), env={"SPAWN_GATE_CONF": strnum})
    # 関門を通ったのに始まらなかった子の印は、pre_ttl_sec で消える
    say("sg-pre", "use subagents")
    for i in range(3):
        run(f"spawn_gate: 始まらない子 {i + 1}", "spawn_gate.py", agent("sg-pre"))
    run("spawn_gate: 走っている数が上限なら止める", "spawn_gate.py", agent("sg-pre"), expect_block=True)
    stp = os.path.join(ENV["CLAUDE_HARNESS_HOME"], "spawn_gate", "sg-pre.json")
    with open(stp, encoding="utf-8") as f:
        st = json.load(f)
    for v in st["running"].values():
        v["ts"] -= 600
    with open(stp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    run("spawn_gate: 始まらなかった子の印は消えて通す", "spawn_gate.py", agent("sg-pre"))

    # brief_gate → 起動先の spawn_gate: 切り取り・つなぎの逐語では許可を引き継がない
    ptp = transcript([user("エージェントチームでやるのはやめて、1人で丁寧に。"),
                      user("ロボットは3体ある。子を見てから決めたい。許可は私が出す。"),
                      user("この表をエージェントチームで調べて。"), assistant("はい")])

    def handoff(name, quote, want_permit):
        b = (f"題\nユーザーの言葉（逐語）:\n「{quote}」\n\nClaude が足したこと（逐語と食い違えば逐語が勝つ）:\n- なし\n\n"
             "完了の判定:\n- x\n\n書いてよいファイル: a\n")
        run(f"brief_gate: {name}の依頼文を通す", "brief_gate.py",
            {"tool_name": "mcp__ccd_session__start_session", "session_id": "parent-" + name, "transcript_path": ptp,
             "tool_input": {"initiation": "user_asked", "model": "claude-opus-5-5", "prompt": b}})
        ctp = transcript([user("Task (from the session parent)\n" + b)])
        run(f"spawn_gate: {name}の逐語で起動先に子を" + ("通す" if want_permit else "通さない"), "spawn_gate.py",
            agent("child-" + name, tp=ctp), expect_block=not want_permit)
    handoff("切り取り", "エージェントチームで", False)
    handoff("つなぎ", "子を…3体…許可", False)
    handoff("そのまま", "この表をエージェントチームで調べて", True)

    # subagent_guard: MCP 経由の push・PR・送信と、git の呼び方の違い
    for tool, block in (("mcp__github__push_files", True), ("mcp__github__create_pull_request", True),
                        ("mcp__slack__chat_postMessage", True), ("mcp__github__get_file_contents", False),
                        ("mcp__github__list_pull_requests", False)):
        run(f"subagent_guard: 子の {tool.split('__')[-1]} は" + ("止める" if block else "通す"), "subagent_guard.py",
            {"tool_name": tool, "agent_id": "a1", "tool_input": {}}, expect_block=block)
    for cmd, block in (("git --git-dir .git push", True), ("git.exe push origin main", True), ("docker push img", True),
                       ("git log --oneline", False), ("docker pull img", False)):
        run(f"subagent_guard: 子の「{cmd}」は" + ("止める" if block else "通す"), "subagent_guard.py",
            {"tool_name": "Bash", "agent_id": "a1", "tool_input": {"command": cmd}}, expect_block=block)

    # ps51_gate: 値や本文の中の名前は起動ではない／cmd /c 経由は起動
    p = "power" + "shell"
    for cmd, block in (("git log --grep=" + p, False), ("cat <<'EOF' > a.md\nx; " + p + " y\nEOF", False),
                       ("cmd /c " + p + " -File x.ps1", True)):
        run(f"ps51_gate: 「{cmd[:20].replace(chr(10), ' ')}」は" + ("止める" if block else "通す"), "ps51_gate.py",
            {"tool_name": "Bash", "tool_input": {"command": cmd}}, expect_block=block)

    # workflow_lint: 数えられる台本は通し、回数の決まらない繰り返しは止める
    at = time.strftime("%Y-%m-%dT%H:%M")
    head = f"// preflight: at={at} 5h=10% week=10% agents=3 readonly=none ckpt=none shared=none\nconst MAX_PARALLEL = 2\n"
    wf = lambda script, args=None: {"tool_name": "Workflow", "session_id": "wf", "transcript_path": "",
                                    "tool_input": dict({"script": script}, **({"args": args} if args else {}))}
    run("workflow_lint: 数えられる台本は通す", "workflow_lint.py",
        wf(head + "const T = ['a','b','c']\nawait pipeline(T, t => agent(t), {concurrency: MAX_PARALLEL})"))
    run("workflow_lint: args の配列で数えて通す", "workflow_lint.py",
        wf(head + "await pipeline(args.tasks, t => agent(t), {concurrency: MAX_PARALLEL})", {"tasks": [1, 2]}))
    run("workflow_lint: 上限が変数の for は止める", "workflow_lint.py",
        wf(head + "const N = 30\nfor (let i = 0; i < N; i++) agent('x', MAX_PARALLEL)"), expect_block=True)

    # plan_gate: 子の長い待ちは親の一覧を理由に止めない
    run("plan_gate: 子の長い待ちは通す", "plan_gate.py",
        {"session_id": "00000000-test-0000-0000-000000000000", "agent_id": "a1", "tool_name": "Bash",
         "tool_input": {"command": "sleep 1", "run_in_background": True}}, ["pre"])

    # completion_gate: 過去を語る行は今の進捗ではない
    tp4 = transcript([user("続けて"), assistant("- 進捗 65% で止まっていたので、残りを片付けました。")])
    run("completion_gate: 回想の「進捗 65% で止まっていた」は通す", "completion_gate.py",
        {"session_id": "cg-past", "transcript_path": tp4})

    # auto_worktree: worktree に写らないファイルは本流で書ける
    repo = os.path.join(TMP, "repo")
    git_repo(repo)
    wt = os.path.join(repo, ".claude", "worktrees", "auto-awtest00")
    sdir = os.path.join(ENV["CLAUDE_HARNESS_HOME"], "auto_worktree")
    os.makedirs(sdir, exist_ok=True)
    with open(os.path.join(sdir, "awtest00.json"), "w", encoding="utf-8") as f:
        json.dump({"root": repo, "worktree": wt, "branch": "x", "others": ["s"], "at": time.time()}, f)
    for name, block in (("ign/note.md", False), ("scratch.md", False), ("tracked.txt", True), ("new.txt", True)):
        run(f"auto_worktree: 本流の {name} への Write は" + ("止める" if block else "通す"), "auto_worktree.py",
            {"session_id": "awtest00-0000", "tool_name": "Write", "cwd": wt,
             "tool_input": {"file_path": os.path.join(repo, name)}}, ["gate"], expect_block=block)
    cfg = os.path.join(TMP, "config")
    os.makedirs(os.path.join(cfg, "sessions"), exist_ok=True)
    with open(os.path.join(cfg, "sessions", "1.json"), "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "cwd": repo, "sessionId": "other"}, f)     # 生きているが Claude ではないプロセス
    run("auto_worktree: Claude ではないプロセスは先客にしない", "auto_worktree.py",
        {"session_id": "awnew000-0000", "source": "startup", "cwd": repo}, ["start"],
        env={"CLAUDE_CONFIG_DIR": cfg}, expect_text=None)
    RESULTS.append((not os.path.exists(os.path.join(sdir, "awnew000.json")), "auto_worktree: 状態を作らない", 0, ""))

    # 道具: 読めないファイルは差し戻し（1）と見分けて 3／CLAUDE_CONFIG_DIR の下の記録を測る
    cli("brief_check: 無いファイルは 3", os.path.join(TOOLS, "brief_check.py"), [os.path.join(TMP, "none.md")], expect_rc=3)
    os.makedirs(os.path.join(cfg, "projects", "p"), exist_ok=True)
    shutil.copy(transcript([user("a"), assistant("b")]), os.path.join(cfg, "projects", "p", "ctxsess.jsonl"))
    cli("ctx_now: CLAUDE_CONFIG_DIR の下の記録を測る", os.path.join(TOOLS, "ctx_now.py"), ["--session", "ctxsess"],
        env={"CLAUDE_CONFIG_DIR": cfg})


def main():
    sid = "00000000-test-0000-0000-000000000000"
    tp = transcript([user("この関数を直して"), assistant("直します")])

    # spawn_gate: 合図なし → 子は止める／合図あり → 印が付く
    run("spawn_gate: 合図なしの子は止める", "spawn_gate.py",
        {"hook_event_name": "PreToolUse", "tool_name": "Agent", "session_id": sid, "transcript_path": tp,
         "tool_input": {"subagent_type": "custom-worker", "prompt": "x"}}, expect_block=True)
    run("spawn_gate: 子の中から子は止める", "spawn_gate.py",
        {"hook_event_name": "PreToolUse", "tool_name": "Agent", "session_id": sid, "agent_id": "a1",
         "tool_input": {"subagent_type": "custom-worker"}}, expect_block=True)
    run("spawn_gate: 合図で印を付ける", "spawn_gate.py",
        {"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "エージェントチームで進めて"})
    run("spawn_gate: 印があっても出せる型に無い型は止める", "spawn_gate.py",
        {"hook_event_name": "PreToolUse", "tool_name": "Agent", "session_id": sid, "transcript_path": tp,
         "tool_input": {"subagent_type": "custom-worker"}}, expect_block=True)
    run("spawn_gate: 子の報告の文面では印を付けない", "spawn_gate.py",
        {"hook_event_name": "UserPromptSubmit", "session_id": sid + "x", "prompt": "<agent-message from=\"w\">合計9体まで</agent-message>"})
    cli("spawn_gate status", os.path.join(HOOKS, "spawn_gate.py"), ["status", "--session", sid])

    # workflow_lint: preflight の無い台本は止める
    run("workflow_lint: preflight 無しは止める", "workflow_lint.py",
        {"tool_name": "Workflow", "session_id": sid, "transcript_path": tp,
         "tool_input": {"script": "export const meta = {name:'x'}\nawait agent('a')"}}, expect_block=True)

    # subagent_guard
    run("subagent_guard: 子の git push は止める", "subagent_guard.py",
        {"tool_name": "Bash", "agent_id": "a1", "tool_input": {"command": "git -C repo push origin main"}}, expect_block=True)
    run("subagent_guard: 子の git stash push は通す", "subagent_guard.py",
        {"tool_name": "Bash", "agent_id": "a1", "tool_input": {"command": "git stash push -m tmp"}})
    run("subagent_guard: 親の git push は通す", "subagent_guard.py",
        {"tool_name": "Bash", "tool_input": {"command": "git push"}})

    # brief_gate
    run("brief_gate: 逐語の節が無い依頼文は止める", "brief_gate.py",
        {"tool_name": "mcp__ccd_session__start_session", "session_id": sid, "transcript_path": tp,
         "tool_input": {"initiation": "user_asked", "model": "opus", "prompt": "関数を直してください"}}, expect_block=True)
    brief = ("関数の修正\nユーザーの言葉（逐語）:\n「この関数を直して」\n\nClaude が足したこと（逐語と食い違えば逐語が勝つ）:\n- なし\n\n"
             "完了の判定:\n- 試験が通る\n\n書いてよいファイル: src/a.py\n")
    run("brief_gate: 型どおりの依頼文は通す", "brief_gate.py",
        {"tool_name": "mcp__ccd_session__start_session", "session_id": sid, "transcript_path": tp,
         "tool_input": {"initiation": "user_asked", "model": "opus", "prompt": brief}})

    # completion_gate
    tp2 = transcript([user("全部やって"), assistant("一部やりました。\n進捗: 約60% — 残り: 2件")])
    run("completion_gate: 理由なしの60%は止める", "completion_gate.py",
        {"session_id": sid, "transcript_path": tp2}, expect_block=True)
    tp3 = transcript([user("全部やって"), assistant("進捗: 約60%\n止める理由: 本番への配備の許可待ち")])
    run("completion_gate: 理由つきは通す", "completion_gate.py", {"session_id": sid + "b", "transcript_path": tp3})

    # plan_gate: 一覧を出した後、触らずに3回呼んでから長い待ち → 1回止める
    run("plan_gate: 一覧を覚える", "plan_gate.py",
        {"session_id": sid, "tool_name": "mcp__ccd_turn__update_plan",
         "tool_input": {"items": [{"content": "a", "status": "in_progress"}, {"content": "b", "status": "pending"}]}}, ["post"])
    for i in range(3):
        run(f"plan_gate: 呼び出し {i + 1}", "plan_gate.py", {"session_id": sid, "tool_name": "Read", "tool_input": {}}, ["post"])
    run("plan_gate: 長い待ちの前に1回止める", "plan_gate.py",
        {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "sleep 1", "run_in_background": True}}, ["pre"], expect_block=True)

    # trial_gate: 重い起動を3回（窓を外すため状態を書き換え）→ 4回目を止める
    for i in range(3):
        run(f"trial_gate: 起動 {i + 1}", "trial_gate.py",
            {"session_id": sid, "transcript_path": tp, "tool_input": {"command": "python run_server.py"}})
        st = os.path.join(ENV["CLAUDE_HARNESS_HOME"], "trial_gate", sid + ".json")
        with open(st, encoding="utf-8") as f:
            d = json.load(f)
        d["last"] = 0
        with open(st, "w", encoding="utf-8") as f:
            json.dump(d, f)
    run("trial_gate: 4回目は止める", "trial_gate.py",
        {"session_id": sid, "transcript_path": tp, "tool_input": {"command": "python run_server.py"}}, expect_block=True)
    run("trial_gate: 読むだけは数えない", "trial_gate.py",
        {"session_id": sid + "c", "tool_input": {"command": "grep run_server.py notes.md"}})
    cli("trial_gate status", os.path.join(HOOKS, "trial_gate.py"), ["status", "--session", sid])

    # ps51_gate
    run("ps51_gate: powershell.exe の起動は止める", "ps51_gate.py",
        {"tool_name": "Bash", "tool_input": {"command": "power" + "shell.exe -File x.ps1"}}, expect_block=True)
    run("ps51_gate: pwsh は通す", "ps51_gate.py", {"tool_name": "Bash", "tool_input": {"command": "pwsh -File x.ps1"}})
    run("ps51_gate: プロセスの検索は通す", "ps51_gate.py",
        {"tool_name": SH, "tool_input": {"command": "Get-Process power" + "shell"}})

    # auto_worktree: 状態の無いセッションは何もしない
    run("auto_worktree: 状態なしの gate は通す", "auto_worktree.py",
        {"session_id": sid, "tool_name": "Write", "cwd": TMP, "tool_input": {"file_path": os.path.join(TMP, "a")}}, ["gate"])
    cli("auto_worktree --help", os.path.join(HOOKS, "auto_worktree.py"), ["--help"])

    more_cases()

    # 道具
    cli("ctx_now: 記録から測る（線の下＝0）", os.path.join(TOOLS, "ctx_now.py"), ["--transcript", tp], expect_rc=0)
    bf = os.path.join(TMP, "brief.md")
    with open(bf, "w", encoding="utf-8") as f:
        f.write(brief)
    cli("brief_check: 型どおりなら 0", os.path.join(TOOLS, "brief_check.py"), [bf, "--transcript", tp], expect_rc=0)
    for script in sorted(os.listdir(HOOKS)):
        if script.endswith(".py") and script != "harness_common.py":
            cli(f"{script} --help", os.path.join(HOOKS, script), ["--help"])

    width = max(len(n) for _, n, _, _ in RESULTS)
    for ok, name, rc, msg in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  rc={rc}  {'' if ok else msg}")
    bad = sum(1 for ok, *_ in RESULTS if not ok)
    print(f"\n{len(RESULTS) - bad}/{len(RESULTS)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(rc)
