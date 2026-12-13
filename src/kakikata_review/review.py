"""学生 1 人分のレビュー処理（仕様 5 章の流れ）。"""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import prompts
from .chunking import Chunk, make_chunks, split_chunk
from .config import Config
from .consistency import check_consistency
from .discover import Student
from .events import Cancelled, CancelToken, Events
from .extract import Document, extract, marker, normalize_prose, strip_markers
from .llm import ChatModel, LLMTruncated, base_task, redact_images
from .model import Finding, StudentResult, dedupe, number_findings
from .notes import (abbreviation_usage, build_glossary, detect_variants, empty_notes, fit_notes, merge_notes,
                    loc_text, notes_from_facts, notes_from_terms, render_terms, structure_notes, to_loc)
from .profiles import Profile, Rubric, StyleRules
from .localrefs import LocalRefs
from .refcheck import check_references
from .structure import apply_structure, read_structure
from .references import Citation, Fetcher
from .workspace import RunPaths

log = logging.getLogger(__name__)


def _int(v: Any) -> int | None:
    try:
        return int(re.search(r"\d+", str(v)).group()) if v not in (None, "") else None  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        return None


def _page(v: Any) -> str | None:
    if v in (None, "", "null"):
        return None
    m = re.search(r"\d+", str(v))
    return m.group() if m else None


INCOMPLETE_NOTE = "処理の一部が正常に終わらなかったため、確認が不完全な可能性があります。"


