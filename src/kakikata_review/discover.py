"""ワークディレクトリから学生と対象ファイルを検出する。仕様 4 章。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config


LOCAL_REF_EXTENSIONS = (".md", ".txt", ".docx", ".pdf", ".json")  # 提供資料として読むファイル（仕様 9.6）


@dataclass
class Student:
    student_id: str
    files: list[Path] = field(default_factory=list)
    refs_dir: Path | None = None                         # 提供資料のフォルダ（学生フォルダ直下の refs/）
    ref_files: list[Path] = field(default_factory=list)  # その中の資料ファイル

    @property
    def multiple(self) -> bool:
        return len(self.files) > 1


def _is_target(p: Path, exts: list[str]) -> bool:
    return (p.is_file() and p.suffix.lower() in exts
            and not p.name.startswith((".", "~$")))


def discover(workdir: Path, cfg: Config) -> list[Student]:
    if not workdir.is_dir():
        raise FileNotFoundError(f"ワークディレクトリが見つかりません: {workdir}")
    exts = cfg.review.extensions
    skip = {cfg.review.result_dir_name, cfg.review.work_dir_name}
    pattern = re.compile(cfg.review.student_id_pattern)
    students: dict[str, Student] = {}

    def add(sid: str, p: Path) -> None:
        students.setdefault(sid, Student(sid)).files.append(p)

    refs_name = cfg.references.local_refs_dir.strip().lower()

    for entry in sorted(workdir.iterdir()):
        if entry.name.startswith(".") or entry.name in skip:
            continue
        if entry.is_dir():
            refs_dir = next((c for c in sorted(entry.iterdir()) if c.is_dir() and c.name.lower() == refs_name), None)
            for p in sorted(entry.rglob("*")):
                rel_parts = p.relative_to(entry).parts
                if any(part.startswith(".") for part in rel_parts[:-1]):
                    continue
                if refs_dir is not None and rel_parts[0] == refs_dir.name:
                    continue  # 提供資料は評価対象にしない
                if _is_target(p, exts):
                    add(entry.name, p)
            if refs_dir is not None and entry.name in students:  # 提出物のない学生は作らない
                st = students[entry.name]
                st.refs_dir = refs_dir
                st.ref_files = [p for p in sorted(refs_dir.rglob("*"))
                                if _is_target(p, list(LOCAL_REF_EXTENSIONS))
                                and not any(part.startswith(".") for part in p.relative_to(refs_dir).parts)]
        elif _is_target(entry, exts):
            m = pattern.search(entry.stem)
            add(m.group(1) if m and m.groups() else (m.group(0) if m else entry.stem), entry)
    return [students[k] for k in sorted(students)]
