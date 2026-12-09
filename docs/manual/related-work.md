# Kakikata Review 手法の背景と関連研究

Kakikata Review の仕組みは、新しい発明ではなく、すでに公開されている手法や一般的な作法を、学生の論文・レポートの指導という目的に合わせて組み合わせたものです。
この文書では、各手法の考え方の背景と、関連する研究・ツールを紹介します。仕組みそのものの説明は [システムの概要と動作原理](overview.md) を参照してください。

## 1. 長い文書をメモを取りながら読む（読書メモ方式）

### 1.1 Kakikata Review での使い方

文書を範囲ごとに順に読み、前の範囲のメモを引き継ぎながら読書メモを作ります（第1段階）。次に、範囲ごとに本文と文書全体のメモをあわせて LLM に渡し、指摘させます（第2段階）。最後に、メモを突き合わせて文書全体の矛盾の候補を挙げ、原文で確かめます（第3段階）。詳しくは [概要](overview.md) 5 章を参照してください。

### 1.2 背景

LLM が一度に扱える量には限りがあるため、長い文書を区切って処理し、範囲の間で情報を受け渡す手法が多く研究されています。

| 研究 | 内容 | Kakikata Review との関係 |
|---|---|---|
| ReadAgent（Lee ほか、2024） | 人が長い文章を読むときのように、文書をまとまりに分けて要点の記憶（gist memory）に圧縮し、必要なときに原文に戻って詳細を確かめる | 「メモを取りながら読み、必要に応じて原文を確かめる」という考え方 |
| Chain of Agents（Zhang ほか、2024） | 複数の LLM（エージェント）が範囲ごとに順に読み、前の担当者のまとめを引き継いで、最後にまとめ役が統合する | 前のメモを引き継いで順に読む第1段階 |
| Rethinking Document Indexing for LLM-based Analysis（2026） | 1 回目に範囲ごとに読みながら統合した記録を作り、2 回目にその記録を参照して各範囲を読み直す。範囲を単独で読むと、別の範囲で導入された対象と結び付けられないことを指摘 | 第1段階（メモ）→ 第2段階（メモを参照した精読）の構造 |
| 文書全体で用語を統一する研究（長文翻訳など） | 用語集を作って範囲ごとに渡し、文書全体で用語の一貫性を保つ | 用語・表記のメモと、表記ゆれの確認 |
| 設計書の LLM レビューの研究（2025） | 節や表をまたぐ整合性の確認は LLM が苦手で、用語の不統一がよくある欠陥と報告 | 第3段階で、文書全体の整合性を別に確かめる理由 |

Kakikata Review の工夫は、校閲の目的に合わせてメモの項目（用語の表記と位置、略語の定義位置、数値、図表の参照など）を決めた点です。また、メモに記録した位置を使って原文を取り出し、全体の矛盾の候補を確かめてから指摘にしています。

### 1.3 関連研究との違い

関連研究で実現されていて、Kakikata Review にはないもの:

- **必要に応じて原文に戻る**：ReadAgent は、課題を解く途中で LLM 自身が判断して原文のページを読み直します。Kakikata Review が原文に戻るのは第3段階で候補を確かめるときだけで、読む位置はメモから機械的に決めます。精読の途中で LLM が自由に原文の別の箇所を読みに行く仕組みはありません。
- **使う文脈を選ぶ**：Loong は、要約・用例・固有表現の記録から、翻訳に使う文脈を範囲ごとに選びます（選び方は強化学習で学習）。Kakikata Review は、メモ全体を入力の予算に収まるまで簡潔にして、どの範囲にも同じものを渡します。
- **読んだ結果の再利用**：Rethinking Document Indexing for LLM-based Analysis は、文書を要約の階層（索引）に整理し、多くの質問に全文を読み直さずに答えます。Kakikata Review はレビューのたびに文書を読み直し、メモを別の実行で再利用しません（同じ文書に繰り返し質問する用途を想定していないため）。
- **表の理解と複数の文書の間の整合性**：設計書の LLM レビューの研究（Fukuda ほか）は、表を含む設計書を LLM に理解させる工夫をし、複数の設計書の間で設計項目と記述の整合性を確かめています。Kakikata Review は表を 1 行ずつ文字として渡すだけで、整合性を確かめるのも 1 つの提出物の中だけです。

Kakikata Review で実現していて、関連研究の主な対象ではないもの:

- 上の研究の多くは、質問応答・要約・翻訳などの課題で、答えの質を評価しています。Kakikata Review は、問題の箇所を位置（ページ・段落）と対象の文言で示し、改善案を付けて学生に返す、校閲の用途に合わせています。

## 2. 指摘を原文で確かめる

### 2.1 Kakikata Review での使い方

第3段階では、メモから挙がった矛盾の候補ごとに、該当する位置の原文を LLM に示して、本当に問題かを判断させます。確認できたものだけを指摘にします。

### 2.2 背景

LLM の出力をそのまま使わず、別の手順で確かめ直してから採用する手法は、LLM の誤り（いわゆる幻覚）を減らす一般的な方法として広く使われています。

- **Chain-of-Verification**（Dhuliawala ほか、2023）：LLM がまず回答を作り、次にその回答を確かめる質問を立てて独立に答え、最後に修正した回答を出す。
- **原文を根拠にした確認**：要約や抽出の結果を原文と照らし合わせて確かめる手法は、検索拡張生成（RAG）や事実確認の研究で一般的です。

### 2.3 関連研究との違い

Chain-of-Verification は、確かめるための質問を LLM 自身が立て、すべての回答を確かめ直します。Kakikata Review が原文で確かめ直すのは、第3段階の文書全体にまたがる問題の候補だけです。第2段階（精読）で出た指摘は、確かめ直さずにそのまま使います。

## 3. 引用内容と参考文献の照合

### 3.1 Kakikata Review での使い方

本文中の引用箇所と参考文献を対応付けます。文献の本文は、教員が用意した資料、Web、Crossref の順に入手し、引用内容と一致しているかを LLM に判定させます。詳しくは [概要](overview.md) 6 章を参照してください。

### 3.2 背景

文献が実在するか、引用した内容が出典に支えられているかを確かめる研究とツールは、LLM の普及とともに急速に増えています。

| 研究・ツール | 内容 |
|---|---|
| SourceCheckup（Wu ほか、Nature Communications 2025） | LLM の回答の各文が、引用した出典の本文に支えられているかを LLM で判定する。医師による判定とほぼ同じ水準で一致したと報告 |
| RefVerifier（2026） | 原稿で引用された文献に限って全文を取得し、主張を支える箇所を探す |
| DeepSciVerify、CiteAudit など（2026） | 科学論文の主張と引用の対応を LLM で確かめる |
| CheckIfExist、CiteCheck など（2026） | Crossref、Semantic Scholar、OpenAlex などで、文献の実在と書誌情報を確かめる |
| 文献リストと本文の引用の対応の確認 | 引用のない文献、文献のない引用を指摘する機能は、Turnitin などの教育向けツールにもある |

Kakikata Review の工夫は運用面にあります。

- **提供資料を優先する**：教員が用意した文献の本文を優先して使います。Web で取得できない書籍や有料の論文も照合できます。
- **取得の約束を守る**：Web 取得では、運用者が公開した説明ページの約束をプログラムで守ります（4 章）。

### 3.3 関連研究との違い

関連研究で実現されていて、Kakikata Review にはないもの:

- **文献の実在と書誌情報の確認**：CheckIfExist、CiteCheck、CiteAudit、RefVerifier は、Crossref、Semantic Scholar、OpenAlex などの学術データベースと照らし合わせて、文献が実在するか、著者・題名・年などの書誌情報が正しいかを確かめます。CiteCheck は書誌情報の誤りの程度も判定します。Kakikata Review は Crossref だけを使い、見つからないことを指摘にしないため、架空の文献や書誌情報の誤りは見分けられません（書式の不備や項目の欠落は、LLM が文献リストを読んで指摘します）。
- **全文の入手**：RefVerifier は、文献を公開されている全文の PDF に結び付けて入手します。Kakikata Review は、文書に書かれた URL・DOI のページだけを取得し、別の場所にある全文を探しに行きません（説明ページの約束のため）。
- **根拠の箇所の提示**：RefVerifier は、判定の根拠になった文献中の箇所を特定して示します。Kakikata Review の照合結果は、判定と説明だけで、根拠の箇所は示しません。
- **段階的な確認**：DeepSciVerify は、まず抄録で判定し、判断できないものだけ全文の該当箇所を調べます。Kakikata Review は、入手できた本文（取得したページ、提供資料、Crossref の抄録のいずれか）で 1 回判定します。

Kakikata Review で実現していて、関連研究の主な対象ではないもの:

- 上の研究の多くは、LLM が生成した文章や学術論文の引用を対象に、英語の学術文献を確かめています。Kakikata Review は、日本語の学生のレポートを対象に、Web ページや書籍など学術論文以外の資料も、教員が用意した資料（`refs/`）を含めて照合します。
- 参考文献の一覧を作らず「参考：〇〇」と URL だけを書いたレポートでも、出典表示を直前の本文と結び付けて照合し、出典の示し方の不備を指摘します。

## 4. Web サイトに配慮した取得

### 4.1 Kakikata Review での使い方

文書に書かれた URL・DOI のページだけを取得します。取得の前に robots.txt を確認し、同じサイトへは 1 本ずつ 1.0 秒以上の間隔を空けます。エージェント名と説明ページの URL を名乗ってアクセスします。詳しくは [運用マニュアル](operation.md) 2 章を参照してください。

### 4.2 背景

- **Robots Exclusion Protocol**（RFC 9309、2022）：サイトが robots.txt で、自動アクセスの可否を示すための標準。
- **User-Agent による名乗り**と、アクセスの間隔を空けることは、ウェブクローラの一般的な作法です。
- **Crossref REST API**：DOI の書誌情報を提供する公開の API。Kakikata Review は連絡先を付けない公開の枠（public pool）を、1 秒に 1 件、同時に 1 本までで使います。

## 5. 表記ゆれと表記ルールの確認

### 5.1 Kakikata Review での使い方

長音の有無、全角・半角、送り仮名などの表記ゆれを、LLM の判断に加えてプログラムでも機械的に検出します。表記ルールのファイルに書いた規則（例：「下さい」→「ください」）への違反も検出します。

### 5.2 背景

表記ゆれの検出は、日本語の文書校正ツール（ワープロの校正機能、専用の校正ソフト、契約書の確認サービスなど）で長く使われてきた、一般的な機能です。

## 6. ルーブリックによる評価とフィードバック

### 6.1 Kakikata Review での使い方

ルーブリックを指定した場合だけ、規準ごとのレベルと根拠、総合評価、コメントを作ります。

### 6.2 背景

文章の自動採点（Automated Essay Scoring）は長い研究の歴史があり、近年は LLM を使ってルーブリックに沿った評価とフィードバックを作る研究が多数あります。研究では、LLM の評価は人の評価と完全には一致しないことも報告されています。たとえば「LLMs Do Not Grade Essays Like Humans」（2026）は、LLM を人と同等の採点者として扱うことには否定的です。
Kakikata Review は、評価を教員が確認する前提で作っています。ルーブリックがなければ評価を出しません。

### 6.3 関連研究との違い

- 「Using Large Language Models for Automated Grading of Student Writing about Science」（Impey ほか）では、LLM が自分でルーブリックを作ることも試しています。Kakikata Review は、教員が用意したルーブリックだけを使います。
- 「LLMs Do Not Grade Essays Like Humans」は、LLM は人に比べて、短く展開の乏しい文章を高く、軽い文法・綴りの誤りを含む長い文章を低く採点する傾向があると報告しています。Kakikata Review のルーブリック評価でも同じ傾向が出るおそれがあるため、教員が確認してください。

## 7. Kakikata Review の位置づけ

| 観点 | 内容 |
|---|---|
| 目的 | 学会の査読や業務文書の校正ではなく、学生が論文・レポートの書き方を学ぶための、教員の確認作業の支援 |
| 運用 | 学校や研究室などで管理するローカル LLM を使い、学生の文書を外部のサービスに送らない |
| 処理 | ワークディレクトリの学生全員分を一括で処理し、学生ごとの結果ファイル（Markdown / Word）と一覧の CSV を作る |
| 組み合わせ | 書き方の指摘、文書全体の整合性の確認、引用内容の照合を、1 回の実行でまとめて行う |

ここに挙げた研究は、いずれも文章（テキスト）を対象としており、図表や数式の中身と本文の記述の対応を確かめるものはありません。Kakikata Review でも未対応です（[概要](overview.md) 2.2）。

個々の手法は上に挙げた研究・ツールと同じ系統の公知の手法です。Kakikata Review は、それらを教育の目的に合わせて組み合わせ、使いやすくまとめたソフトウェアです。

## 参考文献

