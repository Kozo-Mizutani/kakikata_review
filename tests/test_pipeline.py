import csv
import json
import shutil
from pathlib import Path

import docx

from conftest import FakeLLM, make_docx
from kakikata_review.events import CancelToken
from kakikata_review.profiles import load_profile, load_rubric, load_style_rules
from kakikata_review.runner import run

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"

TEXT = ("被験者数は20名であるユーザー調査を行った。\n"
        "誤植がありますの文。\n"
        "文献[1]によれば空は青い。\n"
        "ユーザの意見をまとめた。サーバーとサーバ。\n"
        "参考文献\n"
        "[1] 山田 (2020) 空の色. {url}\n")


def _workdir(tmp_path: Path, url: str = "") -> Path:
    w = tmp_path / "work"
    (w / "2024001").mkdir(parents=True)
    (w / "2024001" / "report.txt").write_text(TEXT.format(url=url), encoding="utf-8")
    (w / "2024002").mkdir()
    (w / "2024002" / "a.txt").write_text("一つ目", encoding="utf-8")
    (w / "2024002" / "b.docx").write_bytes(b"")
    make_docx(w / "2024003_report.docx", ["ユーザーの調査を行った。", "結果を示す。"])
    (w / "2024003_report.docx").rename(w / "2024003_report.docx")
    return w


