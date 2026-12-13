# AI文書レビューシステム（Kakikata Review）内部設計書

| 項目 | 内容 |
|---|---|
| 版 | 1.7（2026-12-09） |
| 対象 | `src/kakikata_review/` パッケージ（Python 3.10 以上）の実装。テストは `tests/` |
| 関連 | 仕様書 `docs/dev/specification.md`（1.13 版）。本書は「どう作ったか」を、仕様書は「何をするか」を記す |

---

## 1. 設計方針

| 方針 | 内容 |
|---|---|
| 処理エンジンと入口の分離 | 処理はすべてライブラリ関数 `runner.run()` に集約し、CLI（`cli.py`）は引数の解釈と入出力だけを担う。将来のネイティブ GUI は CLI を子プロセスとして起動する（仕様 14.2） |
| LLM の差し替え可能性 | レビュー処理は `ChatModel` プロトコル（`chat_json(messages, task)`）にのみ依存する。本番は `LLMClient`、テストは `FakeLLM` |
| 公開方針の強制 | Web アクセスの方針（説明ページ）は `references.Fetcher` の中で強制し、設定で緩められないようにする（間隔の下限、ポート、robots.txt、リダイレクトの確認） |
| 運用者の識別情報 | 特定の運用者の識別情報をコードに埋め込まない。`agent` 欄が未設定なら `Fetcher` を作らず、Web 取得をしない |
| 学生単位の障害分離 | 学生ごとに例外を捕捉し、エラーを記録して次の学生へ進む。取り消し（`Cancelled`）だけは上位へ伝える |
| 再現性と追跡性 | 実行ごとに実行ID を発行し、ログ・中間生成物・結果を対応付ける。出力したファイルはすべて `RunPaths.record()` を通して記録する |
| 外部依存の最小化 | 外部コマンドに依存しない（将来、Python を同梱して配布するため）。依存ライブラリは requests、python-docx、PyMuPDF、beautifulsoup4、PyYAML のみ |

## 2. モジュール構成

```
cli.py ──▶ runner.py ──▶ discover.py            （対象の検出）
                │
                ├──▶ workspace.py               （RunPaths: 出力先・ログ・記録）
                ├──▶ review.py (Reviewer)       （学生 1 人分の処理）
                │       ├──▶ extract.py         （抽出: Document / Block）
                │       ├──▶ structure.py       （文書の構造: 見出し・図表の題名）
                │       ├──▶ chunking.py        （分割: Chunk）
                │       ├──▶ prompts.py         （プロンプト）──▶ llm.py（LLMClient）
                │       ├──▶ notes.py           （読書メモ・表記ゆれ・用語一覧）
                │       ├──▶ consistency.py     （第3段階: 整合性の確認）
                │       ├──▶ refcheck.py        （参考文献チェック）──▶ references.py（Fetcher）、localrefs.py（提供資料）
                │       └──▶ model.py           （Finding / StudentResult）
                └──▶ report.py                  （Word / summary.csv）

共通: config.py（設定）、profiles.py（プロファイル・ルーブリック・表記ルール）、events.py（イベント・取り消し）
```

| モジュール | 主なクラス・関数 | 責務 |
|---|---|---|
| `config.py` | `Config`、`AgentConfig`、`load_config()` | 設定の読み込みと検証、文字数の予算の計算、エージェントの識別情報（User-Agent の組み立て、Web 取得の可否） |
| `profiles.py` | `Profile`、`Rubric`、`StyleRules`、`load_*()` | YAML / CSV の定義ファイルの読み込み |
| `discover.py` | `Student`、`discover()` | ワークディレクトリから学生と対象ファイル、提供資料（`refs/`）を検出 |
| `workspace.py` | `RunPaths`、`setup_logging()` | 実行ID、`result/`・`_work/` のパス、ファイル出力の記録、ログ設定 |
| `events.py` | `Events`、`CancelToken`、`Cancelled` | 進捗イベントの通知、取り消し |
| `extract.py` | `Document`、`Block`、`extract()` | 対象ファイルのテキスト・画像の抽出と、位置の表記 |
| `structure.py` | `Structure`、`read_structure()`、`apply_structure()` | 文書の構造（見出しと階層、図表の題名）の LLM による読み取りと照合、失敗時の見出しスタイルによる見分け |
| `chunking.py` | `Chunk`、`make_chunks()` | 文書を LLM に渡す範囲に分割 |
| `llm.py` | `LLMClient`、`ChatModel`、`parse_json()` | OpenAI 互換 API の呼び出し、複数サーバへの振り分け、再試行、JSON の取り出し |
| `prompts.py` | `*_messages()` | すべてのプロンプトの組み立て |
| `notes.py` | `merge_notes()`、`fit_notes()`、`detect_variants()` ほか | 読書メモの統合・圧縮・表示、表記ゆれの機械的な検出、用語一覧 |
| `consistency.py` | `check_consistency()` | 全体の整合性の候補の収集と、原文による裏付け |
| `references.py` | `Fetcher`、`HostCounter`、`match_citation()` ほか | Web 取得（方針の強制）、Crossref、文献の解析補助 |
| `refcheck.py` | `check_references()` | 参考文献チェックの手順全体（提供資料 → 並行取得 → 並行照合） |
| `localrefs.py` | `LocalRefs`、`read_source()` | 提供資料（`refs/`）の読み込みと、文献との機械的な対応付け |
| `review.py` | `Reviewer` | 学生 1 人分の処理の流れ |
| `model.py` | `Finding`、`StudentResult`、`number_findings()` | 結果のデータ構造、重複除去、項番付け |
| `report.py` | `student_markdown()`、`write_student_md()`、`write_student_docx()`、`write_summary_csv()` | 結果ファイルの出力（Markdown / Word。表の行は共通関数で作る） |
| `runner.py` | `run()`、`RunOutcome` | 実行全体の制御 |
| `cli.py` | `main()` | コマンドライン、終了コード、標準入力による取り消し |