1. K.-H. Lee, X. Chen, H. Furuta, J. Canny, I. Fischer. A Human-Inspired Reading Agent with Gist Memory of Very Long Contexts. Proceedings of the 41st International Conference on Machine Learning (ICML 2024), PMLR 235, pp. 26396–26415, 2024. https://proceedings.mlr.press/v235/lee24c.html
2. Y. Zhang, R. Sun, Y. Chen ほか. Chain of Agents: Large Language Models Collaborating on Long-Context Tasks. Advances in Neural Information Processing Systems 37 (NeurIPS 2024), pp. 132208–132237, 2024. https://doi.org/10.52202/079017-4202
3. D. Pham, Z. Xu, S. Dong, H. Gong, L. Ma. Rethinking Document Indexing for LLM-based Analysis. Conference on Innovative Data Systems Research (CIDR 2027) 採録予定. arXiv:2611.31679, 2026. https://arxiv.org/abs/2611.31679
4. T. Fukuda, T. Nakagawa, K. Miyazaki, S. Tokumoto. Development of Automated Software Design Document Review Methods Using Large Language Models. 2025 IEEE International Conference on Software Analysis, Evolution and Reengineering (SANER 2025), pp. 91–101, 2025. https://doi.org/10.1109/SANER64311.2025.00017
5. Y. Wang, X. Liu, D. F. Wong ほか. Loong: A Human-Like Long Document Translation Agent with Observe-and-Act Adaptive Context Selection. Proceedings of the 2026 Conference on Empirical Methods in Natural Language Processing (EMNLP 2026), pp. 7574–7600, 2026. https://doi.org/10.18653/2026.emnlp-main.329
6. S. Dhuliawala, M. Komeili, J. Xu ほか. Chain-of-Verification Reduces Hallucination in Large Language Models. Findings of the Association for Computational Linguistics: ACL 2024, pp. 3563–3578, 2024. https://doi.org/10.18653/v1/2024.findings-acl.212
7. K. Wu, E. Wu, K. Wei ほか. An automated framework for assessing how well LLMs cite relevant medical references. Nature Communications, 16, 3615, 2025. https://doi.org/10.1038/s41467-025-58551-6
8. S. Mocan, F. Angermeir, M. Kreitz. RefVerifier: Semi-Automated Reference Claim Verification for Scientific Manuscripts. Proceedings of the 1st International Workshop on Automated Techniques for Integrity and Quality in Software-Engineering Research (ATIQSER 2026), pp. 15–21, 2026. https://doi.org/10.1145/3844135.3845866
9. S. Sadeghi, K. Khajavi, R. Adhikari, A. Tessier. DeepSciVerify: Verifying Scientific Claim–Citation Alignment via LLM-Driven Evidence Escalation. arXiv:2605.27710, 2026. https://arxiv.org/abs/2605.27710
10. K. Shi, W. Sun, Z. Zhang ほか. CiteAudit: You Cited It, But Did You Read It? A Benchmark for Verifying Scientific References in the LLM Era. arXiv:2602.23452, 2026. https://arxiv.org/abs/2602.23452
11. D. Abbonato. CheckIfExist: Detecting Citation Hallucinations in the Era of AI-Generated Content. arXiv:2602.15871, 2026. https://arxiv.org/abs/2602.15871
12. K. Khajavi, S. Sadeghi, R. Adhikari, A. Tessier. CiteCheck: Retrieval-Grounded Detection of LLM Citation Hallucinations in Scientific Text. Proceedings of the 1st Workshop on Grounding Language Models: Learning Faithfully and Efficiently (GroundLM 2026), pp. 779–795, 2026. https://doi.org/10.18653/2026.groundlm-1.58
13. M. Koster, G. Illyes, H. Zeller, L. Sassman. Robots Exclusion Protocol. RFC 9309, 2022. https://www.rfc-editor.org/rfc/rfc9309
14. Crossref REST API. https://www.crossref.org/documentation/retrieve-metadata/rest-api/
15. J. G. Mathew, S. Taher, A. Kundu, D. Barbosa. LLMs Do Not Grade Essays Like Humans. Computers and Education: Artificial Intelligence, 11, 100666, 2026. https://doi.org/10.1016/j.caeai.2026.100666
16. C. Impey, M. Wenger, N. Garuda, S. Golchin, S. Stamer. Using Large Language Models for Automated Grading of Student Writing about Science. International Journal of Artificial Intelligence in Education, 35(4), pp. 1825–1859, 2025. https://doi.org/10.1007/s40593-024-00453-7
