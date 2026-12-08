"""LLM へのプロンプトの組み立て。出力はすべて JSON オブジェクト。"""
from __future__ import annotations

import json
from typing import Any

from .chunking import Chunk
from .extract import Document
from .llm import image_part
from .profiles import Profile, Rubric, StyleRules

# ---------------------------------------------------------------- 共通部品


def location_rule(doc: Document) -> str:
    if doc.has_pages and doc.unit:
        return (f"本文はページごとに「=== p.X ===」で区切られ、各{doc.unit}の先頭に [番号] が付いています。"
                f"位置は page に X（文字列）、para に{doc.unit}番号（整数）を記入してください。"
                f"メモの位置（loc）は「p.X {doc.unit}N」の形で書いてください。")
    if doc.has_pages:
        return ("本文はページごとに「=== p.X ===」で区切られています。位置は page に X（文字列）を記入し、"
                "para は null としてください。メモの位置（loc）は「p.X」の形で書いてください。")
    return (f"本文の各{doc.unit}の先頭に [番号] が付いています（ページ情報はありません）。"
            f"位置は page を null、para に{doc.unit}番号（整数）を記入してください。"
            f"メモの位置（loc）は「{doc.unit}N」の形で書いてください。")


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
                  '"location": "節・図表などの手がかり", "quote": "本文から正確に抜き出した問題の文言（60字以内）", '
                  '"problem": "問題点", "suggestion": "改善案", '
                  '"others": ["同様の問題がある他の位置（例として最大3つ。なければ空）", ...]}')
CITATION_SCHEMA = ('{"ref": "本文中の引用表記（[3]、(山田, 2020) など）", "page": ..., "para": ..., '
                   '"quote": "引用している本文の文言（80字以内）", "claim": "その箇所で文献に基づいて述べている内容の要約"}')
NOTES_SCHEMA = """{
  "page_summaries": [{"loc": "位置（ページ、または段落・行の範囲）", "summary": "内容の要点（100字以内）"}],
  "sections": [{"title": "章・節の見出し", "loc": "位置"}],
  "terms": [{"term": "重要な用語・専門用語", "forms": [{"form": "実際に使われた表記", "locs": ["位置", ...]}], "defined_at": "定義した位置 または null"}],
  "abbreviations": [{"abbr": "略語", "full": "正式名称 または null", "defined_at": "定義した位置 または null", "used_before_definition": ["定義前に使った位置", ...]}],
  "facts": [{"subject": "数値・事実の対象（例: 被験者数）", "value": "値と単位", "loc": "位置"}],
  "figures": [{"label": "図1・表2 など", "title": "題名 または null", "loc": "図表がある位置 または null", "referenced_at": ["本文で参照している位置", ...]}],
  "claims": [{"claim": "重要な主張・結論（80字以内）", "loc": "位置"}]
}"""

NOTES_RULES = """- 後で文書全体の表記ゆれ・矛盾を確認するためのメモです。漏れなく、ただし簡潔に記録してください。
- terms には、この範囲で使われた重要な用語・専門用語について、表記が異なるものはすべて forms に分けて記録してください（例: 「ユーザー」と「ユーザ」、「AI」と「ＡＩ」）。各表記の locs は主な位置を最大5つまでとしてください。
- facts には、後で矛盾を確認できるよう、数値・人数・年・割合・固有名詞などの事実を対象と値の組で記録してください。
- figures には、図表そのものの位置と、本文で「図1に示す」などと参照している位置の両方を記録してください。"""


def doc_header(doc: Document, chunk: Chunk | None, n_chunks: int) -> str:
    total = f"全{doc.page_count}ページ" if doc.has_pages else f"全{doc.blocks[-1].no if doc.blocks else 0}{doc.unit}"
    head = f"文書「{doc.path.name}」（{total}）"
    if chunk is not None and n_chunks > 1:
        head += f"の一部（{chunk.range_label(doc)}、{chunk.index + 1}/{n_chunks}）"
    return head


# ---------------------------------------------------------------- 第1段階：メモ取り


def notes_messages(profile: Profile, doc: Document, chunk: Chunk, n_chunks: int,
                   prev_notes: str) -> list[dict[str, Any]]:
    prev = f"\n# ここまでの読書メモ（前の範囲）\n{prev_notes}\n" if prev_notes else ""
    text = f"""以下は{doc_header(doc, chunk, n_chunks)}です。この範囲を読み、読書メモを作成してください。
{location_rule(doc)}
{prev}
# 指示
{NOTES_RULES}
- 前の範囲のメモにある用語が別の表記で現れた場合も、その表記を forms に記録してください。

# 本文
{chunk.text}

# 出力形式（JSON のみ）
{NOTES_SCHEMA}"""
    return [system_message(profile), user_message(text, chunk)]


# ---------------------------------------------------------------- 第2段階：精読（読書メモ方式）／単純レビュー


