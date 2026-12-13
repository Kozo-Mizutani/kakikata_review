"""LLM へのプロンプトの組み立て。出力はすべて JSON オブジェクト。"""
from __future__ import annotations

import json
from typing import Any

from .chunking import Chunk
from .extract import Document
from .llm import image_part
from .profiles import Profile, Rubric, StyleRules

# ---------------------------------------------------------------- 共通部品


# 指摘の文は学生が読む。内部の仕組み（読書メモ、位置の目印）に触れさせない
PROSE_RULE = ("- problem・suggestion は学生が読む文です。読書メモには触れず、@番号 や段落番号も書かないでください。"
              "ほかの箇所に触れる場合は、節の見出しや図表の番号、その箇所の文言で示してください。")

MARKER_NOTE = ("@番号 は位置を示すための目印で、本文の一部ではありません。"
               "quote などに本文を写すときは目印を含めず、指摘の文（problem・suggestion）にも目印を書かないでください。")


def location_rule(doc: Document, kind: str = "review") -> str:
    """位置の書き方。kind = "notes"（読書メモ: 位置は @番号 の文字列）または "review"（指摘: page・para の欄）。

    位置は内部では段落番号（とページ）だけで扱い、LLM とのやり取りでは @番号 で示す。利用者向けの表記
    （節の見出しと節の中の段落）は結果ファイルを作るときに作る（仕様 8.3）。
    """
    if doc.has_pages and doc.unit:
        intro = f"本文はページごとに「=== p.X ===」で区切られ、各{doc.unit}の先頭に @番号（例: @12）が付いています。"
    elif doc.has_pages:
        intro = "本文はページごとに「=== p.X ===」で区切られています。"
    else:
        intro = f"本文の各{doc.unit}の先頭に @番号（例: @12）が付いています（ページ情報はありません）。"
    if kind == "notes":
        if not doc.unit:
            return intro + "メモの位置（loc・locs・defined_at）は「p.X」の形で書いてください（範囲は「p.3〜p.5」）。"
        return (intro + "メモの位置（loc・locs・defined_at）は、その段落の @番号 をそのまま書いてください（例: \"@12\"。"
                "範囲は \"@5〜@8\"）。@番号 は位置を示すための目印で、本文の一部ではありません。")
    if not doc.unit:
        return intro + "位置は page に X（文字列）を記入し、para は null としてください。"
    page = "page に X（文字列）" if doc.has_pages else "page を null"
    return intro + f"位置は {page}、para に @番号 の数字（整数）を記入してください。{MARKER_NOTE}"


def aspects_text(profile: Profile) -> str:
    return "\n".join(f"- {a.id}（{a.name}）: {a.instruction}" for a in profile.aspects)


def system_message(profile: Profile) -> dict[str, Any]:
    base = profile.system_prompt or "あなたは文書を丁寧に査読する専門家です。"
    return {"role": "system", "content": base + "\n出力は指定された形式の JSON オブジェクトのみとしてください。"
            "JSON には字下げや余分な改行を入れず、各項目は簡潔に書いてください。"}


def user_message(text: str, chunk: Chunk | None = None) -> dict[str, Any]:
    if not chunk or not chunk.images:
        return {"role": "user", "content": text}
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for loc, img in chunk.images:
        parts.append({"type": "text", "text": f"（{loc} の図・画像）"})
        parts.append(image_part(img.data, img.mime))
    return {"role": "user", "content": parts}


def _style_text(rules: StyleRules | None) -> str:
    if rules is None:
        return ""
    return "\n# 表記ルール（この文書が従うべき表記。違反は「誤植・表記」に相当する観点で指摘）\n" + rules.prompt_text() + "\n"


FINDING_SCHEMA = ('{"aspect": "観点id", "page": "3" または null, "para": 12 または null, '
                  '"quote": "本文から正確に抜き出した問題の文言（60字以内）", '
                  '"problem": "問題点", "suggestion": "改善案", '
                  '"others": ["同様の問題がある他の位置（例として最大3つ。なければ空）", ...]}')
