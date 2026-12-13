"""参考文献チェックの処理（仕様 9 章）。"""
from __future__ import annotations

import logging
import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from . import prompts
from .config import Config
from .events import Cancelled
from .extract import Block, Document, strip_markers
from .llm import ChatModel
from .localrefs import LocalRefs
from .profiles import Profile
from .references import (Citation, Fetcher, HostCounter, Marker, RefCheck, Reference, _digits,
                         apply_list_labels, complete_links, extract_urls, find_markers, is_reference_heading,
                         match_citation, select_relevant, strip_tags, title_similarity)
from .workspace import safe_name

log = logging.getLogger(__name__)

# 取得内容を保存するコールバック: (保存名, データ) -> _work 内の相対パス
SaveFn = Callable[[str, bytes | str], str]


@dataclass
class RefOutcome:
    findings: list[dict[str, Any]] = field(default_factory=list)   # 生の指摘（page, para, quote, problem, suggestion, location）
    checks: list[RefCheck] = field(default_factory=list)
    section_found: bool = False
    inline: bool = False      # 見出しがなく、本文中の出典表示（参考：… と URL）を文献として扱った
    notes: list[str] = field(default_factory=list)   # 結果の「注意事項」に載せる事項
    uncertain_markers: list[Marker] = field(default_factory=list)   # (n)・n) の形の引用表記の候補


@dataclass
class _Item:
    """参考文献 1 件分の作業領域（並列処理の間はこの中だけを書き換える）。"""
    ref: Reference
    rc: RefCheck
    cits: list[dict[str, Any]]
    page: str | None
    para: int | None
    source_desc: str = ""
    source_text: str = ""
    local_rel: str = ""            # 提供資料を使う場合の表示名（refs/1.pdf）。空なら Web・Crossref
    notes: list[str] = field(default_factory=list)   # 結果の注意事項（教員向け）
    fetch_findings: list[dict[str, Any]] = field(default_factory=list)
    other_findings: list[dict[str, Any]] = field(default_factory=list)


def _host_key(ref: Reference) -> str:
    """取得をまとめる単位（同じサイトの文献は 1 つの作業で順に取得する）。"""
    if ref.url:
        return urlparse(ref.url).netloc.lower()
    if ref.doi:
        return "doi.org"
    return "api.crossref.org"


def _run_parallel(fn: Callable[[Any], None], items: list[Any], workers: int) -> None:
    if workers <= 1 or len(items) <= 1:
        for x in items:
            fn(x)
        return
    with ThreadPoolExecutor(min(workers, len(items))) as ex:
        futs = [ex.submit(fn, x) for x in items]
        for fut in futs:
            fut.result()  # 例外（取り消しを含む）はここで送出する


def find_section(doc: Document) -> int | None:
    """参考文献見出しのブロック位置（最後に現れたもの）。

    文書の構造の読み取りで見出しと判断された段落を優先し、なければすべての段落から探す。
    """
    idx = None
    for i, b in enumerate(doc.blocks):
        if b.heading and is_reference_heading(b.text):
            idx = i
    if idx is None:
        for i, b in enumerate(doc.blocks):
            if is_reference_heading(b.text):
                idx = i
    return idx if idx is not None and idx < len(doc.blocks) - 1 else None


# 本文中の出典表示（「参考：」「出典：」「参考画像：」「引用元：」など）
_SOURCE_NOTE_RE = re.compile(r"^\s*[（(【\[〔]?\s*(?:参考|出典|引用|参照|出所|資料|画像|図|写真|表)[^:：\n]{0,8}[:：]")
_IMAGE_BLOCK_RE = re.compile(r"^\[図・画像")
_BODY_MAX_CHARS = 800
_BODY_MAX_BLOCKS = 6


_HEADING_LIKE_RE = re.compile(r"^\s*(?:【.*】|〔.*〕|■|◆|●|第\s*[0-9０-９一二三四五六七八九十]+\s*[章節]|[0-9０-９]+(?:[.．][0-9０-９]+)*[.．]?\s)")


def _is_note(text: str) -> bool:
    return bool(_SOURCE_NOTE_RE.match(text))


def _is_heading_like(block: Block) -> bool:
    """見出しらしい行（スタイルの見出し、【…】、第n章、番号付きの短い行、句点のないごく短い行）。"""
    t = block.text.strip()
    if block.heading:
        return True
    return len(t) <= 40 and (bool(_HEADING_LIKE_RE.match(t)) or (len(t) <= 10 and "。" not in t))