def _read_csv(p: Path) -> list[list[str]]:
    with open(p, encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def test_full_run_without_rubric(tmp_path, cfg, web):
    web.html("/sky", "<html><title>空の色</title><body>空は緑色である。</body></html>")
    cfg.references.per_host_delay = 0
    cfg.logging.save_llm_io = False
    cfg.output.format = "both"
    w = _workdir(tmp_path, web.base + "/sky")
    events = []
    llm = FakeLLM()
    out = run(w, cfg, load_profile("default"), None, load_style_rules("example"),
              on_event=events.append, llm=llm, console_log=False)
    assert out.status == "ok"
    by = {r.student_id: r for r in out.results}
    assert set(by) == {"2024001", "2024002", "2024003"}

    # 複数ファイルは評価せず記録のみ
    assert by["2024002"].status == "skipped_multiple_files" and "a.txt" in by["2024002"].message
    assert not any(t.startswith("review") for t, m in llm.calls if "a.txt" in str(m))

    r1 = by["2024001"]
    probs = [f.problem for f in r1.findings]
    assert any("参考文献 1 の内容と不一致" in p for p in probs)          # 引用内容の照合
    assert any(f.source == "consistency" for f in r1.findings)         # 全体の整合性
    assert all(f.number for f in r1.findings)
    assert [f.number for f in r1.findings if f.aspect == "typo"][:2] == ["2-1", "2-2"]
    assert r1.findings[0].para is not None and r1.layout.display_position(None, r1.findings[0].para).startswith("行")
    assert r1.glossary and r1.glossary[0]["variant"]

    # 結果ファイル
    res = w / "result"
    rows = _read_csv(res / "summary.csv")
    assert rows[0] == ["学籍番号", "指摘項目数", "備考", "運用者向けの注意"]       # ルーブリックなし → 規準・総合評価・コメント列なし
    assert rows[2][0] == "2024002" and "複数ファイル" in rows[2][2]
    d = docx.Document(str(res / "2024001.docx"))
    heads = [p.text for p in d.paragraphs if p.style.name.startswith("Heading")]
    assert "1. 文章の正確性" in heads and "参考文献チェック詳細" in heads and "付録：用語・表記一覧" in heads
    assert "ルーブリック評価" not in heads
    assert d.sections[0].page_width > d.sections[0].page_height  # 横向き
    assert "評価できませんでした" in [p.text for p in docx.Document(str(res / "2024002.docx")).paragraphs]
    md = (res / "2024001.md").read_text(encoding="utf-8")       # Markdown も同じ構成
    assert md.startswith("---\nstudent_id: '2024001'") or md.startswith('---\nstudent_id: "2024001"')
    for h in ("## 1. 文章の正確性", "## 参考文献チェック詳細", "## 付録：用語・表記一覧", "| 項番 | 位置 |"):
        assert h in md, h
    assert "## ルーブリック評価" not in md
    assert "評価できませんでした" in (res / "2024002.md").read_text(encoding="utf-8")
    assert not list(res.glob(".*.tmp"))                         # 一時ファイルが残らない

    # _work: 実行ごとの中間生成物とログ
    sdir = w / "_work" / "2024001" / out.run_id
    for name in ("extracted.txt", "chunks.json", "notes.json", "consistency.json", "findings.json", "references.json"):
        assert (sdir / name).is_file(), name
    assert (sdir / "sources" / "ref_1.txt").read_text(encoding="utf-8").count("空は緑色") == 1
    assert not (sdir / "llm").exists()
    log = Path(out.log_file).read_text(encoding="utf-8")
    assert "結果ファイルを出力: result/2024001.docx" in log or "結果ファイルを出力: result\\2024001.docx" in log
    assert "中間生成物を出力" in log and "サマリを出力" in log and "参考文献の取得" in log

    kinds = [e["event"] for e in events]
    assert kinds[0] == "run_started" and kinds[-1] == "run_finished"
    assert {"student_started", "stage", "file_written", "student_finished", "fetch"} <= set(kinds)
    assert all(e["run_id"] == out.run_id for e in events)


def test_run_with_rubric_and_llm_io(tmp_path, cfg):
    cfg.references.fetch = False
    cfg.logging.save_llm_io = True
    w = _workdir(tmp_path)
    shutil.rmtree(w / "2024002")
    llm = FakeLLM()
    llm.recorder = None  # save_llm_io の対象（LLMClient と同じ属性）
    calls = []

    def rec_wrapper(messages, task=""):
        out = FakeLLM.chat_json(llm, messages, task)
        if llm.recorder:
            llm.recorder(task, messages, "{}", {})
        calls.append(task)
        return out
    llm.chat_json = rec_wrapper  # type: ignore[method-assign]

    out = run(w, cfg, load_profile("default"), load_rubric(EXAMPLES / "rubrics" / "report.csv"),
              llm=llm, console_log=False)
    rows = _read_csv(w / "result" / "summary.csv")
    assert rows[0] == ["学籍番号", "指摘項目数", "課題理解", "表現・表記", "総合評価", "コメント", "備考", "運用者向けの注意"]
    assert rows[1][2:5] == ["4", "3", "A"] and len(rows[1][5]) == 400
    assert (w / "_work" / "2024001" / out.run_id / "evaluation.json").is_file()
    assert list((w / "_work" / "2024001" / out.run_id / "llm").glob("*.json"))
    md = (w / "result" / "2024001.md").read_text(encoding="utf-8")   # 既定は Markdown のみ
    assert "## ルーブリック評価" in md and "### コメント" in md and "rubric:" in md.split("---")[1]
    assert not (w / "result" / "2024001.docx").exists()


def test_simple_mode_and_long_document_chunks(tmp_path, cfg):
    cfg.review.mode = "notes"
    cfg.review.max_review_chars = 2000
    cfg.references.enabled = False
    w = tmp_path / "w"
    (w / "S1").mkdir(parents=True)
    (w / "S1" / "long.txt").write_text("\f".join("本文" * 400 for _ in range(6)), encoding="utf-8")
    llm = FakeLLM()
    run(w, cfg, load_profile("default"), llm=llm, console_log=False)
    tasks = [t for t, _ in llm.calls]
    # 1 ページ 800 字 × 6 ページ、担当範囲 2000 字 → 2 ページずつ 3 範囲
    assert [t for t in tasks if t.startswith("notes")] == ["notes1:terms", "notes2:terms", "notes3:terms",
                                                           "notes1:facts", "notes2:facts", "notes3:facts"]
    assert [t for t in tasks if t.startswith("review")] == ["review1", "review2", "review3"]
    assert tasks.index("notes3:facts") < tasks.index("review1")  # 通読してから精読
    # 用語の依頼には前の範囲までの用語を渡す
    terms2 = [m for t, m in llm.calls if t == "notes2:terms"][0][-1]["content"]
    assert "前の範囲までに記録した用語・略語" in terms2 and "ユーザー" in terms2
    assert terms2.index("# 指示") < terms2.index("# 本文")             # 指示が先、本文が最後
    # 第2段階のプロンプトには文書全体の読書メモが入る
    review_prompt = [m for t, m in llm.calls if t == "review3"][0][-1]["content"]
    assert "文書全体の読書メモ" in review_prompt

    cfg.review.mode = "simple"
    llm2 = FakeLLM()
    run(w, cfg, load_profile("default"), llm=llm2, console_log=False)
    tasks2 = [t for t, _ in llm2.calls]
    assert not any(t.startswith(("notes", "consistency")) for t in tasks2)


def test_cancel_writes_summary(tmp_path, cfg):
    cfg.references.enabled = False
    w = _workdir(tmp_path)
    token = CancelToken()
    seen = []

    def on_event(e):
        seen.append(e)
        if e["event"] == "student_finished":
            token.cancel()
    out = run(w, cfg, load_profile("proofread"), on_event=on_event, cancel=token, llm=FakeLLM(), console_log=False)
    assert out.status == "cancelled" and len(out.results) == 1
    assert len(_read_csv(w / "result" / "summary.csv")) == 2
    assert seen[-1]["event"] == "run_finished" and seen[-1]["status"] == "cancelled"


def test_forced_stop_writes_summary(tmp_path, cfg):
    """強制終了（Ctrl+C を 2 回）でも、終わった学生の結果と summary.csv を出力し、ログに記録する。"""
    cfg.references.enabled = False
    w = _workdir(tmp_path)
    n = {"review": 0}

    def review(messages):
        n["review"] += 1
        if n["review"] >= 2:
            raise KeyboardInterrupt
        return {"findings": [], "citations": [], "summary": "", "notes": {}}
    out = run(w, cfg, load_profile("proofread"), llm=FakeLLM({"review": review}), console_log=False)
    assert out.status == "cancelled" and out.forced and len(out.results) >= 1
    assert (w / "result" / "summary.csv").exists()
    log = Path(out.log_file).read_text(encoding="utf-8")
    assert "強制終了" in log


def test_error_in_one_student_continues(tmp_path, cfg):
    cfg.references.enabled = False
    w = _workdir(tmp_path)
    shutil.rmtree(w / "2024002")
    (w / "2024001" / "report.txt").write_bytes(b"")  # テキストなし → 抽出エラー
    out = run(w, cfg, load_profile("default"), llm=FakeLLM(), console_log=False)
    by = {r.student_id: r for r in out.results}
    assert by["2024001"].status == "error" and by["2024003"].status == "ok"
    rows = _read_csv(w / "result" / "summary.csv")
    assert "エラー" in rows[1][2]


def test_no_agent_means_no_web_access(tmp_path, cfg, web):
    web.html("/sky", "<html>空は緑色である。</html>")
    cfg.agent.name = cfg.agent.info_url = ""
    w = _workdir(tmp_path, web.base + "/sky")
    out = run(w, cfg, load_profile("default"), llm=FakeLLM(), console_log=False)
    assert not web.seen
    r1 = {r.student_id: r for r in out.results}["2024001"]
    assert r1.ref_checks and "識別情報が未設定" in r1.ref_checks[0]["fetch_status"]
    assert "識別情報（agent.name / agent.info_url）が未設定" in Path(out.log_file).read_text(encoding="utf-8")


def test_local_refs_are_used_instead_of_web(tmp_path, cfg, web):
    """refs/ に資料があれば Web に取りに行かずに照合し、使わなかった資料は注意事項に記録する。"""
    web.html("/sky", "<html><body>取得されてはいけない</body></html>")
    cfg.references.per_host_delay = 0
    cfg.references.fetch_concurrency = 4
    cfg.references.verify_concurrency_per_llm = 2
    w = _workdir(tmp_path, web.base + "/sky")
    refs = w / "2024001" / "refs"
    refs.mkdir()
    (refs / "1.txt").write_text("空の色\n空は緑色である。", encoding="utf-8")
    (refs / "other.md").write_text("関係のない資料", encoding="utf-8")
    llm = FakeLLM()
    out = run(w, cfg, load_profile("default"), None, None, llm=llm, console_log=False, students_filter=["2024001"])
    r = out.results[0]
    assert r.status == "ok"
    assert not any(p.startswith("/sky") or p == "/robots.txt" for p, _ in web.seen)
    chk = r.ref_checks[0]
    assert chk["fetch_status"].startswith("提供資料を参照（refs/1.txt")
    assert any("参考文献 1 の内容と不一致" in f.problem for f in r.findings)
    verify_msgs = [m for t, m in llm.calls if t.startswith("references:verify")]
    assert "空は緑色である" in str(verify_msgs[0])
    assert any("refs/other.md" in x and "使っていません" in x for x in r.operator_notes)


def test_local_ref_mismatch_is_a_note_not_a_finding(tmp_path, cfg, web):
    """提供資料が文献と別の資料と判定されたら、学生への指摘にせず注意事項（教員向け）に記録する。"""
    w = _workdir(tmp_path, web.base + "/sky")
    refs = w / "2024001" / "refs"
    refs.mkdir()
    (refs / "1.txt").write_text("別の論文\n無関係な内容。", encoding="utf-8")
    llm = _ScriptedLLM({"references:verify:1": {
        "source_matches_reference": False, "source_note": "題名が異なる",
        "results": [{"index": 0, "verdict": "確認不能", "explanation": "", "suggestion": ""}]}})
    out = run(w, cfg, load_profile("default"), None, None, llm=llm, console_log=False, students_filter=["2024001"])
    r = out.results[0]
    assert not any("参照先の内容" in f.problem for f in r.findings)
    assert any("refs/1.txt" in x and "別の資料の可能性" in x for x in r.operator_notes)
    assert "提供資料が文献の記載と一致しない" in r.ref_checks[0]["note"]


# ---------------------------------------------------------------- 出力の量の制御（仕様 7.4）

class _ScriptedLLM(FakeLLM):
    """task ごとに応答を差し替えるフェイク。値が例外なら送出する。"""

    def __init__(self, script):
        super().__init__()
        self.script = script

    def chat_json(self, messages, task=""):
        if task in self.script:
            self.calls.append((task, messages))
            v = self.script[task]
            if isinstance(v, Exception):
                raise v
            return v(messages) if callable(v) else v
        return super().chat_json(messages, task)


def _one_doc(tmp_path: Path) -> Path:
    w = tmp_path / "work"
    (w / "2024001").mkdir(parents=True)
    (w / "2024001" / "report.txt").write_text(TEXT.format(url=""), encoding="utf-8")
    return w


def _f(quote, para=2, **kw):
    return {"aspect": "typo", "page": None, "para": para, "location": "", "quote": quote,
            "problem": f"{quote}の誤り", "suggestion": "直す", **kw}


def test_continuation_collects_all_findings(tmp_path, cfg):
    """「続きがある」（more）と返されたら、既出の指摘を示して続きを依頼し、すべての指摘を集める。"""
    cfg.references.enabled = False
    w = _one_doc(tmp_path)
    notes = {"terms": [], "page_summaries": [{"loc": "行1", "summary": "要約"}]}
    llm = _ScriptedLLM({
        "notes1:facts": notes,
        "review1": {"findings": [_f("誤植1", 1)], "citations": [], "more": True},
        "review1:more1": lambda m: {"findings": [_f("誤植1", 1), _f("誤植2", 2)], "citations": [], "more": True},
        "review1:more2": {"findings": [], "citations": [], "more": False},
    })
    out = run(w, cfg, load_profile("proofread"), llm=llm, console_log=False)
    r = out.results[0]
    quotes = sorted(f.quote for f in r.findings if f.source == "review")
    assert quotes == ["誤植1", "誤植2"]                              # 重複は除き、続きの分も集める
    tasks = [t for t, _ in llm.calls]
    assert "review1:more1" in tasks and "review1:more2" in tasks
    cont = [m for t, m in llm.calls if t == "review1:more1"][0][-1]["content"]
    assert "続きの依頼" in cont and "誤植1" in cont                   # 既出の指摘を示す
    assert tasks.index("notes1:facts") < tasks.index("review1")       # 範囲が 1 つでもメモを先に作る


def test_truncated_response_is_split(tmp_path, cfg):
    """何も救えないほど切れたら範囲を分けて読み直す。"""
    from kakikata_review.llm import LLMTruncated
    cfg.references.enabled = False
    w = _one_doc(tmp_path)
    llm = _ScriptedLLM({
        "review1": LLMTruncated("切れた"),
        "review1.1": {"findings": [_f("前半の誤り", 1)], "citations": [], "_partial": True},
        "review1.1:more1": {"findings": [], "citations": [], "more": False},
        "review1.2": {"findings": [_f("後半の誤り", 5)], "citations": [], "more": False},
    })
    out = run(w, cfg, load_profile("proofread"), llm=llm, console_log=False)
    r = out.results[0]
    assert r.status == "ok"
    assert {"前半の誤り", "後半の誤り"} <= {f.quote for f in r.findings}
    tasks = [t for t, _ in llm.calls]
    assert tasks.index("review1.1") < tasks.index("review1.2")


def test_truncated_notes_are_split(tmp_path, cfg):
    """読書メモの応答が切れたら（救えた分があっても）範囲を分けて作り直す。分けられなければ救えた分を使う。"""
    from kakikata_review.llm import LLMTruncated
    cfg.references.enabled = False
    w = _one_doc(tmp_path)
    llm = _ScriptedLLM({
        "notes1:terms": LLMTruncated("切れた"),
        "notes1:facts": {"facts": [{"subject": "人数", "value": "3名", "loc": "行1"}], "_partial": True},
    })
    out = run(w, cfg, load_profile("proofread"), llm=llm, console_log=False)
    tasks = [t for t, _ in llm.calls]
    assert "notes1:terms.1" in tasks and "notes1:terms.2" in tasks
    assert "notes1:facts.1" in tasks and "notes1:facts.2" in tasks
    assert out.results[0].status == "ok"
    notes = json.loads(next((w / "_work" / "2024001").glob("*/notes.json")).read_text(encoding="utf-8"))
    assert any(t["term"] == "ユーザー" for t in notes["terms"])        # 分けた後のメモが入る


def test_similar_findings_show_examples(tmp_path, cfg):
    """同様の問題は代表例と例の位置（最大 3）で示し、見直しを促す。"""
    cfg.references.enabled = False
    cfg.output.format = "both"
    w = _one_doc(tmp_path)
    llm = _ScriptedLLM({"review1": {"findings": [
        _f("ユーザー", 1, others=["行2", "行3", "行4", "行5"])], "citations": [], "more": False}})
    out = run(w, cfg, load_profile("proofread"), llm=llm, console_log=False)
    f = [x for x in out.results[0].findings if x.quote == "ユーザー"][0]
    assert f.others == [(None, 2), (None, 3), (None, 4)]      # 位置は番号のまま持ち、結果ファイルで表記にする
    md = (w / "result" / "2024001.md").read_text(encoding="utf-8")
    assert "同様の箇所がほかにもあります（例: 行2、行3、行4 など）。文書全体を見直してください。" in md
    assert "（同様の箇所あり）" in md
    text = "\n".join(c.text for t in docx.Document(str(w / "result" / "2024001.docx")).tables
                     for row in t.rows for c in row.cells)
    assert "文書全体を見直してください" in text


def test_result_files_are_replaced_not_overwritten(tmp_path, cfg):
    """結果ファイルは一時ファイルから置き換える（短い内容で上書きしても古い末尾が残らない）。"""
    from kakikata_review.workspace import atomic_write
    p = tmp_path / "a.docx"
    p.write_bytes(b"x" * 1000)
    atomic_write(p, lambda t: t.write_bytes(b"short"))
    assert p.read_bytes() == b"short"
    assert [x.name for x in tmp_path.iterdir()] == ["a.docx"]

    def boom(t):
        t.write_bytes(b"half")
        raise OSError("disk full")
    import pytest
    with pytest.raises(OSError):
        atomic_write(p, boom)
    assert p.read_bytes() == b"short" and [x.name for x in tmp_path.iterdir()] == ["a.docx"]


def test_markdown_table_cells_are_escaped():
    from kakikata_review.report import _md_table
    t = _md_table(["a", "b"], [["x|y", "1行目\n2行目"]])
    assert "x\\|y" in t and "1行目<br>2行目" in t


INLINE_TEXT = ("【問1】\n"
               "空の色は時間帯によって変わり、夕方は赤くなる。\n"
               "[図・画像 1 点（添付画像を参照）]\n"
               "参考画像：空の色の話\n"
               "空のサイト\n"
               "{sky}\n"
               "【問2】\n"
               "海の色は青い。海水は赤い光を吸収する。\n"
               "参考：海の色\n"
               "{sea}\n"
               "{sea2}\n"
               "詳しくは {sky} を参照すると、空の色が夕方に赤くなる理由が説明されている。\n")


def test_inline_sources_are_linked_by_position(tmp_path, cfg, web):
    """参考文献の見出しがない文書: 出典表示と URL を位置で直前の本文に結び付けて照合し、出典の示し方を指摘する。"""
    from kakikata_review.extract import extract
    from kakikata_review.refcheck import inline_sources
    web.html("/sky", "<html><title>空の色の話</title><body>夕方の空は赤い。</body></html>")
    web.html("/sea", "<html><title>海の色</title><body>海は青い。</body></html>")
    web.html("/sea2", "<html><title>海の色 2</title><body>海は青い。</body></html>")
    cfg.references.per_host_delay = 0
    w = tmp_path / "work"
    (w / "2024001").mkdir(parents=True)
    p = w / "2024001" / "report.txt"
    p.write_text(INLINE_TEXT.format(sky=web.base + "/sky", sea=web.base + "/sea", sea2=web.base + "/sea2"),
                 encoding="utf-8")

    srcs = inline_sources(extract(p, cfg))
    assert [r.label for r, _, _ in srcs] == ["出典1", "出典2", "出典3"]
    sky, sky_cits, _ = srcs[0]
    assert sky.title == "空の色の話 空のサイト" and sky.raw.startswith("参考画像：空の色の話")
    assert sky_cits[0]["para"] == 2 and "夕方は赤くなる" in sky_cits[0]["claim"]     # 見出し【問1】・画像の行は含めない
    assert "【問1】" not in sky_cits[0]["claim"]
    assert "理由が説明されている" in sky_cits[1]["claim"]                            # 文中の URL はその文自体
    assert srcs[1][1][0]["claim"] == srcs[2][1][0]["claim"] == "海の色は青い。海水は赤い光を吸収する。"  # 続く出典は同じ本文

    llm = FakeLLM()
    out = run(w, cfg, load_profile("default"), llm=llm, console_log=False)
    r = out.results[0]
    checks = {c["label"]: c for c in r.ref_checks}
    assert checks["出典1"]["citations"] == 2 and checks["出典1"]["verdicts"]
    verify = [m for t, m in llm.calls if t.startswith("references:verify")][0][-1]["content"]
    assert "参考文献の一覧がないため" in verify
    fmt = [f for f in r.findings if f.location == "出典の示し方"]
    assert len(fmt) == 1 and fmt[0].aspect == "references" and fmt[0].others              # 1 件にまとめ、ほかの箇所を例示
    assert any(f.problem.startswith("出典「空の色の話") for f in r.findings)            # 照合の指摘は出典の題名で示す
    assert not any("見当たりません" in f.problem for f in r.findings)                    # LLM の引用表記は使わない


def test_dedupe_overlapping_quotes_and_prose_positions(tmp_path):
    from kakikata_review.extract import Block, Document
    from kakikata_review.model import Finding, dedupe
    from kakikata_review.extract import normalize_prose
    a = Finding("accuracy", None, 5, "", "代返は完全に防止できる", "断定", "", "review")
    b = Finding("accuracy", None, 5, "", "以上の結果から，本システムを用いれば，代返は完全に防止できる", "断定2", "", "review")
    c = Finding("accuracy", None, 6, "", "代返は完全に防止できる", "別の段落", "", "review")
    assert [f.problem for f in dedupe([a, b, c])] == ["断定", "別の段落"]
    # 文の中の位置は、受け取った時点で目印に揃え（normalize_prose）、結果ファイルを作るときに表記にする（Layout）
    doc = Document(tmp_path / "a.docx", "docx", [Block(i + 1, None, t) for i, t in
                                                  enumerate(["1. 序論", "本文", "2. 結果", "結果の本文", "続き"])],
                   False, "段落")
    doc.heads = [(0, "1. 序論"), (2, "2. 結果")]
    text = normalize_prose("段落4では短縮できたとあるが、段落4〜段落5 と @2 を見よ", "段落")
    assert text == "@4では短縮できたとあるが、@4〜@5 と @2 を見よ"
    assert doc.layout().display_prose(text) == \
        "「2. 結果」の 1 段落目では短縮できたとあるが、「2. 結果」の 1〜2 段落目 と 「1. 序論」の 1 段落目 を見よ"
    assert doc.layout().display_range((None, 2), (None, 4)) == "「1. 序論」の 1 段落目〜「2. 結果」の 1 段落目"


def test_operator_notes_are_separated_from_student_warnings(tmp_path, cfg):
    """原因と設定の改善策は運用者向け（summary.csv の列）に書き、学生の結果には事実だけを書く。"""
    cfg.references.enabled = False
    w = _one_doc(tmp_path)

    class ThinkingLLM(FakeLLM):
        thinking_exhausted: list = []

        def chat_json(self, messages, task=""):
            if task == "review1":
                self.thinking_exhausted.append(task)     # 思考だけで上限に達した呼び出しがあったとする
            return super().chat_json(messages, task)
    run(w, cfg, load_profile("default"), llm=ThinkingLLM(), console_log=False)
    md = (w / "result" / "2024001.md").read_text(encoding="utf-8")
    assert "確認が不完全な可能性があります" in md
    assert "reasoning_effort" not in md and "max_output_tokens" not in md and "読書メモ" not in md
    rows = list(csv.reader((w / "result" / "summary.csv").read_text(encoding="utf-8-sig").splitlines()))
    assert "reasoning_effort" in rows[1][rows[0].index("運用者向けの注意")]


def test_rescued_requests_go_only_to_operator_notes(tmp_path, cfg):
    """temperature を上げた送り直しで答えが得られた依頼は、運用者向けの注意にだけ書く（学生の結果は欠けていない）。"""
    cfg.references.enabled = False
    w = _one_doc(tmp_path)

    class RescuedLLM(FakeLLM):
        thinking_exhausted: list = []
        temperature_retries: list = []

        def chat_json(self, messages, task=""):
            if task == "review1":
                self.thinking_exhausted.append(task)
                self.temperature_retries.append((task, 1, 0.44, True))
            return super().chat_json(messages, task)
    run(w, cfg, load_profile("default"), llm=RescuedLLM(), console_log=False)
    md = (w / "result" / "2024001.md").read_text(encoding="utf-8")
    assert "確認が不完全な可能性があります" not in md and "temperature" not in md
    rows = list(csv.reader((w / "result" / "summary.csv").read_text(encoding="utf-8-sig").splitlines()))
    note = rows[1][rows[0].index("運用者向けの注意")]
    assert "temperature を上げて送り直し" in note and "0.44" in note and "思考が長く" not in note