CITATION_SCHEMA = ('{"ref": "本文中の引用表記（[3]、(山田, 2020) など）", "page": ..., "para": ..., '
                   '"quote": "引用している本文の文言（80字以内）", "claim": "その箇所で文献に基づいて述べている内容の要約"}')
# 読書メモは 2 つの依頼に分ける（仕様 7.3）。節・図表は文書の構造の読み取り（structure.py）と機械的な検出で作る。
# 出力形式の例は 1 行に詰めて書く（字下げつきの例を示すと、字下げつきで出力して出力の上限を浪費するモデルがあるため）
TERMS_SCHEMA = ('{"terms":[{"term":"用語の代表の表記","form":"実際に使われた表記","locs":["位置",...],"defined_at":"定義した位置 または null"},...],'
                '"abbreviations":[{"abbr":"略語","full":"正式名称 または null","defined_at":"正式名称を示した位置 または null"},...]}')
TERMS_RULES = """- 後で文書全体の表記ゆれ・用語の定義を確認するためのメモです。
- terms には、この範囲の専門用語・重要な用語のうち、表記が揺れうるもの（例: 「ユーザー」と「ユーザ」、「AI」と「ＡＩ」）と、
  定義や説明が必要なものを記録してください。表記ごとに 1 件とし、同じ用語の別の表記は term を同じにして別の件にしてください。
- 数値・人数・時間・金額・日付・割合と、それを含む語句（例: 「62 名」「100 秒」「週に 1 回」）は用語ではありません。記録しないでください。
- 一般的な語は記録しないでください。terms は重要なものから最大 {max_terms} 件、locs は主な位置を最大 3 つとしてください。
- abbreviations には、この範囲に現れた略語（英字の略語など）を最大 {max_abbr} 件記録してください。defined_at は正式名称や説明を示した位置です。"""

FACTS_SCHEMA = ('{"summaries":[{"loc":"位置の範囲（例: @1〜@12）","summary":"内容の要点（100字以内）"},...],'
                '"facts":[{"subject":"数値・事実の対象（例: 被験者数）","value":"値と単位","loc":"位置"},...],'
                '"claims":[{"claim":"重要な主張・結論（80字以内）","loc":"位置"},...]}')
FACTS_RULES = """- 後で文書全体の数値の矛盾・主張の食い違いを確認するためのメモです。
- summaries には、節（■ の見出し）ごと、または内容のまとまりごとに要点を記録してください（最大 {max_summaries} 件）。
- facts には、文書の別の箇所と食い違いうる重要な数値・事実（対象者の数、条件、結果の値、期間、回数など）を、対象と値の組で記録してください。
  同じ対象の値が範囲の中で複数回現れる場合は、それぞれ記録してください。細かい数値をすべて拾う必要はありません。重要なものから最大 {max_facts} 件としてください。
- claims には、研究の目的・結論・主要な主張を記録してください（最大 {max_claims} 件）。"""

NOTES_LIMITS = {"max_terms": 30, "max_abbr": 15, "max_summaries": 10, "max_facts": 40, "max_claims": 8}


def doc_header(doc: Document, chunk: Chunk | None, n_chunks: int) -> str:
    total = f"全{doc.page_count}ページ" if doc.has_pages else f"全{doc.blocks[-1].no if doc.blocks else 0}{doc.unit}"
    head = f"文書「{doc.path.name}」（{total}）"
    if chunk is not None and n_chunks > 1:
        head += f"の一部（{chunk.range_marker(doc)}、{chunk.index + 1}/{n_chunks}）"
    return head


# ---------------------------------------------------------------- 文書の構造（見出し・図表の題名）


