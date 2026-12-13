# Kakikata Review 設定ファイルの解説

設定ファイル（`kakikata_review.yaml`）の書き方と、項目ごとの意味・既定値・使いどころを説明します。
まず必要な最小限の設定は [ユーザマニュアル](user.md) 7 章にまとめています。仕組みの説明は [システムの概要と動作原理](overview.md) を参照してください。

## 1. 設定ファイルの基本

### 1.1 置き場所と読み込み

- kakikata-review を実行するフォルダ（カレントディレクトリ）に `kakikata_review.yaml`（または `kakikata_review.yml`）という名前で置くと、自動的に読み込まれます。
- 別の場所や別の名前のファイルを使うときは、`--config <パス>` で指定します。
- ひな形は `examples/kakikata_review.example.yaml` です。コピーして書き換えてください。
- 書いていない項目は既定値になります。必要な項目だけを書けば十分です。
- 文字コードは UTF-8 で保存してください（Windows のメモ帳では「UTF-8」を選びます）。

### 1.2 書き方（YAML）

```yaml
llm:                                  # 区分（llm、review、references、agent、logging）
  base_url: http://localhost:8000/v1  # 「項目名: 値」。区分の中は空白 2 つで字下げする
  context_length: 256000              # 数値はそのまま
  vision: false                       # 真偽値は true / false
  api_key: ""                         # 空の文字列は "" と書く
agent:
  excluded_hosts:                     # 一覧は「- 値」を並べる（[a, b] とも書ける）
    - example.com
profile: default                      # 区分に属さない項目は字下げしない
```

- 字下げにはタブではなく空白を使います。
- `#` から行末まではコメントです。
- 綴りを間違えた項目や存在しない項目があると、「不明な設定項目: …」というエラーで止まります（誤った設定のまま動かないようにするため）。

### 1.3 優先順位

同じ項目を複数の方法で指定した場合は、次の順で優先されます。

```
コマンドラインのオプション ＞ 環境変数 ＞ 設定ファイル ＞ 既定値
```

| 指定方法 | 対応する項目 |
|---|---|
| `--base-url`、`--model`、`--context-length` | `llm.base_url`、`llm.model`、`llm.context_length` |
| `--mode notes\|simple` | `review.mode` |
| `--profile`、`--rubric`、`--style-rules` | `profile`、`rubric`、`style_rules` |
| `--no-references` / `--no-fetch` | `references.enabled: false` / `references.fetch: false` |
| `-v` | `logging.level: DEBUG` |
| 環境変数 `KAKIKATA_REVIEW_BASE_URL`、`KAKIKATA_REVIEW_MODEL` | `llm.base_url`、`llm.model` |
| 環境変数 `KAKIKATA_REVIEW_API_KEY`（名前は `llm.api_key_env` で変更可） | API キー（`llm.api_key` が空のとき） |

### 1.4 確認のしかた

| コマンド | 内容 |
|---|---|
| `kakikata-review --validate` | 設定の誤りと LLM サーバへの接続を確認する（モデルに短い依頼を 1 回送り、応答できるかも確かめる）。Web 取得の可否と User-Agent も表示する |
| `kakikata-review --validate --check-context` | さらに、1 回に送る最大の長さの依頼が切り捨てられずに届くかを確かめる（数分かかることがある）。サーバのコンテキスト長が `llm.context_length` より小さいと、入力の前の方が黙って捨てられることがあるため。Ollama では、コンテキストを指定したモデルを作って使う（install.md） |
| `kakikata-review --show-config` | 最終的な設定と、自動計算された値（1 回に渡す本文の文字数など）を表示する。API キーは伏せて表示する |

## 2. `llm` — LLM サーバとモデル

