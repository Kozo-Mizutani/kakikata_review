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


def _short(title: str, n: int = 30) -> str:
    t = re.sub(r"\s+", " ", title).strip()
    return t if len(t) <= n else t[:n] + "…"


def _squash(s: str) -> str:
    return re.sub(r"[\s　]+", "", s or "")


# LLM に渡す本文の各ブロックの先頭に付ける位置の目印（例: "@12 本文"）。
# 引用表記（[1]、(1)、1) など）と紛れない形にする（仕様 6 章）。
MARKER_PREFIX = "@"
# LLM の出力に漏れた目印。メールアドレス・アカウント名・コードと取り違えないよう、
# 前に英数字や . がなく、@ の後が数字だけで、直後が空白か行末のものに限る。
_MARKER_RE = re.compile(r"(?<![0-9A-Za-z.@_])@(\d+)(?=\s|$)")


def marker(no: int) -> str:
    return f"{MARKER_PREFIX}{no}"


def strip_markers(text: str) -> str:
    """引用・文献の記載など、原文を写すべき欄に漏れた位置の目印を取り除く。"""
    if "@" not in text:
        return text
    return re.sub(r"(?<![0-9A-Za-z.@_])@\d+(?:[ \t\u3000]+|$)", "", text).strip()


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
    hints: str = ""         # 書式の手がかり（docx のスタイル名・太字・文字の大きさなど。文書の構造の判断に使う）


@dataclass
class Document:
    path: Path
    kind: str                     # pdf / docx / txt
    blocks: list[Block]
    has_pages: bool
    unit: str | None              # "段落" / "行" / None（pdf はページのみで示す）
    page_count: int = 0
    warnings: list[str] = field(default_factory=list)
    operator_notes: list[str] = field(default_factory=list)
    heads: list[tuple[int, str]] = field(default_factory=list)   # 節の見出し（blocks の位置, 題名）。文書の構造の結果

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
            out.append(f"{marker(b.no)} {body}" if self.unit else body)
        return "\n".join(out)

    def layout(self) -> "Layout":
        """利用者に見せる位置の表記を作るための配置の情報（結果ファイルを作るときに使う）。"""
        return Layout(self.unit, self.has_pages, [(b.no, b.page, b.hints == "表の行") for b in self.blocks],
                      list(self.heads))

    def loc_of(self, b: "Block") -> Loc:
        """ブロックの位置（内部の形）。"""
        return (b.page if self.has_pages else None, b.no if self.unit else None)

    def locate_quote(self, quote: str, no: int | None) -> tuple[int | None, str | None]:
        """引用を原文と照らし合わせる。(見つかったブロックの番号, 原文どおりの引用) を返す。

        指定の段落（と前後）にあればその段落、なければ文書全体で 1 か所だけ見つかればその段落を返す。
        見つからなければ、指定の段落の中で最も近い部分（一致率 0.75 以上）を原文どおりの引用として返す。
        """
        q = _squash(quote)
        if len(q) < 4:
            return no, None
        i = self.find_block(no) if no is not None else None
        near = [j for j in (i, i - 1 if i else None, i + 1 if i is not None else None)
                if j is not None and 0 <= j < len(self.blocks)]
        for j in near:
            if q in _squash(self.blocks[j].text):
                return self.blocks[j].no, None
        hits = [b.no for b in self.blocks if q in _squash(b.text)]
        if len(hits) == 1:
            return hits[0], None
        best, best_text = 0.0, None
        import difflib
        for j in near:
            t = self.blocks[j].text
            n = len(quote)
            for s in range(0, max(1, len(t) - n + 1), max(1, n // 8)):
                w = t[s:s + n]
                r = difflib.SequenceMatcher(None, quote, w).ratio()
                if r > best:
                    best, best_text = r, w
        if best >= 0.75 and best_text:
            return no, best_text.strip()
        return no, ""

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


# 位置の内部の形: (ページ, 段落番号・行番号)。どちらもなければ None。pdf はページだけ（段落番号は使わない）。
Loc = tuple


def as_loc(v: object) -> Loc | None:
    """内部の位置（タプル・JSON から戻したリスト）を Loc にする。位置でなければ None。"""
    if isinstance(v, (tuple, list)) and len(v) == 2 and (v[0] is not None or v[1] is not None) \
            and (v[0] is None or isinstance(v[0], str)) \
            and (v[1] is None or (isinstance(v[1], int) and not isinstance(v[1], bool))):
        return (v[0], v[1])
    return None


# 指摘の文などに残した位置の目印（@12、範囲は @5〜@8）
_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z.@_])@(\d+)(?:\s*[〜~～\-–—]\s*@?(\d+))?(?![0-9A-Za-z@])")


