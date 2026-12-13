import http.server
import json
import threading

import pytest

from kakikata_review.config import LLMConfig
from kakikata_review.events import Cancelled, CancelToken
from kakikata_review.llm import LLMClient, LLMError, LLMTruncated, is_truncation_error, parse_json


def test_parse_json_tolerant():
    assert parse_json('```json\n{"a": 1,}\n```') == {"a": 1}
    assert parse_json('<think>考え中 {x}</think>結果: {"b": [1, 2]} 以上') == {"b": [1, 2]}
    with pytest.raises(ValueError):
        parse_json("JSON なし")


class H(http.server.BaseHTTPRequestHandler):
    bodies: list = []
    headers_seen: list = []
    plan: list = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        H.bodies.append(body)
        H.headers_seen.append(dict(self.headers))
        status, content = H.plan.pop(0)
        out = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 5, "completion_tokens": 2}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    H.bodies, H.headers_seen, H.plan = [], [], []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()


def test_client_json_mode_fallback_and_auth(server, monkeypatch):
    monkeypatch.setenv("KAKIKATA_REVIEW_API_KEY", "secret")
    H.plan = [(400, ""), (200, '{"ok": true}')]
    c = LLMClient(LLMConfig(base_url=server, model="m", max_output_tokens=123))
    assert c.chat_json([{"role": "user", "content": "x"}], task="t") == {"ok": True}
    assert "response_format" in H.bodies[0] and "response_format" not in H.bodies[1]
    assert H.bodies[1]["max_tokens"] == 123
    assert H.headers_seen[0]["Authorization"] == "Bearer secret"
    assert c.usage["calls"] == 1


def test_client_retries_then_reparses(server, monkeypatch):
    monkeypatch.setattr("kakikata_review.events.CancelToken.sleep", lambda self, s: None)
    H.plan = [(500, ""), (200, "not json"), (200, '{"x": 1}')]
    c = LLMClient(LLMConfig(base_url=server, model="m", max_retries=2))
    assert c.chat_json([{"role": "user", "content": "x"}]) == {"x": 1}


def _raw_server(status: int, body: str, delay: float = 0.0):
    """決まった状態コードと本文を返す LLM スタブ。呼ばれた回数を数える。"""
    import time as _t

    class S(http.server.BaseHTTPRequestHandler):
        calls = 0

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            S.calls += 1
            _t.sleep(delay)
            out = body.encode()
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), S)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1", S


def test_truncation_error_is_retried_only_with_raised_temperature(monkeypatch):
    """出力の上限で打ち切られたエラーは、同じ条件では繰り返さない。temperature を上げた送り直し（2 回）の後、
    対処の分かるエラーにする。"""
    monkeypatch.setattr("kakikata_review.events.CancelToken.sleep", lambda self, s: None)
    err = json.dumps({"error": {"type": "structured_output_failed", "code": "structured_output_failed",
                                "message": "structured output was incomplete (finish_reason=length); "
                                           "increase the output budget"}})
    srv, url, S = _raw_server(502, err)
    try:
        c = LLMClient(LLMConfig(base_url=url, model="m", max_retries=3))
        with pytest.raises(LLMTruncated) as ei:
            c.chat_json([{"role": "user", "content": "x"}], task="review+notes")
        assert S.calls == 3
        assert "max_output_tokens" in str(ei.value) and "thinking" in str(ei.value)
        assert c.usage["failed"] == 3 and c.usage["calls"] == 0
        assert c.temperature_retries == [("review+notes", 2, pytest.approx(0.608), False)]
    finally:
        srv.shutdown()
    assert is_truncation_error('{"finish_reason": "length"}')
    assert not is_truncation_error("Bad Gateway")


def test_cancel_aborts_inflight_request():
    """取り消すと、処理中の呼び出しの応答を待たずに止まる。"""
    import time as _t
    srv, url, S = _raw_server(200, "{}", delay=5.0)
    try:
        token = CancelToken()
        c = LLMClient(LLMConfig(base_url=url, model="m"), cancel=token)
        threading.Timer(0.3, token.cancel).start()
        t0 = _t.monotonic()
        with pytest.raises(Cancelled):
            c.chat([{"role": "user", "content": "x"}], task="t")
        assert _t.monotonic() - t0 < 2.0
        assert c._inflight[c.servers[0]] == 0
    finally:
        srv.shutdown()


def test_client_requires_model():
    with pytest.raises(LLMError):
        LLMClient(LLMConfig(base_url="http://x", model=""))


# ---------------------------------------------------------------- 複数の LLM サーバ

