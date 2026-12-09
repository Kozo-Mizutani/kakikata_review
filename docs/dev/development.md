# Kakikata Review 開発者ガイド

Kakikata Review の開発に参加する人向けに、開発環境の作り方、テスト、ソースの構成、守るべき約束をまとめます。
何をするかは [仕様書](specification.md)、どう作ったかは [内部設計書](design.md) を参照してください。仕様を変えるときは、先に仕様書を改定します。

## 1. 開発環境

- Python 3.10 以上（Windows / macOS / Linux）
- 依存パッケージ: requests、python-docx、pymupdf、beautifulsoup4、pyyaml（`pyproject.toml` に記載）。開発時は pytest も使います

```bash
python -m venv .venv
.venv/bin/pip install -e '.[dev]'          # Windows: .venv\Scripts\pip install -e ".[dev]"
```

`-e`（編集可能モード）で入れると、ソースの変更がすぐにコマンド `kakikata-review` に反映されます。

## 2. テスト

```bash
pytest                                     # すべてのテスト
pytest tests/test_extract.py -k docx       # ファイルと名前で絞り込む
```

- テストは LLM にもインターネットにも接続しません。
  - LLM の代わりに `tests/conftest.py` の `FakeLLM` が、呼び出しの task 名（`notes1`、`review2`、`references:verify:<文献の番号>` など）に応じて決まった応答を返します。task 名を変えるとテストが応答できなくなるので、変えるときは `FakeLLM` もあわせて直してください。
  - Web 取得は、テスト中だけ起動するローカルの HTTP サーバ（`web` フィクスチャ）を相手に行います。
- テストの一覧と内容は [内部設計書](design.md) 10 章にあります。
- 実際の LLM での品質（プロンプトの効果、JSON 形式の応答を守るか）は自動テストでは確かめられません。プロンプトを変えたときは、実際の LLM で試行して確認してください。

動作の確認には、次のコマンドも使えます。

```bash
kakikata-review <ワークディレクトリ> --dry-run --json   # 対象の検出だけ（LLM は呼ばない）
kakikata-review --validate --json                       # 設定と LLM への接続の確認
kakikata-review --show-config --json                    # 最終的な設定と、自動計算された値
```

## 3. ソースの構成

```
src/kakikata_review/      … パッケージ本体（src レイアウト）
  profiles/               … 組み込みのプロファイル（評価の観点とプロンプト）
  style_rules/            … 組み込みの表記ルール
tests/                    … テスト
examples/                 … 設定・プロファイル・表記ルール・ルーブリックの例（一覧は examples/README.md）
agent-info/template.html  … 運用者が説明ページを作るためのテンプレート
docs/manual/              … 利用者・運用者向けのマニュアル
docs/dev/                 … 仕様書、内部設計書、本書
```

- 処理全体の入口は `runner.run()` です。コマンドライン（`cli.py`）はこれを呼ぶだけの薄い層です。
- 学生 1 人分の処理は `review.py` の `Reviewer` です。
- モジュールごとの役割、データ構造、処理の流れ、LLM のタスク一覧は、[内部設計書](design.md) 2〜5 章にあります。
- 観点やプロンプトを変えるだけなら、コードを変えずにプロファイル（YAML）を追加できます。拡張のしかたは内部設計書 9 章を参照してください。

## 4. 守るべき約束

### 4.1 Web アクセス

参考文献の取得は、運用者が公開する説明ページで約束している動作です。`references.Fetcher` がプログラムで強制しています。

- robots.txt の確認（転送先も含む）、同じサイトへは 1 本ずつ 1.0 秒以上の間隔、記載された URL・DOI だけの取得（リンクをたどらない）、ポート 80 / 443 のみ、403 を回避しない、取得しないサイトの除外。
- **ポートの制限と間隔の下限は、設定項目にしてはいけません**。テストでは `monkeypatch` で `Fetcher.ALLOWED_PORTS` と `references.MIN_PER_HOST_DELAY` を緩めます。
- 識別情報（`agent.name` / `agent.version` / `agent.info_url`）は運用者ごとの設定です。コードに書き込んではいけません。未設定なら Web 取得も Crossref も行いません。
- 1 文書あたりの件数の内部上限（`agent.published_max_pages` の 2 倍）は、説明ページには書きません。
- Crossref には連絡先（mailto）を付けません。1 秒に 1 件、同時に 1 本までとし、429 応答や制限のヘッダに従います。
- 取得の動作を変えたら、`agent-info/template.html`、仕様書、運用マニュアルも直し、変更履歴で運用者に知らせてください（運用者は説明ページを改定する必要があります）。

### 4.2 LLM と学生の文書

- LLM は OpenAI 互換の Chat Completions API で呼びます。レビューの処理は `ChatModel` プロトコル（`chat_json(messages, task)`）にだけ依存させ、特定のサーバに依存させないでください。
- すべてのプロンプトは `prompts.py` に置き、応答は JSON で受け取ります。
- 取得した文献の抄録は LLM に渡すだけで、出力ファイルには書きません。
- ルーブリックを指定しないときは、レベル・総合評価・コメントをどこにも出力しません。

### 4.3 設定項目

設定項目を追加・変更したら、次も直してください。

- `config.py` の既定値と検証
- 仕様書 13 章
- [設定ファイルの解説](../manual/configuration.md)
- 設定例 `examples/kakikata_review.example.yaml`

### 4.4 Windows と将来の GUI

- Windows でも動くようにします。パスは `pathlib` で扱い、ファイルの読み書きでは文字コードを明示してください。
- 将来、ネイティブ GUI（C# など）が子プロセスとして呼び出す前提です。処理はすべて `runner.run()` に置き、進捗はコールバック（`--events jsonl` で 1 行 1 JSON）、取り消しは標準入力の `cancel`、結果は決められた終了コードで返します。詳細は仕様書 14.2 節にあります。

### 4.5 名称

文書の本文では一般名「Kakikata Review」と書きます。`kakikata_review` はパッケージ・リポジトリ・ファイルの名前、`kakikata-review` はコマンドの名前としてだけ使います。

### 4.6 ライセンス

本体は MIT ライセンスです（`LICENSE`）。依存パッケージを追加するときは、ライセンスを確認してください。現在の依存パッケージは、PyMuPDF（AGPL-3.0）を除き、MIT・BSD・Apache 系です。GPL・AGPL 系のパッケージを新たに必須の依存にする場合は、README のライセンスの節に追記します。

### 4.7 リポジトリに入れないもの

運用者ごとの設定ファイル（`kakikata_review.yaml`）と公開した説明ページ、API キー、学生の文書やワークディレクトリの出力は、リポジトリに入れないでください。