@dataclass
class Layout:
    """利用者に見せる位置の表記を作るための、文書の配置の情報（仕様 8.3）。

    処理の途中では位置を段落番号（とページ）だけで持ち、結果ファイルを作るとき（report.py）に、
    この 1 か所で利用者向けの表記にする。段落番号は空の段落を数えず表の 1 行を 1 つと数えるので、Word の画面では
    数えられない。そのため、直前の見出しと、その節の中で何段落目か（表の行は、その表の何行目か）で示す。
    見出しがなければ従来の表記（p.3 段落12 / 行34 / p.3）。
    """
    unit: str | None
    has_pages: bool
    rows: list[tuple[int, str | None, bool]] = field(default_factory=list)   # (番号, ページ, 表の行か)
    heads: list[tuple[int, str]] = field(default_factory=list)              # (rows の位置, 題名)

    def __post_init__(self) -> None:
        self._index = {no: i for i, (no, _, _) in enumerate(self.rows)}

    def position(self, page: str | None, no: int | None) -> str:
        parts = []
        if page and self.has_pages:
            parts.append(f"p.{page}")
        if no and self.unit:
            parts.append(f"{self.unit}{no}")
        return " ".join(parts)

    def _where(self, no: int) -> tuple[str, str, str, int] | None:
        """(ページの表記, 節の表記, 数え方, 何番目)。見出しそのものなら数え方は "見出し"。"""
        i = self._index.get(no)
        if i is None or not self.unit or not self.heads:
            return None
        _, page, _ = self.rows[i]
        pg = f"p.{page} " if self.has_pages and page else ""
        head = None
        for hi, title in self.heads:
            if hi > i:
                break
            head = (hi, title)
        if head and head[0] == i:
            return pg, f"見出し「{_short(head[1])}」", "見出し", 0
        start = head[0] + 1 if head else 0
        where = f"「{_short(head[1])}」の" if head else "文書の冒頭から"
        if self.rows[i][2]:
            row = 1
            while i - row >= start and self.rows[i - row][2]:
                row += 1
            return pg, where, "表の行", row
        return pg, where, "段落", sum(1 for x in self.rows[start:i + 1] if not x[2])

    def _fmt(self, w: tuple[str, str, str, int]) -> str:
        pg, where, kind, k = w
        if kind == "見出し":
            return f"{pg}{where}"
        return f"{pg}{where}表の {k} 行目" if kind == "表の行" else f"{pg}{where} {k} {self.unit}目"

    def display_position(self, page: str | None, no: int | None) -> str:
        """利用者に見せる位置（例: 「3.2 全体の構成」の 2 段落目 / p.5「3.2 全体の構成」の表の 3 行目）。"""
        w = self._where(no) if no is not None else None
        return self._fmt(w) if w else self.position(page, no)

    def display_range(self, a: Loc, b: Loc) -> str:
        """範囲の表記。同じ節の中なら「「3.1 …」の 2〜4 段落目」、またがるなら「（始まり）〜（終わり）」。"""
        if a == b:
            return self.display_loc(a)
        wa = self._where(a[1]) if a[1] is not None else None
        wb = self._where(b[1]) if b[1] is not None else None
        if wa and wb and wa[:3] == wb[:3] and wa[2] != "見出し":
            pg, where, kind, _ = wa
            if kind == "表の行":
                return f"{pg}{where}表の {wa[3]}〜{wb[3]} 行目"
            return f"{pg}{where} {wa[3]}〜{wb[3]} {self.unit}目"
        if not wa and not wb and self.unit and a[1] is not None and b[1] is not None and not self.has_pages:
            return f"{self.unit}{a[1]}〜{b[1]}"
        return f"{self.display_loc(a)}〜{self.display_loc(b)}"

    def display_loc(self, v: object) -> str:
        """内部の位置（Loc）を利用者向けにする。文字列（LLM が書いた手がかりなど）は目印だけを変換する。"""
        loc = as_loc(v)
        if loc is not None:
            return self.display_position(*loc)
        return self.display_prose(str(v or ""))

    def display_prose(self, text: str) -> str:
        """文の中の位置の目印（@12、@5〜@8）を利用者向けの表記にする。"""
        if "@" not in text or not self.unit:
            return text

        def repl(m: re.Match) -> str:
            a = int(m.group(1))
            if m.group(2):
                return self.display_range((None, a), (None, int(m.group(2))))
            return self.display_position(None, a)
        return _TOKEN_RE.sub(repl, text)