class Reviewer:
    def __init__(self, cfg: Config, profile: Profile, rubric: Rubric | None, style: StyleRules | None,
                 llm: ChatModel, fetcher: Fetcher | None, paths: RunPaths, events: Events,
                 cancel: CancelToken | None = None):
        self.cfg = cfg
        self.profile = profile
        self.rubric = rubric
        self.style = style
        self.llm = llm
        self.fetcher = fetcher
        self.paths = paths
        self.events = events
        self.cancel = cancel or CancelToken()
        self._llm_seq = 0

    # ------------------------------------------------------------ 入口

    def review_student(self, student: Student) -> StudentResult:
        sid = student.student_id
        res = StudentResult(sid, [self.paths.rel(f) for f in student.files])
        if student.multiple:
            res.status = "skipped_multiple_files"
            res.message = "対象ファイルが複数あるため評価していません: " + "、".join(f.name for f in student.files)
            log.warning("%s: %s", sid, res.message)
            return res
        self._setup_recorder(sid)
        since = len(getattr(self.llm, "records", []))
        since_ex = len(getattr(self.llm, "thinking_exhausted", []))
        since_tr = len(getattr(self.llm, "temperature_retries", []))
        try:
            self._review(student, res)
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001  学生単位で捕捉して次へ進む（仕様 15 章）
            log.exception("%s: 処理中にエラーが発生しました", sid)
            res.status = "error"
            res.message = f"{type(e).__name__}: {e}"
        retries = getattr(self.llm, "temperature_retries", [])[since_tr:]
        rescued = {task for task, _, _, ok in retries if ok}
        if rescued:
            msg = (f"応答が出力の上限で切れて答えが得られなかった依頼 {len(rescued)} 件を、temperature を上げて送り直し、"
                   f"答えを得ました（最大 {max(t for _, _, t, ok in retries if ok):.2f}。時間が延びています）。")
            log.warning("%s: %s", sid, msg)
            res.operator_notes.append(msg)
        # temperature を上げた送り直しで答えが得られた依頼は、結果が欠けていないので学生向けの注意事項にしない
        exhausted = {base_task(t) for t in getattr(self.llm, "thinking_exhausted", [])[since_ex:]} - rescued
        if exhausted:
            n = len(exhausted)
            msg = (f"モデルの思考が長く、答えを書く前に出力の上限に達した依頼が {n} 件ありました"
                   "（temperature を上げて送り直しても答えが得られず、範囲を分けて作り直すなどしましたが、"
                   "時間がかかり、一部の結果が欠けている可能性があります）。"
                   "思考の設定（llm.extra_body の reasoning_effort など。方法はサーバによる）を下げるか、"
                   "llm.max_output_tokens を増やすと改善することがあります。")
            log.warning("%s: %s", sid, msg)
            res.operator_notes.append(msg)
            res.warnings.append(INCOMPLETE_NOTE)
        suspects = self.llm.suspect_truncations(since) if hasattr(self.llm, "suspect_truncations") else []
        if suspects:
            msg = ("LLM への入力が途中で切り捨てられた可能性があります: " + "、".join(suspects[:5]) +
                   "。サーバのコンテキスト長が設定（llm.context_length）より小さい可能性があります。"
                   "kakikata-review --validate --check-context で確かめてください。")
            log.warning("%s: %s", sid, msg)
            self.events.emit("warning", student_id=sid, message=msg)
            res.operator_notes.append(msg)
            res.warnings.append(INCOMPLETE_NOTE)
        res.warnings = list(dict.fromkeys(res.warnings))
        res.operator_notes = list(dict.fromkeys(res.operator_notes))
        return res

    @staticmethod
    def _add_notes(res: StudentResult, notes: list[dict[str, str]]) -> None:
        for n in notes:
            res.warnings.append(n["student"])
            res.operator_notes.append(n["operator"])

    def _setup_recorder(self, sid: str) -> None:
        if not self.cfg.logging.save_llm_io or not hasattr(self.llm, "recorder"):
            return
        self._llm_seq = 0

        def rec(task: str, messages: list, content: str, meta: dict) -> None:
            self._llm_seq += 1
            name = f"llm/{self._llm_seq:03d}_{re.sub(r'[^A-Za-z0-9_.-]+', '_', task)}.json"
            self.paths.write_json(sid, name, {"task": task, "meta": meta, "request": redact_images(messages),
                                              "response": content}, kind="llm")
        self.llm.recorder = rec  # type: ignore[attr-defined]

    def _stage(self, sid: str, stage: str, current: int = 0, total: int = 0) -> None:
        self.cancel.check()
        self.events.emit("stage", student_id=sid, stage=stage, current=current, total=total)

    # ------------------------------------------------------------ 本体

    def _review(self, student: Student, res: StudentResult) -> None:
        sid = student.student_id
        cfg = self.cfg
        path = student.files[0]

        self._stage(sid, "extract")
        doc = extract(path, cfg.review, want_images=cfg.llm.vision)
        res.warnings += doc.warnings
        res.operator_notes += doc.operator_notes
        res.file_info = {"file": path.name, "kind": doc.kind,
                         "pages": doc.page_count if doc.has_pages else None,
                         "unit_count": doc.blocks[-1].no if doc.blocks and doc.unit else None,
                         "unit": doc.unit, "chars": doc.char_count, "images": doc.image_count}
        log.info("%s: 抽出 %s（%s, %s字, 図・画像 %d 点）", sid, path.name,
                 f"{doc.page_count}ページ" if doc.has_pages else f"{res.file_info['unit_count']}{doc.unit}",
                 doc.char_count, doc.image_count)
        for w in doc.warnings:
            log.warning("%s: %s", sid, w)
            self.events.emit("warning", student_id=sid, message=w)
        self._stage(sid, "structure")
        structure = read_structure(self.llm, self.profile, doc, cfg.llm.max_input_chars // 2)
        apply_structure(doc, structure)
        res.layout = doc.layout()     # 位置の利用者向けの表記は、結果ファイルを作るときにこれで作る（仕様 8.3）
        self.paths.write_json(sid, "structure.json", structure.to_dict())
        log.info("%s: 文書の構造: 見出し %d、図表の題名 %d（%s）%s", sid, len(structure.headings),
                 len(structure.captions), "LLM" if structure.source == "llm" else "見出しスタイル",
                 f"、{structure.note}" if structure.note else "")
        if structure.source != "llm" and structure.note:
            res.operator_notes.append(f"文書の構造（見出し）を LLM で読み取れなかったため、見出しスタイルで見分けました"
                                      f"（{structure.note}）。")
        if doc.unit and not doc.heads:
            res.warnings.append(f"見出しが判断できなかったため、位置は{doc.unit}番号（空の{doc.unit}を除いて先頭から数えた番号）"
                                "で示しています。")
        self.paths.write_text(sid, "extracted.txt", doc.render())

        notes_mode = cfg.review.mode == "notes"
        max_in = cfg.llm.max_input_chars
        notes_budget = int(max_in * 0.3) if notes_mode else 0
        full_text = ""
        if cfg.review.full_context:
            rendered = doc.render()
            if len(rendered) <= int(max_in * 0.6):
                full_text = rendered
            else:
                log.info("%s: 文書が長いため full_context は使いません", sid)
        chunk_chars = max(2_000, min(cfg.review_chars, max_in - notes_budget - len(full_text)))
        chunks = make_chunks(doc, chunk_chars, cfg.review.max_images_per_chunk if cfg.llm.vision else 0)
        self.paths.write_json(sid, "chunks.json", {"chunk_chars": chunk_chars, "mode": cfg.review.mode,
                                                   "chunks": [c.info(doc) for c in chunks]})
        log.info("%s: %d 範囲に分割（1 範囲あたり最大 %d 字, 方式 %s）", sid, len(chunks), chunk_chars, cfg.review.mode)
        for c in chunks:
            if c.skipped_images:
                res.warnings.append(f"{c.range_marker(doc)} の画像 {c.skipped_images} 点は上限のため評価していません。")

        raw_findings: list[dict[str, Any]] = []
        citations: list[Citation] = []
        cross: list[dict[str, Any]] = []
        notes = empty_notes()

        if notes_mode:
            # 第1段階: 読書メモ。節・図表は文書の構造と本文から機械的に作り、残りを 2 つの依頼で作る（仕様 7.3）
            merge_notes(notes, structure_notes(doc, structure))
            for c in chunks:  # 用語・略語は前の範囲の用語と照らすため順番に
                self._stage(sid, "notes", c.index + 1, len(chunks))
                prev = render_terms(notes, notes_budget) if notes["terms"] or notes["abbreviations"] else ""
                outs, warns = self._notes_chunk(sid, doc, c, len(chunks), "terms", f"notes{c.index + 1}:terms",
                                                prev_terms=prev)
                for out in outs:
                    merge_notes(notes, notes_from_terms(out))
                self._add_notes(res, warns)
            for outs, warns in self._parallel(sid, "notes", chunks, lambda c: self._notes_chunk(
                    sid, doc, c, len(chunks), "facts", f"notes{c.index + 1}:facts")):
                for out in outs:
                    merge_notes(notes, notes_from_facts(out))
                self._add_notes(res, warns)
            abbreviation_usage(doc, notes)
            # 第2段階: 精読（範囲が 1 つでも、メモを作ってからレビューする）
            notes_text = fit_notes(notes, notes_budget)
            for out in self._parallel(sid, "review", chunks, lambda c: self._review_chunk(
                    sid, doc, c, len(chunks), f"review{c.index + 1}", notes_text=notes_text,
                    full_text=full_text, want_cross=True)):
                self._collect(out, raw_findings, citations, cross)
                res.warnings += out["warnings"]
            self.paths.write_json(sid, "notes.json", notes)
            self._stage(sid, "consistency")
            confirmed, record = check_consistency(
                self.llm, self.profile, doc, notes, cross, self.style, int(max_in * 0.5),
                progress=lambda i, n: self._stage(sid, "consistency", i, n))
            self.paths.write_json(sid, "consistency.json", record)
            for r in confirmed:
                r["_source"] = "consistency"
            raw_findings += confirmed
            res.glossary = build_glossary(notes, detect_variants(doc), self.style)
        else:
            head = doc.render(doc.blocks[:40])[:1500]
            for out in self._parallel(sid, "review", chunks, lambda c: self._review_chunk(
                    sid, doc, c, len(chunks), f"review{c.index + 1}", full_text=full_text,
                    context_head=head if c.index else "")):
                self._collect(out, raw_findings, citations, cross)
                res.warnings += out["warnings"]
                for s in out["summaries"]:
                    notes["page_summaries"].append({"range": None, "summary": s})

        # 参考文献
        ref_aspect = self.profile.reference_aspect
        if ref_aspect and cfg.references.enabled:
            self._stage(sid, "references")
            outcome = check_references(
                cfg, self.llm, self.profile, doc, citations, self.fetcher,
                save=lambda name, data: self._save_source(sid, name, data),
                progress=lambda i, n: self._stage(sid, "references", i, n),
                on_fetch=lambda url, st: self.events.emit("fetch", student_id=sid, url=url, result=st),
                local=LocalRefs(student.refs_dir, student.ref_files) if cfg.references.local_refs else None)
            for note in outcome.notes:
                log.warning("%s: %s", sid, note)
                self.events.emit("warning", student_id=sid, message=note)
            res.operator_notes += outcome.notes
            for f in outcome.findings:
                f["aspect"] = ref_aspect
                f["_source"] = "reference"
            raw_findings += outcome.findings
            res.ref_checks = [c.to_dict() for c in outcome.checks]
            self.paths.write_json(sid, "references.json", {
                "section_found": outcome.section_found,
                "citations": [c.__dict__ for c in citations],
                "references": res.ref_checks})

        res.findings = self._to_findings(raw_findings, doc)
        grouped = number_findings(res.findings, [a.id for a in self.profile.aspects])
        res.findings = [f for a in self.profile.aspects for f in grouped[a.id]]
        self.paths.write_json(sid, "findings.json", [f.to_dict() for f in res.findings])
        log.info("%s: 指摘 %d 件（%s）", sid, len(res.findings),
                 "、".join(f"{a.name} {len(grouped[a.id])}" for a in self.profile.aspects))

        if self.rubric:
            self._stage(sid, "rubric")
            res.rubric = self._evaluate(doc, notes, res)
            self.paths.write_json(sid, "evaluation.json", res.rubric)

    # ------------------------------------------------------------ 範囲ごとのレビュー（出力の量の制御）

    def _review_chunk(self, sid: str, doc: Document, chunk: Chunk, n_chunks: int, task: str,
                      depth: int = 0, **kw: Any) -> dict[str, Any]:
        """1 つの範囲をレビューし、指摘・引用箇所などを集める。

        出力の量がモデルによって大きく違っても指摘を失わないように、次の順で対処する（仕様 7.4）。
          1. 応答が「続きがある」（more）か、出力の上限で切れた（_partial）なら、既出の指摘を示して続きを依頼する
          2. 応答から何も救えないほど切れた（LLMTruncated）なら、範囲を前後に分けて読み直す
        """
        rc = self.cfg.review
        agg: dict[str, Any] = {"findings": [], "citations": [], "cross_issues": [], "summaries": [], "warnings": []}
        try:
            out = self.llm.chat_json(prompts.review_messages(
                self.profile, doc, chunk, n_chunks, style=self.style, max_findings=rc.max_findings_per_call, **kw),
                task=task)
        except LLMTruncated:
            parts = split_chunk(doc, chunk, rc.max_images_per_chunk if self.cfg.llm.vision else 0) \
                if depth < rc.max_split_depth else [chunk]
            if len(parts) < 2:
                raise
            log.warning("%s: 応答が出力の上限に収まらないため、範囲（%s）を前後に分けて読み直します",
                        sid, chunk.range_label(doc))
            for k, part in enumerate(parts, start=1):
                sub = self._review_chunk(sid, doc, part, n_chunks, f"{task}.{k}", depth + 1, **kw)
                for key in ("findings", "citations", "cross_issues", "summaries", "warnings"):
                    agg[key] += sub[key]
            return agg

        self._absorb(agg, out)
        rounds = 0
        incomplete = False
        while out.get("more") or out.get("_partial"):
            if rounds >= rc.max_continuations:
                incomplete = True
                break
            rounds += 1
            log.info("%s: 指摘が 1 回の応答に収まらなかったため、続きを依頼します（%s、%d 回目）", sid, task, rounds)
            try:
                out = self.llm.chat_json(prompts.review_messages(
                    self.profile, doc, chunk, n_chunks, style=self.style, max_findings=rc.max_findings_per_call,
                    already=self._already(agg), **kw), task=f"{task}:more{rounds}")
            except LLMTruncated as e:
                log.warning("%s: 続きの依頼の応答も出力の上限で切れました（%s）: %s", sid, task, e)
                incomplete = True
                break
            if not self._absorb(agg, out):
                break
        if incomplete:
            agg["warnings"].append(f"{chunk.range_marker(doc)} は指摘が多く、すべてを出し切れなかった可能性があります"
                                   f"（続きの依頼 {rounds} 回）。")
        return agg

    def _notes_chunk(self, sid: str, doc: Document, chunk: Chunk, n_chunks: int, kind: str, task: str,
                     depth: int = 0, prev_terms: str = "") -> tuple[list[dict[str, Any]], list[str]]:
        """1 つの範囲の読書メモ（kind = terms / facts）。応答が出力の上限で切れたら範囲を前後に分けて作り直す。

        戻り値は (応答の一覧, 注意事項)。分けられないほど短い範囲で切れた場合は、救えた分だけを使う。
        """
        rc = self.cfg.review
        msgs = prompts.notes_messages(self.profile, doc, chunk, n_chunks, kind, prev_terms)
        out: dict[str, Any] | None = None
        try:
            out = self.llm.chat_json(msgs, task=task)
        except LLMTruncated:
            out = None
        if out is not None and not out.get("_partial"):
            return [out], []
        parts = split_chunk(doc, chunk, rc.max_images_per_chunk if self.cfg.llm.vision else 0) \
            if depth < rc.max_split_depth else [chunk]
        if len(parts) >= 2:
            log.warning("%s: 読書メモの応答が出力の上限に収まらないため、範囲（%s）を前後に分けて作り直します（%s）",
                        sid, chunk.range_label(doc), task)
            outs: list[dict[str, Any]] = []
            warns: list[str] = []
            for k, part in enumerate(parts, start=1):
                o, w = self._notes_chunk(sid, doc, part, n_chunks, kind, f"{task}.{k}", depth + 1, prev_terms)
                outs += o
                warns += w
            return outs, warns
        what = "用語・略語" if kind == "terms" else "要約・数値・事実"
        op = (f"{chunk.range_label(doc)} の読書メモ（{what}）が" +
              ("一部しか作れませんでした" if out is not None else "作れませんでした") + "（応答が出力の上限で切れたため）。")
        log.warning("%s: %s", sid, op)
        stu = (f"{chunk.range_marker(doc)} は、文書全体にまたがる確認（表記ゆれ・数値の食い違いなど）が"
               "十分にできていない可能性があります。")
        return ([out] if out is not None else []), [{"student": stu, "operator": op}]

    @staticmethod
    def _finding_key(f: dict[str, Any]) -> tuple:
        return (str(f.get("page")), str(f.get("para")), re.sub(r"\s", "", str(f.get("quote", "")))[:30],
                str(f.get("aspect")))

    def _absorb(self, agg: dict[str, Any], out: dict[str, Any]) -> int:
        """応答を集計に加える。戻り値は新しく加わった指摘・引用箇所の数。"""
        seen = {self._finding_key(f) for f in agg["findings"]}
        seen_c = {(str(c.get("ref")), str(c.get("quote", ""))[:30]) for c in agg["citations"]}
        added = 0
        for f in out.get("findings") or []:
            if isinstance(f, dict) and self._finding_key(f) not in seen:
                seen.add(self._finding_key(f))
                agg["findings"].append(f)
                added += 1
        for c in out.get("citations") or []:
            if isinstance(c, dict) and (str(c.get("ref")), str(c.get("quote", ""))[:30]) not in seen_c:
                seen_c.add((str(c.get("ref")), str(c.get("quote", ""))[:30]))
                agg["citations"].append(c)
                added += 1
        agg["cross_issues"] += [x for x in out.get("cross_issues") or [] if isinstance(x, dict)]
        if out.get("summary"):
            agg["summaries"].append(str(out["summary"]))
        return added

    @staticmethod
    def _already(agg: dict[str, Any]) -> list[str]:
        lines = []
        for f in agg["findings"]:
            pos = " ".join(str(x) for x in (f.get("page") and f"p.{f.get('page')}", f.get("para") and marker(_int(f.get("para")) or 0)) if x)
            lines.append(f"- 指摘 {pos} 「{str(f.get('quote', ''))[:30]}」 {str(f.get('problem', ''))[:40]}")
        for c in agg["citations"]:
            lines.append(f"- 引用 {c.get('ref')} 「{str(c.get('quote', ''))[:30]}」")
        return lines

    # ------------------------------------------------------------ 補助

    def _parallel(self, sid: str, stage: str, chunks: list[Chunk], fn) -> list[dict[str, Any]]:
        n = len(chunks)
        results: list[dict[str, Any]] = [{} for _ in chunks]
        workers = self.cfg.review_workers
        if workers == 1 or n == 1:
            for c in chunks:
                self._stage(sid, stage, c.index + 1, n)
                results[c.index] = fn(c)
            return results
        done = 0
        with ThreadPoolExecutor(workers) as ex:
            futs = {ex.submit(fn, c): c for c in chunks}
            for fut in futs:
                c = futs[fut]
                results[c.index] = fut.result()
                done += 1
                self._stage(sid, stage, done, n)
        return results

    @staticmethod
    def _collect(out: dict[str, Any], findings: list, citations: list[Citation], cross: list) -> None:
        for f in out.get("findings") or []:
            if isinstance(f, dict):
                findings.append(f)
        for c in out.get("citations") or []:
            if isinstance(c, dict) and c.get("ref"):
                citations.append(Citation(str(c["ref"]), _page(c.get("page")), _int(c.get("para")),
                                          strip_markers(str(c.get("quote", "") or "")),
                                          strip_markers(str(c.get("claim", "") or ""))))
        for x in out.get("cross_issues") or []:
            if isinstance(x, dict):
                cross.append(x)

    def _to_findings(self, raw: list[dict[str, Any]], doc: Document) -> list[Finding]:
        out = []
        for r in raw:
            a = self.profile.aspect(str(r.get("aspect", "")))
            if a is None:
                log.debug("観点が不明な指摘を除外: %s", r)
                continue
            page = _page(r.get("page")) if doc.has_pages else None
            para = _int(r.get("para")) if doc.unit else None
            others = [str(o).strip() for o in (r.get("others") or []) if str(o).strip()] \
                if isinstance(r.get("others"), list) else []
            # 文の中の位置は内部の目印（@12）に揃えて持つ。利用者向けの表記は結果ファイルを作るときに作る
            words = lambda k: normalize_prose(str(r.get(k, "") or "").strip(), doc.unit)  # noqa: E731
            quote = strip_markers(str(r.get("quote", "") or "").strip())
            quote_note = ""
            if quote and doc.unit:
                # 引用を原文と照らし合わせる。別の段落にあれば位置を直し、少し違えば原文どおりに直す
                found, fixed = doc.locate_quote(quote, para)
                if found is not None and found != para:
                    para = found
                    i = doc.find_block(para)
                    page = doc.blocks[i].page if doc.has_pages and i is not None else page
                if fixed:
                    quote = fixed
                elif fixed == "":
                    quote_note = "引用は原文の該当箇所と一致しませんでした。位置と内容を確かめてください。"
            # location は、プログラムが付けた説明（参考文献の確認の「引用 [2]」など）だけを使う。
            # LLM が書いた手がかりは位置と重なる（節の名前・段落番号）ので表示しない
            source = r.get("_source", "review")
            location = str(r.get("location", "") or "") if source == "reference" else ""
            out.append(Finding(a.id, page, para, location, quote, words("problem"), words("suggestion"), source,
                               others=[to_loc(o) or normalize_prose(o, doc.unit)
                                       for o in others[:self.cfg.review.similar_examples]],
                               quote_note=quote_note))
        return dedupe([f for f in out if f.problem])

    def _save_source(self, sid: str, name: str, data: bytes | str) -> str:
        p = (self.paths.write_bytes(sid, name, data, kind="source") if isinstance(data, bytes)
             else self.paths.write_text(sid, name, data, kind="source"))
        return self.paths.rel(p)

    def _evaluate(self, doc: Document, notes: dict[str, list], res: StudentResult) -> dict[str, Any]:
        assert self.rubric is not None
        rendered = doc.render()
        budget = self.cfg.overall_chars
        if len(rendered) <= budget:
            title, material = "評価対象の本文", rendered
        else:
            title, material = "評価対象の読書メモ（本文が長いため、通読して作成したメモ）", fit_notes(notes, budget)
        counts = "、".join(f"{a.name} {sum(1 for f in res.findings if f.aspect == a.id)}件" for a in self.profile.aspects)
        lines = [f"観点別の件数: {counts}"]
        for f in res.findings[:40]:
            lines.append(f"- [{f.number}] {loc_text((f.page, f.para))} {f.problem[:100]}")
        verdicts = [v["verdict"] for c in res.ref_checks for v in c.get("verdicts", [])]
        refs_text = (f"文献 {len(res.ref_checks)} 件、引用の照合: " +
                     "、".join(f"{k} {verdicts.count(k)}件" for k in ("一致", "一部不一致", "不一致", "確認不能") if verdicts.count(k))
                     ) if res.ref_checks else ""
        n = self.profile.comment_chars
        out = self.llm.chat_json(prompts.rubric_messages(self.profile, self.rubric, title, material,
                                                         "\n".join(lines), refs_text), task="rubric")
        comment = str(out.get("comment", "") or "")
        if not (n * 0.7 <= len(comment) <= n * 1.4):
            log.info("コメントの字数（%d字）が目安から外れているため再要求します", len(comment))
            out2 = self.llm.chat_json(prompts.rubric_messages(
                self.profile, self.rubric, title, material, "\n".join(lines), refs_text,
                retry_note=f"- 前回のコメントは{len(comment)}字でした。必ず{n}字程度にしてください。"), task="rubric:retry")
            if out2.get("comment"):
                out = out2
        criteria = []
        given = {str(c.get("name", "")): c for c in out.get("criteria") or [] if isinstance(c, dict)}
        for c in self.rubric.criteria:
            g = given.get(c.name) or {}
            level = str(g.get("level", "") or "")
            labels = [l.label for l in c.levels]
            if labels and level not in labels:
                m = next((l for l in labels if l and l in level), None)
                level = m or level
            criteria.append({"name": c.name, "level": level, "reason": str(g.get("reason", "") or "")})
        return {"criteria": criteria, "overall": str(out.get("overall", "") or ""),
                "comment": str(out.get("comment", "") or "")}


def dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)
