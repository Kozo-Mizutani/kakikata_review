"""OpenAI 互換 Chat Completions API クライアント（ローカル LLM）。仕様 7.1。"""
from __future__ import annotations

import base64
import json
import logging
import random
import re
import threading
import time
from typing import Any, Callable, Protocol

import requests

from .config import LLMConfig
from .events import Cancelled, CancelToken

log = logging.getLogger(__name__)


class LLMError(Exception):
    pass


class LLMTruncated(LLMError):
    """応答が出力の上限（max_output_tokens）で打ち切られ、答えが得られなかった（temperature を上げた送り直しも含めて）。"""


TRUNCATED_HINT = ("LLM の応答が出力の上限（llm.max_output_tokens）で打ち切られました。"
                  "llm.max_output_tokens を増やすか、モデルの思考（thinking）モードを無効にしてください"
                  "（llm.extra_body で指定。方法はサーバによる）")
# 応答が出力の上限で切れて答えが得られなかった依頼は、temperature を t → t + (1 − t) × p と上げて送り直す（仕様 7.4）。
# temperature が低すぎると同じ内容の繰り返し（思考が止まらないなど）を招くモデルがあるため。1 に近づける
# （モデルの確率分布をそのまま使う方向）だけで、特定のモデルの推奨値には依存しない。設定では変えない。
TEMPERATURE_STEP = 0.3        # p
TEMPERATURE_RETRIES = 2       # 0.2 → 0.44 → 0.61


def raised_temperature(t: float, p: float = TEMPERATURE_STEP) -> float:
    """送り直しの temperature（1 との差を (1 − p) 倍に縮める）。"""
    return t + (1 - t) * p


def base_task(task: str) -> str:
    """送り直し（:t1 など）と形式の再要求（:retry）の印を除いた task。"""
    return re.sub(r"(:t\d+)?(:retry)?$", "", task)


_TRUNCATED_RE = re.compile(r"finish_reason\W{0,6}length|structured_output_failed|increase the output budget", re.I)


def is_truncation_error(text: str) -> bool:
    """サーバのエラー応答が「出力の上限で打ち切られた」ことを示しているか。"""
    return bool(_TRUNCATED_RE.search(text or ""))


class ChatModel(Protocol):
    """レビュー処理が依存するインタフェース（テストではフェイクに差し替える）。"""

    model_name: str

    def chat_json(self, messages: list[dict[str, Any]], task: str = "") -> dict[str, Any]: ...


