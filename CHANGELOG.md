# Changelog

## 0.1.0 — 2026-12-17

最初の公開。9 本のフックと 2 本の道具。

公開前の見直し（漏れ・壊れ・欠けの3観点）で直したもの:

- Windows の既定のコードページ（cp1252 など）で、日本語の理由を書けずにフックが黙って素通りしていたのを直した（標準出力を UTF-8 に固定）。
- `spawn_gate`: CLI では使用率の道具が無く子を永久に出せなかったのを直した（`require_usage`、既定 false）。既定で出せる型を組み込みの
  `general-purpose`・`Explore`・`Plan` にした。打ち消しの判定を句の単位にした。設定の書き損じを知らせ、数の文字列を数に直す。
  始まらなかった子の印を `pre_ttl_sec` で消す。依頼文から許可を引き継ぐのは、切り貼りしていない逐語だけにした。
- `subagent_guard`: `git --git-dir … push`・`git.exe`・フルパスの git、`gh workflow run` 等、`docker push` 等、GitHub／Slack／Notion の
  MCP 道具の push・PR・投稿を止めるようにした。
- `workflow_lint`: 回数を数えられない繰り返しの中の子を止め、Workflow の args の配列の長さで数えるようにした。時差つきの `at=` で例外になるのを直した。
- `ps51_gate`: `--grep=…` の値やヒアドキュメントの本文を起動と見ていたのを直し、`cmd /c` 経由の起動を止めるようにした。
- `auto_worktree`: ignore 済み・未追跡の既存ファイルを本流で書けるようにした。Claude ではないプロセスを先客と見なさない。
  作った worktree を `.git/info/exclude` に足す。使っている間は状態が7日で消えない。
- `plan_gate`: 子の道具の呼び出しを親の一覧の数に足していたのを直した。
- `trial_gate`: 案内のコマンドを絶対パスにした。
- `completion_gate`: 「進捗 65% で止まっていた」のような回想の行を今の進捗と見ないようにした。
- `ctx_now`: `CLAUDE_CONFIG_DIR` を見るようにした。`brief_check`: 確かめられないときは 3 で終わる。
- 試験を 41 項目から 91 項目にした（通す場合と、上の壊れ方の再現）。GitHub Actions で Windows・macOS・Linux と Python 3.9・3.12 で回す。
