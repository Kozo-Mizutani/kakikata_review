"""提供資料（学生フォルダの refs/）の読み込みと参考文献との対応付け。仕様 9.6。

参考文献ごとに、次の順で対応する資料を探す。見つかれば Web には取りに行かない。
  1. ファイル名の文献番号（例: 1.pdf、[1]_論文名.pdf、ref1.txt、文献1.docx）
  2. 資料の中に、文献の URL または DOI が書かれている
  3. 資料の題名・冒頭が、文献の題名と一致する
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .references import Reference, title_similarity

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 50_000_000
HEAD_CHARS = 3_000          # 題名の照合に使う冒頭の文字数
TITLE_THRESHOLD = 0.8
MIN_TITLE_CHARS = 6

_NUM_NAME_RE = re.compile(r"^(?:\[|\(|（|［)?(?:ref|reference|文献|参考文献|no\.?)?[_\-\s]*(\d{1,4})(?:\]|\)|）|］)?(?:[_\-\s.　].*)?$",
                          re.I)
_URL_RE = re.compile(r"https?://[^\s<>\"'）」』】]+")
_DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s<>\"'）」』】]+", re.I)


@dataclass
class LocalSource:
    path: Path
    rel: str                       # 表示用（refs/xxx.pdf）
    title: str = ""
    text: str = ""
    number: int | None = None      # ファイル名の文献番号
    urls: set[str] = field(default_factory=set)   # 正規化した URL
    dois: set[str] = field(default_factory=set)   # 小文字の DOI
    error: str = ""
    used: bool = False

    @property
    def description(self) -> str:
        return f"提供資料（{self.rel}）"


def norm_url(url: str) -> str:
    u = re.sub(r"^https?://", "", url.strip().lower())
    u = re.sub(r"^www\.", "", u)
    u = u.split("#")[0]
    return u.rstrip("/.,;:)")


def _norm_text(s: str) -> str:
    return re.sub(r"[\W_]+", "", s.lower())


def _from_json(data: Any) -> tuple[str, str, list[str], list[str]]:
    """JSON から（題名, 本文, URL, DOI）を取り出す。よく使われるキーを優先し、なければ文字列をすべて連結する。"""
    title, urls, dois, texts = "", [], [], []

    def walk(x: Any, key: str = "") -> None:
        nonlocal title
        if isinstance(x, dict):
            for k, v in x.items():
                walk(v, str(k).lower())
        elif isinstance(x, list):
            for v in x:
                walk(v, key)
        elif isinstance(x, str):
            if key in ("title", "name", "題名", "タイトル") and not title:
                title = x
            elif key in ("url", "link", "href", "source", "source_url"):
                urls.append(x)
            elif key == "doi":
                dois.append(x)
            texts.append(x)
        elif isinstance(x, (int, float)) and not isinstance(x, bool):
            texts.append(str(x))

    walk(data)
    return title, "\n".join(texts), urls, dois


def read_source(path: Path, refs_dir: Path) -> LocalSource:
    rel = f"{refs_dir.name}/{path.relative_to(refs_dir).as_posix()}"
    src = LocalSource(path, rel)
    m = _NUM_NAME_RE.match(path.stem.strip())
    if m:
        src.number = int(m.group(1))
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            src.error = "ファイルが大きすぎます"
            return src
        ext = path.suffix.lower()
        urls: list[str] = []
        dois: list[str] = []
        if ext in (".txt", ".md"):
            from .extract import read_text_file
            src.text = read_text_file(path)
        elif ext == ".docx":
            import docx
            d = docx.Document(str(path))
            src.title = (d.core_properties.title or "").strip()
            parts = [p.text for p in d.paragraphs]
            for t in d.tables:
                for row in t.rows:
                    parts.append(" ".join(c.text for c in row.cells))
            src.text = "\n".join(parts)
        elif ext == ".pdf":
            import pymupdf
            with pymupdf.open(str(path)) as pdf:
                src.title = ((pdf.metadata or {}).get("title") or "").strip()
                src.text = "\n".join(p.get_text("text") for p in pdf)
        elif ext == ".json":
            from .extract import read_text_file
            src.title, src.text, urls, dois = _from_json(json.loads(read_text_file(path)))
        else:
            src.error = "未対応の形式"
            return src
    except Exception as e:  # noqa: BLE001
        src.error = f"読み込めません: {type(e).__name__}: {e}"
        return src
    if not src.title:
        src.title = next((ln.strip().lstrip("#").strip() for ln in src.text.splitlines() if ln.strip()), "")[:200]
    src.urls = {norm_url(u) for u in urls + _URL_RE.findall(src.text)}
    src.dois = {d.lower().rstrip(".,;:)") for d in dois + _DOI_RE.findall(src.text)}
    if not src.text.strip():
        src.error = "本文を抽出できません"
    return src


class LocalRefs:
    """1 人分の提供資料。"""

    def __init__(self, refs_dir: Path | None, files: list[Path]):
        self.refs_dir = refs_dir
        self.sources: list[LocalSource] = []
        if refs_dir is None:
            return
        for p in files:
            s = read_source(p, refs_dir)
            if s.error:
                log.warning("提供資料 %s を使えません: %s", s.rel, s.error)
            self.sources.append(s)
        log.info("提供資料: %s/ %d 件", refs_dir.name, len(self.sources))

    def __bool__(self) -> bool:
        return any(not s.error for s in self.sources)

    def match(self, ref: Reference) -> tuple[LocalSource | None, str]:
        """文献に対応する資料と、対応付けの根拠を返す。"""
        usable = [s for s in self.sources if not s.error]
        if not usable:
            return None, ""
        nums = [int(n) for n in re.findall(r"\d+", ref.label)] if re.fullmatch(r"\W*\d+\W*", ref.label or "") else []
        if nums:
            for s in usable:
                if s.number == nums[0]:
                    return self._use(s), "ファイル名の文献番号"
        if ref.url:
            u = norm_url(ref.url)
            for s in usable:
                if u in s.urls:
                    return self._use(s), "資料中の URL"
        if ref.doi:
            d = ref.doi.lower()
            for s in usable:
                if d in s.dois:
                    return self._use(s), "資料中の DOI"
        title = ref.title.strip()
        if len(_norm_text(title)) >= MIN_TITLE_CHARS:
            nt = _norm_text(title)
            best, best_sim = None, 0.0
            for s in usable:
                if nt in _norm_text(s.text[:HEAD_CHARS]):
                    return self._use(s), "資料の冒頭の題名"
                sim = title_similarity(title, s.title)
                if sim > best_sim:
                    best, best_sim = s, sim
            if best is not None and best_sim >= TITLE_THRESHOLD:
                return self._use(best), "資料の題名"
        return None, ""

    @staticmethod
    def _use(s: LocalSource) -> LocalSource:
        s.used = True
        return s

    def unused(self) -> list[LocalSource]:
        return [s for s in self.sources if not s.used]
