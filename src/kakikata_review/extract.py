"""対象ファイル（.txt / .docx / .pdf）からテキストと画像を抽出する。仕様 6 章。

文書は「ブロック」（docx = 段落・表の行、txt = 行、pdf = ページ内のテキストブロック）の列として表す。
位置はページ番号（あれば）と、docx/txt ではブロック番号（段落番号・行番号）で示す。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import ReviewConfig

log = logging.getLogger(__name__)

SUPPORTED_IMAGE_MIME = {
    "png": "image/png", "jpeg": "image/jpeg", "jpg": "image/jpeg",
    "gif": "image/gif", "webp": "image/webp",
}


@dataclass
class PageImage:
    data: bytes
    mime: str


@dataclass
class Block:
    no: int                 # 段落番号・行番号（docx/txt）。pdf はページ内の通し番号
    page: str | None        # ページ番号（ページ情報がなければ None）
    text: str
    image_count: int = 0
    images: list[PageImage] = field(default_factory=list)
    heading: bool = False


@dataclass
class Document:
    path: Path
    kind: str                     # pdf / docx / txt
    blocks: list[Block]
    has_pages: bool
    unit: str | None              # "段落" / "行" / None（pdf はページのみで示す）
    page_count: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def char_count(self) -> int:
        return sum(len(b.text) for b in self.blocks)

    @property
    def image_count(self) -> int:
        return sum(b.image_count for b in self.blocks)

    def position(self, page: str | None, no: int | None) -> str:
        """指摘箇所の位置の表記（例: p.3 / p.3 段落12 / 行34）。"""
        parts = []
        if page and self.has_pages:
            parts.append(f"p.{page}")
        if no and self.unit:
            parts.append(f"{self.unit}{no}")
        return " ".join(parts)

    def render(self, blocks: list[Block] | None = None) -> str:
        """LLM に渡すテキスト。ページ見出しと、docx/txt では各ブロックの先頭に番号を付ける。"""
        out: list[str] = []
        cur_page: str | None = "__none__"
        for b in blocks if blocks is not None else self.blocks:
            if self.has_pages and b.page != cur_page:
                out.append(f"=== p.{b.page} ===")
                cur_page = b.page
            body = b.text
            if b.image_count and not b.images:
                body = (body + " " if body else "") + f"[図・画像 {b.image_count} 点（内容は未提供）]"
            elif b.images:
                body = (body + " " if body else "") + f"[図・画像 {len(b.images)} 点（添付画像を参照）]"
            if b.heading:
                body = f"■ {body}"
            out.append(f"[{b.no}] {body}" if self.unit else body)
        return "\n".join(out)

    def find_block(self, no: int) -> int | None:
        for i, b in enumerate(self.blocks):
            if b.no == no:
                return i
        return None

    def excerpt(self, page: str | None = None, no: int | None = None, radius: int = 2,
                max_chars: int = 1500) -> str:
        """位置の周辺の原文を取り出す（全体の整合性確認の裏付け用）。"""
        idx: list[int] = []
        if no is not None and self.unit:
            i = self.find_block(no)
            if i is not None:
                idx = list(range(max(0, i - radius), min(len(self.blocks), i + radius + 1)))
        if not idx and page is not None:
            idx = [i for i, b in enumerate(self.blocks) if b.page == str(page)]
        if not idx:
            return ""
        text = self.render([self.blocks[i] for i in idx])
        return text if len(text) <= max_chars else text[:max_chars] + "……"


class ExtractionError(Exception):
    pass


def extract(path: Path, cfg: ReviewConfig, want_images: bool = False) -> Document:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        doc = _extract_pdf(path, cfg, want_images)
    elif suffix == ".docx":
        doc = _extract_docx(path, cfg, want_images)
    elif suffix == ".txt":
        doc = _extract_txt(path)
    else:
        raise ExtractionError(f"未対応の形式です: {path.name}")
    if doc.char_count == 0 and not any(b.images for b in doc.blocks):
        raise ExtractionError(f"テキストを抽出できませんでした: {path.name}")
    if not doc.has_pages:
        doc.warnings.append(f"ページ情報がないため、位置は{doc.unit}番号で示しています。")
    total_img = doc.image_count
    if total_img and not want_images:
        doc.warnings.append(f"図・画像が {total_img} 点含まれていますが、画像は LLM に渡していないため、図の内容"
                            "（図中の文字、グラフの値、本文との対応）は評価していません。画像を扱えるモデルを使う場合は、"
                            "設定ファイルの llm 欄に vision: true を加えると評価できます。")
    return doc


# ---------------------------------------------------------------- txt

def read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp932", "euc_jp"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_txt(path: Path) -> Document:
    text = read_text_file(path).replace("\r\n", "\n").replace("\r", "\n")
    has_pages = "\f" in text
    blocks: list[Block] = []
    page = 1
    for i, line in enumerate(text.split("\n"), start=1):
        if "\f" in line:
            # 改ページ文字の前はそのページ、後ろは次のページ
            segs = line.split("\f")
            for j, seg in enumerate(segs):
                if j:
                    page += 1
                if seg.strip():
                    blocks.append(Block(i, str(page), seg.rstrip()))
            continue
        if line.strip():
            blocks.append(Block(i, str(page) if has_pages else None, line.rstrip()))
    return Document(path, "txt", blocks, has_pages, "行", page if has_pages else 0)


# ---------------------------------------------------------------- docx

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_V = "{urn:schemas-microsoft-com:vml}"


def _extract_docx(path: Path, cfg: ReviewConfig, want_images: bool) -> Document:
    import docx  # python-docx

    try:
        d = docx.Document(str(path))
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"Word ファイルを開けません: {path.name}: {e}") from e

    related = d.part.related_parts
    page = 1
    page_has_content = False
    had_break = False
    blocks: list[Block] = []
    pending_imgs: list[PageImage] = []
    pending_count = 0

    def page_break() -> None:
        nonlocal page, page_has_content, had_break
        if page_has_content:  # 明示改ページ直後の描画時改ページなどの重複を 1 回とみなす
            page += 1
            page_has_content = False
            had_break = True

    def collect_image(rid: str | None) -> None:
        nonlocal pending_count
        if not rid:
            return
        pending_count += 1
        if not want_images:
            return
        part = related.get(rid)
        if part is None:
            return
        ext = Path(str(getattr(part, "partname", ""))).suffix.lstrip(".").lower()
        mime = SUPPORTED_IMAGE_MIME.get(ext)
        blob = getattr(part, "blob", b"")
        if mime and blob and len(blob) <= cfg.max_image_bytes:
            pending_imgs.append(PageImage(blob, mime))

    def emit(text: str, heading: bool = False) -> None:
        nonlocal pending_imgs, pending_count, page_has_content
        text = text.strip()
        if not text and not pending_count:
            return
        blocks.append(Block(len(blocks) + 1, str(page), text, pending_count, pending_imgs, heading))
        pending_imgs, pending_count = [], 0
        page_has_content = True

    def is_heading(p_el) -> bool:
        style = p_el.find(f"{_W}pPr/{_W}pStyle")
        if style is None:
            return False
        val = (style.get(f"{_W}val") or "").lower()
        return val.startswith("heading") or "見出し" in val or val == "title"

    def walk_paragraph(p_el) -> None:
        buf: list[str] = []
        heading = is_heading(p_el)
        for el in p_el.iter():
            tag = el.tag
            if tag == f"{_W}t":
                buf.append(el.text or "")
            elif tag == f"{_W}tab":
                buf.append("\t")
            elif tag == f"{_W}br":
                if el.get(f"{_W}type") == "page":
                    emit("".join(buf), heading)
                    buf = []
                    page_break()
                else:
                    buf.append(" ")
            elif tag == f"{_W}lastRenderedPageBreak":
                emit("".join(buf), heading)
                buf = []
                page_break()
            elif tag == f"{_A}blip":
                collect_image(el.get(f"{_R}embed"))
            elif tag == f"{_V}imagedata":
                collect_image(el.get(f"{_R}id"))
        emit("".join(buf), heading)

    for child in d.element.body.iterchildren():
        if child.tag == f"{_W}p":
            walk_paragraph(child)
        elif child.tag == f"{_W}tbl":
            for tr in child.iter(f"{_W}tr"):
                cells = []
                for tc in tr.iter(f"{_W}tc"):
                    cells.append(" ".join("".join(t.text or "" for t in p.iter(f"{_W}t"))
                                          for p in tc.iter(f"{_W}p")).strip())
                    for blip in tc.iter(f"{_A}blip"):
                        collect_image(blip.get(f"{_R}embed"))
                if any(cells):
                    emit("| " + " | ".join(cells) + " |")
    emit("")

    doc = Document(path, "docx", blocks, had_break, "段落", page if had_break else 0)
    if not had_break:
        for b in blocks:
            b.page = None
    return doc


# ---------------------------------------------------------------- pdf

def _extract_pdf(path: Path, cfg: ReviewConfig, want_images: bool) -> Document:
    import pymupdf

    try:
        pdf = pymupdf.open(str(path))
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"PDF を開けません: {path.name}: {e}") from e
    if pdf.needs_pass:
        raise ExtractionError(f"パスワード付きの PDF は処理できません: {path.name}")
    blocks: list[Block] = []
    no_text: list[str] = []
    with pdf:
        n_pages = len(pdf)
        for i, page in enumerate(pdf):
            label = str(i + 1)
            texts = []
            for b in page.get_text("blocks"):
                if b[6] == 0:  # テキストブロック
                    t = re.sub(r"[ \t]*\n[ \t]*", "\n", b[4]).strip()
                    if t:
                        texts.append(t)
            n_img = len(page.get_images(full=True))
            total = sum(len(t) for t in texts)
            images: list[PageImage] = []
            if total < 30:
                no_text.append(label)
                n_img = n_img or 1  # スキャン PDF などページ全体が画像のケース
            if want_images and (n_img or total < 30):
                png = page.get_pixmap(dpi=cfg.image_dpi).tobytes("png")
                if len(png) <= cfg.max_image_bytes:
                    images.append(PageImage(png, "image/png"))
            if not texts:
                texts = [""]
            for j, t in enumerate(texts):
                blk = Block(len(blocks) + 1, label, t)
                if j == 0:
                    blk.image_count, blk.images = n_img, images
                blocks.append(blk)
    blocks = [b for b in blocks if b.text or b.image_count]
    doc = Document(path, "pdf", blocks, True, None, n_pages)
    if no_text and len(no_text) == n_pages:
        doc.warnings.append("PDF からテキストをほとんど抽出できません（スキャン画像の可能性）。"
                            + ("" if want_images else "画像を扱えるモデルを使う場合は、設定ファイルの llm 欄に vision: true を加えると、"
                                                     "ページを画像として評価できます。"))
    elif no_text:
        doc.warnings.append(f"テキストがほとんどないページ: p.{', p.'.join(no_text[:20])}"
                            + (" ほか" if len(no_text) > 20 else ""))
    return doc
