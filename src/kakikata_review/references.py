"""参考文献の抽出・Web 取得・Crossref。仕様 9 章。

Web 取得は説明ページ（テンプレート agent-info/template.html）に記載した方針に従う:
  - 識別情報（User-Agent）を付ける / robots.txt を確認（リダイレクト先も）
  - 文書に記載された URL のみ取得し、リンクはたどらない
  - 同一サイトへの間隔 1.0 秒以上 / 403 などを回避しない / ポート 80・443 のみ
"""
from __future__ import annotations

import difflib
import io
import logging
import re
import threading
import time
import unicodedata
import urllib.robotparser
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests

from .config import MIN_PER_HOST_DELAY, AgentConfig, ReferenceConfig
from .events import CancelToken

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 抽出

_HEADING_RE = re.compile(
    r"^[\s　■]*(?:[0-9０-９]+[.．、]?\s*|[IVXLC]+[.．]\s*|第[0-9０-９一二三四五六七八九十]+章\s*)?[【［\[(（]?\s*"
    r"(参考文献|引用文献|参考資料|参照文献|参考URL|参考ＵＲＬ|参考サイト|文献|References?|Bibliography|Works Cited)"
    r"\s*(?:一覧|リスト)?[】］\])）]?[\s　:：]*$",
    re.I,
)
URL_RE = re.compile(r"https?://[^\s<>\"'（）「」『』【】、。，　]+")
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>，、。]+)", re.I)


def clean_url(url: str) -> str:
    url = url.rstrip(".,;:]}>")
    while url.endswith(")") and url.count("(") < url.count(")"):
        url = url[:-1]
    return url


def extract_urls(text: str) -> list[str]:
    seen: dict[str, None] = {}
    for m in URL_RE.finditer(text):
        seen.setdefault(clean_url(m.group(0)), None)
    return list(seen)


def is_reference_heading(text: str) -> bool:
    return bool(_HEADING_RE.match(text.strip())) if len(text) <= 40 else False


@dataclass
class Reference:
    label: str
    raw: str
    title: str = ""
    authors: str = ""
    year: str = ""
    url: str = ""
    doi: str = ""


@dataclass
class Citation:
    ref: str      # 本文中の引用表記（[3]、(山田, 2020) など）
    page: str | None
    para: int | None
    quote: str
    claim: str


# ---------------------------------------------------------------- 番号方式の引用表記の機械的な取り出し（仕様 9.2）

# 文献の一覧の各項目の先頭の番号: [1] ［1］ (1) （1） 1) 1. 1．
_LABEL_RE = re.compile(r"^\s*(?:\[\s*(\d+)\s*\]|\(\s*(\d+)\s*\)|(\d+)\s*\)|(\d+)\s*[.．](?!\d))")
_STYLE_OF_GROUP = {1: "bracket", 2: "paren", 3: "close", 4: "dot"}


def list_label(raw: str) -> tuple[str, str] | None:
    """文献の記載の先頭の番号と、その書き方（bracket / paren / close / dot）。"""
    m = _LABEL_RE.match(unicodedata.normalize("NFKC", raw))
    if not m:
        return None
    for g, style in _STYLE_OF_GROUP.items():
        if m.group(g):
            return str(int(m.group(g))), style
    return None


