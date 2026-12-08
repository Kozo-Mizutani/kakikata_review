import json
from pathlib import Path

from kakikata_review.cli import EXIT_INPUT, EXIT_OK, main


def test_list_profiles_json(capsys):
    assert main(["--list-profiles", "--json"]) == EXIT_OK
    ids = {p["id"] for p in json.loads(capsys.readouterr().out)}
    assert {"default", "proofread"} <= ids


def test_dry_run_json(tmp_path: Path, capsys):
    (tmp_path / "A1").mkdir()
    (tmp_path / "A1" / "r.txt").write_text("x", encoding="utf-8")
    (tmp_path / "A1" / "~$r.docx").write_text("x", encoding="utf-8")
    (tmp_path / "result").mkdir()
    (tmp_path / "result" / "B1.txt").write_text("x", encoding="utf-8")
    (tmp_path / "B2_report.pdf").write_bytes(b"%PDF")
    assert main([str(tmp_path), "--dry-run", "--json"]) == EXIT_OK
    items = json.loads(capsys.readouterr().out)
    assert [(i["student_id"], len(i["files"])) for i in items] == [("A1", 1), ("B2", 1)]


def test_missing_model_is_input_error(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.delenv("KAKIKATA_REVIEW_MODEL", raising=False)
    monkeypatch.delenv("KAKIKATA_REVIEW_BASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    assert main([str(tmp_path)]) == EXIT_INPUT
    assert "llm.model" in capsys.readouterr().err


def test_show_config_hides_key(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kakikata_review.yaml").write_text("llm:\n  api_key: abc\n  context_length: 256000\n", encoding="utf-8")
    assert main(["--show-config", "--json"]) == EXIT_OK
    d = json.loads(capsys.readouterr().out)
    assert d["llm"]["api_key"] == "***" and d["derived"]["max_input_chars"] > 190000
    assert d["references"]["per_host_delay"] >= 1.0


def test_unknown_config_key(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "kakikata_review.yaml").write_text("llm:\n  modle: x\n", encoding="utf-8")
    assert main(["--show-config"]) == EXIT_INPUT


def test_stdin_cancel_subprocess(tmp_path: Path):
    """将来の GUI 連携: 子プロセスとして起動し、標準入力の cancel で停止できる（終了コード 3）。"""
    import http.server
    import subprocess
    import sys
    import threading
    import time

    class Slow(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            time.sleep(0.3)
            body = json.dumps({"findings": [], "citations": [], "summary": "", "notes": {}, "candidates": [],
                               "results": []})
            out = json.dumps({"choices": [{"message": {"content": body}, "finish_reason": "stop"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for i in range(5):
        (tmp_path / f"S{i}").mkdir()
        (tmp_path / f"S{i}" / "r.txt").write_text("本文です。", encoding="utf-8")
    env = {"KAKIKATA_REVIEW_BASE_URL": f"http://127.0.0.1:{srv.server_address[1]}/v1", "KAKIKATA_REVIEW_MODEL": "m",
           "PATH": "", "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src")}
    p = subprocess.Popen([sys.executable, "-m", "kakikata_review", str(tmp_path), "--events", "jsonl", "--no-references"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=tmp_path)
    events = []
    for line in p.stdout:
        ev = json.loads(line)
        events.append(ev)
        if ev["event"] == "student_finished":
            p.stdin.write(b"cancel\n")
            p.stdin.flush()
    assert p.wait(timeout=30) == 3
    srv.shutdown()
    assert events[-1]["event"] == "run_finished" and events[-1]["status"] == "cancelled"
    assert 1 <= sum(e["event"] == "student_finished" for e in events) < 5
    assert (tmp_path / "result" / "summary.csv").is_file()
