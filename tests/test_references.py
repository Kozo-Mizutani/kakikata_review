from pathlib import Path

import pytest
import yaml

from kakikata_review.config import AgentConfig, Config, ReferenceConfig, load_config
from kakikata_review.references import (Fetcher, HostCounter, Reference, complete_links, extract_urls,
                                  is_reference_heading, match_citation, select_relevant)


def test_heading_detection():
    for h in ["参考文献", "【参考文献】", "6. 参考文献", "References", "■ 引用文献", "第5章 参考文献"]:
        assert is_reference_heading(h), h
    assert not is_reference_heading("参考文献によれば次のとおりである")


def test_urls_and_links():
    assert extract_urls("詳細は（https://example.com/a）を参照。https://x.jp/b.html、") == \
        ["https://example.com/a", "https://x.jp/b.html"]
    r = Reference("1", "山田 (2020) 題名. https://doi.org/10.1234/abc.5")
    complete_links([r])
    assert r.url == "https://doi.org/10.1234/abc.5" and r.doi == "10.1234/abc.5"


def test_match_citation():
    refs = [Reference("1", "[1] 山田太郎 (2020) A"), Reference("2", "[2] Smith, J. (2019) B"),
            Reference("3", "[3] 佐藤 (2018) C")]
    assert [r.label for r in match_citation("[1, 3]", refs)] == ["1", "3"]
    assert [r.label for r in match_citation("[1-3]", refs)] == ["1", "2", "3"]
    assert [r.label for r in match_citation("(Smith, 2019)", refs)] == ["2"]
    assert [r.label for r in match_citation("山田（2020）", refs)] == ["1"]
    assert match_citation("(Smith, 2021)", refs) == []


def test_select_relevant_keeps_head_and_matches():
    src = "冒頭の題名" + "x" * 3000 + "被験者は二十名であった" + "y" * 3000
    out = select_relevant(src, ["被験者は二十名"], 2100)
    assert out.startswith("冒頭の題名") and "被験者は二十名" in out and len(out) < 2200


ROOT = Path(__file__).resolve().parent.parent
LAB = AgentConfig(name="ExampleUniv-Lab-ReviewBot", info_url="https://www.example.ac.jp/lab/ReviewBot/")


def _fetcher(agent: AgentConfig = LAB, **kw):
    return Fetcher(agent, ReferenceConfig(per_host_delay=0, **kw))


def test_fetch_sends_user_agent_and_respects_robots(web):
    web.html("/robots.txt", "User-agent: ExampleUniv-Lab-ReviewBot\nDisallow: /private/\n")
    web.html("/ok", "<html><title>T</title><body><p>本文です</p><script>x()</script></body></html>")
    web.html("/private/x", "<html>秘密</html>")
    f = _fetcher()
    r = f.fetch(web.base + "/ok")
    assert r.ok and r.title == "T" and "本文です" in r.text and "x()" not in r.text
    ua = [h["User-Agent"] for p, h in web.seen if p == "/ok"][0]
    assert "ExampleUniv-Lab-ReviewBot/1.0" in ua and "+https://www.example.ac.jp/lab/ReviewBot/" in ua
    r2 = f.fetch(web.base + "/private/x")
    assert not r2.ok and r2.blocked == "robots"
    assert not any(p == "/private/x" for p, _ in web.seen)


def test_redirect_to_other_port_is_blocked(web):
    web.html("/r", "", status=302, Location="http://127.0.0.1:8080/x")
    r = _fetcher().fetch(web.base + "/r")
    assert r.blocked == "port"


def test_port_restriction_default():
    f = _fetcher()
    assert f._port_ok("https://example.com/a") and f._port_ok("http://example.com:80/a")
    assert not f._port_ok("http://example.com:8080/a") and not f._port_ok("ftp://example.com/")


def test_dead_link_and_403(web):
    web.html("/gone", "x", status=404)
    web.html("/deny", "x", status=403)
    f = _fetcher()
    assert f.fetch(web.base + "/gone").dead_link
    d = f.fetch(web.base + "/deny")
    assert not d.ok and not d.dead_link
    assert sum(1 for p, _ in web.seen if p == "/deny") == 1  # 403 を回避して再試行しない


def test_per_host_cap(web):
    for i in range(3):
        web.html(f"/p{i}", f"<html>page {i}</html>")
    f = _fetcher()
    c = HostCounter(2)
    rs = [f.fetch(web.base + f"/p{i}", c) for i in range(3)]
    assert [r.ok for r in rs] == [True, True, False] and rs[2].blocked == "cap"


def test_pdf_fetch(web, tmp_path):
    from conftest import make_pdf

    pdf = make_pdf(tmp_path / "s.pdf", ["参照資料の本文です。十分な長さのテキストを入れておきます。"]).read_bytes()
    web.routes["/doc.pdf"] = (200, "application/pdf", pdf, {})
    r = _fetcher().fetch(web.base + "/doc.pdf")
    assert r.ok and r.is_pdf and r.raw == pdf and "参照資料" in r.text