| 項目 | 既定値 | 説明 |
|---|---|---|
| `base_url` | （必須） | LLM サーバの API の URL。末尾は通常 `/v1`（例: `http://192.0.2.10:11434/v1`）。**同じモデルを動かすサーバが複数あれば、コンマ区切り**（またはリスト）で並べると処理を振り分ける。1 台が止まっても別のサーバで続ける |
| `model` | （必須） | モデル名。サーバに登録されている名前と一字一句同じにする（`--validate` で一覧と照合できる）。複数サーバの場合は全サーバで同じ名前であること |
| `api_key` | 空 | API キー。不要なサーバでは空のまま。**設定ファイルに書くより、環境変数で渡すことを推奨**（ファイルの共有・配布で漏れないように） |
| `api_key_env` | `KAKIKATA_REVIEW_API_KEY` | API キーを読む環境変数の名前 |
| `context_length` | 128000 | モデルのコンテキスト長（トークン）。64000 以上を推奨。128000 / 256000 / 1000000 など、**サーバ側で実際に使える値**に合わせる（サーバの設定より大きくすると、長い文書で入力が切り捨てられる・エラーになる） |
| `max_output_tokens` | 16384 | 1 回の応答の最大トークン数。「応答が max_output_tokens で打ち切られました」という警告が出るなら増やす。1 回にレビューさせる範囲の計算にも使う（大きいほど範囲が広がる） |
| `vision` | false | true にすると図・画像を LLM に渡して評価する。**画像を扱えるモデルでのみ**使う。処理時間と負荷が増える |
| `temperature` | 0.2 | 応答のばらつき。低いほど毎回同じような結果になる。通常は変えない。応答が出力の上限で切れて答えが得られなかった依頼に限り、Kakikata Review がこの値から自動的に上げて送り直す（下記） |
| `timeout` | 600 | 1 回の呼び出しを待つ秒数。遅いサーバで長い文書を扱い、タイムアウトが出る場合に増やす |
| `max_retries` | 3 | 接続エラー・一時的なエラー（HTTP 429・5xx など）のときの再試行回数。ただし、応答が出力の上限で打ち切られたことを示すエラーは、同じ条件で繰り返しても同じ結果になるため、この再試行はしない（temperature を上げた送り直しは別に行う） |
| `json_mode` | true | 応答を JSON 形式で求める指定（`response_format`）を送るか。対応していないサーバでは自動的に無効になるので、通常は変えない |
| `tokens_per_char` | 1.2 | 日本語 1 文字を何トークンと見積もるか。文字数の上限の計算に使う。モデルの分かち方により 0.7〜1.5 程度の差がある。入力が長すぎるエラーが出るなら増やす |
| `prompt_reserve_tokens` | 8000 | 指示文（プロンプト）のために残しておくトークン数 |
| `extra_headers` | なし | API に追加で送る HTTP ヘッダ（例: `{X-Org: lab}`）。通常は不要 |
| `extra_body` | なし | API の要求に追加する項目。サーバ固有の指定に使う。例: vLLM で思考の出力を止める `{chat_template_kwargs: {enable_thinking: false}}`（使える項目はサーバによる。2.1 参照） |


### 2.1 思考（thinking）モードのモデル

Qwen3 系など、回答の前に「思考」の文章を出力するモデルがあります。思考の分も `max_output_tokens` に数えられるため、短い文書でも応答が上限で打ち切られ、次のエラーで学生がエラーになることがあります。

```
LLM の応答が出力の上限（llm.max_output_tokens）で打ち切られました。…
```

このとき Kakikata Review は、temperature を上げて同じ依頼を最大 2 回送り直します（temperature が低すぎると同じ内容の繰り返しを招くモデルがあるため）。値は t + (1 − t) × 0.3 の式で 1 に近づけます（既定の 0.2 なら 0.44、0.61）。送り直しで答えが得られた場合は、summary.csv の「運用者向けの注意」にその旨が記されます（学生の結果には書かれません）。送り直しでも答えが得られずエラーになる場合は、次のどちらかで対処してください。

1. **思考モードを無効にする**（おすすめ）: `extra_body` で、サーバに思考の無効化を指定します。指定のしかたはサーバ（推論エンジン）によって異なるので、サーバの説明書を確認してください。例:

   ```yaml
   llm:
     extra_body:
       chat_template_kwargs:
         enable_thinking: false     # vLLM、SGLang、llama.cpp server など（チャットテンプレートが対応している場合）
   ```

   Ollama の OpenAI 互換 API では、モデルやバージョンによって指定方法が異なります。
2. **`max_output_tokens` を増やす**: 思考の分を見込んで増やします（例: 32768）。ただし、処理時間が長くなります。また、1 回にレビューさせる範囲の計算にも使われるため、範囲が広がります。

モデルが同じ内容を繰り返し出力し続けている場合も、同じエラーになります。送り直しでも解決しない場合は、`temperature` を上げるか、別のモデル・量子化を試してください。「temperature を上げて送り直し」という運用者向けの注意が多く出る場合も、`temperature` を上げると時間を短くできることがあります。

効果を確かめるときは、`logging.save_llm_io: true` にすると、呼び出しの依頼と応答（失敗したものも含む）が `_work/<学籍番号>/<実行ID>/llm/` に保存されます。

## 3. `review` — レビューのしかた