def inline_sources(doc: Document, max_lookback: int = 3) -> list[tuple[Reference, list[dict[str, Any]], list[int]]]:
    """参考文献の見出しがない文書で、本文中の URL を位置で出典表示と本文に結び付ける。

    URL ごとに (文献, 引用箇所の一覧, 出典表示のブロック番号の一覧) を返す。
    - 出典表示: URL の行と、その直前の短い行（最大 max_lookback 行。「参考：」などで始まる行まで）
    - 引用箇所: 出典表示の直前の本文（その資料に基づいて書いたと考えられる記述）。見出し・別の出典表示で止める
    """
    blocks = doc.blocks
    order: dict[str, tuple[Reference, list[dict[str, Any]], list[int]]] = {}
    prev: tuple[int, list[Block], str] | None = None   # 直前の出典表示の (末尾のブロック番号, 本文, 文中の本文)
    for i, b in enumerate(blocks):
        urls = extract_urls(b.text)
        if not urls:
            continue
        rest = b.text
        for u in urls:
            rest = rest.replace(u, " ")
        rest = re.sub(r"\s+", " ", rest).strip(" 　:：()（）<>＜＞")
        caption: list[str] = []
        body_inline = ""
        start = i
        if rest and _is_note(rest):
            caption = [rest]
        elif len(rest) >= 15:
            body_inline = rest          # 文中の URL（「詳しくは https://… を参照」など）
        else:
            if rest:
                caption = [rest]
            # 直前の短い行を出典表示として集める（「参考：」などで始まる行で止める）
            j = i - 1
            found = []
            while j >= 0 and len(found) < max_lookback:
                t = blocks[j].text.strip()
                if not t or extract_urls(t) or blocks[j].heading or len(t) > 80 or _IMAGE_BLOCK_RE.match(t):
                    break
                found.insert(0, j)
                if _is_note(t):
                    break
                j -= 1
            if found and (_is_note(blocks[found[0]].text) or len(found) <= 2):
                caption = [blocks[k].text.strip() for k in found] + caption
                start = found[0]
        # 本文: 出典表示より前のブロックを、見出し・別の出典表示・URL の行まで遡る
        body: list[Block] = []
        chars = len(body_inline)
        k = start - 1 if not body_inline else i - 1
        while k >= 0 and len(body) < _BODY_MAX_BLOCKS and chars < _BODY_MAX_CHARS:
            t = blocks[k].text.strip()
            if extract_urls(t) or _is_note(t) or (t and _is_heading_like(blocks[k])):
                break
            if t and not _IMAGE_BLOCK_RE.match(t):
                body.insert(0, blocks[k])
                chars += len(t)
            k -= 1
        if not body and not body_inline and prev and k == prev[0]:
            # 出典表示が続く場合（同じ記述に複数の出典）は、直前の出典と同じ本文に結び付ける
            body, body_inline = prev[1], prev[2]
        prev = (i, body, body_inline)
        claim_parts = [x.text.strip() for x in body] + ([body_inline] if body_inline else [])
        claim = "\n".join(claim_parts)[-_BODY_MAX_CHARS:]
        for u in urls:
            if u not in order:
                cap = " ".join(caption)
                title = _SOURCE_NOTE_RE.sub("", cap).strip() if cap else ""
                label = f"出典{len(order) + 1}"
                order[u] = (Reference(label, f"{cap} {u}".strip(), title=title, url=u), [], [])
            ref, cits, notes = order[u]
            notes.append(start)
            if claim:
                first = body[0] if body else b
                cits.append({"page": first.page, "para": first.no,
                             "quote": claim_parts[0][:60], "claim": claim, "ref": ref.label})
    return list(order.values())