## 3. 主なデータ構造

### 3.1 文書（`extract.py`）

```
Document
 ├─ path, kind（pdf / docx / txt）
 ├─ has_pages: bool           … ページ情報の有無
 ├─ unit: "段落" | "行" | None … ブロック番号の呼び方（pdf は None ＝ページのみで位置を示す）
 ├─ page_count
 ├─ warnings: list[str]
 └─ blocks: list[Block]
      Block(no, page, text, image_count, images, heading, hints)
```

- `heading` は見出しかどうか。抽出時は見出しスタイル（表示名・アウトラインレベル）で決め、文書の構造の読み取り（`structure.apply_structure()`）の結果で置き換える。`hints` は Word の書式の手がかり（`_docx_paragraph_format()`。スタイルの表示名、アウトラインレベル、太字、文字の大きさ、中央揃え、自動の番号付け、表の行）で、構造の読み取りの依頼にだけ使う。

| 形式 | ブロックの単位 | `no` の意味 | `page` |
|---|---|---|---|
| docx | 段落（表は 1 行＝1 ブロック） | 空でない段落の通し番号 | 改ページ情報（`w:br type=page`、`w:lastRenderedPageBreak`）から算出。なければ None |
| txt | 行（空行は除外） | 元のファイルの行番号（空行も数える） | 改ページ文字 `\f` があれば算出。なければ None |
| pdf | ページ内のテキストブロック | 通し番号（位置の表記には使わない） | 物理ページ番号 |

- 位置の内部の形は `Loc = (page, no)`（`Document.loc_of(block)`。PDF は段落番号を使わず `(page, None)`）。読書メモ・候補・`Finding.others`・参考文献の照合結果・用語一覧はこの形で持ち、JSON にはリストで保存する。LLM の応答の位置（`"@12"`、`"段落12"`、`"p.3"`、範囲 `"@5〜@8"`）は `notes.to_loc()` / `to_locs()` / `to_range()` で受け取った時点で変換し、依頼文には `notes.loc_text()`（`@12`）で書く。指摘の文の中の位置は `extract.normalize_prose()` で目印 `@12`（範囲 `@2〜@4`）に揃えて持つ。
- 利用者に見せる表記は `extract.Layout`（`Document.layout()` が作る。段落番号・ページ・表の行か・見出し）だけが作り、`report.py` だけが使う（`StudentResult.layout`）。`display_position(page, no)`（`「3.2 全体の構成」の 2 段落目`、`表の 3 行目`、ページがあれば前に `p.5`。見出しがなければ `p.3 段落12` / `行34`）、`display_range(a, b)`（同じ節なら `「…」の 2〜4 段落目`）、`display_loc(v)`、`display_prose(text)`（文の中の `@12` / `@5〜@8` を変換）。`Document.position(page, no)` は見出しのない場合の従来の表記。`Document.locate_quote()` が対象の文言を原文と照らし合わせる（別の段落に 1 か所だけあれば位置を直す、一致率 0.75 以上なら原文どおりに直す、見つからなければ `Finding.quote_note` に注記）。
- `Document.render(blocks)` が LLM に渡すテキストを作る。ページの変わり目に `=== p.X ===`、docx/txt では各ブロックの先頭に位置の目印 `@n` を付ける（`extract.marker`。引用表記 `[n]` と紛れないため）。LLM の出力に漏れた目印は `strip_markers`（引用・文献の記載）で取り除く。指摘の文の目印は残し、結果ファイルを作るときに `Layout.display_prose` で表記にする。画像は `[図・画像 n 点（…）]` と注記する。
- docx の改ページ処理では、内容のないページを作らない（明示的な改ページの直後に Word の描画時改ページが続く場合の重複を 1 回とみなす）。