| 項目 | 既定値 | 説明 |
|---|---|---|
| `mode` | `notes` | `notes`: 読書メモ方式（通読してメモ → メモを見ながら精読 → 全体の整合性の確認）。`simple`: 範囲ごとのレビューだけ（速いが、表記ゆれや前後の矛盾など文書全体の確認はしない）。仕組みは [概要](overview.md) 5 章 |
| `concurrency_per_llm` | 1 | 範囲ごとのレビューを、**LLM サーバ 1 台あたり**同時に送る数。全体ではこの値 × サーバの台数。サーバ 1 台あたりの同時処理数（Ollama の `OLLAMA_NUM_PARALLEL` など）に合わせる。通読（メモ取り）の段階は常に 1 本ずつ |
| `full_context` | false | true にすると、範囲ごとのレビューでも文書全体を文脈として渡す（全文が入力上限の 6 割以下のとき）。コンテキスト長に余裕がある場合に精度が上がることがある |
| `max_review_chars` | 0（自動） | 1 回にレビューさせる本文の上限（文字）。0 なら応答の上限から自動計算（標準で約 3.3 万字）。指摘が少なすぎる場合に小さくする |
| `finding_tokens` / `findings_per_1000_chars` | 250 / 1.0 | 上の自動計算に使う、指摘 1 件あたりのトークン数と、1,000 字あたりの想定指摘数 |
| `max_findings_per_call` | 30 | 1 回の応答に書かせる指摘の数。残りは「続き」として別の呼び出しで依頼する。**指摘の総数の上限ではない**。応答が出力の上限で切れやすいモデルでは小さくする |
| `max_continuations` | 5 | 1 つの範囲で続きを依頼する最大回数。指摘がとても多い文書で「出し切れなかった可能性」の注意が出る場合に増やす |
| `max_split_depth` | 2 | 応答が切れて何も取り出せなかったときに、範囲を半分に分けて読み直す深さ（2 なら最小で 1/4 の範囲） |
| `similar_examples` | 3 | 同じ種類の問題をまとめた指摘で、例として示すほかの箇所の数。すべての箇所は示さず、学生に見直しを促す |
| `overall_max_chars` | 0（自動） | ルーブリック評価で本文をそのまま渡す上限。超える場合は読書メモ・要約を使う |
| `extensions` | `[.txt, .docx, .pdf]` | 評価対象とする拡張子。対応している形式はこの 3 つだけなので、通常は対象を絞る目的で使う（例: `[.docx]`） |
| `max_images_per_chunk` | 8 | `vision: true` のとき、1 回に渡す画像の最大数。超えた分は評価せず注意事項に記録する |
| `image_dpi` | 110 | `vision: true` のとき、PDF のページを画像にする解像度 |
| `max_image_bytes` | 4000000 | 1 枚の画像の最大サイズ（バイト）。超える画像は LLM に渡さない |
| `student_id_pattern` | `^([A-Za-z0-9]+)` | ワークディレクトリ直下に置いたファイルの名前から学籍番号を取り出す正規表現（最初の括弧の部分が学籍番号）。例: `^s?(\d{7})` |
| `result_dir_name` / `work_dir_name` | `result` / `_work` | 結果と作業データのフォルダ名 |

## 4. `references` — 参考文献チェック

| 項目 | 既定値 | 説明 |
|---|---|---|
| `enabled` | true | 参考文献チェックを行うか（`--no-references` で false） |
| `local_refs` | true | 学生フォルダの `refs/` にある**提供資料**を照合に使うか。使い方は [ユーザマニュアル](user.md) 2.1 |
| `local_refs_dir` | `refs` | 提供資料のフォルダ名（大文字小文字は区別しない） |
| `fetch` | true | 参考文献を Web から取得するか（`--no-fetch` で false）。false でも提供資料は使う |
| `crossref` | true | Crossref（文献の書誌情報のデータベース）に問い合わせるか |
| `save_sources` | true | Web から取得した文献の本文を `_work/<学籍番号>/<実行ID>/sources/` に保存するか。保存しない運用にする場合は、説明ページの記載も直す |
| `fetch_concurrency` | 1 | **違うサイト**の文献を同時に取得する数（1〜8）。同じサイトへは常に 1 本ずつ・1.0 秒以上の間隔。説明ページに「（サイトを限定せず）連続するリクエストの間に 1.0 秒以上」と書いている場合は、2 以上にする前に説明ページを改定する（[運用マニュアル](operation.md) 5.3） |
| `verify_concurrency_per_llm` | 1 | 引用内容の照合を、**LLM サーバ 1 台あたり**同時に送る数。全体ではこの値 × サーバの台数 |
| `per_host_delay` | 1.0 | 同じサイトへの取得の間隔（秒）。**1.0 未満にはできない**（説明ページの約束） |
| `max_per_host` | 0（自動） | 1 文書あたり、同じサイトから取得する上限。0 なら `agent.published_max_pages` の 2 倍。この値は説明ページには書かない |
| `timeout` | 20 | 1 ページの取得を待つ秒数 |
| `max_download_bytes` | 20000000 | 1 ページ（PDF を含む）の最大取得サイズ（バイト）。超えた分は読まない |
| `max_source_chars` | 0（自動） | 照合のときに LLM に渡す文献本文の上限（文字）。0 なら入力上限の 4 分の 1（最低 4,000 字）。超える場合は引用内容と関連の深い部分を優先する |
| `crossref_title_threshold` | 0.8 | Crossref の検索結果を同じ文献とみなす、題名の類似度（0〜1） |
| `max_refs` | 300 | 1 文書で確認する文献の上限 |