def image_part(data: bytes, mime: str) -> dict[str, Any]:
    b64 = base64.b64encode(data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def redact_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保存用に画像データを除いたメッセージ。"""
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c = [{"type": "image_url", "image_url": {"url": f"[画像 {len(p['image_url']['url'])} 文字・保存せず]"}}
                 if p.get("type") == "image_url" else p for p in c]
        out.append({**m, "content": c})
    return out


_THINK_RE = re.compile(r"<think>.*?</think>", re.S)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def parse_json(text: str) -> dict[str, Any]:
    """LLM 応答から JSON オブジェクトを取り出す（コードフェンス・思考タグ・前後の文章に寛容）。"""
    s = _THINK_RE.sub("", text or "").strip()
    if "<think>" in s:  # 閉じタグがない（打ち切り）場合
        s = s.split("<think>")[0]
    m = _FENCE_RE.search(s)
    if m:
        s = m.group(1).strip()
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("JSON オブジェクトが見つかりません")
    body = s[start:end + 1]
    try:
        obj = json.loads(body)
    except json.JSONDecodeError:
        obj = json.loads(re.sub(r",\s*([}\]])", r"\1", body))
    if not isinstance(obj, dict):
        raise ValueError("JSON がオブジェクトではありません")
    return obj


def _strip_wrapping(text: str) -> str:
    s = _THINK_RE.sub("", text or "").strip()
    if "<think>" in s:
        s = s.split("<think>")[0]
    m = _FENCE_RE.search(s)
    if m:
        s = m.group(1).strip()
    elif s.lstrip().startswith("```"):  # 閉じのないコードフェンス（打ち切り）
        s = re.sub(r"^\s*```(?:json)?", "", s)
    return s


def salvage_json(text: str, limit: int | None = None) -> dict[str, Any] | None:
    """途中で切れた・崩れた JSON から、最後まで書かれた要素だけを残したオブジェクトを作る。

    文字列の内外を追いながら、要素が完結した位置（配列の要素の区切りの , の直前と、閉じ括弧の直後）を記録し、
    最も後ろの位置で切って、開いたままの括弧を閉じる。limit があれば、その位置より前だけを使う。
    救えなければ None。
    """
    s = _strip_wrapping(text)
    start = s.find("{")
    if start < 0:
        return None
    s = s[start:]
    end = len(s) if limit is None else max(0, min(len(s), limit - start))
    stack: list[str] = []
    cuts: list[tuple[int, str]] = []   # (切る位置, 閉じるための括弧)
    in_str = esc = False
    for i in range(end):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack:
                break
            stack.pop()
            if not stack:
                cuts.append((i + 1, ""))
                break
            cuts.append((i + 1, "".join(reversed(stack))))
        elif ch == "," and stack and stack[-1] == "]":  # 配列の要素の区切り（途中まで書かれた要素は捨てる）
            cuts.append((i, "".join(reversed(stack))))
    for pos, closers in reversed(cuts[-200:]):
        candidate = re.sub(r",\s*$", "", s[:pos].rstrip()) + closers
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


Recorder = Callable[[str, list[dict[str, Any]], str, dict[str, Any]], None]


class LLMClient:
    """OpenAI 互換 API のクライアント。

    base_url に複数のサーバ（同じモデル・同じ API キー）を指定した場合は、処理中の件数が最も少ない
    サーバに送る。接続エラー・一時エラーのときは、まだ試していない別のサーバで再試行する。
    """

    def __init__(self, cfg: LLMConfig, cancel: CancelToken | None = None,
                 recorder: Recorder | None = None):
        if not cfg.base_urls or not cfg.model:
            raise LLMError("LLM の base_url と model を設定してください")
        self.cfg = cfg
        self.model_name = cfg.model
        self.servers = [u.rstrip("/") for u in cfg.base_urls]
        self.cancel = cancel or CancelToken()
        self.recorder = recorder
        self._json_mode = cfg.json_mode
        self._lock = threading.Lock()
        self._local = threading.local()   # 直前の呼び出しの finish_reason（スレッドごと）
        self._inflight = {s: 0 for s in self.servers}
        self._next = 0
        self.usage = {"calls": 0, "failed": 0, "prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0}
        self.records: list[tuple[str, int, int]] = []   # (task, 送った文字数, 入力トークン数)。切り捨ての検出用
        self.thinking_exhausted: list[str] = []          # 思考だけで出力の上限に達し、答えが書かれなかった呼び出しの task
        # temperature を上げて送り直した依頼: (task, 送り直しの回数, 最後の temperature, 答えが得られたか)
        self.temperature_retries: list[tuple[str, int, float, bool]] = []

    def suspect_truncations(self, since: int = 0) -> list[str]:
        """入力が黙って切り捨てられた可能性のある呼び出し（仕様 7.1）。

        サーバによっては、入力がサーバ側のコンテキストより長いとエラーにせず前の方を捨てる（Ollama の既定など）。
        文字数あたりの入力トークン数は同じ文書・同じ言語ではほぼ一定なので、ほかの呼び出しの半分未満なら疑う。
        言語やモデルの分割の仕方に依存しないよう、同じ実行の中の比較だけで判断する。
        """
        with self._lock:
            recs = list(self.records)
        ratios = sorted(t / c for _, c, t in recs if c >= 200 and t > 0)
        if len(ratios) < 3:
            return []
        ref = ratios[len(ratios) * 3 // 4]
        out = []
        for task, chars, tokens in recs[since:]:
            if chars >= 2000 and tokens > 0 and tokens / chars < 0.5 * ref:
                out.append(f"{task}（{chars} 字に対して入力 {tokens} トークン。ほかの依頼の半分未満）")
        return out

    def check_context(self, chars: int) -> str:
        """設定したコンテキストに近い長さの依頼が切り捨てられずに届くかを確かめる（--validate --check-context）。

        先頭に合言葉を書き、長い埋め草の後で合言葉を尋ねる。前の方が捨てられていれば答えられない。
        """
        word = "".join(random.choice("アイウエオカキクケコサシスセソ") for _ in range(6))
        filler = "これはコンテキストの長さを確かめるための埋め草の文です。"
        n = max(0, (chars - 200) // len(filler))
        text = f"合言葉は「{word}」です。覚えておいてください。\n" + filler * n + \
               "\n最初に示した合言葉を、かぎ括弧なしでそのまま答えてください。"
        body = {"model": self.cfg.model, "messages": [{"role": "user", "content": text}],
                "max_tokens": min(4096, self.cfg.max_output_tokens), **self.cfg.extra_body}
        notes = []
        for server in self.servers:
            start = time.monotonic()
            try:
                r = requests.post(server + "/chat/completions", headers=self._headers(), json=body, timeout=self.cfg.timeout)
            except requests.RequestException as e:
                raise LLMError(f"{server}: 接続できません: {e}") from e
            if r.status_code != 200:
                raise LLMError(f"{server}: {len(text)} 字の依頼にエラーが返りました（HTTP {r.status_code}: {r.text[:300]}）。"
                               "サーバのコンテキスト長を確かめてください")
            try:
                data = r.json()
                answer = data["choices"][0]["message"].get("content") or ""
            except (ValueError, KeyError, IndexError, TypeError) as e:
                raise LLMError(f"{server}: 応答の形式が不正です: {r.text[:300]}") from e
            tokens = (data.get("usage") or {}).get("prompt_tokens", "?")
            if word not in answer:
                raise LLMError(f"{server}: {len(text)} 字（入力 {tokens} トークン）の依頼の先頭が届いていない可能性があります"
                               "（合言葉を答えられませんでした）。サーバのコンテキスト長が llm.context_length より小さくないか"
                               "確かめてください（Ollama ではコンテキストを指定したモデルを作るなど）")
            notes.append(f"{server}: {len(text)} 字（入力 {tokens} トークン）が届くことを確認（{time.monotonic() - start:.0f} 秒）")
        return "、".join(notes)

    def _acquire(self, avoid: set[str]) -> str:
        """処理中の件数が最も少ないサーバを選ぶ（同数なら順番に）。avoid は今回すでに失敗したサーバ。"""
        with self._lock:
            pool = [s for s in self.servers if s not in avoid] or self.servers
            n = len(self.servers)
            order = sorted(pool, key=lambda s: (self._inflight[s], (self.servers.index(s) - self._next) % n))
            server = order[0]
            self._inflight[server] += 1
            self._next = (self.servers.index(server) + 1) % n
            return server

    def _release(self, server: str) -> None:
        with self._lock:
            self._inflight[server] -= 1

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json", **self.cfg.extra_headers}
        key = self.cfg.resolved_api_key()
        if key:
            h["Authorization"] = f"Bearer {key}"
        return h

    def chat(self, messages: list[dict[str, Any]], json_mode: bool = False, task: str = "",
             temperature: float | None = None) -> str:
        self.cancel.check()
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": self.cfg.temperature if temperature is None else round(temperature, 4),
            "max_tokens": self.cfg.max_output_tokens,
            **self.cfg.extra_body,
        }
        use_json = json_mode and self._json_mode
        if use_json:
            body["response_format"] = {"type": "json_object"}

        last_err: Exception | None = None
        attempt = 0
        failed: set[str] = set()
        while attempt <= self.cfg.max_retries:
            server = self._acquire(failed)
            where = f"{task} @ {server}" if len(self.servers) > 1 else task
            t0 = time.monotonic()
            try:
                r = self._post(server, body)
            except Cancelled:
                self._release(server)
                raise
            except requests.RequestException as e:
                last_err = e
                self._count_failure()
                log.warning("LLM 接続エラー (%s, 試行 %d): %s", where, attempt + 1, e)
            else:
                if r.status_code == 200:
                    try:
                        return self._content(r, where, task, messages, time.monotonic() - t0)
                    finally:
                        self._release(server)
                if r.status_code != 200:
                    self._count_failure()
                    if self.recorder:
                        self.recorder(task, messages, r.text, {"status": r.status_code, "error": True,
                                                               "elapsed": round(time.monotonic() - t0, 2)})
                if is_truncation_error(r.text):
                    self._release(server)
                    log.warning("LLM 応答が出力の上限で打ち切られました (%s, %.0f 秒): HTTP %d",
                                where, time.monotonic() - t0, r.status_code)
                    raise LLMTruncated(f"{TRUNCATED_HINT}（{task}、HTTP {r.status_code}: {r.text[:300]}）")
                if r.status_code in (400, 422) and use_json:
                    self._release(server)
                    log.info("サーバが response_format に対応していないため JSON モードを無効化します")
                    self._json_mode = use_json = False
                    body.pop("response_format", None)
                    continue  # 試行回数に数えない
                if r.status_code in (408, 409, 429) or r.status_code >= 500:
                    last_err = LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
                    log.warning("LLM 一時エラー (%s, 試行 %d): HTTP %d", where, attempt + 1, r.status_code)
                else:
                    self._release(server)
                    raise LLMError(f"LLM API エラー HTTP {r.status_code} ({server}): {r.text[:500]}")
            self._release(server)
            failed.add(server)
            attempt += 1
            if attempt <= self.cfg.max_retries:
                if len(failed) >= len(self.servers):  # すべてのサーバで失敗したら待ってからやり直す
                    failed.clear()
                    self.cancel.sleep(min(60, 2 ** attempt * 2))
        raise LLMError(f"LLM 呼び出しに失敗しました ({task}): {last_err}")

    def _count_failure(self) -> None:
        with self._lock:
            self.usage["failed"] += 1

    def _post(self, server: str, body: dict[str, Any]) -> requests.Response:
        """API を呼ぶ。取り消しが要求されたら、応答を待たずに接続を切って Cancelled を送出する。"""
        session = requests.Session()
        box: dict[str, Any] = {}
        done = threading.Event()

        def worker() -> None:
            try:
                box["r"] = session.post(server + "/chat/completions", headers=self._headers(), json=body,
                                        timeout=self.cfg.timeout)
            except BaseException as e:  # noqa: BLE001
                box["e"] = e
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True, name="llm-request").start()
        try:
            while not done.wait(0.2):
                if self.cancel.cancelled:
                    log.warning("取り消しのため、処理中の LLM 呼び出しを打ち切りました")
                    raise Cancelled()
        finally:
            if not done.is_set():
                session.close()
        session.close()
        if "e" in box:
            raise box["e"]
        return box["r"]

    def _content(self, r: requests.Response, where: str, task: str, messages: list[dict[str, Any]],
                 elapsed: float) -> str:
        try:
            data = r.json()
            choice = data["choices"][0]
            content = choice["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError(f"LLM 応答の形式が不正です: {r.text[:300]}") from e
        usage = data.get("usage") or {}
        sent = sum(len(m["content"]) if isinstance(m.get("content"), str) else
                   sum(len(p.get("text", "")) for p in m.get("content") or [] if isinstance(p, dict))
                   for m in messages)
        with self._lock:
            if usage.get("prompt_tokens"):
                self.records.append((task, sent, int(usage["prompt_tokens"])))
            self.usage["calls"] += 1
            self.usage["prompt_tokens"] += usage.get("prompt_tokens", 0) or 0
            self.usage["completion_tokens"] += usage.get("completion_tokens", 0) or 0
            self.usage["seconds"] += elapsed
        log.info("LLM 呼び出し %s: %.1f 秒, 入力 %s / 出力 %s トークン", where, elapsed,
                 usage.get("prompt_tokens", "?"), usage.get("completion_tokens", "?"))
        self._local.finish = choice.get("finish_reason")
        if choice.get("finish_reason") == "length":
            log.warning("LLM 応答が max_output_tokens で打ち切られました (%s)", task)
            if not content.strip():
                with self._lock:
                    self.thinking_exhausted.append(task)
        if self.recorder:
            self.recorder(task, messages, content, {"elapsed": round(elapsed, 2), "usage": usage,
                                                    "finish_reason": choice.get("finish_reason")})
        return content

    def chat_json(self, messages: list[dict[str, Any]], task: str = "") -> dict[str, Any]:
        """JSON の応答を辞書で返す。

        応答が出力の上限で打ち切られた場合は、最後まで書かれた要素だけを救って `_partial: True` を付けて返す。
        何も救えなければ（思考だけで上限に達したなど）、temperature を上げて最大 TEMPERATURE_RETRIES 回送り直し、
        それでも駄目なら LLMTruncated。形式の誤りは 1 回だけ再要求する。
        """
        t = self.cfg.temperature
        for k in range(TEMPERATURE_RETRIES + 1):
            try:
                out = self._chat_json_once(messages, task if k == 0 else f"{task}:t{k}", t)
            except LLMTruncated:
                if k == TEMPERATURE_RETRIES:
                    with self._lock:
                        self.temperature_retries.append((task, k, t, False))
                    log.warning("temperature を上げて送り直しても、応答が出力の上限に収まりませんでした (%s)", task)
                    raise
                nt = raised_temperature(t)
                log.warning("応答が出力の上限で切れて答えが得られなかったため、temperature を %.2f から %.2f に上げて"
                            "送り直します (%s、%d 回目)", t, nt, task, k + 1)
                t = nt
                continue
            if k:
                with self._lock:
                    self.temperature_retries.append((task, k, t, True))
                log.info("temperature %.2f で送り直して答えが得られました (%s)", t, task)
            return out
        raise AssertionError("unreachable")

    def _chat_json_once(self, messages: list[dict[str, Any]], task: str, temperature: float) -> dict[str, Any]:
        self._local.finish = None
        text = self.chat(messages, json_mode=True, task=task, temperature=temperature)
        truncated = self._local.finish == "length"
        try:
            obj = parse_json(text)
            if truncated:
                obj["_partial"] = True
            return obj
        except ValueError as e:
            if truncated:
                return self._salvage_or_raise(text, task, e)
            log.info("JSON 解析に失敗したため再要求します (%s): %s", task, e)
        retry = messages + [
            {"role": "assistant", "content": text[:4000]},
            {"role": "user", "content": "直前の出力は有効な JSON ではありませんでした。指定した形式の JSON オブジェクトのみを出力し直してください。"},
        ]
        self._local.finish = None
        text = self.chat(retry, json_mode=True, task=task + ":retry", temperature=temperature)
        try:
            return parse_json(text)
        except ValueError as e:
            return self._salvage_or_raise(text, task, e, truncated=self._local.finish == "length")

    def _salvage_or_raise(self, text: str, task: str, err: Exception, truncated: bool = True) -> dict[str, Any]:
        obj = salvage_json(text)  # 途中で形が崩れた場合も、崩れる前までを救う
        if obj:
            obj["_partial"] = True
            log.warning("LLM 応答の JSON が%sため、最後まで書かれた部分だけを使います (%s)",
                        "出力の上限で途中で切れた" if truncated else "途中で崩れていた", task)
            return obj
        if truncated:
            raise LLMTruncated(f"{TRUNCATED_HINT}（{task}）") from err
        raise LLMError(f"LLM 応答を JSON として解析できません ({task}): {text[:300]}") from err

    def check_connection(self) -> str:
        """接続確認（--validate 用）。すべてのサーバを確認し、成功時は説明文を返す。1 台でも失敗したら LLMError。"""
        notes, errors = [], []
        for server in self.servers:
            try:
                notes.append(self._check_server(server))
            except LLMError as e:
                errors.append(f"{server}: {e}")
        if errors:
            raise LLMError("接続できないサーバがあります: " + " / ".join(errors))
        if len(self.servers) == 1:
            return notes[0]
        return f"接続成功（{len(self.servers)} 台）" + "".join(f"\n  {s}: {n}" for s, n in zip(self.servers, notes))

    def _check_server(self, server: str) -> str:
        """モデルの一覧（取れれば）を確かめたうえで、短い依頼を必ず 1 回送る。

        一覧だけでは、モデルが実際に応答できるか（名前の誤り、メモリ不足で読み込めないなど）が分からないため。
        サーバがモデルを必要に応じて読み込む方式（Ollama など）では、この依頼でモデルが読み込まれる。
        """
        missing = ""
        try:
            r = requests.get(server + "/models", headers=self._headers(), timeout=15)
            if r.status_code == 200:
                ids = [m.get("id") for m in (r.json().get("data") or []) if isinstance(m, dict)]
                if ids and self.cfg.model not in ids:
                    missing = f"モデル {self.cfg.model} は一覧にありません: {', '.join(map(str, ids[:10]))}"
        except (requests.RequestException, ValueError):
            pass
        body = {"model": self.cfg.model, "messages": [{"role": "user", "content": "OK とだけ返答してください。"}],
                "max_tokens": 16, **self.cfg.extra_body}
        start = time.monotonic()
        try:
            r = requests.post(server + "/chat/completions", headers=self._headers(), json=body, timeout=self.cfg.timeout)
        except requests.RequestException as e:
            raise LLMError(f"接続できません: {e}") from e
        if r.status_code != 200:
            raise LLMError(f"モデル {self.cfg.model} が応答しません（HTTP {r.status_code}: {r.text[:300]}）"
                           + (f"。{missing}" if missing else ""))
        elapsed = time.monotonic() - start
        return f"接続成功（モデルの応答 {elapsed:.1f} 秒" + (f"。ただし{missing}" if missing else "") + "）"
