"""出力先の管理（result/ と _work/）とログ。仕様 11・12 章。"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .events import Events

log = logging.getLogger("kakikata_review")


def atomic_write(path: Path, write: Callable[[Path], None]) -> None:
    """同じフォルダの一時ファイルに書いてから、正式な名前に置き換える。

    上書きしても古い内容の末尾が残らない（短い内容で上書きしてもファイルが縮まない共有フォルダなどへの対策）。
    書き込み中に止まっても、壊れたファイルが正式な名前で残らない。置き換えに失敗したら一時ファイルを消して
    例外をそのまま送出する（Windows で対象のファイルを開いている場合の PermissionError など）。
    """
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        write(tmp)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def new_run_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", s).strip("._") or "_"


@dataclass
class RunPaths:
    workdir: Path
    run_id: str
    result_dir: Path
    work_dir: Path
    log_file: Path
    events: Events
    written: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def create(cls, workdir: Path, cfg: Config, events: Events, run_id: str | None = None) -> "RunPaths":
        rid = run_id or new_run_id()
        work = workdir / cfg.review.work_dir_name
        logs = work / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        log_file = logs / f"run_{rid}.log"
        n = 1
        while log_file.exists():  # 同じ秒に 2 回起動した場合
            n += 1
            rid = f"{run_id or new_run_id()}_{n}"
            log_file = logs / f"run_{rid}.log"
        events.run_id = rid
        return cls(workdir, rid, workdir / cfg.review.result_dir_name, work, log_file, events)

    # ---- 出力の記録
    def record(self, path: Path, kind: str, student_id: str | None = None) -> None:
        rel = self.rel(path)
        with self._lock:
            self.written.append(rel)
        label = {"result": "結果ファイル", "summary": "サマリ", "intermediate": "中間生成物",
                 "source": "参考文献の取得内容", "llm": "LLM 入出力", "log": "ログ"}.get(kind, kind)
        log.info("%sを出力: %s", label, rel)
        self.events.emit("file_written", path=str(path), kind=kind,
                         **({"student_id": student_id} if student_id else {}))

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.workdir))
        except ValueError:
            return str(path)

    # ---- 学生ごとの中間生成物
    def student_dir(self, student_id: str) -> Path:
        d = self.work_dir / safe_name(student_id) / self.run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_json(self, student_id: str, name: str, obj: Any, kind: str = "intermediate") -> Path:
        p = self.student_dir(student_id) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(obj, ensure_ascii=False, indent=2, default=str)
        atomic_write(p, lambda t: t.write_text(data, encoding="utf-8"))
        self.record(p, kind, student_id)
        return p

    def write_text(self, student_id: str, name: str, text: str, kind: str = "intermediate") -> Path:
        p = self.student_dir(student_id) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(p, lambda t: t.write_text(text, encoding="utf-8"))
        self.record(p, kind, student_id)
        return p

    def write_bytes(self, student_id: str, name: str, data: bytes, kind: str = "intermediate") -> Path:
        p = self.student_dir(student_id) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(p, lambda t: t.write_bytes(data))
        self.record(p, kind, student_id)
        return p


def setup_logging(level: str, log_file: Path | None, console: bool = True) -> list[logging.Handler]:
    """kakikata_review ロガーにファイルと標準エラー出力のハンドラを付ける。戻り値は後で外すためのハンドラ。"""
    logger = logging.getLogger("kakikata_review")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = []
    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        handlers.append(fh)
    if console:
        import sys

        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        handlers.append(sh)
    for h in handlers:
        logger.addHandler(h)
    return handlers


def teardown_logging(handlers: list[logging.Handler]) -> None:
    logger = logging.getLogger("kakikata_review")
    for h in handlers:
        logger.removeHandler(h)
        h.close()