## 5. `agent` — Web アクセスの識別情報

運用者が決めて設定します（決め方は [運用マニュアル](operation.md) 2 章）。**`name` と `info_url` が空のままなら、参考文献の Web 取得と Crossref への問い合わせは行いません**（提供資料による照合とその他のレビューは行います）。

| 項目 | 既定値 | 説明 |
|---|---|---|
| `name` | 空 | エージェント名。User-Agent に含め、robots.txt の判定の名前を兼ねる。英数字と `.` `_` `-` のみ |
| `version` | `1.0` | 版。User-Agent に含める |
| `info_url` | 空 | 公開している説明ページの URL |
| `published_max_pages` | 15 | 説明ページに書いた「1 回の確認で同じサイトから取得するページ数」の目安。説明ページの記載と同じ値にする |
| `excluded_hosts` | なし | 取得しないサイトの一覧（サブドメインを含む）。停止の依頼を受けたサイトなど |

送られる User-Agent は `Mozilla/5.0 (compatible; <name>/<version>; +<info_url>)` です。`--validate` で表示されるので、説明ページの記載と一致しているか確認してください。

## 6. `logging` — ログ

| 項目 | 既定値 | 説明 |
|---|---|---|
| `level` | `INFO` | ログの詳しさ。`DEBUG`（最も詳しい。`-v` と同じ）/ `INFO` / `WARNING` |
| `save_llm_io` | false | LLM への依頼と応答（失敗した呼び出しのエラー応答も含む）を `_work/<学籍番号>/<実行ID>/llm/` に保存するか。学生の本文を含むので、プロンプトの調整や不具合の調査のときだけ true にする |

## 7. `output` — 結果ファイルの形式

| 項目 | 既定値 | 説明 |
|---|---|---|
| `format` | `md` | 学生ごとの結果ファイルの形式。`md`（Markdown）/ `docx`（Word のみ）/ `both`（両方）。CLI の `--format` で上書きできる。`summary.csv` は常に出力する |

```yaml
output:
  format: both
```

## 8. その他（区分に属さない項目）

| 項目 | 既定値 | 説明 |
|---|---|---|
| `profile` | `default` | 評価の観点とプロンプトの組（プロファイル）。名前（`default`、`proofread`、`profiles/` に置いたもの）またはファイルのパス。[プロファイルの解説](profile.md)、[ユーザマニュアル](user.md) 5.1 |
| `rubric` | 空 | ルーブリックのファイル（YAML / CSV）のパス。空なら評価しない。[ルーブリックの解説](rubric.md)、[ユーザマニュアル](user.md) 5.3 |
| `style_rules` | 空 | 表記ルールの名前またはパス。空なら文書内の不統一だけを指摘する。[表記ルールの解説](style-rules.md)、[ユーザマニュアル](user.md) 5.2 |

パスは、実行するフォルダ（カレントディレクトリ）からの相対パス、または絶対パスで書きます。

## 9. 設定例

### 9.1 最小限（1 台のサーバ、Web 取得なし）

```yaml
llm:
  base_url: http://localhost:11434/v1
  model: qwen-example
  context_length: 256000
```

### 9.2 研究室での標準的な例

```yaml
llm:
  base_url: http://192.0.2.10:11434/v1
  model: qwen-example
  context_length: 400000
  max_output_tokens: 16384
  vision: false

review:
  mode: notes

agent:
  name: ExampleUniv-Lab-ReviewBot
  version: "1.0"
  info_url: https://www.example.ac.jp/lab/ReviewBot/
  published_max_pages: 15

references:
  local_refs: true
  save_sources: true

rubric: rubrics/report1.yaml
style_rules: lab_rules
```

### 9.3 複数のサーバで速く処理する例

```yaml
llm:
  base_url: http://192.0.2.10:11434/v1, http://192.0.2.11:11434/v1   # 同じモデル・同じ API キー
  model: qwen-example
  context_length: 256000

review:
  concurrency_per_llm: 2          # 1 台あたり 2 本（全体で 4 本）。サーバ側も 2 本同時に処理できる設定にする

references:
  verify_concurrency_per_llm: 2   # 照合も 1 台あたり 2 本
  fetch_concurrency: 4            # 違うサイトを 4 本まで同時に取得（説明ページが「同一サイトへの」と書いている場合）
```

### 9.4 校正だけを手早く行う例

```yaml
llm:
  base_url: http://localhost:11434/v1
  model: qwen-example
profile: proofread        # 誤植・表記だけを確認（参考文献の照合はしない）
review:
  mode: simple            # 範囲ごとのレビューだけ
```