def structure_messages(profile: Profile, doc: Document, outline: str, part: int, n_parts: int) -> list[dict[str, Any]]:
    part_note = f"（一覧の {part + 1}/{n_parts} 部分。前後の部分は別に送ります）" if n_parts > 1 else ""
    text = f"""以下は文書「{doc.path.name}」の各段落を 1 行ずつ示した一覧です{part_note}。
各行は「@番号 （字数） 段落の文字」の形で、長い段落は先頭と末尾だけを「…」でつないでいます。
〔 〕内は Word の書式から取れた手がかりで、取れた場合だけ示しています。

# 一覧
{outline}

# 指示
- 文書の構成を読み取り、章・節などの見出しの段落と、図・表の題名（キャプション）の段落を挙げてください。
- 見出しは、書式が本文と同じこともあります。書式の有無だけで判断せず、番号の付け方とその続き方、語の意味、
  前後の段落との関係（見出しの後に本文が続く）から判断してください。書式が本文と違っても、強調しただけの 1 文は見出しではありません。
- 箇条書きの項目、表の行、本文の文は見出しではありません。「1)」「(1)」のように続けて並ぶ番号は、箇条書きのことが多いです。
- level は見出しの階層です（章 = 1、節 = 2、項 = 3。文書の表題は 0）。参考文献・謝辞・付録の見出しも挙げてください。
- 文書の言語は問いません（日本語・英語など）。
- title には、その段落の先頭の文字をそのまま書いてください（後で段落と照合します）。
- para には行の先頭の @番号 の数字を書いてください。

# 出力形式（JSON のみ。字下げ・改行なし）
{{"headings":[{{"para":7,"level":1,"title":"第 1 章　はじめに"}}],"captions":[{{"para":40,"kind":"図","label":"図1","title":"図 1　システムの構成"}}]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


# ---------------------------------------------------------------- 第1段階：メモ取り


def notes_messages(profile: Profile, doc: Document, chunk: Chunk, n_chunks: int, kind: str,
                   prev_terms: str = "") -> list[dict[str, Any]]:
    """読書メモの依頼。kind = "terms"（用語・略語）または "facts"（要約・数値・事実・主張）。"""
    if kind == "terms":
        prev = (f"\n# 前の範囲までに記録した用語・略語\n{prev_terms}\n"
                "- 前の範囲の用語がこの範囲で別の表記で現れた場合は、term を前の範囲と同じにして、その表記を記録してください。\n"
                ) if prev_terms else ""
        rules, schema, what = TERMS_RULES.format(**NOTES_LIMITS), TERMS_SCHEMA, "用語・略語"
    else:
        prev = ""
        rules, schema, what = FACTS_RULES.format(**NOTES_LIMITS), FACTS_SCHEMA, "要約・数値・事実・主張"
    # 並べ方は、指示が先、本文が最後（これまでの検証で複数のモデルで確かめた形。仕様 7.3）
    text = f"""以下は{doc_header(doc, chunk, n_chunks)}です。この範囲を読み、読書メモ（{what}）を作成してください。
{location_rule(doc, "notes")}
{prev}
# 指示
{rules}
- 位置（loc・locs・defined_at）は上の位置の書き方に従ってください。

# 本文
{chunk.text}

