"""結果の出力: 学生ごとの結果ファイル（Markdown / Word）と summary.csv（仕様 11 章）。

Markdown と Word は同じ内容・同じ順序で書く。表の行の組み立ては共通の関数（_finding_rows など）で行う。
位置（指摘の位置、同様の箇所の例、文の中の @12、参考文献の照合結果、用語・表記一覧）は、処理の途中では段落番号
（とページ）のまま持ち、ここで StudentResult.layout（extract.Layout）を通して利用者向けの表記にする（仕様 8.3）。
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from docx import Document as DocxDocument
from docx.enum.section import WD_ORIENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from .extract import Layout
from .model import Finding, StudentResult
from .profiles import Profile, Rubric
from .workspace import atomic_write

FONT = "游ゴシック"
STATUS_TEXT = {"ok": "", "skipped_multiple_files": "複数ファイルのため未評価", "error": "エラー"}
OUTPUT_FORMATS = ("md", "docx", "both")
SIMILAR_MARK = "同様の箇所あり"


def formats_of(fmt: str) -> list[str]:
    """出力形式の指定（md / docx / both）を、書く形式（拡張子）の一覧にする。"""
    return ["md", "docx"] if fmt == "both" else [fmt]


# ---------------------------------------------------------------- 共通（表の中身）


def _files_text(res: StudentResult) -> str:
    fi = res.file_info
    if fi:
        size = (f"{fi['pages']}ページ" if fi.get("pages") else f"{fi.get('unit_count')}{fi.get('unit') or ''}") + \
               f"、{fi.get('chars', 0):,}字、図・画像 {fi.get('images', 0)} 点"
        return f"{fi.get('file')}（{size}）"
    return "、".join(Path(f).name for f in res.files) or "（なし）"


def _basic_pairs(res: StudentResult, profile: Profile, model: str, run_id: str, when: str) -> list[tuple[str, str]]:
    return [("学籍番号", res.student_id), ("対象ファイル", _files_text(res)), ("評価日時", when),
            ("プロファイル", f"{profile.name}（{profile.id}）"), ("使用モデル", model), ("実行ID", run_id)]


FINDING_HEADER = ["項番", "位置", "対象の文言", "問題点", "改善案"]


def _layout(res: StudentResult) -> Layout:
    """位置の表記を作る配置。文書を読む前に止まった場合などは、段落番号だけで示す。"""
    if isinstance(res.layout, Layout):
        return res.layout
    unit = (res.file_info or {}).get("unit", "段落") if res.file_info else "段落"
    return Layout(unit, bool((res.file_info or {}).get("pages")))


def _problem_text(f: Finding, lay: Layout) -> str:
    """表示用の問題点。同様の箇所があれば、見直しを促す一文を添える。"""
    text = lay.display_prose(f.problem)
    if not f.others:
        return text
    examples = "、".join(lay.display_loc(o) for o in f.others)
    return f"{text}\n同様の箇所がほかにもあります（例: {examples} など）。文書全体を見直してください。"


def _finding_rows(items: list[Finding], lay: Layout) -> list[list[str]]:
    rows = []
    for f in items:
        pos = lay.display_position(f.page, f.para) + (f"\n{f.location}" if f.location else "") + \
            (f"\n（{SIMILAR_MARK}）" if f.others else "")
        quote = f.quote + (f"\n（{f.quote_note}）" if f.quote_note else "")
        rows.append([f.number, pos, quote, _problem_text(f, lay), lay.display_prose(f.suggestion)])
    return rows


def _ref_rows(res: StudentResult, lay: Layout) -> list[list[str]]:
    rows = []
    for c in res.ref_checks:
        vs = c.get("verdicts") or []
        where = lambda v: v["position"] if "position" in v else lay.display_position(v.get("page"), v.get("para"))  # noqa: E731
        judge = "、".join(f"{where(v)}: {v['verdict']}" for v in vs[:6]) + (" ほか" if len(vs) > 6 else "")
        status = c.get("fetch_status", "")
        if c.get("crossref"):
            status += f"\n{c['crossref']}"
        rows.append([c["label"], c["raw"][:200], status, str(c.get("citations", 0)), judge or c.get("note", "") or "—"])
    return rows


def _glossary_rows(res: StudentResult, lay: Layout) -> list[list[str]]:
    rows = []
    for e in res.glossary:
        forms = "\n".join(f"{f['form']}（{f['count']}箇所: {', '.join(lay.display_loc(x) for x in f['locs'])}）"
                          for f in e["forms"])
        defined = lay.display_loc(e["defined_at"]) if e.get("defined_at") else ""
        rows.append(["あり" if e["variant"] else "", e["term"], forms, e.get("preferred", ""), defined])
    return rows


GLOSSARY_NOTE = ("表記が複数ある用語（表記ゆれの可能性）を先頭にまとめています。"
                 "指摘では代表例だけを示していますが、ここには確認できた出現箇所をすべて示します。")


# ---------------------------------------------------------------- Markdown


def _md_cell(v: Any) -> str:
    s = str(v or "").replace("\r", "")
    s = s.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")
    return s or " "


def _md_table(header: list[str], rows: list[list[Any]]) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(_md_cell(v) for v in r) + " |" for r in rows]
    return "\n".join(out)


def student_markdown(res: StudentResult, profile: Profile, rubric: Rubric | None, model: str, run_id: str,
                     when: str | None = None) -> str:
    when = when or datetime.now().strftime("%Y-%m-%d %H:%M")
    lay = _layout(res)
    meta: dict[str, Any] = {
        "student_id": res.student_id, "file": res.file_info.get("file") if res.file_info else
        [Path(f).name for f in res.files], "status": res.status, "evaluated_at": when, "profile": profile.id,
        "model": model, "run_id": run_id, "findings": res.finding_count,
        "findings_by_aspect": {a.id: sum(1 for f in res.findings if f.aspect == a.id) for a in profile.aspects},
    }
    if res.status != "ok":
        meta["message"] = res.message
    if rubric and res.rubric:
        meta["rubric"] = {"overall": res.rubric.get("overall", ""),
                          "criteria": {c["name"]: c["level"] for c in res.rubric.get("criteria", [])}}
    out = ["---", yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, width=1000).rstrip(), "---", "",
           f"# 文書レビュー結果　{res.student_id}", "",
           _md_table(["項目", "内容"], [list(p) for p in _basic_pairs(res, profile, model, run_id, when)]), ""]

    if res.status != "ok":
        out += ["## 評価できませんでした", "", res.message, ""]
        if res.status == "skipped_multiple_files":
            out += ["対象ファイル:", ""] + [f"- {f}" for f in res.files] + [""]
        return "\n".join(out)

    out += ["## 指摘事項のサマリ", ""]
    rows = [[f"{i}. {a.name}", f"{sum(1 for f in res.findings if f.aspect == a.id)} 件"]
            for i, a in enumerate(profile.aspects, start=1)]
    rows.append(["合計", f"{len(res.findings)} 件"])
    out += [_md_table(["観点", "件数"], rows), ""]
    if any(f.others for f in res.findings):
        out += [f"「{SIMILAR_MARK}」の指摘は、同じ種類の問題がほかの箇所にもあるものです。代表例と、ほかの箇所の例を示しています。"
                "示した例以外にもある可能性があるので、文書全体を見直してください。", ""]

    for i, a in enumerate(profile.aspects, start=1):
        out += [f"## {i}. {a.name}", ""]
        items = [f for f in res.findings if f.aspect == a.id]
        out += [_md_table(FINDING_HEADER, _finding_rows(items, lay)) if items else "指摘なし", ""]

    if rubric and res.rubric:
        out += ["## ルーブリック評価", "",
                _md_table(["規準", "レベル", "根拠"], [[c["name"], c["level"], lay.display_prose(c["reason"])]
                                                     for c in res.rubric["criteria"]]),
                "", f"**総合評価:** {res.rubric.get('overall', '')}", "", "### コメント", "",
                lay.display_prose(res.rubric.get("comment", "")), ""]

    if res.ref_checks:
        out += ["## 参考文献チェック詳細", "",
                _md_table(["文献", "記載", "取得・確認状況", "引用箇所数", "照合結果"], _ref_rows(res, lay)), ""]

    if res.warnings:
        out += ["## 注意事項", ""] + [f"- {lay.display_prose(w)}" for w in res.warnings] + [""]

    if res.glossary:
        out += ["## 付録：用語・表記一覧", "", GLOSSARY_NOTE, "",
                _md_table(["表記ゆれ", "用語", "表記（出現箇所）", "推奨表記", "定義の位置"], _glossary_rows(res, lay)), ""]
    return "\n".join(out)


def write_student_md(path: Path, res: StudentResult, profile: Profile, rubric: Rubric | None,
                     model: str, run_id: str) -> None:
    text = student_markdown(res, profile, rubric, model, run_id)
    atomic_write(path, lambda t: t.write_text(text, encoding="utf-8", newline="\n"))


# ---------------------------------------------------------------- Word


def _set_font(doc) -> None:
    for name in ("Normal", "Heading 1", "Heading 2", "Heading 3", "Title"):
        st = doc.styles[name]
        st.font.name = FONT
        rpr = st.element.get_or_add_rPr()
        fonts = rpr.find(qn("w:rFonts"))
        if fonts is None:
            fonts = OxmlElement("w:rFonts")
            rpr.append(fonts)
        for attr in ("w:ascii", "w:hAnsi", "w:eastAsia"):
            fonts.set(qn(attr), FONT)
    doc.styles["Normal"].font.size = Pt(9.5)


def _shade(cell, color: str = "D9E2F3") -> None:
    tcpr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), color)
    tcpr.append(shd)


def _repeat_header(row) -> None:
    trpr = row._tr.get_or_add_trPr()
    el = OxmlElement("w:tblHeader")
    el.set(qn("w:val"), "true")
    trpr.append(el)


def _table(doc, header: list[str], rows: list[list[str]], widths_cm: list[float]):
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    t.autofit = False
    for i, h in enumerate(header):
        c = t.rows[0].cells[i]
        c.text = h
        c.paragraphs[0].runs[0].bold = True
        _shade(c)
    _repeat_header(t.rows[0])
    for r in rows:
        cells = t.add_row().cells
        for i, v in enumerate(r):
            cells[i].text = str(v or "")
    for row in t.rows:
        for i, w in enumerate(widths_cm):
            row.cells[i].width = Cm(w)
    return t


def _kv_table(doc, pairs: list[tuple[str, str]]) -> None:
    t = doc.add_table(rows=0, cols=2)
    t.style = "Table Grid"
    for k, v in pairs:
        cells = t.add_row().cells
        cells[0].text, cells[1].text = k, v
        _shade(cells[0], "F2F2F2")
        cells[0].width, cells[1].width = Cm(4), Cm(21)


def student_docx_bytes(res: StudentResult, profile: Profile, rubric: Rubric | None, model: str, run_id: str,
                       when: str | None = None) -> bytes:
    when = when or datetime.now().strftime("%Y-%m-%d %H:%M")
    lay = _layout(res)
    doc = DocxDocument()
    _set_font(doc)
    sec = doc.sections[0]
    sec.orientation = WD_ORIENT.LANDSCAPE
    sec.page_width, sec.page_height = Cm(29.7), Cm(21.0)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(sec, side, Cm(1.8))

    doc.add_heading(f"文書レビュー結果　{res.student_id}", level=0)
    _kv_table(doc, _basic_pairs(res, profile, model, run_id, when))

    def done() -> bytes:
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    if res.status != "ok":
        doc.add_heading("評価できませんでした", level=1)
        p = doc.add_paragraph(res.message)
        p.runs[0].font.color.rgb = RGBColor(0xC0, 0x00, 0x00)
        if res.status == "skipped_multiple_files":
            doc.add_paragraph("対象ファイル:")
            for f in res.files:
                doc.add_paragraph(f, style="List Bullet")
        return done()

    doc.add_heading("指摘事項のサマリ", level=1)
    rows = [[f"{i}. {a.name}", f"{sum(1 for f in res.findings if f.aspect == a.id)} 件"]
            for i, a in enumerate(profile.aspects, start=1)]
    rows.append(["合計", f"{len(res.findings)} 件"])
    _table(doc, ["観点", "件数"], rows, [8, 3])
    if any(f.others for f in res.findings):
        doc.add_paragraph(f"「{SIMILAR_MARK}」の指摘は、同じ種類の問題がほかの箇所にもあるものです。代表例と、ほかの箇所の例を"
                          "示しています。示した例以外にもある可能性があるので、文書全体を見直してください。")

    for i, a in enumerate(profile.aspects, start=1):
        doc.add_heading(f"{i}. {a.name}", level=1)
        items = [f for f in res.findings if f.aspect == a.id]
        if not items:
            doc.add_paragraph("指摘なし")
            continue
        _table(doc, FINDING_HEADER, _finding_rows(items, lay), [1.4, 3.2, 6.0, 7.2, 7.2])

    if rubric and res.rubric:
        doc.add_heading("ルーブリック評価", level=1)
        _table(doc, ["規準", "レベル", "根拠"],
               [[c["name"], c["level"], lay.display_prose(c["reason"])] for c in res.rubric["criteria"]], [5, 2.5, 17.5])
        doc.add_paragraph()
        p = doc.add_paragraph()
        p.add_run("総合評価: ").bold = True
        p.add_run(res.rubric.get("overall", ""))
        doc.add_heading("コメント", level=2)
        doc.add_paragraph(lay.display_prose(res.rubric.get("comment", "")))

    if res.ref_checks:
        doc.add_heading("参考文献チェック詳細", level=1)
        _table(doc, ["文献", "記載", "取得・確認状況", "引用箇所数", "照合結果"], _ref_rows(res, lay), [1.6, 8.5, 6.0, 1.8, 7.1])

    if res.warnings:
        doc.add_heading("注意事項", level=1)
        for w in res.warnings:
            doc.add_paragraph(lay.display_prose(w), style="List Bullet")

    if res.glossary:
        doc.add_heading("付録：用語・表記一覧", level=1)
        doc.add_paragraph(GLOSSARY_NOTE)
        _table(doc, ["表記ゆれ", "用語", "表記（出現箇所）", "推奨表記", "定義の位置"], _glossary_rows(res, lay),
               [1.8, 4.5, 12, 3, 3.7])
    return done()


def write_student_docx(path: Path, res: StudentResult, profile: Profile, rubric: Rubric | None,
                       model: str, run_id: str) -> None:
    data = student_docx_bytes(res, profile, rubric, model, run_id)
    atomic_write(path, lambda t: t.write_bytes(data))


WRITERS = {"md": write_student_md, "docx": write_student_docx}


# ---------------------------------------------------------------- summary.csv


def summary_rows(results: list[StudentResult], rubric: Rubric | None) -> tuple[list[str], list[list[str]]]:
    header = ["学籍番号", "指摘項目数"]
    if rubric:
        header += [c.name for c in rubric.criteria] + ["総合評価", "コメント"]
    header += ["備考", "運用者向けの注意"]
    rows = []
    for r in sorted(results, key=lambda r: r.student_id):
        row = [r.student_id, str(r.finding_count) if r.status == "ok" else ""]
        if rubric:
            levels = {c["name"]: c["level"] for c in (r.rubric or {}).get("criteria", [])}
            row += [levels.get(c.name, "") for c in rubric.criteria]
            row += [(r.rubric or {}).get("overall", ""), (r.rubric or {}).get("comment", "")]
        note = STATUS_TEXT.get(r.status, r.status)
        if r.message and r.status != "ok":
            note = f"{note}: {r.message}" if note else r.message
        row.append(note)
        row.append(" / ".join(r.operator_notes))
        rows.append(row)
    return header, rows


def write_summary_csv(path: Path, results: list[StudentResult], rubric: Rubric | None) -> None:
    header, rows = summary_rows(results, rubric)
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    data = buf.getvalue()
    atomic_write(path, lambda t: t.write_text(data, encoding="utf-8-sig", newline=""))


def result_to_dict(r: StudentResult) -> dict[str, Any]:
    return {"student_id": r.student_id, "status": r.status, "findings": r.finding_count,
            "message": r.message}