### 3.2 チャンク（`chunking.py`）

`Chunk(index, blocks, text, images, skipped_images)`。先に範囲の数を決め（全体の字数 ÷ 上限、切り上げ）、`_cut_points()` で字数がほぼ均等になる区切りを選ぶ（目標の位置の前後 1/4 以内に見出しで始まるブロックがあればそこ）。そのうえで、ページを単位に（ページ情報がなければブロックを単位に）区切りと上限文字数に従って詰める。上限で区切った直後の予定の区切りは、目標の 3 割未満の範囲を作るなら使わない。1 ページが上限を超える場合はブロック単位、さらに 1 ブロックが超える場合は文字数で分割する。画像は 1 チャンクの上限枚数を超えないように区切り、超えた分は `skipped_images` に数えて警告にする。

### 3.3 読書メモ（`notes.py`）

`dict[str, list]` で、キーは `sections`、`page_summaries`、`terms`、`abbreviations`、`facts`、`figures`、`claims`（仕様 7.3 の表に対応）。

- `merge_notes()` は範囲ごとの LLM 出力を累積する。用語は `term_key()`（NFKC 正規化・小文字化・長音・中黒・空白・ハイフンの除去）で同一視し、表記（forms）と位置を合算する。略語・図表はラベルで合算する。
- 位置はすべて `Loc`（要約は `range: (始まり, 終わり)`）。`render_notes(level, fmt)` は簡潔さの段階（0〜3）ごとに要約の長さと件数を絞って表示する（位置は `fmt`、既定は `@12`）。`fit_notes(budget, fmt)` は予算に収まる最も詳しい段階を選ぶ。

### 3.4 指摘と結果（`model.py`）

```
Finding(aspect, page, para, location, quote, problem, suggestion, source, number, others, quote_note)
  location: プログラムが付ける説明（参考文献の確認の「引用 [2]」「参考文献 4」など）だけ。LLM の手がかりは使わない
  problem / suggestion: 文の中の位置は目印 @12 のまま。others: Loc（解釈できなければ文字列）
  source: review（精読）/ consistency（第3段階）/ reference（参考文献）
StudentResult(student_id, files, status, message, file_info, findings, ref_checks, rubric, glossary, warnings, operator_notes, layout)

`warnings` は結果ファイルの注意事項（学生も読む。結果の確かさに関わる事実だけ）、`operator_notes` は運用者向け（原因と設定の改善策。summary.csv の「運用者向けの注意」の列）。`Document.warnings` / `Document.operator_notes` も同じ分け方。
  status: ok / skipped_multiple_files / error
```

- `dedupe()`: 観点・位置・文言（正規化して先頭 40 字）が同じものを 1 件にまとめる。
- `number_findings()`: 観点ごとに（ページ, 段落・行）の順に並べ、`観点番号-連番` を振る。

## 4. 処理の流れ

### 4.1 実行全体（`runner.run()`）

1. `RunPaths.create()`: 実行ID（`YYYYMMDD_HHMMSS`。同じ秒の重複時は `_2` などを付ける）を決め、`_work/logs/run_<実行ID>.log` を作る。
2. `setup_logging()`: `kakikata_review` ロガーにファイルと標準エラー出力のハンドラを付ける（終了時に外す）。
3. 設定の要点をログに記録し、`discover()` で対象を検出、`run_started` を通知。
4. `cfg.warnings()`（識別情報が未設定など）をログとイベントに出し、`LLMClient`、`Fetcher`（`cfg.web_enabled` のときのみ。実行全体で 1 つ共有し、キャッシュと間隔を管理）、`Reviewer` を作る。
5. 学生ごとに `review_student()` → `_write_result()`（`output.format` に応じて `.md` / `.docx` / 両方を書く。開かれていて置き換えられない場合は `<学籍番号>_<実行ID>.<拡張子>` に保存）。
6. `summary.csv` を出力。取り消し時も、それまでの結果で出力する。
7. `finally` で実行のまとめ（状態、件数、所要時間、トークン数）を記録し、`run_finished` を通知。

### 4.2 学生 1 人分（`Reviewer._review()`）

```
抽出
  │
文書の構造 structure1..N（read_structure。失敗したら見出しスタイル）─▶ structure.json
  │  見出しを Block.heading に反映（apply_structure）─▶ extracted.txt
  │  予算の計算（4.3）
分割 ─▶ chunks.json
  │
  ├─ notes モード ─ 構成・図表のメモ（structure_notes: 構造の結果と本文の「図 n」などの機械的な検出）
  │                ─▶ notes1..N:terms（用語・略語。順番に。前の範囲までの用語を渡す）
  │                ─▶ notes1..N:facts（要約・数値・事実・主張。並列可）
  │                ─▶ 略語の定義前の使用（abbreviation_usage。本文から機械的に）
  │                ─▶ review1..N（全体のメモを渡す。並列可。範囲が 1 つでも同じ）
  │                ─▶ notes.json
  │                ─▶ 第3段階 check_consistency ─▶ consistency.json
  │                ─▶ 用語一覧 build_glossary
  │
  └─ simple モード ─ review1..N（文書の冒頭を文脈として渡す）
  │
参考文献チェック check_references ─▶ references.json、sources/
  │
指摘の変換・重複除去・項番付け ─▶ findings.json
  │
ルーブリック評価（指定時のみ） ─▶ evaluation.json
```