def apply_list_labels(refs: list["Reference"]) -> str | None:
    """文献の番号を記載の先頭から機械的に取り直し、一覧の番号の書き方（多数のもの）を返す。

    LLM は著者が組織の文献などで番号の代わりに「著者名＋年」を入れることがあるため、記載に番号があればそれを使う。
    """
    styles: dict[str, int] = {}
    for r in refs:
        got = list_label(r.raw)
        if got:
            r.label = got[0]
            styles[got[1]] = styles.get(got[1], 0) + 1
    if not styles or sum(styles.values()) < max(1, len(refs) // 2):
        return None
    return max(styles, key=lambda s: styles[s])


# 本文中の番号方式の引用表記。[1] [1,2] [1-3] [1]–[3] [1][2]（全角も可）
_BRACKET_CITE = re.compile(r"\[\s*\d+(?:\s*[,、\-–〜~－]\s*\d+)*\s*\](?:\s*[-–〜~－,、]?\s*\[\s*\d+(?:\s*[,、\-–〜~－]\s*\d+)*\s*\])*")
_PAREN_CITE = re.compile(r"\(\s*\d+(?:\s*[,、\-–〜~－]\s*\d+)*\s*\)")
_CLOSE_CITE = re.compile(r"(?<![\d(])\d+(?:\s*[,、\-–〜~－]\s*\d+)*\)")
_SENT_SPLIT = re.compile(r"(?<=[。．！？!?])|(?<=\.\s)")


@dataclass
class Marker:
    text: str           # 本文中の表記（例: [2][3]）
    nums: list[int]
    block: int          # doc.blocks の位置
    sentence: str       # 表記を含む文
    certain: bool       # True: [n] の形（紛れない）。False: (n)・n) の形（箇条書き・式番号と紛れる。候補）


def find_markers(blocks: list[Any], style: str | None, labels: set[int]) -> list[Marker]:
    """本文から番号方式の引用表記を拾う。一覧の番号の書き方に合わせ、一覧にある番号を含むものだけを返す。

    [n] の形は紛れないので確定として扱う。(n)・n) の形は箇条書き・式番号と紛れるため候補にとどめる。
    """
    rx_list = [(_BRACKET_CITE, True)]
    if style == "paren":
        rx_list.append((_PAREN_CITE, False))
    elif style == "close":
        rx_list.append((_CLOSE_CITE, False))
    out: list[Marker] = []
    for i, b in blocks:
        if getattr(b, "heading", False):
            continue
        text = unicodedata.normalize("NFKC", b.text)
        for rx, certain in rx_list:
            for m in rx.finditer(text):
                nums = sorted(_digits(re.sub(r"[\])]\s*[-–〜~－]\s*[\[(]", "-", m.group(0))))
                if not nums:
                    continue
                # [n] の形は、一覧にない番号（一覧の最大の番号より少し大きいものまで）も拾う（一覧にない文献の引用の検出）。
                # (n)・n) の形は一覧にある番号だけ
                limit = max(labels, default=0) + 5
                if not (any(n in labels for n in nums) if not certain else all(0 < n <= limit for n in nums)):
                    continue
                before = text[max(0, m.start() - 4):m.start()]
                if re.search(r"[A-Za-z0-9_]$", before) and not re.search(r"\.$", before):
                    continue                             # a[1]、x(2) のようなコード・数式
                if not certain and (m.start() == 0 or re.search(r"(?:式|Eq\.?|eq\.?)\s*$", before)):
                    continue                             # 行頭の (1)・1) は箇条書き、式(1) は式番号
                sent = _sentence_at(text, m.start())
                out.append(Marker(m.group(0), nums, i, sent, certain))
    return out


def _sentence_at(text: str, pos: int) -> str:
    start = 0
    for m in _SENT_SPLIT.finditer(text):
        if m.end() > pos:
            break
        start = m.end()
    end_m = re.search(r"[。．！？!?]|\.\s", text[pos:])
    end = pos + (end_m.end() if end_m else len(text) - pos)
    s = text[start:end].strip()
    return s if len(s) <= 120 else s[:120] + "…"


def _digits(s: str) -> set[int]:
    nums: set[int] = set()
    for a, b in re.findall(r"(\d+)\s*[-–〜~－]\s*(\d+)", s):
        lo, hi = int(a), int(b)
        if 0 < hi - lo <= 50:
            nums.update(range(lo, hi + 1))
    nums.update(int(x) for x in re.findall(r"\d+", s))
    return nums


def match_citation(marker: str, refs: list[Reference]) -> list[Reference]:
    """引用表記に対応する参考文献を返す。番号方式と著者年方式に対応。"""
    m = unicodedata.normalize("NFKC", marker.strip())
    # 連続した表記: 「[2][3][4][5]」→ 2,3,4,5、「[2]–[5]」→ 2-5（かっこを外すと「2345」とつながるため先に区切る）
    m2 = re.sub(r"[\])]\s*[-–〜~－]\s*[\[(]", "-", m)
    m2 = re.sub(r"[\])]\s*[,、]?\s*[\[(]", ",", m2)
    norm = re.sub(r"[\s\[\]()]", "", m2)
    if norm and re.fullmatch(r"[\d,，、\-–〜~－]+", norm):
        nums = _digits(norm)
        out = []
        for r in refs:
            lab = re.sub(r"\D", "", r.label)
            if lab and int(lab) in nums:
                out.append(r)
        return out
    years = re.findall(r"(?:19|20)\d{2}", m)
    words = [w for w in re.split(r"[\s,，、;；()（）\[\]［］.・&]+|et al|ほか|他|ら", m)
             if len(w) >= 2 and not re.fullmatch(r"\d+[a-z]?", w)]
    out = []
    for r in refs:
        hay = f"{r.raw} {r.authors} {r.year}".lower()
        if years and not any(y in hay for y in years):
            continue
        if words and any(w.lower() in hay for w in words):
            out.append(r)
    return out


def complete_links(refs: list[Reference]) -> None:
    """LLM が拾い損ねた URL / DOI を原文から補完する。"""
    for r in refs:
        if not r.url:
            urls = extract_urls(r.raw)
            if urls:
                r.url = urls[0]
        else:
            r.url = clean_url(r.url.strip())
        if not r.doi:
            m = DOI_RE.search(r.raw)
            if m:
                r.doi = m.group(1).rstrip(".,;)")
        if r.url and not r.doi:
            m = re.search(r"doi\.org/(10\.\d{4,9}/\S+)", r.url, re.I)
            if m:
                r.doi = m.group(1)


# ---------------------------------------------------------------- Web 取得

@dataclass
class FetchResult:
    url: str
    ok: bool
    status: int = 0
    final_url: str = ""
    content_type: str = ""
    title: str = ""
    text: str = ""
    raw: bytes = b""
    is_pdf: bool = False
    error: str = ""
    blocked: str = ""  # robots / port / cap / scheme / excluded

    def describe(self) -> str:
        if self.blocked == "robots":
            return "robots.txt により取得せず"
        if self.blocked == "cap":
            return "同一サイトの上限により未確認"
        if self.blocked == "port":
            return "ポート 80/443 以外のため取得せず"
        if self.blocked == "scheme":
            return "http(s) 以外のため取得せず"
        if self.blocked == "excluded":
            return "運用者の設定（取得しないサイト）により取得せず"
        if self.ok:
            return f"取得成功（{'PDF' if self.is_pdf else 'HTML/テキスト'}, {len(self.text)}字）"
        return f"取得失敗（{self.error or f'HTTP {self.status}'}）"

    @property
    def dead_link(self) -> bool:
        """リンク切れと判断できるか（403/429 等はボット拒否の可能性があるので含めない）。"""
        return (not self.ok and not self.blocked
                and (self.status in (404, 410) or self.error.startswith("接続できません")))


class Fetcher:
    """agent-info の方針に従って Web 資料を取得する。実行全体で 1 つ共有する（キャッシュ・間隔管理）。"""

    ALLOWED_PORTS = (80, 443)  # テストでのみ差し替える
    MAX_REDIRECTS = 5

    def __init__(self, agent: AgentConfig, cfg: ReferenceConfig, cancel: CancelToken | None = None):
        if not agent.configured:
            raise ValueError("エージェントの識別情報が未設定のため Web 取得はできません")
        self.cfg = cfg
        self.headers = {"User-Agent": agent.user_agent}
        self.robots_name = agent.robots_name
        self.excluded = [h.lower().strip().lstrip(".") for h in agent.excluded_hosts if h.strip()]
        self.delay = max(MIN_PER_HOST_DELAY, cfg.per_host_delay)
        self.cancel = cancel or CancelToken()
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._cache: dict[str, FetchResult] = {}
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._crossref_lock = threading.Lock()  # Crossref は同時に 1 本まで

    def _host_lock(self, key: str) -> threading.Lock:
        """同一サイトへの取得を 1 本ずつにするためのロック（違うサイトは並行して取得できる）。"""
        with self._lock:
            return self._host_locks.setdefault(key, threading.Lock())

    # ---- 基本
    def is_excluded(self, url: str) -> bool:
        """運用者が取得しないと決めたサイト（サブドメインを含む）か。"""
        host = (urlparse(url).hostname or "").lower()
        return any(host == h or host.endswith("." + h) for h in self.excluded)

    def _port_ok(self, url: str) -> bool:
        u = urlparse(url)
        if u.scheme not in ("http", "https"):
            return False
        try:
            port = u.port or (443 if u.scheme == "https" else 80)
        except ValueError:
            return False
        return port in self.ALLOWED_PORTS

    def _wait(self, host: str) -> None:
        with self._lock:
            now = time.monotonic()
            at = max(now, self._last.get(host, -1e9) + self.delay)
            self._last[host] = at
        if at > now:
            self.cancel.sleep(at - now)

    def _get(self, url: str, **kw: Any) -> requests.Response:
        self.cancel.check()
        self._wait(urlparse(url).netloc.lower())
        return requests.get(url, headers={**self.headers, **kw.pop("headers", {})},
                            timeout=self.cfg.timeout, allow_redirects=False, **kw)

    def allowed_by_robots(self, url: str) -> bool:
        u = urlparse(url)
        base = f"{u.scheme}://{u.netloc}"
        with self._host_lock("robots:" + base):
            return self._allowed_by_robots(base, url)

    def _allowed_by_robots(self, base: str, url: str) -> bool:
        if base not in self._robots:
            rp: urllib.robotparser.RobotFileParser | None = urllib.robotparser.RobotFileParser()
            try:
                r = self._get(base + "/robots.txt")
                if r.status_code in (401, 403):
                    rp.disallow_all = True  # type: ignore[union-attr]
                elif r.status_code >= 300:
                    rp = None  # robots.txt なし → 制限なし
                else:
                    rp.parse(r.text.splitlines())  # type: ignore[union-attr]
            except requests.RequestException:
                rp = None
            self._robots[base] = rp
            log.debug("robots.txt 確認: %s", base)
        rp = self._robots[base]
        return True if rp is None else rp.can_fetch(self.robots_name, url)

    # ---- ページの取得
    def fetch(self, url: str, counter: "HostCounter | None" = None) -> FetchResult:
        host = urlparse(url).netloc.lower()
        with self._host_lock("host:" + host):
            if url in self._cache:
                return self._cache[url]
            if counter is not None and not counter.take(host):
                res = FetchResult(url, False, blocked="cap")
                log.info("取得見送り（同一サイトの上限 %d 件）: %s", counter.limit, url)
                return res  # 上限による見送りはキャッシュしない
            res = self._fetch(url)
            self._cache[url] = res
        log.info("参考文献の取得: %s → %s", url, res.describe())
        return res

    def _fetch(self, url: str) -> FetchResult:
        if urlparse(url).scheme not in ("http", "https"):
            return FetchResult(url, False, blocked="scheme")
        current = url
        for _ in range(self.MAX_REDIRECTS + 1):
            if self.is_excluded(current):
                return FetchResult(url, False, final_url=current, blocked="excluded")
            if not self._port_ok(current):
                return FetchResult(url, False, final_url=current, blocked="port")
            if not self.allowed_by_robots(current):
                return FetchResult(url, False, final_url=current, blocked="robots")
            try:
                r = self._get(current, stream=True)
            except requests.RequestException as e:
                return FetchResult(url, False, final_url=current, error=f"接続できません: {type(e).__name__}")
            with r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    current = urljoin(current, r.headers["Location"])
                    continue
                res = FetchResult(url, r.status_code < 300, r.status_code, current,
                                  r.headers.get("Content-Type", "").lower())
                if not res.ok:
                    res.error = f"HTTP {r.status_code}"
                    return res
                data = bytearray()
                for chunk in r.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > self.cfg.max_download_bytes:
                        break
                return self._parse(res, bytes(data), r.encoding)
        return FetchResult(url, False, final_url=current, error="リダイレクトが多すぎます")

    @staticmethod
    def _parse(res: FetchResult, data: bytes, encoding: str | None) -> FetchResult:
        try:
            res.title, res.text, res.is_pdf = html_or_pdf_to_text(data, res.content_type, encoding)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"内容を解析できません: {e}"
            return res
        res.raw = data
        if not res.text.strip():
            res.ok, res.error = False, "本文を抽出できません"
        return res

    # ---- Crossref（public 枠・連絡先なし。1 秒 1 回・同時 1 本）
    def _crossref_get(self, url: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        if self.is_excluded(url) or not self._port_ok(url) or not self.allowed_by_robots(url):
            log.info("Crossref への問い合わせを見送り（robots.txt）: %s", url)
            return None
        with self._crossref_lock:
            for attempt in range(3):
                try:
                    r = self._get(url, params=params)
                except requests.RequestException as e:
                    log.info("Crossref 接続エラー: %s", e)
                    return None
                if r.status_code == 429:
                    wait = _retry_after(r) or 5 * (attempt + 1)
                    log.info("Crossref 429（%s 秒待機）", wait)
                    self.cancel.sleep(min(wait, 60))
                    continue
                interval = _rate_interval(r)
                if interval:
                    with self._lock:  # 応答ヘッダで指定された間隔を守る
                        host = urlparse(url).netloc.lower()
                        self._last[host] = max(self._last.get(host, 0), time.monotonic() + interval - self.delay)
                if r.status_code != 200:
                    return None
                try:
                    return r.json().get("message")
                except ValueError:
                    return None
        return None

    def crossref_work(self, doi: str) -> dict[str, Any] | None:
        url = f"https://api.crossref.org/works/{quote(doi, safe='/')}"
        log.info("Crossref 問い合わせ（DOI）: %s", doi)
        return self._crossref_get(url)

    def crossref_search(self, bibliographic: str) -> dict[str, Any] | None:
        log.info("Crossref 問い合わせ（書誌検索）: %s", bibliographic[:80])
        msg = self._crossref_get("https://api.crossref.org/works",
                                 {"query.bibliographic": bibliographic[:500], "rows": 1})
        items = (msg or {}).get("items") or []
        return items[0] if items else None


class HostCounter:
    """1 文書あたりの同一サイトの取得件数（仕様 9.2）。"""

    def __init__(self, limit: int):
        self.limit = limit
        self.counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def take(self, host: str) -> bool:
        with self._lock:
            n = self.counts.get(host, 0)
            if n >= self.limit:
                return False
            self.counts[host] = n + 1
            return True


def _retry_after(r: requests.Response) -> float | None:
    try:
        return float(r.headers.get("Retry-After", ""))
    except ValueError:
        return None


def _rate_interval(r: requests.Response) -> float | None:
    """X-Rate-Limit-Limit / X-Rate-Limit-Interval（例: 5 と 1s）から 1 回あたりの間隔を求める。"""
    try:
        limit = float(r.headers.get("X-Rate-Limit-Limit", ""))
        interval = float(r.headers.get("X-Rate-Limit-Interval", "").rstrip("s"))
        return interval / limit if limit > 0 else None
    except ValueError:
        return None


def html_or_pdf_to_text(data: bytes, ctype: str, encoding: str | None) -> tuple[str, str, bool]:
    if "pdf" in ctype or data[:5] == b"%PDF-":
        import pymupdf

        with pymupdf.open(stream=io.BytesIO(data), filetype="pdf") as pdf:
            title = (pdf.metadata or {}).get("title", "") or ""
            return title, "\n".join(p.get_text("text") for p in pdf), True
    if "html" in ctype or b"<html" in data[:2000].lower():
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(data, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else ""
        for t in soup(["script", "style", "noscript", "nav", "footer", "header", "form", "aside", "svg"]):
            t.decompose()
        text = soup.get_text("\n")
        text = re.sub(r"[ \t　]+", " ", text)
        return title, re.sub(r"\n\s*\n+", "\n\n", text).strip(), False
    if ctype.startswith("text/") or not ctype:
        return "", data.decode(encoding or "utf-8", errors="replace"), False
    raise ValueError(f"未対応の Content-Type: {ctype}")


def strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()


def title_similarity(a: str, b: str) -> float:
    def n(x: str) -> str:
        return re.sub(r"[\W_]+", "", x.lower())
    return difflib.SequenceMatcher(None, n(a), n(b)).ratio() if a and b else 0.0


# ---------------------------------------------------------------- 照合用の抜粋

def _bigrams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", s.lower())
    return {s[i:i + 2] for i in range(len(s) - 1)}


def select_relevant(source: str, queries: list[str], budget: int, window: int = 1000) -> str:
    """取得内容が長い場合、引用内容と文字バイグラムが多く重なる部分を優先して budget 文字に収める。"""
    if len(source) <= budget:
        return source
    windows = [source[i:i + window] for i in range(0, len(source), window)]
    q: set[str] = set().union(*(_bigrams(x) for x in queries)) if queries else set()
    scored = sorted(range(1, len(windows)), key=lambda i: -len(_bigrams(windows[i]) & q))
    keep = {0}  # 冒頭（題名・要旨）は常に含める
    used = len(windows[0])
    for i in scored:
        if used + len(windows[i]) > budget:
            break
        keep.add(i)
        used += len(windows[i])
    out: list[str] = []
    prev = -1
    for i in sorted(keep):
        if prev >= 0 and i != prev + 1:
            out.append("\n……（中略）……\n")
        out.append(windows[i])
        prev = i
    return "".join(out)


@dataclass
class RefCheck:
    """参考文献 1 件ごとの確認結果（結果ファイルの「参考文献チェック詳細」と references.json）。"""
    label: str
    raw: str
    url: str = ""
    doi: str = ""
    crossref: str = ""        # Crossref の確認結果
    fetch_status: str = ""    # 取得状況の説明
    source_file: str = ""     # 保存した取得内容（_work 内の相対パス）
    citations: int = 0
    verdicts: list[dict[str, Any]] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
