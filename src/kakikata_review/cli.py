"""コマンドラインの入口（仕様 14 章）。将来の GUI はこの CLI を子プロセスとして呼び出す。"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from . import __version__
from .config import ConfigError, load_config
from .discover import discover
from .events import CancelToken
from .profiles import (describe_yaml, list_profiles, list_style_rules, load_profile, load_rubric,
                       load_style_rules)

EXIT_OK, EXIT_INPUT, EXIT_FATAL, EXIT_CANCELLED = 0, 1, 2, 3


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="kakikata-review", description="LLM による論文・レポートの文書レビュー")
    p.add_argument("workdir", nargs="?", help="ワークディレクトリ")
    p.add_argument("--config", help="設定ファイル（YAML）")
    p.add_argument("--profile", help="プロファイル（名前またはパス）")
    p.add_argument("--rubric", help="ルーブリック（YAML / CSV）")
    p.add_argument("--style-rules", help="表記ルール（名前またはパス）")
    p.add_argument("--mode", choices=["notes", "simple"], help="レビューの方式")
    p.add_argument("--model", help="LLM のモデル名")
    p.add_argument("--base-url", help="LLM の API の URL")
    p.add_argument("--context-length", type=int, help="LLM のコンテキスト長（トークン）")
    p.add_argument("--format", choices=["md", "docx", "both"], help="学生ごとの結果ファイルの形式（既定 md）")
    p.add_argument("--students", help="処理する学籍番号（カンマ区切り）")
    p.add_argument("--no-references", action="store_true", help="参考文献チェックを行わない")
    p.add_argument("--no-fetch", action="store_true", help="参考文献の Web 取得を行わない")
    p.add_argument("--dry-run", action="store_true", help="対象の検出結果だけを表示する")
    p.add_argument("--list-profiles", action="store_true", help="プロファイルの一覧")
    p.add_argument("--list-style-rules", action="store_true", help="表記ルールの一覧")
    p.add_argument("--show-config", action="store_true", help="最終的な設定を表示する")
    p.add_argument("--validate", action="store_true", help="設定と LLM 接続を確認する")
    p.add_argument("--check-context", action="store_true",
                   help="--validate とともに使う。1 回に送る最大の長さの依頼が切り捨てられずに届くかも確かめる（時間がかかる）")
    p.add_argument("--json", action="store_true", help="一覧・確認の結果を JSON で出力する")
    p.add_argument("--events", choices=["jsonl"], help="標準出力に進捗イベントを出力する")
    p.add_argument("-v", "--verbose", action="store_true", help="詳細ログ")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _overrides(a: argparse.Namespace) -> dict[str, Any]:
    o: dict[str, Any] = {}
    llm = {k: v for k, v in (("model", a.model), ("base_url", a.base_url),
                             ("context_length", a.context_length)) if v}
    if llm:
        o["llm"] = llm
    if a.mode:
        o["review"] = {"mode": a.mode}
    if a.format:
        o["output"] = {"format": a.format}
    refs = {}
    if a.no_references:
        refs["enabled"] = False
    if a.no_fetch:
        refs["fetch"] = False
    if refs:
        o["references"] = refs
    for key, val in (("profile", a.profile), ("rubric", a.rubric), ("style_rules", a.style_rules)):
        if val:
            o[key] = val
    if a.verbose:
        o["logging"] = {"level": "DEBUG"}
    return o


def _out(obj: Any, as_json: bool, text: str) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2) if as_json else text)


def _utf8_stdio() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    a = _parser().parse_args(argv)

    if a.list_profiles or a.list_style_rules:
        items = [describe_yaml(p) for p in (list_profiles() if a.list_profiles else list_style_rules()).values()]
        _out(items, a.json, "\n".join(f"{i['id']}\t{i['name']}\t{i['description']}" for i in items))
        return EXIT_OK

    try:
        cfg = load_config(a.config, _overrides(a))
    except ConfigError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return EXIT_INPUT

    if a.show_config:
        d = cfg.to_public_dict()
        d["derived"] = {"max_input_chars": cfg.llm.max_input_chars, "review_chars": cfg.review_chars,
                        "overall_chars": cfg.overall_chars, "source_chars": cfg.source_chars,
                        "web_enabled": cfg.web_enabled, "max_per_host": cfg.max_per_host,
                        "user_agent": cfg.agent.user_agent if cfg.agent.configured else None}
        _out(d, a.json, json.dumps(d, ensure_ascii=False, indent=2))
        return EXIT_OK

    # プロファイル・ルーブリック・表記ルールの読み込み
    errors = cfg.validate() if not a.dry_run else []
    profile = rubric = style = None
    try:
        profile = load_profile(cfg.profile)
    except (FileNotFoundError, ValueError, KeyError) as e:
        errors.append(f"プロファイル: {e}")
    if cfg.rubric:
        try:
            rubric = load_rubric(cfg.rubric)
        except (FileNotFoundError, ValueError, KeyError) as e:
            errors.append(f"ルーブリック: {e}")
    if cfg.style_rules:
        try:
            style = load_style_rules(cfg.style_rules)
        except (FileNotFoundError, ValueError, KeyError) as e:
            errors.append(f"表記ルール: {e}")

    if a.validate:
        from .llm import LLMClient, LLMError

        conn = ""
        if not cfg.validate():
            try:
                client = LLMClient(cfg.llm)
                conn = client.check_connection()
                if a.check_context:
                    conn += "\nコンテキスト: " + client.check_context(cfg.llm.max_input_chars)
            except LLMError as e:
                errors.append(f"LLM 接続: {e}")
        warns = cfg.warnings()
        result = {"ok": not errors, "errors": errors, "warnings": warns, "llm_connection": conn,
                  "web_access": {"enabled": cfg.web_enabled,
                                 "user_agent": cfg.agent.user_agent if cfg.agent.configured else None,
                                 "robots_name": cfg.agent.robots_name or None,
                                 "max_per_host": cfg.max_per_host,
                                 "excluded_hosts": cfg.agent.excluded_hosts},
                  "profile": profile.id if profile else None, "rubric": rubric.name if rubric else None,
                  "style_rules": style.name if style else None}
        text = ("OK " + conn) if not errors else "\n".join(f"エラー: {e}" for e in errors)
        text += "".join(f"\n注意: {w}" for w in warns)
        if cfg.web_enabled:
            text += f"\nWeb 取得: 有効（User-Agent: {cfg.agent.user_agent}）"
        _out(result, a.json, text)
        return EXIT_OK if not errors else EXIT_INPUT

    if not a.workdir:
        print("エラー: ワークディレクトリを指定してください（kakikata-review <ワークディレクトリ>）", file=sys.stderr)
        return EXIT_INPUT
    workdir = Path(a.workdir)

    if a.dry_run:
        try:
            students = discover(workdir, cfg)
        except FileNotFoundError as e:
            print(f"エラー: {e}", file=sys.stderr)
            return EXIT_INPUT
        items = [{"student_id": s.student_id, "files": [str(f) for f in s.files], "multiple": s.multiple,
                  "ref_files": [str(f) for f in s.ref_files]} for s in students]
        _out(items, a.json, "\n".join(f"{i['student_id']}\t" + "\t".join(Path(f).name for f in i["files"])
                                      + (f"\t（提供資料 {len(i['ref_files'])} 件）" if i["ref_files"] else "")
                                      + ("\t（複数ファイルのため評価しません）" if i["multiple"] else "")
                                      for i in items) or "対象が見つかりません")
        if errors:
            for e in errors:
                print(f"エラー: {e}", file=sys.stderr)
        return EXIT_OK

    if errors:
        for e in errors:
            print(f"エラー: {e}", file=sys.stderr)
        return EXIT_INPUT
    if not workdir.is_dir():
        print(f"エラー: ワークディレクトリが見つかりません: {workdir}", file=sys.stderr)
        return EXIT_INPUT

    cancel = CancelToken()
    _install_cancel(cancel)
    on_event = None
    if a.events == "jsonl":
        lock = threading.Lock()

        def on_event(ev: dict[str, Any]) -> None:
            with lock:
                sys.stdout.write(json.dumps(ev, ensure_ascii=False) + "\n")
                sys.stdout.flush()

    from .runner import run

    assert profile is not None
    students = [s.strip() for s in a.students.split(",")] if a.students else None
    try:
        outcome = run(workdir, cfg, profile, rubric, style, on_event=on_event, cancel=cancel,
                      students_filter=students)
    except KeyboardInterrupt:
        print("強制終了しました。", file=sys.stderr)
        return EXIT_CANCELLED
    if outcome.forced:
        print("強制終了しました。それまでに終わった学生の結果と summary.csv を出力しました。", file=sys.stderr)
    if outcome.status == "cancelled":
        return EXIT_CANCELLED
    if outcome.status == "error":
        return EXIT_FATAL
    return EXIT_OK


def _notice(msg: str) -> None:
    """ログ（ファイルと画面）に記録する。ログの出力先がまだなければ画面にだけ出す。"""
    logger = logging.getLogger("kakikata_review")
    if logger.handlers:
        logger.warning(msg)
    else:
        print(msg, file=sys.stderr)


def _install_cancel(cancel: CancelToken) -> None:
    """Ctrl+C と、標準入力の「cancel」行で取り消す（仕様 14.2）。"""
    def handler(signum, frame):  # noqa: ARG001
        if cancel.cancelled:
            raise KeyboardInterrupt
        _notice("取り消しを受け付けました（Ctrl+C）。処理中の呼び出しを打ち切って停止します（もう一度押すと強制終了）")
        cancel.cancel()

    try:
        signal.signal(signal.SIGINT, handler)
    except ValueError:  # メインスレッド以外
        pass

    if sys.stdin is None or sys.stdin.isatty():
        return

    def reader() -> None:
        try:
            for line in sys.stdin:
                if line.strip().lower() == "cancel":
                    _notice("取り消しを受け付けました（標準入力の cancel）")
                    cancel.cancel()
                    return
        except (OSError, ValueError):
            return

    threading.Thread(target=reader, daemon=True).start()


if __name__ == "__main__":
    sys.exit(main())