def review_messages(profile: Profile, doc: Document, chunk: Chunk, n_chunks: int, *,
                    notes_text: str = "", full_text: str = "", context_head: str = "",
                    with_notes: bool = False, style: StyleRules | None = None,
                    want_cross: bool = False, max_findings: int = 30,
                    already: list[str] | None = None) -> list[dict[str, Any]]:
    """チャンクのレビュー。with_notes=True なら読書メモも同時に作る（短い文書の第1+2段階）。

    already を渡すと「続きの依頼」になる（すでに挙げた指摘・引用箇所を示し、それ以外を求める）。
    """
    ctx = ""
    if full_text:
        ctx += f"\n# 文書全体（文脈。指摘は担当範囲のみ）\n{full_text}\n"
    if notes_text:
        ctx += f"\n# 文書全体の読書メモ（前後の内容・用語・数値の参照用）\n{notes_text}\n"
    if context_head and not full_text:
        ctx += f"\n# 文書の冒頭（文脈把握用。評価対象外）\n{context_head}\n"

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
    ]
    if notes_text:
        rules.append("- 読書メモを参照し、範囲外の記述（定義・数値・用語の表記・図表）との食い違いも確認してください。")
    if want_cross:
        keys.append('"cross_issues": [{"type": "表記ゆれ|数値の矛盾|図表番号|略語・用語|主張の矛盾|その他", '
                    '"description": "範囲をまたぐ整合性の問題の疑い", "locs": ["関係する位置", ...]}, ...]')
        rules.append("- 担当範囲と範囲外（読書メモ）の間の整合性の問題が疑われる場合は cross_issues に記録してください（後で原文を確認します）。")
    if with_notes:
        keys.append(f'"notes": {NOTES_SCHEMA}')
        rules.append("- あわせて読書メモ（notes）を作成してください。")
        rules.append(NOTES_RULES)
    else:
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
    text = f"""以下は{doc_header(doc, chunk, n_chunks)}です。この{task}をレビューしてください。
{location_rule(doc)}

# 評価観点（aspect には id を記入）
{aspects_text(profile)}
{_style_text(style)}{ctx}{cont}
# 指示
{chr(10).join(rules)}

# 担当範囲の本文
{chunk.text}

# 出力形式（JSON のみ）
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
- locs には関係する位置をメモの表記のまま記入してください。

# 出力形式（JSON のみ）
{{"candidates": [{{"type": "表記ゆれ|数値の矛盾|図表番号|略語・用語|主張の矛盾|その他", "description": "問題の内容", "locs": ["位置", ...]}}, ...]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


def verify_messages(profile: Profile, doc: Document, items: list[dict[str, Any]],
                    style: StyleRules | None) -> list[dict[str, Any]]:
    blocks = []
    for i, it in enumerate(items):
        ex = "\n".join(f"〔{e['loc']}〕\n{e['text']}" for e in it["excerpts"]) or "（原文を特定できませんでした）"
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

# 出力形式（JSON のみ）
{{"results": [{{"index": 0, "confirmed": true, "aspect": "観点id", "page": ..., "para": ..., "location": "手がかり", "quote": "...", "problem": "問題点", "suggestion": "改善案", "others": ["同様の問題がある他の位置", ...]}}, ...]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


# ---------------------------------------------------------------- 参考文献


def parse_refs_messages(profile: Profile, section_text: str) -> list[dict[str, Any]]:
    text = f"""以下は文書の参考文献リストです。文献を 1 件ずつ構造化してください。

# 参考文献リスト
{section_text}

# 指示
- label には番号付きなら番号（例: "1"）、なければ第一著者名と年（例: "山田2020"）を記入してください。
- raw には元の記載をそのまま入れてください（改行で途切れた URL はつなげてください）。
- 記載のない項目は空文字にしてください。参考文献でない文章（付録・謝辞など）は含めないでください。

# 出力形式（JSON のみ）
{{"references": [{{"label": "1", "raw": "元の記載", "authors": "著者", "title": "題名", "year": "年", "url": "URL", "doi": "DOI"}}, ...]}}"""
    return [system_message(profile), {"role": "user", "content": text}]


def ref_verify_messages(profile: Profile, ref_raw: str, source_desc: str, source_text: str,
                        citations: list[dict[str, Any]], inline: bool = False) -> list[dict[str, Any]]:
    """inline: 文献リストがなく、本文中の出典表示の直前の記述を引用箇所として渡す場合。"""
    cits = "\n".join(f"{i}. （{c['position']}）「{c['quote']}」— 文献に基づく記述: {c['claim']}"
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
{retry_note}
# 出力形式（JSON のみ）
{{"criteria": [{{"name": "規準名", "level": "レベル", "reason": "根拠"}}, ...], "overall": "総合評価", "comment": "コメント"}}"""
    return [system_message(profile), {"role": "user", "content": text}]