各段階の前に `CancelToken.check()` と `stage` イベントの通知を行う（`Reviewer._stage()`）。

- 読書メモの依頼は `Reviewer._notes_chunk()` が行う。応答が `LLMTruncated`、または `_partial`（一部だけ救えた）なら、`split_chunk()` で範囲を前後に分けて作り直す（task 名 `<元の task>.1` / `.2`、最大 `review.max_split_depth` 段）。分けられなければ救えた分を使い、注意事項に記録する。応答は `notes_from_terms()` / `notes_from_facts()` で読書メモの形（3.3）にして `merge_notes()` で統合する。
- 範囲ごとのレビュー（review1..N）は `Reviewer._review_chunk()` が行う（仕様 7.4）。
  - 応答に `more: true` があるか、`chat_json()` が `_partial: True`（応答が切れて一部だけ救った）を返したら、`_already()` で既出の指摘・引用箇所の一覧を作り、`review_messages(already=...)` で続きを依頼する（task 名 `<元の task>:more<n>`、最大 `review.max_continuations` 回）。新しい指摘・引用箇所が 1 つも増えなければ打ち切る。`_absorb()` が（位置、文言、観点）で重複を除いて集計する。
  - `chat_json()` が `LLMTruncated`（何も救えない）を送出したら、`chunking.split_chunk()` で範囲を前後に分けて再帰的に読み直す（task 名 `<元の task>.1` / `.2`、最大 `review.max_split_depth` 段）。
  - 出し切れなかった可能性がある場合は、範囲ごとの警告を結果の注意事項に加える。
- review1..N（およびメモなしの分割レビュー）は `Reviewer._parallel()` で `Config.review_workers`（`review.concurrency_per_llm` × LLM サーバの台数）本まで並行に送る。notes1..N:facts も同様。notes1..N:terms は前の範囲の用語に依存するので常に順番に行う。

### 4.3 文字数の予算（`config.py`）

| 値 | 計算 | 用途 |
|---|---|---|
| `llm.max_input_chars` | (context_length − max_output_tokens − prompt_reserve_tokens) ÷ tokens_per_char | 1 回の入力の上限 |
| `review_chars` | max_review_chars の指定、なければ max_output_tokens × 0.8 ÷ (finding_tokens × findings_per_1000_chars ÷ 1000)。いずれも max_input_chars 以下 | 1 回のレビューの担当範囲 |
| 読書メモの予算 | max_input_chars × 0.3 | 第2段階に添えるメモ |
| チャンクの上限 | min(review_chars, max_input_chars − メモの予算 − 全文の文脈) | 分割 |
| 全文の文脈（full_context） | 全文が max_input_chars × 0.6 以下のときのみ使う | 第2段階の文脈 |
| 第3段階の予算 | max_input_chars × 0.5 | 候補抽出のメモ、裏付けのバッチ |
| `overall_chars` | overall_max_chars、なければ max_input_chars | ルーブリック評価で本文をそのまま渡す上限 |
| `source_chars` | max_source_chars、なければ max(4000, max_input_chars ÷ 4) | 参考文献の照合で渡す取得内容 |

既定値（context_length 128k、max_output_tokens 16,384）では max_input_chars ≒ 8.6 万字、review_chars ≒ 3.3 万字。

### 4.4 第3段階（`consistency.py`）

1. 候補の収集
   - 機械的: `detect_variants()`（カタカナ語の長音・中黒、英数字の全角半角・大文字小文字。最大 30 グループ）、`detect_style_violations()`（表記ルールの避ける表記、文体）
   - 読書メモから: 表記が複数ある用語、図表番号の欠番・重複・本体なし、定義前に使われた略語、同じ対象で値が異なる数値・事実
   - 第2段階の `cross_issues`
   - LLM（`consistency:global`）がメモを突き合わせて挙げた候補
2. 説明文の先頭 60 字で重複をまとめ、最大 80 件に絞る。
3. 候補ごとに位置（最大 4 か所）から原文を取り出す（`excerpt_for()`。段落・行番号があれば前後 1 ブロック、ページだけなら探す語を含むブロックの周辺）。
4. 予算と 15 件を上限にバッチ化し、`consistency:verify{n}` で裏付け。`confirmed: true` のものだけを指摘にする。

