"""1 回の実行全体の処理（CLI・将来の GUI 共通の入口）。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .discover import Student, discover
from .events import Cancelled, CancelToken, EventCallback, Events
from .llm import ChatModel, LLMClient
from .model import StudentResult
from .profiles import Profile, Rubric, StyleRules
from .references import Fetcher
from .report import WRITERS, formats_of, write_summary_csv
from .review import Reviewer
from .workspace import RunPaths, safe_name, setup_logging, teardown_logging

log = logging.getLogger("kakikata_review")


@dataclass
class RunOutcome:
    run_id: str
    status: str                       # ok / cancelled / error
    results: list[StudentResult] = field(default_factory=list)
    log_file: str = ""
    error: str = ""
    forced: bool = False              # 強制終了（Ctrl+C を 2 回）

    @property
    def counts(self) -> dict[str, int]:
        c: dict[str, int] = {}
        for r in self.results:
            c[r.status] = c.get(r.status, 0) + 1
        return c


def run(workdir: Path, cfg: Config, profile: Profile, rubric: Rubric | None = None,
        style: StyleRules | None = None, *, on_event: EventCallback | None = None,
        cancel: CancelToken | None = None, students_filter: list[str] | None = None,
        llm: ChatModel | None = None, console_log: bool = True) -> RunOutcome:
    workdir = workdir.resolve()
    cancel = cancel or CancelToken()
    events = Events(on_event)
    paths = RunPaths.create(workdir, cfg, events)
    handlers = setup_logging(cfg.logging.level, paths.log_file, console=console_log)
    t0 = time.monotonic()
    outcome = RunOutcome(paths.run_id, "ok", log_file=str(paths.log_file))
    try:
        log.info("実行開始: 実行ID %s", paths.run_id)
        log.info("ワークディレクトリ: %s", workdir)
        log.info("モデル: %s（%s）、コンテキスト長 %d、方式 %s、プロファイル %s、ルーブリック %s、表記ルール %s",
                 cfg.llm.model, cfg.llm.base_url, cfg.llm.context_length, cfg.review.mode, profile.id,
                 rubric.name if rubric else "なし", style.name if style else "なし")
        log.info("LLM サーバ %d 台、同時実行数: レビュー %d（1 台あたり %d）、照合 %d（1 台あたり %d）",
                 len(cfg.llm.base_urls), cfg.review_workers, cfg.review.concurrency_per_llm,
                 cfg.verify_workers, cfg.references.verify_concurrency_per_llm)
        log.info("参考文献チェック: %s（提供資料 %s、Web 取得 %s（違うサイトの同時取得 %d）、Crossref %s、"
                 "取得内容の保存 %s）、LLM 入出力の保存 %s",
                 "有効" if cfg.references.enabled and profile.reference_aspect else "無効",
                 f"{cfg.references.local_refs_dir}/" if cfg.references.local_refs else "使わない",
                 cfg.web_enabled, cfg.references.fetch_concurrency, cfg.web_enabled and cfg.references.crossref,
                 cfg.references.save_sources, cfg.logging.save_llm_io)
        if cfg.web_enabled:
            log.info("エージェント: %s（同一サイトの上限 %d 件/文書、取得しないサイト %d 件）",
                     cfg.agent.user_agent, cfg.max_per_host, len(cfg.agent.excluded_hosts))

        students = discover(workdir, cfg)
        if students_filter:
            wanted = set(students_filter)
            students = [s for s in students if s.student_id in wanted]
        log.info("対象の検出: %d 人", len(students))
        for s in students:
            log.info("  %s: %s%s%s", s.student_id, "、".join(paths.rel(f) for f in s.files),
                     f"（提供資料 {s.refs_dir.name}/ {len(s.ref_files)} 件）" if s.ref_files else "",
                     "（複数ファイルのため評価しません）" if s.multiple else "")
        events.emit("run_started", workdir=str(workdir), students=len(students),
                    settings={"model": cfg.llm.model, "context_length": cfg.llm.context_length,
                              "mode": cfg.review.mode, "profile": profile.id,
                              "rubric": rubric.name if rubric else None,
                              "style_rules": style.name if style else None})

        if llm is None:
            llm = LLMClient(cfg.llm, cancel=cancel)
        for w in cfg.warnings():
            log.warning(w)
            events.emit("warning", message=w)
        fetcher = Fetcher(cfg.agent, cfg.references, cancel) if cfg.web_enabled else None
        reviewer = Reviewer(cfg, profile, rubric, style, llm, fetcher, paths, events, cancel)
        paths.result_dir.mkdir(parents=True, exist_ok=True)

        try:
            for i, s in enumerate(students, start=1):
                cancel.check()
                events.emit("student_started", student_id=s.student_id, index=i, total=len(students),
                            files=[str(f) for f in s.files])
                log.info("[%d/%d] %s の処理を開始", i, len(students), s.student_id)
                st = time.monotonic()
                res = reviewer.review_student(s)
                _write_result(paths, res, profile, rubric, cfg.llm.model, cfg.output.format)
                outcome.results.append(res)
                log.info("[%d/%d] %s の処理を終了（%s、%.0f 秒）", i, len(students), s.student_id,
                         res.status, time.monotonic() - st)
                events.emit("student_finished", student_id=s.student_id, status=res.status,
                            findings=res.finding_count, message=res.message)
        except Cancelled:
            outcome.status = "cancelled"
            log.warning("取り消しが要求されたため停止します（処理済み %d 人）", len(outcome.results))
        except KeyboardInterrupt:
            outcome.status, outcome.forced = "cancelled", True
            log.warning("強制終了が要求されたため停止します（処理済み %d 人。処理中の学生の結果は出力しません）",
                        len(outcome.results))

        summary = paths.result_dir / "summary.csv"
        write_summary_csv(summary, outcome.results, rubric)
        paths.record(summary, "summary")
    except Exception as e:  # noqa: BLE001
        outcome.status, outcome.error = "error", f"{type(e).__name__}: {e}"
        log.exception("実行中に致命的なエラーが発生しました")
    finally:
        elapsed = time.monotonic() - t0
        usage: dict[str, Any] = getattr(llm, "usage", {}) if llm is not None else {}
        log.info("実行終了: %s%s、学生 %d 人（%s）、%.0f 秒、LLM 呼び出し 成功 %s 回・失敗 %s 回、入力 %s / 出力 %s トークン",
                 outcome.status, "（強制終了）" if outcome.forced else "", len(outcome.results),
                 "、".join(f"{k} {v}" for k, v in outcome.counts.items()) or "なし", elapsed,
                 usage.get("calls", "-"), usage.get("failed", "-"),
                 usage.get("prompt_tokens", "-"), usage.get("completion_tokens", "-"))
        log.info("出力したファイル: %d 件（一覧はこのログの「を出力」の行）", len(paths.written))
        events.emit("run_finished", status=outcome.status, counts=outcome.counts, elapsed=round(elapsed, 1),
                    tokens={k: usage.get(k) for k in ("calls", "failed", "prompt_tokens", "completion_tokens")},
                    log_file=str(paths.log_file), error=outcome.error or None)
        teardown_logging(handlers)
    return outcome


def _write_result(paths: RunPaths, res: StudentResult, profile: Profile, rubric: Rubric | None, model: str,
                  fmt: str = "md") -> None:
    for ext in formats_of(fmt):
        write = WRITERS[ext]
        out = paths.result_dir / f"{safe_name(res.student_id)}.{ext}"
        try:
            write(out, res, profile, rubric, model, paths.run_id)
            paths.record(out, "result", res.student_id)
        except PermissionError:
            # Word などで開いたままの場合
            alt = paths.result_dir / f"{safe_name(res.student_id)}_{paths.run_id}.{ext}"
            write(alt, res, profile, rubric, model, paths.run_id)
            log.warning("%s を上書きできないため別名で保存しました", out.name)
            paths.record(alt, "result", res.student_id)


def plan(workdir: Path, cfg: Config) -> list[Student]:
    return discover(workdir.resolve(), cfg)