# 出力形式（JSON のみ。字下げ・改行なし）
{schema}"""
    return [system_message(profile), user_message(text, chunk)]


# ---------------------------------------------------------------- 第2段階：精読（読書メモ方式）／単純レビュー


def review_messages(profile: Profile, doc: Document, chunk: Chunk, n_chunks: int, *,
                    notes_text: str = "", full_text: str = "", context_head: str = "",
                    style: StyleRules | None = None,
                    want_cross: bool = False, max_findings: int = 30,
                    already: list[str] | None = None) -> list[dict[str, Any]]:
    """チャンクのレビュー。

    already を渡すと「続きの依頼」になる（すでに挙げた指摘・引用箇所を示し、それ以外を求める）。
    """
    ctx = ""
    if full_text:
        ctx += f"\n# 文書全体（文脈。指摘は担当範囲のみ）\n{full_text}\n"
    if notes_text:
        ctx += f"\n# 文書全体の読書メモ（前後の内容・用語・数値の参照用）\n{notes_text}\n"
    if context_head and not full_text:
        ctx += f"\n# 文書の冒頭（文脈把握用。評価対象外）\n{context_head}\n"

    # 指摘を先に出させる。引用箇所を先にすると、引用箇所を書き終えたところで指摘を少なく済ませるモデルがあった
    # （検証: gemma4）。応答が切れて引用箇所が失われても、番号方式の引用表記は本文から機械的に拾う（refcheck）
    keys = [f'"findings": [{FINDING_SCHEMA}, ...]', f'"citations": [{CITATION_SCHEMA}, ...]']
    rules = [
        "- 各観点について問題箇所を指摘してください。問題がない観点は指摘不要です。",
        "- 確実に問題があると判断できる箇所のみを指摘し、推測による水増しはしないでください。",
        "- quote は本文から一字一句そのまま抜き出してください。",
        "- 同じ種類の問題（同じ表記の誤り・同じ語の誤用・同じ記号の使い方など）が複数の箇所にある場合は、"
        "1件にまとめてください。最初の箇所を代表例として page・para・quote に書き、ほかの箇所の位置を例として"
        "最大3つ others に書いてください。すべての箇所を列挙する必要はありません（学生自身に見直してもらいます）。",
        "- 重要な問題から順に書いてください。",
        f"- 1回の出力に書く指摘は最大{max_findings}件としてください。それ以上ある場合は、重要なものから{max_findings}件を書き、"
        "more を true にしてください（残りは続けて依頼します）。すべて書けた場合は more を false にしてください。",
        "- 参考文献を引用・参照している箇所は、すべて citations に列挙してください。",
        PROSE_RULE,
    ]
    if notes_text:
        rules.append("- 読書メモを参照し、範囲外の記述（定義・数値・用語の表記・図表）との食い違いも確認してください。")
    if want_cross:
        keys.append('"cross_issues": [{"type": "表記ゆれ|数値の矛盾|図表番号|略語・用語|主張の矛盾|その他", '
                    '"description": "範囲をまたぐ整合性の問題の疑い", "locs": ["関係する位置", ...]}, ...]')
        rules.append("- 担当範囲と範囲外（読書メモ）の間の整合性の問題が疑われる場合は cross_issues に記録してください（後で原文を確認します）。")
    if not notes_text:
        keys.append('"summary": "この範囲の内容の要約（300字以内）"')
    if profile.extra_instructions:
        rules.append(profile.extra_instructions)
    keys.append('"more": false')
    cont = ""
    if already is not None:
        cont = ("\n# すでに挙げた指摘・引用箇所（続きの依頼です。これらは繰り返さないでください）\n" +
                ("\n".join(already) or "（なし）") + "\n")
        rules.insert(0, "- これは続きの依頼です。下の「すでに挙げた指摘・引用箇所」以外の指摘と引用箇所だけを出力してください。"
                        "残りがなければ findings と citations を空にし、more を false にしてください。")

    task = "範囲（担当範囲）" if n_chunks > 1 else "文書"
    # 並べ方は、指示が先、本文が最後（これまでの検証で複数のモデルで確かめた形。仕様 7.3）
    text = f"""以下は{doc_header(doc, chunk, n_chunks)}です。この{task}をレビューしてください。
{location_rule(doc)}

# 評価観点（aspect には id を記入）
{aspects_text(profile)}
{_style_text(style)}{ctx}{cont}
# 指示
{chr(10).join(rules)}

# 担当範囲の本文
{chunk.text}

# 出力形式（JSON のみ。字下げ・改行なし）
{{{", ".join(keys)}}}"""
    return [system_message(profile), user_message(text, chunk)]


# ---------------------------------------------------------------- 第3段階：全体の整合性


def global_check_messages(profile: Profile, doc: Document, notes_text: str,
                          style: StyleRules | None) -> list[dict[str, Any]]:
    text = f"""文書「{doc.path.name}」の読書メモ（文書全体を通読して作成したもの）を示します。
