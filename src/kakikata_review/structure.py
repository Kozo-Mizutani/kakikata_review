"""文書の構造（見出しと図表の題名）の読み取り（仕様 7.1）。

見出しは書式が本文と同じこともあり、言語もさまざまなので、機械的な規則（見出しスタイル、太字、句点など）では
決めない。各段落を 1 行ずつ短くした一覧と、取れる場合だけ書式の手がかりを LLM に渡して判断させる。
結果は段落番号と題名の一致を機械的に確かめ、合わないものは捨てる。依頼が失敗したら見出しスタイルによる
従来の見分けに戻す。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from . import prompts
from .extract import Document, marker
from .llm import ChatModel, LLMError, LLMTruncated
from .profiles import Profile

log = logging.getLogger(__name__)

HEAD_CHARS = 60
TAIL_CHARS = 20
LONG_CHARS = 150          # これより長い段落は見出しではありえないので、さらに短く示す（字数で判断。言語に依存しない）
LONG_HEAD, LONG_TAIL = 40, 10

_CAPTION_RE = re.compile(r"^\s*(図|表|Fig(?:ure)?\.?|Table)\s*([0-9０-９]+(?:[.\-－‐][0-9０-９]+)*)", re.I)


@dataclass
class Heading:
    index: int          # doc.blocks の位置
    level: int          # 0 = 文書の表題、1 = 章、2 = 節 …
    title: str


@dataclass
class Caption:
    index: int
    kind: str           # 図 / 表
    label: str          # 図1、表2 など
    title: str


@dataclass
class Structure:
    headings: list[Heading] = field(default_factory=list)
    captions: list[Caption] = field(default_factory=list)
    source: str = "style"    # llm / style（見出しスタイルによる従来の見分け）
    note: str = ""

    def section_of(self, index: int) -> Heading | None:
        """ブロックが属する最も近い見出し（表題は除く）。"""
        cur = None
        for h in self.headings:
            if h.index > index:
                break
            if h.level >= 1:
                cur = h
        return cur

    def to_dict(self) -> dict[str, Any]:
        return {"source": self.source, "note": self.note,
                "headings": [h.__dict__ for h in self.headings], "captions": [c.__dict__ for c in self.captions]}


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or "")).lower()


def outline_lines(doc: Document) -> list[str]:
    """LLM に渡す 1 段落 1 行の一覧。番号は doc.blocks の位置（1 始まり）で、本文の段落番号とは別。"""
    lines = []
    for i, b in enumerate(doc.blocks):
        t = re.sub(r"\s+", " ", b.text).strip()
        if len(t) > LONG_CHARS:
            t = f"{t[:LONG_HEAD]} … {t[-LONG_TAIL:]}"
        elif len(t) > HEAD_CHARS + TAIL_CHARS + 5:
            t = f"{t[:HEAD_CHARS]} … {t[-TAIL_CHARS:]}"
        if not t and b.image_count:
            t = f"（図・画像 {b.image_count} 点）"
        hint = f" 〔{b.hints}〕" if b.hints else ""
        page = f"p.{b.page} " if doc.has_pages and b.page else ""
        lines.append(f"{marker(i + 1)} {page}({len(b.text)}字) {t}{hint}")
    return lines


def _from_style(doc: Document) -> Structure:
    """見出しスタイルによる従来の見分け（LLM の依頼が失敗したときの代わり）。"""
    st = Structure(source="style")
    for i, b in enumerate(doc.blocks):
        if b.heading:
            m = re.search(r"(?:レベル|heading\s*|見出し\s*)(\d)", b.hints, re.I)
            level = 0 if re.search(r"「(title|表題)」", b.hints, re.I) else (int(m.group(1)) if m else 1)
            st.headings.append(Heading(i, level, b.text.strip()[:80]))
        else:
            m = _CAPTION_RE.match(b.text)
            if m and len(b.text) <= 120:
                kind = "表" if m.group(1).lower().startswith(("表", "table")) else "図"
                st.captions.append(Caption(i, kind, f"{kind}{unicodedata.normalize('NFKC', m.group(2))}",
                                           b.text.strip()[:80]))
    return st


def _matches(doc: Document, index: int, title: str) -> bool:
    """LLM が返した題名がその段落の先頭（または中）と一致するか。"""
    text, t = _norm(doc.blocks[index].text), _norm(title)
    if not t:
        return False
    return text.startswith(t[:30]) or t[:30] in text[:200]


def read_structure(llm: ChatModel, profile: Profile, doc: Document, max_chars: int) -> Structure:
    """文書の構造を LLM で読み取る。長い文書は一覧を分けて送る。"""
    lines = outline_lines(doc)
    pieces: list[list[str]] = [[]]
    size = 0
    for ln in lines:
        if pieces[-1] and size + len(ln) > max_chars:
            pieces.append([])
            size = 0
        pieces[-1].append(ln)
        size += len(ln) + 1
    st = Structure(source="llm")
    rejected = 0
    def ask(lines: list[str], k: int, n: int, task: str, depth: int = 0) -> list[dict[str, Any]]:
        """一覧の一部を送る。応答が出力の上限で切れたら（思考が長いモデルなど）、一覧を半分に分けて送り直す。"""
        try:
            out = llm.chat_json(prompts.structure_messages(profile, doc, "\n".join(lines), k, n), task=task)
            if not out.get("_partial"):
                return [out]
        except LLMTruncated:
            out = None
        if depth >= 2 or len(lines) < 40:
            if out is not None:
                return [out]
            raise LLMTruncated(f"{task}: 一覧を分けても応答が出力の上限に収まりませんでした")
        log.warning("文書の構造の読み取りの応答が出力の上限で切れたため、一覧を分けて送り直します（%s）", task)
        half = len(lines) // 2
        return ask(lines[:half], 0, 2, f"{task}.1", depth + 1) + ask(lines[half:], 1, 2, f"{task}.2", depth + 1)

    try:
        outs = [o for k, piece in enumerate(pieces) for o in ask(piece, k, len(pieces), f"structure{k + 1}")]
        for out in outs:
            for h in out.get("headings") or []:
                i = _index(h, len(doc.blocks))
                if i is None or not _matches(doc, i, str(h.get("title", ""))):
                    rejected += 1
                    continue
                try:
                    level = max(0, min(9, int(h.get("level", 1))))
                except (TypeError, ValueError):
                    level = 1
                st.headings.append(Heading(i, level, doc.blocks[i].text.strip()[:80]))
            for c in out.get("captions") or []:
                i = _index(c, len(doc.blocks))
                if i is None or not _matches(doc, i, str(c.get("title", "") or c.get("label", ""))):
                    rejected += 1
                    continue
                kind = "表" if str(c.get("kind", "")).startswith(("表", "T", "t")) else "図"
                label = unicodedata.normalize("NFKC", str(c.get("label", "") or "")).replace(" ", "") or kind
                st.captions.append(Caption(i, kind, label, doc.blocks[i].text.strip()[:80]))
    except LLMError as e:
        log.warning("文書の構造の読み取りに失敗したため、見出しスタイルで見分けます: %s", e)
        fb = _from_style(doc)
        fb.note = f"LLM による読み取りに失敗（{e}）"
        return fb
    if not st.headings:
        fb = _from_style(doc)
        if fb.headings:
            log.warning("LLM が見出しを返さなかったため、見出しスタイルで見分けます")
            fb.note = "LLM が見出しを返さなかった"
            return fb
    notes = [f"段落と一致しない {rejected} 件を除外"] if rejected else []
    # 構造の読み取りの正しさはモデルに依存するので、言語に依存しない範囲で明らかにおかしい判断を除き、
    # 見出しスタイルがあればそれも使う（仕様 6.3）
    long = [h for h in st.headings if len(doc.blocks[h.index].text) > LONG_CHARS]
    if long:
        st.headings = [h for h in st.headings if h not in long]
        notes.append(f"長い段落を見出しとした {len(long)} 件を除外")
    style = _from_style(doc)
    style_heads = {h.index: h for h in style.headings}
    llm_heads = {h.index for h in st.headings}
    n_blocks = len(doc.blocks)
    if n_blocks >= 10 and len(st.headings) > n_blocks // 2:
        log.warning("LLM が段落の半分を超える %d 件を見出しとしたため、見出しスタイルで見分けます", len(st.headings))
        style.note = f"LLM が段落の半分を超える {len(st.headings)} 件を見出しとした"
        return style
    if len(style_heads) >= 3 and len(set(style_heads) - llm_heads) > len(style_heads) / 2:
        log.warning("LLM が見出しスタイルの段落の半分以上を見出しとしなかったため、見出しスタイルで見分けます")
        style.note = f"LLM の判断が見出しスタイルと大きく食い違った（見出しスタイル {len(style_heads)} 件中 " \
                     f"{len(set(style_heads) - llm_heads)} 件を見逃し）"
        style.captions = style.captions or st.captions
        return style
    added = [h for i, h in style_heads.items() if i not in llm_heads]
    if added:
        st.headings += added
        notes.append(f"見出しスタイルの段落 {len(added)} 件を加えた")
    uniq: dict[int, Heading] = {h.index: h for h in st.headings}
    st.headings = [uniq[i] for i in sorted(uniq)]
    capu: dict[int, Caption] = {c.index: c for c in st.captions if c.index not in uniq}
    st.captions = [capu[i] for i in sorted(capu)]
    st.note = "、".join(notes)
    return st


def _index(item: Any, n: int) -> int | None:
    if not isinstance(item, dict):
        return None
    m = re.search(r"\d+", str(item.get("para", "")))
    if not m:
        return None
    i = int(m.group()) - 1
    return i if 0 <= i < n else None


def apply_structure(doc: Document, st: Structure) -> None:
    """見出しの判断を本文の印（■）に反映する（後の依頼で LLM が節の区切りを見られるように）。"""
    heads = {h.index for h in st.headings}
    for i, b in enumerate(doc.blocks):
        b.heading = i in heads
    doc.heads = [(h.index, h.title) for h in st.headings if h.level >= 1]
