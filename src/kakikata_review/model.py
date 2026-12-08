"""レビュー結果のデータ構造。"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Finding:
    aspect: str               # 観点 id
    page: str | None
    para: int | None          # 段落番号・行番号（docx/txt）
    position: str             # 表示用の位置（p.3 段落12 など）
    location: str             # 補足の手がかり（節名・図表など）
    quote: str
    problem: str
    suggestion: str
    source: str = "review"    # review / consistency / reference / style
    number: str = ""          # 項番（観点番号-連番）
    others: list[str] = field(default_factory=list)  # 同様の問題がある他の位置（例。すべてではない）

    @property
    def problem_text(self) -> str:
        """表示用の問題点。同様の箇所があれば、見直しを促す一文を添える。"""
        if not self.others:
            return self.problem
        return (f"{self.problem}\n同様の箇所がほかにもあります（例: {'、'.join(self.others)} など）。"
                "文書全体を見直してください。")

    def sort_key(self) -> tuple:
        def num(s: str | None) -> float:
            m = re.search(r"\d+", s or "")
            return float(m.group()) if m else float("inf")
        return (num(self.page), self.para if self.para is not None else float("inf"))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm(s: str) -> str:
    return re.sub(r"[\s「」『』\"'、。，．,.]", "", s or "")


def dedupe(findings: list[Finding]) -> list[Finding]:
    """同じ観点・同じ位置・同じ文言の指摘を 1 件にまとめる。"""
    seen: set[tuple] = set()
    out = []
    for f in findings:
        key = (f.aspect, f.page, f.para, _norm(f.quote)[:40], "" if f.quote else _norm(f.problem)[:40])
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def number_findings(findings: list[Finding], aspect_ids: list[str]) -> dict[str, list[Finding]]:
    """観点ごとに位置順に並べ、項番「観点番号-連番」を振る。"""
    grouped: dict[str, list[Finding]] = {a: [] for a in aspect_ids}
    for f in findings:
        if f.aspect in grouped:
            grouped[f.aspect].append(f)
    for i, a in enumerate(aspect_ids, start=1):
        items = sorted(grouped[a], key=lambda f: f.sort_key())
        for j, f in enumerate(items, start=1):
            f.number = f"{i}-{j}"
        grouped[a] = items
    return grouped


@dataclass
class StudentResult:
    student_id: str
    files: list[str]
    status: str = "ok"                 # ok / skipped_multiple_files / error
    message: str = ""
    file_info: dict[str, Any] = field(default_factory=dict)   # 種類・ページ数・文字数など
    findings: list[Finding] = field(default_factory=list)
    ref_checks: list[dict[str, Any]] = field(default_factory=list)
    rubric: dict[str, Any] | None = None   # {"criteria": [...], "overall": str, "comment": str}
    glossary: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def finding_count(self) -> int:
        return len(self.findings)