### 4.5 参考文献チェック（`refcheck.py`）

1. `find_section()`: `is_reference_heading()` に一致する最後のブロックを見出しとする（文書の構造で見出しと判断されたブロックを優先）。見つからなければ `inline_sources()` で本文中の出典表示を文献とみなす（仕様 9.7）: URL の行から最大 3 行遡って出典表示（`_SOURCE_NOTE_RE`）を、さらにその前を見出しらしい行（`_is_heading_like()`）・別の出典表示・URL の行まで遡って本文を集め、引用箇所（claim = 本文）を機械的に作る。LLM の引用箇所は使わない。`_inline_format_finding()` が出典の示し方の指摘を 1 件作り、`ref_verify_messages(inline=True)` は資料に基づく部分だけを判定させる。
2. `parse_references()`: 見出し以降を入力上限の半分ずつ `references:parse{n}` で構造化し、`complete_links()` で URL・DOI を補完する。`strip_markers()` で記載に漏れた位置の目印を除く。
3. `apply_list_labels()`: 記載の先頭の番号（`list_label()`）で文献の番号を取り直し、一覧の番号の書き方（bracket / paren / close / dot）を決める。`_merge_markers()` が `find_markers()` で本文（見出しの前まで）の引用表記を拾い、`[n]` の形で LLM が同じ段落で報告していないものを `Citation`（quote = 表記を含む文、claim は空）として加える。`(n)`・`n)` の形は `RefOutcome.uncertain_markers`（候補）にだけ入れ、その番号の文献には「引用箇所が検出できない」の指摘を出さない。
4. `match_citation()`: 引用表記と文献の対応付け（番号・範囲・列挙・連続した表記、著者名＋年）。
5. 提供資料: `LocalRefs.match()` で対応する資料があれば、その本文を照合に使い、以下の取得は行わない（`_Item.local_rel` に資料名を記録）。対応付けられなかった資料は `RefOutcome.notes`（注意事項）に記録する。
6. 残りの文献をサイト（`_host_key()`: URL のホスト、DOI のみなら doi.org、どちらもなければ api.crossref.org）ごとにまとめ、`_run_parallel()` で `references.fetch_concurrency` 本まで並行に処理する。同じサイトの文献は 1 つの作業の中で順に `_gather_source()` する:
   - URL → `Fetcher.fetch()`（取得成功なら保存、404/410・接続不可ならリンク切れの指摘）
   - DOI → `crossref_work()`（抄録は照合用）、URL がなければ `https://doi.org/<DOI>` を取得
   - どちらもない → `crossref_search()`。題名の類似度と年で一致判定。**検索で見つけた DOI のリンク先は取得しない**（文書に記載されていないため）
7. 取得内容と引用箇所があれば `_verify()`（`references:verify:{label}`。20 件ずつ）。`Config.verify_workers`（`references.verify_concurrency_per_llm` × LLM サーバの台数）本まで並行に実行する。不一致・一部不一致、リンク先の誤りを指摘にする。ただし提供資料が別の資料と判定された場合は指摘にせず、`_Item.notes` から注意事項に記録する（仕様 9.6）。
8. 並行処理の間は、文献ごとの作業領域（`_Item`）だけを書き換え、最後に文献の順に指摘と確認結果をまとめる（結果の順序は並列数によらない）。
9. 対応する文献がない引用、引用されていない文献、引用表記が 1 つもない場合も指摘にする（要確認と明記）。

### 4.6 Web 取得（`references.Fetcher`）

```
Fetcher(agent, cfg)      … agent.configured でなければ ValueError。User-Agent と robots の名称は agent から
fetch(url, counter)
 ├─ キャッシュにあれば返す（件数に数えない）
 ├─ HostCounter.take(host) が偽 → blocked="cap"（キャッシュしない）
 └─ _fetch(url): 最大 5 回のリダイレクトを手動で処理
      各段階で: 取得しないサイト（excluded_hosts。サブドメインを含む）→ スキームとポート（80/443）→ robots.txt → GET（allow_redirects=False）
      3xx → Location をたどる（次の段階でも同じ確認）
      2xx → 最大 max_download_bytes まで読み、HTML / PDF / テキストを本文に変換
      4xx/5xx → 失敗として返す（再試行しない）
```