def _inline_format_finding(doc: Document, note_blocks: list[int], examples: int) -> dict[str, Any]:
    b = doc.blocks[note_blocks[0]]
    others = [doc.loc_of(doc.blocks[i]) for i in note_blocks[1:1 + examples]]
    return {"page": b.page, "para": b.no, "location": "出典の示し方", "quote": b.text.strip()[:60], "others": others,
            "problem": "参考文献の一覧がなく、出典が本文中に「参考：…」や URL だけで示されています。"
                       "本文のどの記述がどの資料に基づくのかが分かりにくく、レポート・論文の引用の形式になっていません。",
            "suggestion": "本文の該当箇所に [1] などの引用番号を付け、文末に「参考文献」の見出しを設けて、"
                          "各資料を「著者（運営者）、題名、サイト名、公開日（更新日）、URL、閲覧日」の形で記載してください。"
                          "図を引用した場合は、図番号とキャプションを付け、キャプションに出典の番号を示してください。"}


def _ref_position(doc: Document, start: int, ref: Reference) -> tuple[str | None, int | None]:
    probe = [ref.url, ref.raw[:20]]
    for b in doc.blocks[start:]:
        if any(p and p in b.text for p in probe):
            return b.page, b.no
    b = doc.blocks[start - 1] if start > 0 else doc.blocks[0]
    return b.page, b.no


def _merge_markers(doc: Document, start: int, style: str | None, labels: set[int],
                   citations: list[Citation]) -> tuple[list[Citation], list[Marker]]:
    """本文から機械的に拾った引用表記を、LLM が報告した引用箇所に加える。

    [n] の形は、LLM が同じ段落で同じ番号を報告していなければ引用箇所として加える。
    (n)・n) の形は箇条書き・式番号と紛れるので加えず、候補として返す（「引用箇所が見つからない」の指摘を出さないためだけに使う）。
    """
    have: set[tuple[int, int | None]] = set()
    for c in citations:
        for n in _citation_numbers(c.ref):
            have.add((n, c.para))
    merged = list(citations)
    uncertain: list[Marker] = []
    added = 0
    for mk in find_markers(list(enumerate(doc.blocks[:start])), style, labels):
        b = doc.blocks[mk.block]
        if not mk.certain:
            uncertain.append(mk)
            continue
        if all((n, b.no) in have for n in mk.nums):
            continue
        merged.append(Citation(mk.text, b.page, b.no, mk.sentence, ""))
        have.update((n, b.no) for n in mk.nums)
        added += 1
    if added:
        log.info("本文の引用表記を機械的に %d 件加えました（LLM の報告になかったもの）", added)
    return merged, uncertain


def _citation_numbers(ref: str) -> set[int]:
    s = unicodedata.normalize("NFKC", ref)
    s = re.sub(r"[\])]\s*[-–〜~－]\s*[\[(]", "-", s)
    if not re.fullmatch(r"[\s\[\]()\d,、\-–〜~－]+", s):
        return set()
    return _digits(s)


def parse_references(llm: ChatModel, profile: Profile, doc: Document, start: int, max_chars: int) -> list[Reference]:
    refs: list[Reference] = []
    blocks = doc.blocks[start:]
    pieces: list[list] = [[]]
    size = 0
    for b in blocks:
        if pieces[-1] and size + len(b.text) > max_chars:
            pieces.append([])
            size = 0
        pieces[-1].append(b)
        size += len(b.text) + 8
    for i, piece in enumerate(pieces):
        res = llm.chat_json(prompts.parse_refs_messages(profile, doc.render(piece)), task=f"references:parse{i + 1}")
        for r in res.get("references") or []:
            if isinstance(r, dict) and str(r.get("raw", "")).strip():
                refs.append(Reference(str(r.get("label", "")).strip() or str(len(refs) + 1),
                                      strip_markers(str(r["raw"]).strip()), strip_markers(str(r.get("title", "") or "")),
                                      str(r.get("authors", "") or ""), str(r.get("year", "") or ""),
                                      str(r.get("url", "") or ""), str(r.get("doi", "") or "")))
    complete_links(refs)
    return refs


