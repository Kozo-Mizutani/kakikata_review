from __future__ import annotations

import http.server
import json
import re
import threading
from pathlib import Path
from typing import Any

import pytest

from kakikata_review import references
from kakikata_review.config import Config


@pytest.fixture
def cfg() -> Config:
    c = Config()
    c.llm.base_url = "http://127.0.0.1:9/v1"
    c.llm.model = "test-model"
    c.references.crossref = False
    c.agent.name = "Test-ReviewBot"
    c.agent.info_url = "https://example.ac.jp/bot/"
    return c


def make_docx(path: Path, paragraphs: list[str], page_break_after: int | None = None,
              table: list[list[str]] | None = None, heading: str | None = None) -> Path:
    import docx
    from docx.enum.text import WD_BREAK

    d = docx.Document()
    if heading:
        d.add_heading(heading, level=1)
    for i, t in enumerate(paragraphs):
        p = d.add_paragraph(t)
        if page_break_after is not None and i == page_break_after:
            p.add_run().add_break(WD_BREAK.PAGE)
    if table:
        t = d.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, v in enumerate(row):
                t.cell(r, c).text = v
    d.save(str(path))
    return path


def make_pdf(path: Path, pages: list[str]) -> Path:
    import pymupdf

    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text, fontname="japan", fontsize=11)
    doc.save(str(path))
    return path


class FakeLLM:
    """task ごとに決まった応答を返すフェイク LLM。呼び出し履歴を記録する。"""

    model_name = "fake-model"

    def __init__(self, overrides: dict[str, Any] | None = None):
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.overrides = overrides or {}
        self.usage = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}

    def chat_json(self, messages: list[dict[str, Any]], task: str = "") -> dict[str, Any]:
        self.calls.append((task, messages))
        self.usage["calls"] += 1
        for prefix, resp in self.overrides.items():
            if task.startswith(prefix):
                return resp(messages) if callable(resp) else resp
        text = messages[-1]["content"] if isinstance(messages[-1]["content"], str) else messages[-1]["content"][0]["text"]
        if task.startswith("review+notes") or task.startswith("review"):
            out: dict[str, Any] = {
                "findings": [{"aspect": "typo", "page": None, "para": 2, "location": "第2段落",
                              "quote": "誤植があります", "problem": "誤字", "suggestion": "修正する"}],
                "citations": [{"ref": "[1]", "page": None, "para": 3, "quote": "文献[1]によれば",
                               "claim": "空は青い"}],
                "summary": "要約",
            }
            if task.startswith("review+notes"):
                out["notes"] = {"terms": [{"term": "ユーザー", "forms": [{"form": "ユーザー", "locs": ["段落1"]},
                                                                       {"form": "ユーザ", "locs": ["段落4"]}]}],
                                "facts": [{"subject": "被験者数", "value": "20名", "loc": "段落1"},
                                          {"subject": "被験者数", "value": "30名", "loc": "段落4"}],
                                "page_summaries": [{"loc": "段落1〜5", "summary": "テスト文書"}]}
            else:
                out["cross_issues"] = []
            return out
        if task.startswith("notes"):
            return {"terms": [{"term": "ユーザー", "forms": [{"form": "ユーザー", "locs": ["p.1"]}]}],
                    "page_summaries": [{"loc": "p.1", "summary": "要約"}]}
        if task.startswith("consistency:global"):
            return {"candidates": [{"type": "主張の矛盾", "description": "目的と結論が対応しない", "locs": ["段落1"]}]}
        if task.startswith("consistency:verify"):
            n = len(re.findall(r"^## 候補 \d+", text, re.M))
            return {"results": [{"index": i, "confirmed": True, "aspect": "typo" if i == 0 else "accuracy",
                                 "page": None, "para": 1, "location": "", "quote": f"候補{i}",
                                 "problem": f"整合性の問題{i}", "suggestion": "統一する"} for i in range(n)]}
        if task.startswith("references:parse"):
            refs = []
            for line in text.splitlines():
                m = re.match(r"\[\d+\]\s*\[(\d+)\]\s*(.*)", line)
                if m:
                    refs.append({"label": m.group(1), "raw": f"[{m.group(1)}] {m.group(2)}", "title": "", "url": ""})
            return {"references": refs}
        if task.startswith("references:verify"):
            return {"source_matches_reference": True,
                    "results": [{"index": 0, "verdict": "不一致", "explanation": "資料では空は緑", "suggestion": "直す"}]}
        if task.startswith("rubric"):
            return {"criteria": [{"name": "課題理解", "level": "4", "reason": "よい"},
                                 {"name": "表現・表記", "level": "3", "reason": "誤字あり"}],
                    "overall": "A", "comment": "あ" * 400}
        return {}


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, tuple[int, str, bytes, dict[str, str]]] = {}
    seen: list[tuple[str, dict[str, str]]] = []

    def do_GET(self):  # noqa: N802
        self.seen.append((self.path, dict(self.headers)))
        status, ctype, body, extra = self.routes.get(self.path, (404, "text/plain", b"not found", {}))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for k, v in extra.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # noqa: D401
        pass


@pytest.fixture
def web(monkeypatch):
    """ローカル HTTP サーバ。テストのためだけにポート制限と間隔を緩める。"""
    _Handler.routes = {}
    _Handler.seen = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    port = srv.server_address[1]
    monkeypatch.setattr(references.Fetcher, "ALLOWED_PORTS", (80, 443, port))
    monkeypatch.setattr(references, "MIN_PER_HOST_DELAY", 0.0)

    class W:
        base = f"http://127.0.0.1:{port}"
        routes = _Handler.routes
        seen = _Handler.seen

        @staticmethod
        def html(path: str, body: str, status: int = 200, **headers: str) -> None:
            _Handler.routes[path] = (status, "text/html; charset=utf-8", body.encode("utf-8"), headers)

    yield W
    srv.shutdown()


def jsonl(text: str) -> list[dict[str, Any]]:
    return [json.loads(l) for l in text.splitlines() if l.strip()]