- 並行取得: `fetch()` は取得元のホスト（`netloc`）ごとのロック（`_host_lock("host:…")`）を取ってから処理するので、同じサイトへの取得は常に 1 本ずつになる。robots.txt の取得もサイトごとのロックで 1 回に限る。キャッシュ・`HostCounter` はスレッド安全。
- `_wait(host)`: ホストごとに最後の送信時刻を管理し、`delay = max(MIN_PER_HOST_DELAY, 設定値)` 秒の間隔を空ける。`MIN_PER_HOST_DELAY` は 1.0 で、設定では下回れない。
- robots.txt はホストごとに 1 回取得してキャッシュする。401/403 なら全面禁止、その他の 3xx 以上は制限なしとして扱う（標準ライブラリの慣習に合わせた）。
- Crossref: `_crossref_lock` で同時 1 本に制限し、429 では `Retry-After`（なければ 5 秒×試行回数）待って最大 3 回試行する。`X-Rate-Limit-*` ヘッダがあれば、次の送信時刻をそれに合わせて遅らせる。
- `ALLOWED_PORTS` と `MIN_PER_HOST_DELAY` はクラス属性・モジュール変数で、テストでのみ差し替える。
- 1 文書あたりの同一サイトの上限は `Config.max_per_host`（`references.max_per_host`、0 なら `agent.published_max_pages × 2`）。`refcheck.check_references()` が文書ごとに `HostCounter` を作る。

### 4.7 LLM の呼び出し（`llm.LLMClient`）

- 複数サーバ: `base_url` をコンマで区切った `LLMConfig.base_urls` を持つ。`_acquire()` は処理中の件数が最も少ないサーバ（同数なら順番）を選ぶ。接続エラー・一時エラーのサーバは、その呼び出しの中では避けて別のサーバで直ちに再試行し、すべてのサーバで失敗したときだけ待つ。ログの task 名に送信先を付ける。`check_connection()` は全サーバを確認する。
- 入力の切り捨ての検出: `_content()` が呼び出しごとに（task, 送った文字数, `usage.prompt_tokens`）を `LLMClient.records` に記録し、`suspect_truncations(since)` が同じ実行の中の比較（上位 1/4 の比率の半分未満）で疑わしい呼び出しを返す。`Reviewer.review_student()` が学生ごとに確かめ、注意事項と `warning` イベントにする。`check_context(chars)` は `--validate --check-context` 用（合言葉を先頭に置いた長い依頼）。
- `chat()`: 取り消しを確認してから送信する。`json_mode` が有効なら `response_format` を付け、サーバが 400/422 を返したら以後は付けない（試行回数に数えない）。接続エラー・408/409/429/5xx は待ち時間を倍にしながら `max_retries` 回まで再試行する。ただし、エラー応答の本文が出力の上限による打ち切りを示す（`is_truncation_error()`: `finish_reason=length`、`structured_output_failed` など）場合は再試行せず `LLMTruncated` を送出する（temperature を上げた送り直しは `chat_json()` が行う）。引数 `temperature` があれば `llm.temperature` の代わりに送る。200 応答の `finish_reason == "length"` は警告する。
- `_post()`: 要求を別スレッドで送り、0.2 秒ごとに取り消しを確認する。取り消されたら応答を待たずにセッションを閉じて `Cancelled` を送出する（Ctrl+C がすぐ効くようにするため）。
- `usage` は成功した呼び出し（`calls`）と失敗した呼び出し（`failed`）を分けて数える。
- `chat_json()`: `parse_json()`（`<think>` の除去、コードフェンス、前後の文章、末尾カンマに寛容）。応答が出力の上限で切れていた（スレッドごとに記録した `finish_reason` が `length`）場合は再要求せず、`salvage_json()` で最後まで書かれた要素だけを取り出して `_partial: True` を付けて返す（何も救えなければ `LLMTruncated`）。それ以外の解析の失敗は、直前の出力を添えて 1 回だけ再要求し（task 名に `:retry`）、それでも失敗したら同じく救出を試みる。以上の 1 回分（`_chat_json_once()`）が `LLMTruncated` で終わったら、temperature を `raised_temperature()`（t + (1 − t) × `TEMPERATURE_STEP`、p = 0.3）で上げて最大 `TEMPERATURE_RETRIES`（2）回送り直す（task 名に `:t1` / `:t2`。`base_task()` で元の task に戻せる）。送り直した依頼は `temperature_retries`（task、回数、最後の temperature、答えが得られたか）に記録し、`Reviewer.review_student()` が、答えが得られた依頼を運用者向けの注意に、得られなかった思考だけの呼び出し（`thinking_exhausted` から送り直しで救えた task を除いたもの）を運用者向けの注意と学生向けの注意事項に書く。p と回数は設定にしない（仕様 7.4）。
- `salvage_json()`: 文字列の内外を追い、配列の要素の区切り（`,` の直前）と閉じ括弧の直後を「要素が完結した位置」として記録し、最も後ろの位置で切って開いた括弧を閉じる。途中まで書かれた要素は捨てる。
- `recorder`（`logging.save_llm_io`）は、成功した呼び出しに加えて、失敗した呼び出しのエラー応答も記録する。
- `recorder`: `logging.save_llm_io` が有効なとき、`Reviewer` が学生ごとに設定し、`llm/NNN_<task>.json` に依頼と応答を保存する（画像データは除く）。
- `usage`: 呼び出し回数・トークン数・所要時間を累計し、実行のまとめに記録する。