def test_operator_config_matches_published_page():
    """運用者の設定（local/lab/）から組み立てた User-Agent・robots 名が、その説明ページの記載と一致する。

    local/lab/ は運用者ごとの非公開リポジトリ（研究室の説明ページと設定）。ない環境では飛ばす。
    """
    lab = ROOT / "local" / "lab"
    page_path, cfg_path = lab / "agent-info" / "index.html", lab / "kakikata_review.yaml"
    if not (page_path.exists() and cfg_path.exists()):
        pytest.skip("local/lab/ の説明ページ・設定がない")
    cfg = load_config(cfg_path)
    page = page_path.read_text(encoding="utf-8")
    assert f"<code>{cfg.agent.user_agent}</code>" in page
    assert f"<code>User-agent: {cfg.agent.robots_name}" in page
    assert f"最大{cfg.agent.published_max_pages}ページ" in page
    # 内部の上限（公開数の 2 倍）は説明ページに書かない
    assert cfg.max_per_host == 2 * cfg.agent.published_max_pages
    assert f"{cfg.max_per_host}ページ" not in page and f"{cfg.max_per_host} ページ" not in page


def test_unconfigured_agent_disables_web():
    cfg = Config()
    cfg.llm.base_url, cfg.llm.model = "http://x/v1", "m"
    assert not cfg.web_enabled and cfg.warnings() and not cfg.validate()
    with pytest.raises(ValueError):
        Fetcher(cfg.agent, cfg.references)
    cfg.agent.name = "Bad Name"
    cfg.agent.info_url = "https://x/"
    assert any("agent.name" in e for e in cfg.validate())


def test_excluded_hosts(web):
    web.html("/a", "<html>a</html>")
    f = _fetcher(AgentConfig(name="T-Bot", info_url="https://x/", excluded_hosts=["127.0.0.1"]))
    r = f.fetch(web.base + "/a")
    assert r.blocked == "excluded" and not any(p == "/a" for p, _ in web.seen)
    f2 = _fetcher(AgentConfig(name="T-Bot", info_url="https://x/", excluded_hosts=["example.com"]))
    assert f2.is_excluded("https://www.example.com/x") and not f2.is_excluded("https://notexample.com/")


def test_template_user_agent_format_matches_code():
    """説明ページのテンプレートに書いた User-Agent の形が、プログラムが送る形と一致する。"""
    page = (ROOT / "agent-info" / "template.html").read_text(encoding="utf-8")
    ua = AgentConfig(name="【エージェント名】", version="【版】", info_url="【説明ページのURL】").user_agent
    assert f"<code>{ua}</code>" in page


# ---------------------------------------------------------------- 並行取得

def test_fetch_is_serial_per_host_but_parallel_across_hosts(monkeypatch):
    """同じサイトは常に 1 本ずつ、違うサイトは同時に取得できる。"""
    import http.server
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    active: dict[str, int] = {}
    peak: dict[str, int] = {}
    total = {"now": 0, "peak": 0}
    lock = threading.Lock()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            host = self.headers["Host"]
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
                return
            with lock:
                active[host] = active.get(host, 0) + 1
                peak[host] = max(peak.get(host, 0), active[host])
                total["now"] += 1
                total["peak"] = max(total["peak"], total["now"])
            time.sleep(0.2)
            with lock:
                active[host] -= 1
                total["now"] -= 1
            body = b"<html><body>text</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), H) for _ in range(2)]  # 別のサイトとして扱う
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    hosts = [f"127.0.0.1:{srv.server_address[1]}" for srv in servers]
    monkeypatch.setattr(Fetcher, "ALLOWED_PORTS", (80, 443, *(srv.server_address[1] for srv in servers)))
    monkeypatch.setattr("kakikata_review.references.MIN_PER_HOST_DELAY", 0.0)
    try:
        f = _fetcher()
        urls = [f"http://{h}/p{i}" for h in hosts for i in range(3)]
        with ThreadPoolExecutor(6) as ex:
            assert all(r.ok for r in ex.map(f.fetch, urls))
        assert peak == {hosts[0]: 1, hosts[1]: 1}
        assert total["peak"] == 2
    finally:
        for srv in servers:
            srv.shutdown()


# ---------------------------------------------------------------- 提供資料（refs/）

