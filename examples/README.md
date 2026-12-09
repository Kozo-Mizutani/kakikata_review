# Kakikata Review のファイルの例

設定ファイル、プロファイル、表記ルール、ルーブリックの例です。コピーして、使う目的に合わせて書き換えてください。

| ファイル | 内容 | 使い方 | 解説 |
|---|---|---|---|
| `kakikata_review.example.yaml` | 設定ファイルのひな形 | 実行するフォルダに `kakikata_review.yaml` としてコピーする | [設定ファイルの解説](../docs/manual/configuration.md) |
| `profiles/report_exp.yaml` | プロファイル：実験レポート向け | 実行するフォルダの `profiles/` にコピーし、`--profile report_exp` で指定する | [プロファイルの解説](../docs/manual/profile.md) 例 1 |
| `profiles/refs_only.yaml` | プロファイル：参考文献の確認だけ | 実行するフォルダの `profiles/` にコピーし、`--profile refs_only` で指定する | [プロファイルの解説](../docs/manual/profile.md) 例 2 |
| `style_rules/lab_rules.yaml` | 表記ルール：研究室の表記ルール | 実行するフォルダの `style_rules/` にコピーし、`--style-rules lab_rules` で指定する | [表記ルールの解説](../docs/manual/style-rules.md) 例 2 |
| `rubrics/report.yaml` | ルーブリック：論述レポート（YAML） | `--rubric <ファイルのパス>` で指定する | [ルーブリックの解説](../docs/manual/rubric.md) 例 1 |
| `rubrics/report.csv` | ルーブリック：論述レポート（CSV） | `--rubric <ファイルのパス>` で指定する | [ルーブリックの解説](../docs/manual/rubric.md) 例 2 |

組み込みのプロファイル（`default`、`proofread`）と表記ルール（`example`）は、パッケージの中（`src/kakikata_review/profiles/`、`src/kakikata_review/style_rules/`）にあります。コピーせずに名前で指定できます。独自のものを作るときのひな形にもなります。
