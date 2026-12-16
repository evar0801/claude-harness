# Contributing

不具合の報告・提案は Issue へどうぞ。日本語でも英語でも構いません。 / Issues and suggestions are welcome, in Japanese or English.

- 報告には、どのフックか・Claude Code の版・OS・フックに渡った入力（分かれば）・期待した動きと実際の動きを書いてください。
- Pull Request は、`python tests/smoke_test.py` が通ること、直した壊れ方を再現する試験を1つ足すことをお願いします。
  止める場合だけでなく、通す場合も試験に入れてください（止めすぎは使えなくなる不具合です）。
- 外部ライブラリは使いません（標準ライブラリだけ・Python 3.9 以上）。