def test_local_refs_matching(tmp_path):
    import json

    from conftest import make_docx, make_pdf
    from kakikata_review.localrefs import LocalRefs

    d = tmp_path / "refs"
    d.mkdir()
    make_pdf(d / "[1]_山田2020.pdf", ["空の色についての論文本文"])
    (d / "web.txt").write_text("保存した Web ページ\nURL: https://www.example.org/sky/\n空は緑色である。", encoding="utf-8")
    make_docx(d / "b.docx", ["深層学習による画像認識の研究", "本文です。"])
    (d / "c.json").write_text(json.dumps({"title": "情報セキュリティ白書", "doi": "10.1234/ABC.5",
                                          "text": "白書の本文"}, ensure_ascii=False), encoding="utf-8")
    (d / "unused.md").write_text("# 関係のない資料\n本文", encoding="utf-8")
    files = sorted(p for p in d.iterdir())
    lr = LocalRefs(d, files)
    src, why = lr.match(Reference("1", "[1] 山田 (2020) 空の色"))
    assert src.rel == "refs/[1]_山田2020.pdf" and why == "ファイル名の文献番号" and "空の色" in src.text
    src, why = lr.match(Reference("2", "[2] 空", url="http://example.org/sky"))
    assert src.rel == "refs/web.txt" and why == "資料中の URL"
    src, why = lr.match(Reference("3", "[3] 鈴木: 深層学習による画像認識の研究", title="深層学習による画像認識の研究"))
    assert src.rel == "refs/b.docx" and "題名" in why
    src, why = lr.match(Reference("4", "[4] 白書", doi="10.1234/abc.5"))
    assert src.rel == "refs/c.json" and why == "資料中の DOI"
    assert lr.match(Reference("5", "[5] どこにもない文献", title="どこにもない文献の題名"))[0] is None
    assert [s.rel for s in lr.unused()] == ["refs/unused.md"]


def test_discover_excludes_refs_folder(tmp_path, cfg):
    from kakikata_review.discover import discover

    w = tmp_path / "w"
    (w / "2024001" / "refs" / "sub").mkdir(parents=True)
    (w / "2024001" / "report.docx").write_bytes(b"x")
    (w / "2024001" / "refs" / "1.pdf").write_bytes(b"%PDF-")
    (w / "2024001" / "refs" / "sub" / "2.json").write_text("{}", encoding="utf-8")
    (w / "2024001" / "refs" / "memo.xlsx").write_bytes(b"x")
    (w / "2024002" / "REFS").mkdir(parents=True)          # 提出物がなく refs だけの学生は作らない
    (w / "2024002" / "REFS" / "1.txt").write_text("a", encoding="utf-8")
    students = discover(w, cfg)
    assert [s.student_id for s in students] == ["2024001"]
    s = students[0]
    assert not s.multiple and [p.name for p in s.files] == ["report.docx"]
    assert s.refs_dir.name == "refs" and [p.name for p in s.ref_files] == ["1.pdf", "2.json"]


def test_connected_markers_and_list_labels():
    from kakikata_review.references import apply_list_labels, list_label
    refs = [Reference(str(i), f"[{i}] 著者{i}：題名", ) for i in range(1, 6)]
    assert [r.label for r in match_citation("[2][3][4][5]", refs)] == ["2", "3", "4", "5"]
    assert [r.label for r in match_citation("[2]〜[4]", refs)] == ["2", "3", "4"]
    org = [Reference("架空大学 情報基盤センター2026", "[6] 架空大学 情報基盤センター：学内無線 LAN の利用案内"),
           Reference("x", "(7) 山田：題名"), Reference("y", "8) 佐藤：題名")]
    assert apply_list_labels(org) == "bracket" and [r.label for r in org] == ["6", "7", "8"]
    assert list_label("2020年の調査") is None


def test_mechanical_citations_fill_llm_gaps(tmp_path, cfg):
    """引用箇所は本文の [n] からも機械的に拾う（LLM の報告が欠けても照合でき、誤った指摘を出さない）。"""
    from conftest import FakeLLM
    from kakikata_review.extract import extract
    from kakikata_review.profiles import load_profile
    from kakikata_review.refcheck import check_references
    from kakikata_review.references import Citation
    p = tmp_path / "r.txt"
    p.write_text("本文。先行研究[1]によれば空は青い。\n組織の案内[2]と表[3][4]。\n手順は次のとおり。\n(1) 準備する\n"
                 "参考文献\n[1] 山田：空の色\n[2] 架空大学 情報基盤センター：案内\n[3] 佐藤：表\n[4] 鈴木：表\n",
                 encoding="utf-8")
    doc = extract(p, cfg.review)
    llm = FakeLLM({"references:parse": {"references": [
        {"label": "1", "raw": "[1] 山田：空の色"}, {"label": "架空大学2026", "raw": "[2] 架空大学 情報基盤センター：案内"},
        {"label": "3", "raw": "[3] 佐藤：表"}, {"label": "4", "raw": "[4] 鈴木：表"}]}})
    cfg.references.fetch = False
    # LLM は [1] だけを報告し、[2][3][4] を拾い損ねた（応答が切れた場合など）
    out = check_references(cfg, llm, load_profile("default"), doc, [Citation("[1]", None, 1, "先行研究[1]", "空は青い")],
                           None, None)
    problems = [f["problem"] for f in out.findings]
    assert not any("見当たりません" in x or "検出できませんでした" in x for x in problems), problems
    assert {c.label: c.citations for c in out.checks} == {"1": 1, "2": 1, "3": 1, "4": 1}