def check_references(cfg: Config, llm: ChatModel, profile: Profile, doc: Document,
                     citations: list[Citation], fetcher: Fetcher | None, save: SaveFn | None,
                     progress: Callable[[int, int], None] | None = None,
                     on_fetch: Callable[[str, str], None] | None = None,
                     local: LocalRefs | None = None) -> RefOutcome:
    out = RefOutcome()
    rc_cfg = cfg.references
    start = find_section(doc)
    inline: list[tuple[Reference, list[dict[str, Any]], list[int]]] = []
    if start is not None:
        out.section_found = True
        refs = parse_references(llm, profile, doc, start + 1, cfg.llm.max_input_chars // 2)
        sec_start = start + 1
    else:
        # 見出しがない場合は、本文中の URL を、位置で出典表示とその前の本文に結び付けて文献として扱う
        inline = inline_sources(doc)
        refs = [r for r, _, _ in inline]
        sec_start = 0
        if not refs:
            return out
        out.inline = True
        notes = sorted({n for _, _, ns in inline for n in ns})
        out.findings.append(_inline_format_finding(doc, notes, cfg.review.similar_examples))
        log.info("参考文献の見出しがないため、本文中の出典表示 %d 件（URL %d 件）を位置で対応付けます", len(notes), len(refs))
    # 番号方式の一覧なら、文献の番号を記載の先頭から機械的に取り直し、本文の引用表記も機械的に拾う（仕様 9.2）。
    # 引用箇所を LLM の応答だけから取ると、応答が切れたときに失われ、表記の読み違いも起きるため
    if out.section_found and refs:
        style = apply_list_labels(refs)
        labels = {int(r.label) for r in refs if r.label.isdigit()}
        if labels:
            citations, uncertain = _merge_markers(doc, start, style, labels, citations)
            out.uncertain_markers = uncertain
    if len(refs) > rc_cfg.max_refs:
        log.warning("参考文献が多いため先頭の %d 件のみ確認します（%d 件中）", rc_cfg.max_refs, len(refs))
        refs = refs[:rc_cfg.max_refs]

    # 引用箇所と文献の対応付け
    by_ref: dict[int, list[dict[str, Any]]] = {i: [] for i in range(len(refs))}
    for i, (_, cits, _) in enumerate(inline[:len(refs)]):
        by_ref[i] = list(cits)
    for c in (citations if not inline else []):
        matched = match_citation(c.ref, refs)
        if not matched and out.section_found:
            out.findings.append({"page": c.page, "para": c.para, "location": f"引用 {c.ref}", "quote": c.quote,
                                 "problem": f"引用表記「{c.ref}」に対応する文献が参考文献リストに見当たりません。",
                                 "suggestion": "引用表記と参考文献リストの対応を確認し、文献を追加するか表記を修正してください。"})
        for r in matched:
            by_ref[refs.index(r)].append({"page": c.page, "para": c.para,
                                          "quote": c.quote, "claim": c.claim, "ref": c.ref})

    if out.section_found and refs and not citations:
        b = doc.blocks[start]
        out.findings.append({"page": b.page, "para": b.no, "location": "参考文献", "quote": "",
                             "problem": "本文中に参考文献の引用表記が見当たりません（要確認）。",
                             "suggestion": "本文中で、どの記述がどの文献に基づくかを引用表記で示してください。"})

    counter = HostCounter(cfg.max_per_host)
    items: list[_Item] = []
    for i, ref in enumerate(refs):
        page, para = _ref_position(doc, sec_start, ref)
        items.append(_Item(ref, RefCheck(ref.label, ref.raw, ref.url, ref.doi, citations=len(by_ref[i])),
                           by_ref[i], page, para))
    total = len(items)
    done = 0
    done_lock = threading.Lock()

    def tick() -> None:
        nonlocal done
        with done_lock:
            done += 1
            n = done
        if progress:
            progress(n, total)

    # 1. 提供資料（refs/）にあれば、それを使う（Web には取りに行かない）
    if local is not None and rc_cfg.local_refs and local:
        for it in items:
            src, why = local.match(it.ref)
            if src:
                it.source_desc = src.description
                it.source_text = (f"題名: {src.title}\n" if src.title else "") + src.text
                it.local_rel = src.rel
                it.rc.fetch_status = f"提供資料を参照（{src.rel}。{why}で対応付け）"
                log.info("参考文献 %s: 提供資料 %s を使用（%s）", it.ref.label, src.rel, why)
        for s in local.unused():
            out.notes.append(f"提供資料 {s.rel} は、どの参考文献にも対応付けられなかったため使っていません"
                             + (f"（{s.error}）" if s.error else "") + "。")

    # 2. Web 取得・Crossref（違うサイトは fetch_concurrency 本まで並行、同じサイトは 1 つの作業で順に）
    def gather(group: list[_Item]) -> None:
        for it in group:
            try:
                it.source_desc, it.source_text = _gather_source(cfg, fetcher, it.ref, it.rc, counter, save,
                                                                on_fetch, it.page, it.para, it.fetch_findings)
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("参考文献 %s の確認に失敗しました: %s", it.ref.label, e)
                it.rc.note = f"確認中にエラー: {e}"
                it.source_desc, it.source_text = "", ""

    groups: dict[str, list[_Item]] = {}
    for it in items:
        if not it.source_text:
            groups.setdefault(_host_key(it.ref), []).append(it)
    _run_parallel(gather, list(groups.values()), rc_cfg.fetch_concurrency if fetcher is not None else 1)

    # 3. 引用内容の照合（LLM。verify_concurrency_per_llm × サーバの台数 本まで並行）
    hinted = {n for m in out.uncertain_markers for n in m.nums}
    for it in items:
        if it.ref.label.isdigit() and int(it.ref.label) in hinted and not it.cits:
            it.rc.note = (it.rc.note + " " if it.rc.note else "") + "本文に引用表記の候補（(n)・n) の形）があるが、引用か確かめられなかった"
            continue
        if out.section_found and citations and not it.cits:
            it.other_findings.append({"page": it.page, "para": it.para, "location": f"参考文献 {it.ref.label}",
                                      "quote": it.ref.raw[:60],
                                      "problem": "この文献を引用している箇所が本文中に検出できませんでした（要確認）。",
                                      "suggestion": "本文で引用していない文献はリストから削除するか、本文中に引用表記を加えてください。"})
    to_verify = [it for it in items if it.source_text and it.cits]
    for it in items:
        if it not in to_verify:
            tick()

    def verify(it: _Item) -> None:
        _verify(cfg, llm, profile, it.ref, it.rc, it.source_desc, it.source_text, it.cits, it.page, it.para,
                it.other_findings, inline=bool(inline), local_rel=it.local_rel, notes=it.notes)
        tick()

    _run_parallel(verify, to_verify, cfg.verify_workers)

    for it in items:
        if it.cits and not it.source_text and not it.rc.note:
            it.rc.note = "照合に使える資料を取得できなかったため、引用内容は未確認"
        elif not it.cits and not it.rc.note:
            it.rc.note = ("この出典に基づく本文の記述を特定できなかったため、引用内容は未確認" if inline
                          else "本文中の引用箇所と対応付けられなかったため、引用内容は未確認")
        out.findings += it.fetch_findings + it.other_findings
        out.notes += it.notes
        out.checks.append(it.rc)
    return out


def _gather_source(cfg: Config, fetcher: Fetcher | None, ref: Reference, rc: RefCheck, counter: HostCounter,
                   save: SaveFn | None, on_fetch, page, para, findings: list[dict[str, Any]]) -> tuple[str, str]:
    rc_cfg = cfg.references
    if fetcher is None:
        rc.fetch_status = "Web 取得は無効" if cfg.agent.configured or not rc_cfg.fetch else "識別情報が未設定のため Web 取得せず"
        return "", ""
    source_desc, source_text = "", ""

    def fetch(url: str) -> None:
        nonlocal source_desc, source_text
        fr = fetcher.fetch(url, counter)
        rc.fetch_status = fr.describe() + (f"（{fr.final_url}）" if fr.final_url and fr.final_url != url else "")
        if on_fetch:
            on_fetch(url, rc.fetch_status)
        if fr.ok:
            source_desc = f"{'PDF' if fr.is_pdf else 'Web ページ'}（{fr.final_url or url}）"
            source_text = (f"題名: {fr.title}\n" if fr.title else "") + fr.text
            if rc_cfg.save_sources and save:
                name = f"sources/ref_{safe_name(ref.label)[:40]}"
                rc.source_file = save(name + (".pdf" if fr.is_pdf else ".txt"),
                                      fr.raw if fr.is_pdf else f"URL: {fr.final_url or url}\n{source_text}")
        elif fr.dead_link:
            findings.append({"page": page, "para": para, "location": f"参考文献 {ref.label}", "quote": url,
                                 "problem": f"参照先の URL にアクセスできませんでした（{fr.error or f'HTTP {fr.status}'}）。",
                                 "suggestion": "URL が正しいか確認し、移転している場合は新しい URL と閲覧日を記載してください。"})

    if ref.url:
        fetch(ref.url)
    if ref.doi and rc_cfg.crossref:
        work = fetcher.crossref_work(ref.doi)
        if work:
            title = (work.get("title") or [""])[0]
            rc.crossref = f"DOI を確認（{title[:80]}）"
            if not source_text and work.get("abstract"):
                source_desc, source_text = "Crossref の抄録", f"題名: {title}\n{strip_tags(work['abstract'])}"
        else:
            rc.crossref = "DOI の書誌情報を取得できず"
        if not ref.url:
            fetch(f"https://doi.org/{ref.doi}")  # 文書に記載された DOI のリンク先
    elif not ref.url and rc_cfg.crossref and (ref.title or ref.raw):
        item = fetcher.crossref_search(ref.raw)
        if item:
            title = (item.get("title") or [""])[0]
            sim = title_similarity(ref.title, title) if ref.title else (
                1.0 if re.sub(r"\W", "", title.lower()) and re.sub(r"\W", "", title.lower()) in re.sub(r"\W", "", ref.raw.lower()) else 0.0)
            year = str(((item.get("issued") or {}).get("date-parts") or [[None]])[0][0] or "")
            year_ok = not ref.year or not year or year in ref.year
            if sim >= rc_cfg.crossref_title_threshold and year_ok:
                rc.crossref = f"Crossref に該当あり（DOI: {item.get('DOI', '')}）"
                if item.get("abstract"):
                    source_desc, source_text = "Crossref の抄録", f"題名: {title}\n{strip_tags(item['abstract'])}"
            else:
                rc.crossref = "Crossref に該当なし"
        else:
            rc.crossref = "Crossref に該当なし"
    if not ref.url and not ref.doi and not rc.fetch_status:
        rc.fetch_status = "URL・DOI の記載なし"
    return source_desc, source_text


def _verify(cfg: Config, llm: ChatModel, profile: Profile, ref: Reference, rc: RefCheck, source_desc: str,
            source_text: str, cits: list[dict[str, Any]], page, para, findings: list[dict[str, Any]],
            inline: bool = False, local_rel: str = "", notes: list[str] | None = None) -> None:
    name = f"出典「{(ref.title or ref.url)[:40]}」" if inline else f"参考文献 {ref.label} "
    queries = [c["claim"] + c["quote"] for c in cits]
    excerpt = select_relevant(source_text, queries, cfg.source_chars)
    for start in range(0, len(cits), 20):
        batch = cits[start:start + 20]
        res = llm.chat_json(prompts.ref_verify_messages(profile, ref.raw, source_desc, excerpt, batch, inline=inline),
                            task=f"references:verify:{ref.label}")
        if res.get("source_matches_reference") is False and start == 0 and local_rel:
            # 提供資料の取り違え（教員側の用意の問題）は学生への指摘にせず、注意事項に記録する（仕様 9.6）
            rc.note = f"提供資料が文献の記載と一致しない可能性: {res.get('source_note', '')}"
            if notes is not None:
                notes.append(f"提供資料 {local_rel} は、参考文献 {ref.label} と別の資料の可能性があります"
                             f"（{res.get('source_note', '')}）。資料とファイル名の番号を確認してください。")
        elif res.get("source_matches_reference") is False and start == 0:
            rc.note = f"取得内容が文献の記載と一致しない可能性: {res.get('source_note', '')}"
            findings.append({"page": page, "para": para, "location": f"参考文献 {ref.label}", "quote": ref.url or ref.raw[:60],
                                 "problem": f"参照先の内容が参考文献の記載と一致しない可能性があります。{res.get('source_note', '')}",
                                 "suggestion": "URL・DOI が正しい資料を指しているか確認してください。"})
        by_index = {r.get("index"): r for r in res.get("results") or [] if isinstance(r, dict)}
        for j, c in enumerate(batch):
            r = by_index.get(j) or {}
            verdict = str(r.get("verdict", "確認不能"))
            rc.verdicts.append({"page": c["page"], "para": c["para"], "quote": c["quote"], "verdict": verdict,
                                "explanation": str(r.get("explanation", ""))})
            if verdict in ("不一致", "一部不一致"):
                findings.append({"page": c["page"], "para": c["para"], "location": f"引用 {c['ref']}",
                                     "quote": c["quote"],
                                     "problem": f"{name}の内容と{verdict}です。{r.get('explanation', '')}",
                                     "suggestion": str(r.get("suggestion", "") or "参考文献の記述を確認し、引用内容を修正してください。")})