def _llm_server(name: str, delay: float = 0.0):
    """呼ばれたサーバ名を記録する LLM スタブ。"""
    import time as _t

    class S(http.server.BaseHTTPRequestHandler):
        calls: list = []

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            S.calls.append(name)
            _t.sleep(delay)
            out = json.dumps({"choices": [{"message": {"content": json.dumps({"server": name})},
                                           "finish_reason": "stop"}], "usage": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):  # noqa: N802
            out = json.dumps({"data": [{"id": "m"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), S)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1", S


def _closed_port_url() -> str:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}/v1"


def test_base_urls_comma_and_list(tmp_path):
    from kakikata_review.config import load_config
    assert LLMConfig(base_url=" http://a/v1, http://b/v1 ,").base_urls == ["http://a/v1", "http://b/v1"]
    p = tmp_path / "c.yaml"
    p.write_text("llm:\n  model: m\n  base_url:\n    - http://a/v1\n    - http://b/v1\n", encoding="utf-8")
    cfg = load_config(p)
    assert cfg.llm.base_urls == ["http://a/v1", "http://b/v1"] and not cfg.validate()
    cfg.references.verify_concurrency_per_llm = 3
    cfg.review.concurrency_per_llm = 2
    assert cfg.verify_workers == 6 and cfg.review_workers == 4  # 1 台あたりの数 × 2 台
    cfg.llm.base_url = "http://a/v1, ftp://b"
    assert any("http(s)://" in e for e in cfg.validate())


def test_requests_are_spread_over_servers():
    from concurrent.futures import ThreadPoolExecutor
    s1, u1, h1 = _llm_server("A", delay=0.2)
    s2, u2, h2 = _llm_server("B", delay=0.2)
    try:
        c = LLMClient(LLMConfig(base_url=f"{u1}, {u2}", model="m"))
        with ThreadPoolExecutor(4) as ex:
            got = list(ex.map(lambda i: c.chat_json([{"role": "user", "content": "x"}], task=f"t{i}")["server"], range(4)))
        assert sorted(got) == ["A", "A", "B", "B"]
        assert c.check_connection().startswith("接続成功（2 台）")
    finally:
        s1.shutdown()
        s2.shutdown()


def test_failover_to_another_server_without_waiting(monkeypatch):
    s1, u1, h1 = _llm_server("A")
    slept = []
    monkeypatch.setattr("kakikata_review.events.CancelToken.sleep", lambda self, s: slept.append(s))
    try:
        c = LLMClient(LLMConfig(base_url=f"{_closed_port_url()},{u1}", model="m", max_retries=2))
        for _ in range(2):
            assert c.chat_json([{"role": "user", "content": "x"}], task="t")["server"] == "A"
        assert not slept  # 別のサーバで成功したので待たない
        with pytest.raises(LLMError, match="接続できないサーバ"):
            c.check_connection()
    finally:
        s1.shutdown()


def test_truncated_200_response_is_salvaged_without_retry():
    """応答が出力の上限で切れた（finish_reason=length）場合は再要求せず、書き終わった要素だけを使う。"""
    content = '{"findings": [{"quote": "a", "problem": "p1"}, {"quote": "b", "problem": "p2"}, {"quote": "c", "pro'
    body = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "length"}], "usage": {}})
    srv, url, S = _raw_server(200, body)
    try:
        c = LLMClient(LLMConfig(base_url=url, model="m"))
        out = c.chat_json([{"role": "user", "content": "x"}], task="review1")
        assert S.calls == 1
        assert out["_partial"] is True and [f["quote"] for f in out["findings"]] == ["a", "b"]
    finally:
        srv.shutdown()


def test_salvage_json_variants():
    from kakikata_review.llm import salvage_json
    assert salvage_json('```json\n{"a": [1, 2, {"b": "x,]"}, {"c": "tr') == {"a": [1, 2, {"b": "x,]"}]}
    assert salvage_json('{"findings":[{"q":1}\n {"q":2}]}') == {"findings": [{"q": 1}]}   # 途中で崩れた
    assert salvage_json('{"more": true, "findings": [{"q": 1}') == {"more": True, "findings": [{"q": 1}]}
    assert salvage_json("JSON なし") is None


def test_failed_calls_are_recorded():
    """save_llm_io のとき、失敗した呼び出しの応答も記録する。"""
    srv, url, S = _raw_server(500, "server exploded")
    rec = []
    try:
        c = LLMClient(LLMConfig(base_url=url, model="m", max_retries=0), recorder=lambda *a: rec.append(a))
        with pytest.raises(LLMError):
            c.chat([{"role": "user", "content": "x"}], task="t")
        assert rec and rec[0][2] == "server exploded" and rec[0][3]["error"] is True
    finally:
        srv.shutdown()


def test_check_connection_always_sends_a_short_request():
    """--validate は、モデルの一覧が取れても短い依頼を必ず送る（モデルが応答できるかの確認と、読み込みのため）。"""
    s1, u1, h1 = _llm_server("A")
    try:
        h1.calls.clear()
        assert LLMClient(LLMConfig(base_url=u1, model="m")).check_connection().startswith("接続成功（モデルの応答")
        assert h1.calls == ["A"]
        note = LLMClient(LLMConfig(base_url=u1, model="other")).check_connection()
        assert "other は一覧にありません" in note
    finally:
        s1.shutdown()