def normalize_prose(text: str, unit: str | None) -> str:
    """LLM が書いた文の中の位置（「段落12」「段落2〜段落4」「@12」）を、内部の目印（@12、@2〜@4）に揃える。

    利用者向けの表記には、結果ファイルを作るときに Layout.display_prose で直す。
    """
    if not text or not unit:
        return text
    guard = r"(?<![一-龥])" if len(unit) == 1 else ""   # 「行」は「実行5」などと紛れないように
    u = re.escape(unit)
    rx = re.compile(rf"{guard}{u}\s*(\d+)(?:\s*[〜~～\-–—]\s*(?:{u})?\s*(\d+))?(?![\d.])(?!\s*(?:{u})?目)")
    return rx.sub(lambda m: f"@{m.group(1)}" + (f"〜@{m.group(2)}" if m.group(2) else ""), text)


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
    total_img = doc.image_count
    if total_img and not want_images:
        doc.warnings.append(f"図・画像が {total_img} 点含まれていますが、図の内容"
                            "（図中の文字、グラフの値、本文との対応）は確認していません。")
        doc.operator_notes.append("画像を LLM に渡していないため、図の内容は評価していません。画像を扱えるモデルを使う場合は、"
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


@dataclass
class _StyleInfo:
    name: str = ""
    outline: int | None = None
    bold: bool | None = None
    size: int | None = None      # 半ポイント（w:sz）
    numbered: bool = False


def _on(el) -> bool:
    """w:b などの真偽の要素（val が 0/false なら偽）。"""
    return el is not None and (el.get(f"{_W}val") or "true").lower() not in ("0", "false", "off")


def _docx_styles(d) -> tuple[dict[str, _StyleInfo], int | None]:
    """段落スタイルの表示名・アウトラインレベル・太字・文字の大きさ・番号付け（基にしたスタイルから継承）。"""
    try:
        root = d.styles.element
    except Exception:  # noqa: BLE001
        return {}, None
    raw: dict[str, tuple[str | None, _StyleInfo]] = {}
    for st in root.iter(f"{_W}style"):
        sid = st.get(f"{_W}styleId") or ""
        name_el, based = st.find(f"{_W}name"), st.find(f"{_W}basedOn")
        info = _StyleInfo(name=(name_el.get(f"{_W}val") if name_el is not None else sid) or sid)
        lvl = st.find(f"{_W}pPr/{_W}outlineLvl")
        if lvl is not None and (lvl.get(f"{_W}val") or "").isdigit():
            info.outline = int(lvl.get(f"{_W}val"))
        b = st.find(f"{_W}rPr/{_W}b")
        if b is not None:
            info.bold = _on(b)
        sz = st.find(f"{_W}rPr/{_W}sz")
        if sz is not None and (sz.get(f"{_W}val") or "").isdigit():
            info.size = int(sz.get(f"{_W}val"))
        info.numbered = st.find(f"{_W}pPr/{_W}numPr") is not None
        raw[sid] = (based.get(f"{_W}val") if based is not None else None, info)

    def resolve(sid: str, depth: int = 0) -> _StyleInfo:
        base, info = raw[sid]
        if base and base in raw and depth < 10:
            parent = resolve(base, depth + 1)
            return _StyleInfo(info.name, info.outline if info.outline is not None else parent.outline,
                              info.bold if info.bold is not None else parent.bold,
                              info.size if info.size is not None else parent.size,
                              info.numbered or parent.numbered)
        return info

    styles = {sid: resolve(sid) for sid in raw}
    default_size = None
    dsz = root.find(f"{_W}docDefaults/{_W}rPrDefault/{_W}rPr/{_W}sz")
    if dsz is not None and (dsz.get(f"{_W}val") or "").isdigit():
        default_size = int(dsz.get(f"{_W}val"))
    for st in root.iter(f"{_W}style"):  # 既定の段落スタイル（標準）の大きさを本文の大きさとみなす
        if st.get(f"{_W}type") == "paragraph" and _on(st) and st.get(f"{_W}default") in ("1", "true"):
            info = styles.get(st.get(f"{_W}styleId") or "")
            if info and info.size:
                default_size = info.size
    return styles, default_size


_BODY_STYLE_NAMES = {"normal", "標準", "body text", "本文", "list paragraph", "リスト段落", "no spacing", "行間詰め"}


def _docx_paragraph_format(p_el, styles: dict[str, _StyleInfo], default_size: int | None) -> tuple[bool, str]:
    """段落が見出しスタイルか（従来の判定）と、文書の構造の判断に使う書式の手がかり。"""
    ppr = p_el.find(f"{_W}pPr")
    sid_el = ppr.find(f"{_W}pStyle") if ppr is not None else None
    info = styles.get(sid_el.get(f"{_W}val") or "") if sid_el is not None else None
    info = info or _StyleInfo()
    name = info.name or ""
    outline = info.outline
    if ppr is not None:
        lvl = ppr.find(f"{_W}outlineLvl")
        if lvl is not None and (lvl.get(f"{_W}val") or "").isdigit():
            outline = int(lvl.get(f"{_W}val"))
    numbered = info.numbered or (ppr is not None and ppr.find(f"{_W}numPr") is not None)
    centered = ppr is not None and (ppr.find(f"{_W}jc") is not None
                                    and ppr.find(f"{_W}jc").get(f"{_W}val") in ("center", "centre"))
    bolds: list[bool] = []
    sizes: list[int] = []
    for r in p_el.iter(f"{_W}r"):
        if not "".join(t.text or "" for t in r.iter(f"{_W}t")).strip():
            continue
        b = r.find(f"{_W}rPr/{_W}b")
        bolds.append(_on(b) if b is not None else bool(info.bold))
        sz = r.find(f"{_W}rPr/{_W}sz")
        v = sz.get(f"{_W}val") if sz is not None else None
        if v and v.isdigit():
            sizes.append(int(v))
        elif info.size:
            sizes.append(info.size)
    low = name.lower()
    heading = (low.startswith("heading") or "見出し" in name or low in ("title", "表題")
               or (outline is not None and outline < 9))
    hints = []
    if name and low not in _BODY_STYLE_NAMES:
        hints.append(f"スタイル「{name}」")
    if outline is not None and outline < 9:
        hints.append(f"アウトライン レベル{outline + 1}")
    if bolds and all(bolds):
        hints.append("太字")
    if sizes and default_size and max(sizes) != default_size:
        hints.append(f"{max(sizes) / 2:g}pt（本文 {default_size / 2:g}pt）")
    if centered:
        hints.append("中央揃え")
    if numbered:
        hints.append("自動の番号付き")
    return heading, "・".join(hints)


_SUP_CITE = re.compile(r"\s*[0-9０-９]+(?:\s*[,，、\-–〜~－]\s*[0-9０-９]+)*\s*")


def _extract_docx(path: Path, cfg: ReviewConfig, want_images: bool) -> Document:
    import docx  # python-docx

    try:
        d = docx.Document(str(path))
    except Exception as e:  # noqa: BLE001
        raise ExtractionError(f"Word ファイルを開けません: {path.name}: {e}") from e

    related = d.part.related_parts
    styles, default_size = _docx_styles(d)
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

    def emit(text: str, heading: bool = False, hints: str = "") -> None:
        nonlocal pending_imgs, pending_count, page_has_content
        text = text.strip()
        if not text and not pending_count:
            return
        blocks.append(Block(len(blocks) + 1, str(page), text, pending_count, pending_imgs, heading, hints))
        pending_imgs, pending_count = [], 0
        page_has_content = True

    def walk_paragraph(p_el) -> None:
        buf: list[str] = []
        sup: list[str] = []
        heading, hints = _docx_paragraph_format(p_el, styles, default_size)

        def flush_sup() -> None:
            # 上付き文字の番号（「〜と報告されている¹」）は引用番号として [1] の形にする。
            # 直前が英数字の上付き（m²、10³ など）は指数なのでそのまま
            if sup:
                s = "".join(sup)
                prev = "".join(buf)[-1:]
                if _SUP_CITE.fullmatch(s) and not re.match(r"[A-Za-z0-9]", prev):
                    buf.append(f"[{s.strip()}]")
                else:
                    buf.append(s)
                sup.clear()

        for el in p_el.iter():
            tag = el.tag
            if tag == f"{_W}t":
                r = el.getparent()
                va = r.find(f"{_W}rPr/{_W}vertAlign") if r is not None else None
                if va is not None and va.get(f"{_W}val") == "superscript":
                    sup.append(el.text or "")
                    continue
                flush_sup()
                buf.append(el.text or "")
                continue
            if tag in (f"{_W}tab", f"{_W}br", f"{_W}lastRenderedPageBreak"):
                flush_sup()
            if tag == f"{_W}tab":
                buf.append("\t")
            elif tag == f"{_W}br":
                if el.get(f"{_W}type") == "page":
                    emit("".join(buf), heading, hints)
                    buf = []
                    page_break()
                else:
                    buf.append(" ")
            elif tag == f"{_W}lastRenderedPageBreak":
                emit("".join(buf), heading, hints)
                buf = []
                page_break()
            elif tag == f"{_A}blip":
                collect_image(el.get(f"{_R}embed"))
            elif tag == f"{_V}imagedata":
                collect_image(el.get(f"{_R}id"))
        flush_sup()
        emit("".join(buf), heading, hints)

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
                    emit("| " + " | ".join(cells) + " |", hints="表の行")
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
