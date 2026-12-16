# claude-harness

**AI エージェントに任せきっても事故らないための、Claude Code のフック集。**

[![tests](https://github.com/evar0801/claude-harness/actions/workflows/test.yml/badge.svg)](https://github.com/evar0801/claude-harness/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-555555.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-555555.svg)](https://www.python.org/)
[![Dependencies: none](https://img.shields.io/badge/dependencies-stdlib%20only-555555.svg)](#使い方)

子エージェントの出しすぎ・並行セッションの衝突・依頼文の言い換え・途中で止まる癖などを、文章の決まりではなく機械で止める。

[English below](#english)

> 2026年9月から12月にかけて、個人の作業場で毎日 Claude Code を動かしながら育てたフックから、汎用に使える物だけを抜き出して公開している。
> 元の作業場ではフックと道具の Python ファイルが 60 本あり、そのうち場所や個人の運用に縛られない 9 本のフックと 2 本の道具をここに置いた。

## どこで何を止めるか

```mermaid
flowchart LR
    U([人間の発言]) --> UPS[UserPromptSubmit]
    UPS -->|合図の語で許可の印| SG1[spawn_gate]
    SS[SessionStart] -->|同じ本流に先客| AW1[auto_worktree]

    UPS --> CALL{道具を呼ぶ}
    CALL --> PRE[PreToolUse]
    PRE -->|Agent / Workflow| SG2[spawn_gate<br/>数・型・使用率・文脈量]
    PRE -->|Workflow| WL[workflow_lint<br/>preflight と子の数]
    PRE -->|子の push・送信| SA[subagent_guard]
    PRE -->|start_session| BG[brief_gate<br/>逐語の照合]
    PRE -->|本流への書き込み| AW2[auto_worktree]
    PRE -->|powershell.exe| PS[ps51_gate]
    PRE -->|重い起動の4回目| TG[trial_gate]
    PRE -->|長い待ちの前| PG[plan_gate]

    CALL --> POST[PostToolUse]
    POST -->|文脈の線| SG3[spawn_gate]
    POST -->|一覧の進め忘れ| PG2[plan_gate]

    POST --> STOP[Stop]
    STOP -->|理由なしの 100% 未満| CG[completion_gate]

    classDef gate stroke:#FF6900,stroke-width:2px;
    class SG1,SG2,SG3,WL,SA,BG,AW1,AW2,PS,TG,PG,PG2,CG gate;
```

差し戻すときは、理由を Claude に返す。Claude はそれを読んで自分で直すので、人間の手は要らない。

---

## なぜ作ったか

CLAUDE.md に「子エージェントは合計6体まで」と書いても、モデルは「上限を大きく超えています」と自分で書いたうえで
調査役 26 体とレビュー役 4 体を出し、5 時間の利用枠を使い切った。文章の決まりは、守る理由が強いときほど破られる。

そこで、決まりを **道具を呼ぶ瞬間に効くフック** に置き換えた。フックは Claude Code が道具を呼ぶ前後・発言の受け取り・
ターンの終わりに走る小さな Python で、差し戻すときは理由を Claude に返し、Claude はそれを読んで自分で直す。
人間の手は要らない。

## 効果（元の作業場の記録から）

フックが残したログを数えたもの（2026-12-17 時点）。どれも記録が残っている範囲の数で、それより前の分は入っていない。

| フック | 期間 | 数 |
|---|---|---|
| `spawn_gate` | 2026-10-04 〜 2026-12-17 | 子の起動を 127 回差し戻し（うち 80 回は合図の無いセッション）、121 回通した。子を出したセッションは 58 本で、1 本の最多は 7 体。入れる前に起きた「1 本で 30 体」は、その後起きていない |
| `brief_gate` | 2026-10-15 〜 2026-12-17 | 並行セッションへの依頼文 2,893 件のうち 1,289 件を差し戻した（逐語の節が無い・モデルの指定が無い 等）。差し戻された依頼文は、Claude が書き直して出し直した |
| `completion_gate` | 2026-10-25 〜 2026-12-17 | ターンの終わり 3,544 回のうち 38 回、理由のない途中の停止を止めた |

## 入っているもの

| フック | 止める事故 | 止め方 | きっかけ（イベント） |
|---|---|---|---|
| `spawn_gate.py` | 子エージェント・Workflow の出しすぎで利用枠を使い切る | 既定は子0体。人間の発言に合図の語があるときだけ許可の印を付け、合計・同時数・型・親の文脈量（と、取れれば5時間枠の使用率）を見て、超えたら差し戻す | UserPromptSubmit / PreToolUse / PostToolUse / SubagentStart / SubagentStop |
| `workflow_lint.py` | Workflow の台本が子を大量に並べ、払った分が途中で消える | 台本に1行の preflight（使用率・子の数・読み取り専用の段・途中結果の置き場）を書かせ、子の数を静的に数えて、親の effort ごとの上限を超えたら起動前に止める。回数を数えられない繰り返しの中の子も止める | PreToolUse(Workflow) |
| `subagent_guard.py` | 子が push・公開・外への送信をしてしまう | 子（agent_id あり）の git push・gh の書き込み・パッケージやイメージの公開・webhook／メールへの送信・送る類の MCP 道具（GitHub の push や PR、Slack の投稿 等）・守りたいパスへの書き込みを止める | PreToolUse |
| `brief_gate.py` ＋ `tools/brief_check.py` | 並行セッションへの依頼文を書き直すたびに、人間の元の要求から離れていく | 依頼文の先頭に人間の発言の逐語の節が無ければ差し戻す。逐語が会話の記録の人間の発言に無いときは、知らせて通す（言い換えを Claude に気づかせる）。1ターンに起動できるセッション数と、モデルの指定も見る | PreToolUse(start_session) |
| `completion_gate.py` | 「進捗 65%」と書いて、理由もなく途中で止まる | 最後の報告の進捗が100%未満で「止める理由:」の行が無ければ、ターンを終わらせない（1ターン2回まで） | Stop |
| `plan_gate.py` | タスク一覧が1段目のまま動かず、人間が「止まっている」と思って取り消す | 一覧を触らずに10回道具を呼ぶと知らせ、長い待ちの前には1回差し戻して一覧を今の段に合わせさせる | PreToolUse / PostToolUse / UserPromptSubmit |
| `trial_gate.py` | 起動に数分かかる試験を、1つずつ直しては起動し直して迷走する | 重い起動が3回続けて通らなかったら4回目を止め、「分かったこと／残る仮説／次の1回」の控えを書かせる | PreToolUse / PostToolUse / UserPromptSubmit |
| `auto_worktree.py` | 同じフォルダで並行セッションが同じ作業ツリーを書き、互いの書きかけを混ぜる | 起動時に同じリポジトリの本流で別のセッションが生きていたら worktree を作り、入るまで本流への書き込みとシェルを止める（worktree に写らない ignore 済み・未追跡のファイルは本流で書ける） | SessionStart / PreToolUse |
| `ps51_gate.py` | Windows PowerShell 5.1 が BOM の無い UTF-8 のスクリプトを化かして黙って落ちる | `powershell.exe` の起動を止めて `pwsh` に書き換えさせる | PreToolUse(Bash/PowerShell) |

| 道具 | 何をするか |
|---|---|
| `tools/ctx_now.py` | 会話の記録の usage から、今のセッションの文脈の大きさを測る（`spawn_gate` の線もここ） |
| `tools/brief_check.py` | 依頼文が型どおりかを確かめる（`brief_gate` が呼ぶ。単体でも動く。0=通る・1=差し戻し・3=確かめられない） |

各フックの設計の根拠（何が起きて、どう直したか）は、ファイルの先頭の説明に書いてある。`python hooks/<名前>.py --help` で読める。

どのフックも、壊れたときに作業を止めない作り（fail-open）にしてある（例外は記録して素通り）。
ただし `spawn_gate` と `workflow_lint` は、数えられないまま通すと縛りが黙って外れるので、例外のときは差し戻す。

## 止めたときの出力の例

`tests/smoke_test.py` と同じ偽の入力でフックを動かしたときの、実際の出力。

合図の無いセッションで子エージェントを出そうとしたとき（`spawn_gate`・exit 2 で stderr を Claude に返す）:

```text
[spawn_gate] 差し戻しました: 既定は子0体（親だけで進める）です。子を出せるのは、ユーザーが合図を言ったセッション
（「エージェントチームで」「use subagents」等。語は spawn_gate.json の team_signals）か、子を使う手順のスキルが
呼ばれたときだけです。この作業は自分で進めてください。広い調査は Grep・範囲指定の Read で自分で読み、文脈が
重くなったらタスクの区切りで引き継ぎを書いて締めます。ユーザーに合図を求めないでください。
```

「進捗: 約65%」と書いて止まろうとしたとき（`completion_gate`・Stop フックの block）:

```json
{"decision": "block", "reason": "[completion] 最後の報告の進捗が 65% で、止める理由が書かれていません。残りが Claude にできる仕事なら、次回へ回さず、このターンで続けて実行し、終えたら進捗の行を書き直してください。止めてよいときは、報告に「止める理由: 〜」の1行を書いてください（…）。"}
```

## 使い方

1. このリポジトリを好きな場所に置く（以下 `<HARNESS_DIR>`）。Python 3.9 以上。外部ライブラリは使わない。
2. `examples/settings.example.json` の `<HARNESS_DIR>` を実際のパスに置き換え、`~/.claude/settings.json` の `hooks` に写す。
   全部入れる必要はない。要るフックの行だけ写せばよい。
   **macOS・Linux では、例の `python` を `python3` に置き換える**（`python` が無いと、フックは起動に失敗して黙って素通りになる）。
3. 状態とログは `~/.claude/harness/` に書かれる（環境変数 `CLAUDE_HARNESS_HOME` で変えられる）。
4. 数字と合図の語を変えたいときは、`examples/` の `spawn_gate.json`・`trial_gate.json`・`subagent_guard.json` を
   `~/.claude/harness/` に写して書き換える。`spawn_gate.json` が読めない・型が違うときは、既定値で動きつつ Claude に知らせる。
5. 動作確認: `python tests/smoke_test.py`（一時フォルダだけを使い、終わったら消す。91 項目。止める場合と通す場合の両方を見る）。

### Claude Code デスクトップアプリと CLI の違い

一部のフックは、デスクトップアプリだけが出す道具を見ている。

| フック | 見ている道具 | CLI では |
|---|---|---|
| `brief_gate` | `mcp__ccd_session__start_session` | その道具が無いので、何もせずに通る |
| `plan_gate` | `mcp__ccd_turn__update_plan` | 一覧が出ないので、知らせも差し戻しも起きない |
| `spawn_gate` の使用率 | 名前が `get_usage` で終わる道具 | 控えが取れないので使用率は見ない（合計・同時数・型・文脈量は効く）。`spawn_gate.json` の `"require_usage": true` で、控えの無い子を止める動きに変えられる |

### エージェントの型

`spawn_gate` が合図の後に出してよい型（`team_types`）の既定は、Claude Code に組み込みの `general-purpose`・`Explore`・`Plan`。
自作のエージェント（`~/.claude/agents/`）を使うなら、`spawn_gate.json` の `team_types` に名前を足す（`examples/spawn_gate.json`）。

### 環境変数

| 変数 | 既定 | 何を変えるか |
|---|---|---|
| `CLAUDE_HARNESS_HOME` | `~/.claude/harness` | 状態・ログ・設定ファイルの置き場 |
| `SPAWN_GATE_CONF` | `<CLAUDE_HARNESS_HOME>/spawn_gate.json` | spawn_gate の設定ファイルの場所 |
| `BRIEF_ATTEST_DIR` | `<CLAUDE_HARNESS_HOME>/verbatim` | brief_gate が照合を通した逐語の控えの置き場 |
| `AUTO_WORKTREE_BRANCH_PREFIX` | `claude/` | auto_worktree が作るブランチ名の頭 |
| `TRIAL_GATE_RELAY_MARK` | `[ask-parent]` | 依頼文にこの印がある並行セッションは、trial_gate の見直しを親セッションに回す |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude Code 自体の設定の場所（auto_worktree が `sessions/`、ctx_now が `projects/` を読む） |

### 外し方

- 一時的に止める: `~/.claude/harness/` に `plan_gate.off`・`trial_gate.off`・`auto_worktree.off` を置く（この3本だけ）。ほかは settings から外す。
- 完全に外す: `~/.claude/settings.json` の `hooks` から該当の行を消し、`~/.claude/harness/` を消す。
- auto_worktree が作った worktree は `git worktree list` で見て、要らなければ `git worktree remove <パス>` で消す
  （本流の `.git/info/exclude` に足した `/.claude/worktrees/` の行も、要らなければ消す）。

## 既知の制約

- **事故を防ぐための関所で、悪意のある回避を防ぐ守りではない。** 判定は正規表現と名前の語で、変数に入れた宛先への送信、
  シェルの別名やスクリプトの中からの push、`trial_gate.py reset` を Claude 自身が回すこと、などは見えない。
- `workflow_lint` は台本を静的に数える。回数を数えられない繰り返し（上限が変数の for・while・中身の分からない配列の map）の
  中の子は止めるので、上限を数字で書くか、配列を台本か Workflow の args に入れる。名前つきの保存済み Workflow は中を見ない。
- `brief_gate` の逐語の照合は、一致しなくても止めない（知らせるだけ）。起動先のセッションに子の許可を引き継ぐのは、
  照合を通った、「…」で切っていない逐語だけで、打ち消しは元の発言の文で見る。
- 会話の記録（transcript の jsonl）の形、`~/.claude/sessions/*.json`、デスクトップアプリの道具の名前など、
  Claude Code が安定を約束していない内部の形に頼っている。版が上がって形が変わると、関係するフックは素通りになる。
- 差し戻しの文は日本語。判定の語（合図・打ち消し）は設定で変えられる。

## 確かめた環境

- Windows 11 ／ Python 3.12 ／ Claude Code 2.1.332（デスクトップアプリ）で毎日使っている。
- `tests/smoke_test.py` は GitHub Actions で Windows・macOS・Linux と Python 3.9・3.12 で回している（上のバッジ）。

## 設計の考え方

- **文章の決まりを、道具の呼び出しで止める。** 破られた決まりから順にフックにした。
- **差し戻しの文は Claude に向けて書く。** 何が足りないか・どう直せば通るかを書き、人間に合図を求めさせない。
- **人間の発言だけを信じる。** `UserPromptSubmit` は子の報告や別セッションの知らせでも届く。それで許可を付けると、
  子の報告の文面で上限が書き換わる（実際に起きた）。`harness_common.kind_of` で見分ける。
- **止まれない輪を作らない。** Stop フックの差し戻しは1ターンの回数に上限を置く。
- **状態の読み書きは鍵の中で。** 同時に出した子のイベントは別のプロセスで同時に走り、鍵なしでは更新が落ちた。
- **試験は止める側と通す側の両方を見る。** 止める側だけでは、止めすぎて使えない不具合が見えない。

## brownie とのつながり

[brownie](https://github.com/evar0801/brownie) は、不在の間に溜めた作業を1件ずつ使い捨ての `claude -p` セッションで進める
無人実行の司令塔（Python）。brownie が「誰も見ていない間に、何を・どの順で回すか」を受け持ち、このリポジトリのフックは
「回っている1本1本のセッションの中で、事故を起こさせない」側を受け持つ。brownie が起動するセッションも Claude Code なので、
同じ settings に登録すれば、これらのフックがそのまま効く。

## 貢献・変更履歴・ライセンス

- 不具合の報告と提案は Issue へ（`CONTRIBUTING.md`）。変更の履歴は `CHANGELOG.md`。
- MIT。`LICENSE` を参照。

---

<a id="english"></a>
## English

**Claude Code hooks that let you hand work to an AI agent without things going wrong.**
They stop runaway sub-agent spawning, parallel sessions clobbering each other, briefs drifting from what the user said,
and stopping halfway — mechanically, at tool-call time, instead of relying on written rules.

> Grown between September and December 2026 in a personal workspace where Claude Code runs every day. Of the 60 Python
> hook/tool files there, the 9 hooks and 2 tools that are not tied to that workspace are published here. Messages to
> Claude are in Japanese; the logic is language-neutral and the signal words are configurable.

### Why

Writing "at most 6 sub-agents in total" in CLAUDE.md did not hold: the model wrote "this is well over the limit" and then
spawned 26 researchers and 4 reviewers, burning the whole 5-hour usage window. Written rules break exactly when the
pressure to break them is high. These hooks enforce the rules at the moment a tool is called and hand the reason back to
Claude, which then corrects itself — no human in the loop.

### Effect (from the original workspace's logs, as of 2026-12-17)

| Hook | Period | Count |
|---|---|---|
| `spawn_gate` | 2026-10-04 – 2026-12-17 | Denied 127 sub-agent launches (80 in sessions with no signal) and allowed 121. 58 sessions spawned sub-agents, at most 7 in one session. The "30 in one session" incident has not recurred |
| `brief_gate` | 2026-10-15 – 2026-12-17 | Sent back 1,289 of 2,893 briefs for parallel sessions; Claude rewrote and resent them |
| `completion_gate` | 2026-10-25 – 2026-12-17 | Blocked 38 of 3,544 turn ends that stopped halfway without a reason |

### What's inside

| Hook | Accident it prevents | How it stops it mechanically |
|---|---|---|
| `spawn_gate.py` | Spawning too many sub-agents / Workflows and exhausting the usage window | Zero sub-agents by default. A permit is set only when a *human* message contains a signal word; total, concurrency, agent type, the parent's context size (and 5-hour usage when available) are checked and the call is denied when over |
| `workflow_lint.py` | A Workflow script fans out many children and the spend is lost mid-run | Requires a one-line preflight, statically counts `agent()` calls (including literal arrays and arrays passed in `args`), denies children inside loops whose count cannot be known, and caps them by the parent's effort level |
| `subagent_guard.py` | A sub-agent pushes, publishes, or sends something outward | Denies, for sub-agents only, `git push` (any spelling of git), `gh` writes, package/image publishing, webhook/mail sends, "send/push/merge"-type MCP tools (GitHub push and PRs, Slack posts, …), and writes to protected paths |
| `brief_gate.py` + `tools/brief_check.py` | Each rewrite of a brief for a parallel session drifts from the user's original request | Denies a brief without a verbatim section of the user's words at the top; when the quotes are not found in the transcript it passes with a notice; also caps sessions started per turn and checks the model choice |
| `completion_gate.py` | Stopping at "Progress: 65%" with no reason | Blocks the end of the turn when the last report says < 100% and has no "Stop reason:" line (at most twice per turn) |
| `plan_gate.py` | The task list stays on step 1, so the user thinks the session is stuck and cancels it | Nudges after 10 tool calls without touching the list; denies once before a long wait so the list is brought up to date |
| `trial_gate.py` | Re-launching a multi-minute test after each small fix and wandering for hours | After 3 failed heavy launches, blocks the 4th until a note with "what we learned / remaining hypotheses / what the next run checks" is written |
| `auto_worktree.py` | Two sessions writing the same working tree and mixing each other's half-done edits | On start, if another live Claude session is on the same repo's main checkout, creates a worktree and blocks writes and shell in the main checkout until the session enters it (ignored and existing untracked files, which a worktree does not have, stay writable) |
| `ps51_gate.py` | Windows PowerShell 5.1 mis-decoding BOM-less UTF-8 scripts and failing silently | Denies launching `powershell.exe` (also via `cmd /c` or `Start-Process`) and asks for `pwsh` |

`tools/ctx_now.py` measures the current context size from the transcript's usage records. `tools/brief_check.py` checks a
brief on its own (exit 0 = ok, 1 = would be sent back, 3 = could not check). Each hook's design notes are in its module
docstring: `python hooks/<name>.py --help`.

Every hook fails open (errors are logged and the call proceeds), except `spawn_gate` and `workflow_lint`, which deny on an
internal error because passing uncounted would silently remove the limit.

### Example output

When a sub-agent is requested in a session with no signal (`spawn_gate`, exit 2, stderr goes back to Claude):

```text
[spawn_gate] 差し戻しました: 既定は子0体（親だけで進める）です。子を出せるのは、ユーザーが合図を言ったセッション…
```
(= "Sent back: the default is zero sub-agents. Only a session where the user said a signal word may spawn them …")

### Setup

1. Put this repository anywhere (`<HARNESS_DIR>`). Python 3.9+, standard library only.
2. Replace `<HARNESS_DIR>` in `examples/settings.example.json` and copy the hooks you want into `~/.claude/settings.json`.
   **On macOS/Linux, replace `python` with `python3`** — otherwise the hooks fail to start and silently pass.
3. State and logs go to `~/.claude/harness/` (override with `CLAUDE_HARNESS_HOME`).
4. To tune limits and signal words, copy `examples/*.json` into `~/.claude/harness/` and edit them. If `spawn_gate.json`
   cannot be read, the defaults are used and Claude is told so.
5. Check: `python tests/smoke_test.py` (temp directory only, removed afterwards; 91 checks covering both deny and allow).

**Desktop app vs CLI.** `brief_gate` (`mcp__ccd_session__start_session`), `plan_gate` (`mcp__ccd_turn__update_plan`) and the
usage capture in `spawn_gate` (a tool ending in `get_usage`) watch tools that only the desktop app exposes. In the CLI the
first two do nothing, and `spawn_gate` skips the usage check (total, concurrency, type and context limits still apply);
set `"require_usage": true` in `spawn_gate.json` to deny sub-agents when no usage record exists.

**Agent types.** The default `team_types` are the built-in `general-purpose`, `Explore` and `Plan`. Add your own agents
(`~/.claude/agents/`) to `team_types` in `spawn_gate.json`.

| Environment variable | Default | What it changes |
|---|---|---|
| `CLAUDE_HARNESS_HOME` | `~/.claude/harness` | Where state, logs and config files live |
| `SPAWN_GATE_CONF` | `<CLAUDE_HARNESS_HOME>/spawn_gate.json` | spawn_gate's config file |
| `BRIEF_ATTEST_DIR` | `<CLAUDE_HARNESS_HOME>/verbatim` | Where brief_gate keeps the quotes it verified |
| `AUTO_WORKTREE_BRANCH_PREFIX` | `claude/` | Prefix of the branches auto_worktree creates |
| `TRIAL_GATE_RELAY_MARK` | `[ask-parent]` | A parallel session whose brief carries this mark relays trial_gate's review to its parent |
| `CLAUDE_CONFIG_DIR` | `~/.claude` | Claude Code's own config dir (auto_worktree reads `sessions/`, ctx_now reads `projects/`) |

**Turning it off.** Put `plan_gate.off`, `trial_gate.off` or `auto_worktree.off` in `~/.claude/harness/` to pause those three;
remove the others from settings. To uninstall, delete the entries from `~/.claude/settings.json` and remove
`~/.claude/harness/`. List worktrees auto_worktree created with `git worktree list` and remove the ones you don't need.

### Known limitations

- These are guards against *accidents*, not a security boundary against a determined agent: sends to a destination held in
  a variable, pushes from inside a script or a shell alias, or Claude running `trial_gate.py reset` itself are not seen.
- `workflow_lint` counts statically; children inside loops whose count cannot be known are denied. Named, saved Workflows
  are not inspected.
- `brief_gate` does not deny when quotes don't match (it notifies). Only verified quotes not cut with "…" can carry a
  sub-agent permit to the started session, and negation is judged on the original sentence.
- The hooks rely on internal formats Claude Code does not promise to keep (transcript jsonl, `~/.claude/sessions/*.json`,
  desktop-app tool names). If those change, the affected hooks pass through.

### Tested on

Daily use on Windows 11 / Python 3.12 / Claude Code 2.1.332 (desktop app). The smoke tests run in GitHub Actions on Windows,
macOS and Linux with Python 3.9 and 3.12.

### Related

[brownie](https://github.com/evar0801/brownie) is an unattended runner that feeds queued work, one ticket at a time, to
throwaway `claude -p` sessions while you are away. brownie decides *what runs and in what order*; these hooks keep
*each running session* from causing accidents.

### Contributing, changelog, license

Issues and suggestions are welcome (`CONTRIBUTING.md`). Changes are in `CHANGELOG.md`. MIT — see `LICENSE`.
