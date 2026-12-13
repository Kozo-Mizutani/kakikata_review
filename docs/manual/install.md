# Kakikata Review インストールマニュアル

文書レビューツール Kakikata Review を導入し、動作を確認するまでの手順です。
使い方は [ユーザマニュアル](user.md)、運用者が行う設定・管理は [運用マニュアル](operation.md)、設定項目の詳細は [設定ファイルの解説](configuration.md)、仕組みは [システムの概要と動作原理](overview.md) を参照してください。

## 1. 動作環境

| 項目 | 条件 |
|---|---|
| OS | Windows 10/11、Linux（macOS でも動作する見込みですが未確認） |
| Python | 3.10 以上 |
| LLM | OpenAI 互換の Chat Completions API（`POST <URL>/chat/completions`）を提供するローカル LLM サーバ。例: vLLM、llama.cpp server、Ollama（OpenAI 互換モード）、LM Studio、strata など |
| LLM のコンテキスト長 | 64k トークン以上を推奨。短いモデルでも動作するかもしれませんが、分割が細かくなるため処理時間を要し、検出精度も低下する可能性があります |
| ネットワーク | LLM サーバに接続できること。参考文献の確認を行う場合は、インターネット（http/https、ポート 80/443）に接続できること |

> クラウドの LLM サービスは使用しない前提で設計しています。学生の文書と、取得した参考文献の本文は、学校や研究室などで管理するローカル LLM にのみ送ります。

## 2. インストール

### 2.1 Python の準備