メモを突き合わせて、文書全体にまたがる整合性の問題の候補を挙げてください。

# 確認すること
- 表記ゆれ: 同じ用語・語句が複数の表記で書かれていないか
- 数値の矛盾: 同じ対象に異なる値が書かれていないか
- 図表番号: 欠番・重複、本文で参照しているのに存在しない図表、参照されていない図表
- 略語・用語: 定義前の使用、正式名称や定義のない略語・専門用語
- 主張の矛盾: 序論の目的と結論が対応しているか、前後で矛盾する主張がないか
{_style_text(style)}
# 読書メモ
{notes_text}

# 指示
- 候補は後で原文と照合して確認します。疑いがあるものは挙げてください。ただし根拠のないものは挙げないでください。
- locs には関係する位置をメモの表記（@番号）のまま記入してください。

# 出力形式（JSON のみ）
{{"candidates": [{{"type": "表記ゆれ|数値の矛盾|図表番号|略語・用語|主張の矛盾|その他", "description": "問題の内容", "locs": ["位置", ...]}}, ...]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


def verify_messages(profile: Profile, doc: Document, items: list[dict[str, Any]],
                    style: StyleRules | None) -> list[dict[str, Any]]:
    blocks = []
    for i, it in enumerate(items):
        ex = "\n".join(f"〔{e['label']}〕\n{e['text']}" for e in it["excerpts"]) or "（原文を特定できませんでした）"
        blocks.append(f"## 候補 {i}（{it['type']}）\n{it['description']}\n### 原文\n{ex}")
    text = f"""文書「{doc.path.name}」について、文書全体の整合性の問題の候補と、関係する原文を示します。
原文を読み、各候補が本当に問題かどうかを判定してください。
{location_rule(doc)}

# 評価観点（aspect には id を記入）
{aspects_text(profile)}
{_style_text(style)}
{chr(10).join(blocks)}

# 指示
- 原文で確認できたものだけ confirmed を true にしてください。原文で確認できない、問題といえない（引用文中の表記、意図的な使い分けなど）ものは false にしてください。
- confirmed が true のものは、最も代表的な問題箇所の位置と、原文から一字一句抜き出した quote を記入してください。同じ問題がほかの箇所にもある場合は、その位置を例として最大3つ others に書いてください（すべてを列挙する必要はありません）。
- 表記ゆれ・表記ルールは誤植・表記に相当する観点、数値・主張の矛盾は正確性に相当する観点、略語・用語の定義の欠落は不明瞭さに相当する観点を選んでください。
{PROSE_RULE}

# 出力形式（JSON のみ）
{{"results": [{{"index": 0, "confirmed": true, "aspect": "観点id", "page": ..., "para": ..., "quote": "...", "problem": "問題点", "suggestion": "改善案", "others": ["同様の問題がある他の位置", ...]}}, ...]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


# ---------------------------------------------------------------- 参考文献


def parse_refs_messages(profile: Profile, section_text: str) -> list[dict[str, Any]]:
    text = f"""以下は文書の参考文献リストです。文献を 1 件ずつ構造化してください。

# 参考文献リスト
{section_text}

# 指示
- label には番号付きなら番号（例: "1"）、なければ第一著者名と年（例: "山田2020"）を記入してください。
- 各行の先頭の @番号 は位置を示す目印で、参考文献の記載ではありません。raw などに含めないでください。
- raw には元の記載をそのまま入れてください（改行で途切れた URL はつなげてください）。
- 記載のない項目は空文字にしてください。参考文献でない文章（付録・謝辞など）は含めないでください。

# 出力形式（JSON のみ）
{{"references": [{{"label": "1", "raw": "元の記載", "authors": "著者", "title": "題名", "year": "年", "url": "URL", "doi": "DOI"}}, ...]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


def ref_verify_messages(profile: Profile, ref_raw: str, source_desc: str, source_text: str,
                        citations: list[dict[str, Any]], inline: bool = False) -> list[dict[str, Any]]:
    """inline: 文献リストがなく、本文中の出典表示の直前の記述を引用箇所として渡す場合。"""
    cits = "\n".join(f"{i}. 「{c['quote']}」" + (f"— 文献に基づく記述: {c['claim']}" if c.get("claim") else "")
                     for i, c in enumerate(citations))
    inline_rule = ("- この文書には参考文献の一覧がないため、引用箇所には、本文中の出典表示の直前にある記述を示しています。"
                   "このうち、この資料に基づいて書かれたと考えられる部分（事実・数値・説明）が取得内容と整合しているか判定してください。"
                   "学生自身の考察・意見や、この資料と関係しない部分は判定の対象外です。"
                   "資料に基づく部分が見当たらない場合は「確認不能」としてください。\n") if inline else ""
    text = f"""文書中で参考文献を引用・参照している箇所と、その参考文献から取得した内容を示します。

# 参考文献の記載
{ref_raw}

# 取得した内容（{source_desc}。抜粋の場合があります）
{source_text}

# 引用箇所
{cits}

# 指示
- 取得内容が参考文献の記載（題名・著者・内容）と同じ資料か判定し、source_matches_reference に記入してください。
{inline_rule}- 各引用箇所の記述が取得内容と一致しているか判定してください。
  verdict は「一致」「一部不一致」「不一致」「確認不能」のいずれかです。
- 取得内容に該当する記述が見当たらない場合は「確認不能」としてください（取得内容は一部のみの可能性があります）。
- 「一部不一致」「不一致」の場合は、何が違うかを explanation に、修正の方向を suggestion に書いてください。

# 出力形式（JSON のみ）
{{"source_matches_reference": true, "source_note": "同じ資料でない場合の理由", "results": [{{"index": 0, "verdict": "一致", "explanation": "...", "suggestion": "..."}}, ...]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


# ---------------------------------------------------------------- ルーブリック


def rubric_messages(profile: Profile, rubric: Rubric, material_title: str, material: str,
                    findings_text: str, refs_text: str, retry_note: str = "") -> list[dict[str, Any]]:
    crit = []
    for c in rubric.criteria:
        lv = "\n".join(f"    - レベル「{l.label}」: {l.description}" for l in c.levels)
        crit.append(f"- 規準「{c.name}」: {c.description}\n{lv}")
    scale = rubric.overall_scale or profile.overall_scale
    n = profile.comment_chars
    instr = rubric.overall_instructions or profile.overall_instructions
    text = f"""以下の文書をルーブリックに基づいて評価してください。

# ルーブリック
{chr(10).join(crit)}

# 総合評価
段階: {" / ".join(scale)}
{instr}

# {material_title}
{material}

# レビューで検出された指摘（参考）
{findings_text or "（なし）"}

# 参考文献チェックの結果（参考）
{refs_text or "（なし）"}

# 指示
- 規準ごとに、定義されたレベルの表記（例: {json.dumps(rubric.criteria[0].levels[0].label if rubric.criteria[0].levels else "", ensure_ascii=False)}）から 1 つ選び、根拠を述べてください。
- overall には総合評価の段階から 1 つを記入してください。
- comment は学生へのフィードバックとして{n}字程度（{int(n * 0.9)}〜{int(n * 1.1)}字）で、良い点と改善点を具体的に書いてください。
- reason・comment は学生が読む文です。@番号 や段落番号は書かず、箇所に触れる場合は節の見出しや図表の番号、その箇所の文言で示してください。
{retry_note}
# 出力形式（JSON のみ）
{{"criteria": [{{"name": "規準名", "level": "レベル", "reason": "根拠"}}, ...], "overall": "総合評価", "comment": "コメント"}}"""
    return [system_message(profile), {"role": "user", "content": text}]