## 5. LLM のタスク一覧

テストの `FakeLLM` は task 名の接頭辞で応答を選ぶため、task 名は変えないこと。

| task | プロンプト（`prompts.py`） | 出力の主なキー | 呼ぶ場所 |
|---|---|---|---|
| `structure{n}` | `structure_messages()` | headings（para, level, title）, captions（para, kind, label, title） | 抽出の直後（仕様 6.3）。段落の一覧が長い場合は分けて送る |
| `notes{n}:terms` | `notes_messages(kind="terms")` | terms（表記ごとに 1 件: term, form, locs, defined_at）, abbreviations（abbr, full, defined_at） | 第1段階 |
| `notes{n}:facts` | `notes_messages(kind="facts")` | summaries, facts, claims | 第1段階 |
| `<notes の task>.1` / `.2` | 同上（範囲を半分にして） | 同上 | 読書メモの応答が切れたとき |
| `review{n}` | `review_messages()` | findings, citations, cross_issues または summary, more | 第2段階 / simple モード |
| `<review の task>:more{k}` | `review_messages(already=...)` | 同上（続きの分） | 続きの依頼（仕様 7.4） |
| `<review の task>.1` / `.2` | 同上（範囲を半分にして） | 同上 | 応答が切れて何も救えないとき（仕様 7.4） |
| `consistency:global` | `global_check_messages()` | candidates | 第3段階 |
| `consistency:verify{n}` | `verify_messages()` | results（index, confirmed, aspect, 位置, quote, problem, suggestion） | 第3段階 |
| `references:parse{n}` | `parse_refs_messages()` | references | 参考文献 |
| `references:verify:{label}` | `ref_verify_messages()` | source_matches_reference, results（verdict） | 参考文献 |
| `rubric` / `rubric:retry` | `rubric_messages()` | criteria, overall, comment | ルーブリック評価（コメントの字数が目安の 0.7〜1.4 倍から外れたら 1 回再要求） |
| `connection-check` | — | — | `--validate`（`check_connection()`。`GET /models` で名前を照合し、短い依頼を必ず 1 回送る） |
| （task なし） | — | — | `--validate --check-context`（`check_context()`。本文の最大文字数の依頼の先頭に合言葉を置き、答えさせる） |

プロンプトは共通して、プロファイルのシステムプロンプト、評価観点（id・名前・指示）、位置の書き方（`location_rule(doc, kind)`。文書の種類と依頼の種類で変わる。`notes`: メモの位置は `@番号` の文字列／`review`: `page`・`para` の欄、文に目印を書かない）、出力形式の JSON の例を含む。指摘の応答の形式に位置の手がかり（location）の欄はない。

## 6. 出力と記録

- すべてのファイル出力は `RunPaths.write_json / write_text / write_bytes` または `RunPaths.record()` を通す。これにより、ログへの記録（「〜を出力: パス」）と `file_written` イベント（kind: result / summary / intermediate / source / llm）が必ず行われる。
- 結果ファイルと summary.csv、`_work` のファイルは `workspace.atomic_write()` で、同じフォルダの一時ファイル（`.<名前>.<pid>.<thread>.tmp`）に書いてから `os.replace()` で置き換える。短い内容で上書きしてもファイルが縮まない共有フォルダでも古い内容が残らず、書き込み中に止まっても壊れたファイルが残らない。
- `report.student_markdown()`: 先頭に YAML の front matter（学籍番号、ファイル、状態、評価日時、プロファイル、モデル、実行ID、件数、ルーブリック評価）、本文は Word と同じ構成。表のセルは `_md_cell()` で `|` をエスケープし、改行を `<br>` にする。
- `report.student_docx_bytes()` / `write_student_docx()`: A4 横、余白 1.8cm、フォントは游ゴシック（東アジア文字も指定）。表は見出し行に色を付けて、ページをまたぐときに見出し行を繰り返す。
- 指摘の「同様の箇所」: `Finding.others`（例の位置、最大 `review.similar_examples`）があれば、`Finding.problem_text` が問題点の末尾に見直しを促す一文を付け、位置の欄に「同様の箇所あり」を付ける。
- `report.summary_rows()`: ルーブリックがない場合は規準・総合評価・コメントの列を作らない。`write_summary_csv()` は BOM 付き UTF-8。

## 7. 進捗イベントと CLI（仕様 14.2 の実装）

