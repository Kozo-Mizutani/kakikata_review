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
    location: str             # 何についての指摘か（プログラムが付ける「引用 [2]」「参考文献 4」など。位置ではない）
    quote: str
    problem: str              # 文の中の位置は目印（@12、@5〜@8）のまま持ち、結果ファイルを作るときに表記を直す
    suggestion: str
    source: str = "review"    # review / consistency / reference / style
    number: str = ""          # 項番（観点番号-連番）
    others: list[Any] = field(default_factory=list)  # 同様の問題がある他の位置（例。Loc、解釈できなければ文字列）
    quote_note: str = ""      # 引用を原文で確認できなかった場合の注記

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
    """同じ観点・同じ位置・同じ文言の指摘を 1 件にまとめる。

    重なった場合は、参考文献の照合・原文で裏付けた整合性の指摘を、範囲ごとのレビューの指摘より優先して残す
    （照合の結果は機械的な確認や原文との突き合わせに基づくため）。並び順は後で位置順に並べ直す。
    """
    rank = {"reference": 0, "consistency": 1, "style": 2}
    seen: set[tuple] = set()
    out: list[Finding] = []
    for f in sorted(findings, key=lambda f: rank.get(f.source, 3)):
        key = (f.aspect, f.page, f.para, _norm(f.quote)[:40], "" if f.quote else _norm(f.problem)[:40])
        if key in seen or any(_same_place(f, g) for g in out):
            continue
        seen.add(key)
        out.append(f)
    return out


def _same_place(a: Finding, b: Finding) -> bool:
    """同じ観点・同じ位置で、対象の文言の一方が他方に含まれる（同じ箇所を少し違う範囲で抜き出した）指摘。"""
    if a.aspect != b.aspect or a.para is None or a.para != b.para or a.page != b.page:
        return False
    qa, qb = _norm(a.quote), _norm(b.quote)
    return len(qa) >= 6 and len(qb) >= 6 and (qa in qb or qb in qa)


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
    layout: Any = field(default=None, repr=False, compare=False)  # 位置の表記を作るための配置（extract.Layout）
    warnings: list[str] = field(default_factory=list)        # 結果ファイルの「注意事項」（学生も読む。結果の確かさに関わる事実）
    operator_notes: list[str] = field(default_factory=list)  # 運用者向け（原因と設定の改善策。summary.csv とログ）

    @property
    def finding_count(self) -> int:
        return len(self.findings)