def test_suspect_truncations_compares_within_run():
    from kakikata_review.config import LLMConfig
    from kakikata_review.llm import LLMClient
    c = LLMClient(LLMConfig(base_url="http://127.0.0.1:9/v1", model="m"))
    c.records = [("references:verify:1", 1000, 700), ("references:verify:2", 1200, 820), ("review1", 30000, 20000),
                 ("structure1", 22000, 4099)]      # 前の方が切り捨てられた（4,099 トークンしか届かない）
    s = c.suspect_truncations()
    assert len(s) == 1 and s[0].startswith("structure1")
    assert c.suspect_truncations(since=4) == []
    c.records = c.records[:3]
    assert c.suspect_truncations() == []


def test_check_context_detects_lost_head(monkeypatch):
    from kakikata_review.config import LLMConfig
    from kakikata_review.llm import LLMClient, LLMError
    import kakikata_review.llm as llm_mod

    class R:
        status_code = 200

        def __init__(self, answer):
            self.answer = answer

        def json(self):
            return {"choices": [{"message": {"content": self.answer}}], "usage": {"prompt_tokens": 4099}}
    c = LLMClient(LLMConfig(base_url="http://127.0.0.1:9/v1", model="m"))
    seen = {}

    def post(url, headers=None, json=None, timeout=None):
        text = json["messages"][0]["content"]
        seen["word"] = text.split("「")[1].split("」")[0]
        return R(seen["word"])
    monkeypatch.setattr(llm_mod.requests, "post", post)
    assert "届くことを確認" in c.check_context(5000)
    monkeypatch.setattr(llm_mod.requests, "post", lambda *a, **k: R("わかりません"))
    with pytest.raises(LLMError, match="先頭が届いていない"):
        c.check_context(5000)


def test_thinking_exhausted_is_recorded(monkeypatch):
    """思考だけで上限に達した（答えが空で finish_reason=length）呼び出しを数える。"""
    from kakikata_review.llm import LLMTruncated

    class R:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "", "reasoning": "考え中…"}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 16384}}
    c = LLMClient(LLMConfig(base_url="http://127.0.0.1:9/v1", model="m"))
    monkeypatch.setattr(c, "_post", lambda server, body: R())
    with pytest.raises(LLMTruncated):
        c.chat_json([{"role": "user", "content": "x"}], task="notes1:terms")
    assert c.thinking_exhausted == ["notes1:terms", "notes1:terms:t1", "notes1:terms:t2"]


def test_raised_temperature_formula():
    from kakikata_review.llm import base_task, raised_temperature
    assert raised_temperature(0.2) == pytest.approx(0.44)
    assert raised_temperature(0.44) == pytest.approx(0.608)
    assert raised_temperature(1.5) == pytest.approx(1.35)          # 1 より大きい値は 1 に向かって下がる
    assert raised_temperature(1.0) == 1.0
    assert base_task("notes1:terms:t2:retry") == "notes1:terms" and base_task("review1.2") == "review1.2"


def test_unanswered_request_is_resent_with_raised_temperature(monkeypatch):
    """思考だけで上限に達した依頼は temperature を上げて送り直し、答えが得られればそれを使う。"""
    sent = []

    class R:
        status_code = 200
        text = ""

        def __init__(self, content, finish):
            self.content, self.finish = content, finish

        def json(self):
            return {"choices": [{"message": {"content": self.content}, "finish_reason": self.finish}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 100}}
    plan = [R("", "length"), R('{"terms": []}', "stop")]

    def post(server, body):
        sent.append(body["temperature"])
        return plan.pop(0)
    c = LLMClient(LLMConfig(base_url="http://127.0.0.1:9/v1", model="m"))
    monkeypatch.setattr(c, "_post", post)
    assert c.chat_json([{"role": "user", "content": "x"}], task="notes1:terms") == {"terms": []}
    assert sent == [0.2, 0.44]
    assert c.temperature_retries == [("notes1:terms", 1, pytest.approx(0.44), True)]


def test_partial_answer_is_not_resent(monkeypatch):
    """一部でも救える答えがあれば送り直さない（続きの依頼や範囲の分割で扱う）。"""
    content = '{"findings": [{"quote": "a"}, {"quote": "b'
    body = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "length"}], "usage": {}})
    srv, url, S = _raw_server(200, body)
    try:
        c = LLMClient(LLMConfig(base_url=url, model="m"))
        assert c.chat_json([{"role": "user", "content": "x"}], task="review1")["_partial"] is True
        assert S.calls == 1 and c.temperature_retries == []
    finally:
        srv.shutdown()