- `Events.emit(event, **data)` は `event`、`time`（ISO 8601、タイムゾーン付き）、`run_id` を付けて通知先を呼ぶ。通知はロックで直列化する。
- CLI の `--events jsonl` では、通知先が 1 行 1 JSON を標準出力に書いてフラッシュする。人向けのログは標準エラー出力とログファイルだけに出す。
- 取り消し: `_install_cancel()` が SIGINT ハンドラ（2 回目は強制終了）と、標準入力を読むデーモンスレッド（`cancel` 行で取り消し）を設定する。`CancelToken.sleep()` は待機中でも取り消しに反応する。
- 終了コード: 0 正常 / 1 入力・設定の誤り / 2 致命的なエラー / 3 取り消し。
- `_utf8_stdio()` で標準出力・標準エラー出力を UTF-8 にする（Windows 対策）。

## 8. エラー処理

| 発生箇所 | 扱い |
|---|---|
| 設定・プロファイル等の読み込み | `ConfigError` などを CLI で捕捉し、終了コード 1 |
| 抽出（`ExtractionError`） | その学生をエラーとして記録 |
| LLM（`LLMError`） | 再試行後もだめならその学生をエラーとして記録 |
| 第3段階の一部の呼び出し | 警告を記録して続行（候補抽出の失敗、裏付けのバッチ単位の失敗） |
| 参考文献 1 件の確認 | 警告と `RefCheck.note` に記録して次の文献へ |
| 取り消し（`Cancelled`） | 学生単位の捕捉を素通りし、`run()` で停止処理 |
| 実行全体の想定外の例外 | `run()` で捕捉し、状態を error、終了コード 2 |

## 9. 拡張のしかた

| 拡張 | 方法 |
|---|---|
| 評価観点・プロンプトの追加 | `profiles/<名前>.yaml` を追加（カレントの `./profiles/` も可）。コードの変更は不要 |
| 表記ルール | `style_rules/<名前>.yaml` を追加 |
| 対象ファイル形式の追加 | `extract.py` に `_extract_<形式>()` を追加し、`extract()` の分岐と `review.extensions` の既定値に加える。Block の列と has_pages / unit を正しく設定すれば、以降の処理はそのまま使える |
| 出力形式の追加（Excel など） | `report.py` に関数を追加し、`runner.run()` から呼ぶ。出力は必ず `RunPaths.record()` で記録する |
| 別の入口（サーバ方式など） | `runner.run()` を呼び、`on_event` と `CancelToken` を渡す |
| LLM の種類 | OpenAI 互換でないサーバに対応する場合は、`ChatModel` を満たすクラスを作り `run(llm=...)` に渡す |

## 10. テスト

| ファイル | 内容 |
|---|---|
| `tests/conftest.py` | `FakeLLM`（task 名で応答）、テスト用のローカル HTTP サーバ（`web` フィクスチャ。ポート制限と間隔をテストでのみ緩める）、docx / pdf の生成 |
| `test_extract.py` | 形式ごとの抽出、位置の表記、分割 |
| `test_llm.py` | JSON の取り出し、JSON モードの自動無効化、認証ヘッダ、再試行、複数サーバ（指定の形式、振り分け、別サーバでの再試行、接続確認） |
| `test_notes.py` | 位置の解釈、メモの統合・圧縮、表記ゆれ・表記ルールの検出、用語一覧 |
| `test_references.py` | 見出し検出、URL・DOI、引用の対応付け、User-Agent、robots.txt、ポート制限、リダイレクト、403、件数の上限、PDF、取得しないサイト、識別情報が未設定のときの無効化、運用者の設定と説明ページの一致（`local/lab/` がある場合のみ）、テンプレートの User-Agent の形、同一サイトは 1 本ずつ・違うサイトは同時に取得、提供資料の対応付け、`refs/` の検出 |
| `test_pipeline.py` | 提供資料を使い Web に取りに行かないこと、全体の流れ（ルーブリックの有無、複数ファイル、エラーの分離、取り消し、`_work` の構成、ログ、イベント、notes / simple モード） |
| `test_cli.py` | 一覧・dry-run の JSON、設定の誤り、API キーの伏せ字、子プロセスでの標準入力による取り消し |
| `test_examples.py` | `examples/` の設定・プロファイル・表記ルール・ルーブリックが読み込めること、マニュアル（profile.md、style-rules.md、rubric.md）の「ファイル: …」の例がファイルと一致すること（抜粋は除く） |
| `test_pipeline.py`（出力の量の制御） | 続きの依頼で指摘を集める、切れた応答で範囲を分ける・メモを作り直す、同様の箇所の表示（Markdown・Word）、結果ファイルの置き換え、Markdown の表のエスケープ |
| `test_llm.py`（追加） | 打ち切りのエラーを同じ条件では再試行せず temperature を上げて送り直す、送り直しの式、一部救える答えは送り直さない、取り消しで処理中の呼び出しを打ち切る、切れた 200 応答の救出、`salvage_json()`、失敗した呼び出しの記録 |

実際の LLM での品質（プロンプトの効果、JSON の遵守）は自動テストの対象外で、試行による確認が必要。