- Windows: [python.org](https://www.python.org/) からインストーラを入手し、「Add python.exe to PATH」にチェックを入れてインストールします。
- Linux: ディストリビューションの Python 3.10 以上を使います（例: `sudo apt install python3 python3-venv`）。

確認:

```bash
python --version        # Linux では python3 --version
```

### 2.2 Kakikata Review の配置

Kakikata Review 一式（`pyproject.toml` があるフォルダ）を任意の場所に置きます。以下では `C:\tools\kakikata_review`（Windows）または `~/kakikata_review`（Linux）とします。

### 2.3 仮想環境の作成とインストール

Windows（PowerShell）:

```powershell
cd C:\tools\kakikata_review
python -m venv .venv
.venv\Scripts\pip install -e .
.venv\Scripts\kakikata-review --version
```

Linux:

```bash
cd ~/kakikata_review
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/kakikata-review --version
```

`kakikata-review 0.2.0` のように表示されればインストールは完了です。
以降、`kakikata-review` は仮想環境のコマンド（`.venv\Scripts\kakikata-review` / `.venv/bin/kakikata-review`）を指します。仮想環境を有効にしておくと `kakikata-review` だけで実行できます（Windows: `.venv\Scripts\Activate.ps1`、Linux: `source .venv/bin/activate`）。

> フォルダがネットワークドライブなどでシンボリックリンクを作れない場合、仮想環境の作成に失敗することがあります。その場合は仮想環境を別の場所に作ってください（例: `python3 -m venv --copies /tmp/venv`）。

## 3. 設定ファイルの作成

1. `examples/kakikata_review.example.yaml` をコピーし、Kakikata Review を実行するフォルダ（通常はワークディレクトリを置く場所）に `kakikata_review.yaml` という名前で置きます。別の場所に置く場合は、実行時に `--config <パス>` で指定します。
2. 少なくとも次の項目を設定します。

```yaml
llm:
  base_url: http://<LLM サーバのアドレス>:<ポート>/v1
  model: <モデル名>
  context_length: 256000        # 使用するモデルのコンテキスト長（トークン）
```

   - 同じモデルを動かす LLM サーバが複数ある場合は、`base_url` にコンマ区切りで並べられます（[運用マニュアル](operation.md#51-llm-サーバ) 5.1）。
   - 図・画像も評価する場合は `vision: true` を加えます（画像を扱えるモデルのみ。[ユーザマニュアル](user.md#22-図画像の評価) 2.2）。

3. LLM サーバに API キーが必要な場合は、設定ファイルに書かず、環境変数 `KAKIKATA_REVIEW_API_KEY` に設定することを推奨します。

   - Windows: `$env:KAKIKATA_REVIEW_API_KEY = "..."`（その PowerShell の間だけ有効）
   - Linux: `export KAKIKATA_REVIEW_API_KEY=...`

4. 参考文献の Web 確認を使う場合は、運用者が決めたエージェントの識別情報（`agent` 欄）を設定します。詳しくは [運用マニュアル](operation.md#2-エージェントの識別情報と説明ページ) を参照してください。未設定のままでもレビューは行えます（参考文献の Web 確認だけが行われません）。

設定ファイルの書き方と、項目ごとの意味・既定値は [設定ファイルの解説](configuration.md) にあります。よく使う項目は [ユーザマニュアル](user.md#7-設定ファイル) 7 章にまとめています。

## 4. 動作確認

### 4.1 設定と LLM 接続の確認

```bash
kakikata-review --validate
```

| 表示 | 意味 |
|---|---|
| `OK 接続成功（モデルの応答 n 秒）` | 設定と LLM への接続に問題ありません。確認のため、モデルに短い依頼を 1 回送っています。モデルがまだ読み込まれていないサーバ（Ollama など）では、ここで読み込まれるため時間がかかることがあります |
| `接続成功（… ただしモデル … は一覧にありません …）` | モデルは応答しましたが、モデル名がサーバの一覧と一致しません（サーバが別名で受け付けている可能性があります）。`llm.model` を確認してください |
| `エラー: LLM 接続: … モデル … が応答しません` | サーバにはつながりましたが、モデルが応答しません。モデル名の誤り、モデルがサーバにない、メモリ不足で読み込めないなどが考えられます |
| `エラー: llm.base_url が設定されていません` など | 設定ファイルの該当項目を確認してください |
| `エラー: LLM 接続: …` | LLM サーバのアドレス・ポート・API キーを確認してください |
| `注意: エージェントの識別情報 … が未設定のため …` | 参考文献の Web 確認は行われません（意図どおりなら問題ありません） |
| `Web 取得: 有効（User-Agent: …）` | 参考文献の Web 確認に使う識別情報です。説明ページの記載と一致しているか確認してください |

最終的な設定値（1 回に LLM へ渡す本文の文字数など、計算された値を含む）は次のコマンドで確認できます。

```bash
kakikata-review --show-config
```

### 4.2 試しに実行する

1. 空のフォルダを作り、その中に `T001` というフォルダを作って、短いテキストファイル（例: `report.txt`）を置きます。
2. 対象が検出されるか確認します（LLM は呼びません）。

   ```bash
   kakikata-review <作ったフォルダ> --dry-run
   ```

3. 実行します。

   ```bash
   kakikata-review <作ったフォルダ>
   ```

4. `<作ったフォルダ>/result/T001.md` と `summary.csv` ができていれば完了です（Word ファイルが必要なら `--format docx` を付けて実行します）。

## 5. 更新・アンインストール

- 更新: Kakikata Review のフォルダを新しい版に置き換え、`pip install -e .` をもう一度実行します。設定ファイル（`kakikata_review.yaml`）、独自のプロファイル（`profiles/`）、表記ルール（`style_rules/`）は上書きしないよう注意してください。
- アンインストール: Kakikata Review のフォルダ（仮想環境 `.venv` を含む）を削除します。ワークディレクトリの `result/`・`_work/` は別途扱いを決めてください（[運用マニュアル](operation.md#4-データの保管と削除)）。

## 6. 開発者向け

```bash
pip install -e '.[dev]'
pytest
```

テストはフェイクの LLM とローカルのテスト用サーバで動くため、LLM やインターネットへの接続は不要です。内部の構成は `docs/dev/design.md` を参照してください。
