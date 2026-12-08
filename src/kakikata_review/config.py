"""設定の読み込み（既定値 < 設定ファイル < 環境変数 < CLI）。仕様書 13 章。"""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_NAMES = ("kakikata_review.yaml", "kakikata_review.yml")

MIN_PER_HOST_DELAY = 1.0  # 説明ページ（agent-info）の記載: 1.0 秒以上の間隔
MAX_FETCH_CONCURRENCY = 8  # 違うサイトへの同時取得数の上限（設定で超えられない）
_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ConfigError(Exception):
    pass


@dataclass
class LLMConfig:
    base_url: str = ""  # コンマ区切り（または YAML のリスト）で複数のサーバを指定できる（モデル・API キーは同一）
    api_key: str = ""
    api_key_env: str = "KAKIKATA_REVIEW_API_KEY"
    model: str = ""
    context_length: int = 150_000
    max_output_tokens: int = 16_384
    tokens_per_char: float = 1.2
    prompt_reserve_tokens: int = 8_000
    temperature: float = 0.2
    timeout: float = 600.0
    max_retries: int = 3
    json_mode: bool = True
    vision: bool = False
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_body: dict[str, Any] = field(default_factory=dict)

    @property
    def base_urls(self) -> list[str]:
        """LLM サーバの一覧（base_url をコンマで区切ったもの）。"""
        raw = self.base_url
        items = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
        return [str(u).strip() for u in items if str(u).strip()]

    def resolved_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""

    @property
    def max_input_chars(self) -> int:
        """1 回の呼び出しに入れられる本文の最大文字数（仕様 7.2）。"""
        tokens = self.context_length - self.max_output_tokens - self.prompt_reserve_tokens
        return max(2_000, int(tokens / self.tokens_per_char))


@dataclass
class ReviewConfig:
    mode: str = "notes"  # notes | simple
    extensions: list[str] = field(default_factory=lambda: [".txt", ".docx", ".pdf"])
    max_review_chars: int = 0  # 0 = 自動
    finding_tokens: int = 250
    findings_per_1000_chars: float = 1.0
    full_context: bool = False
    overall_max_chars: int = 0  # 0 = 自動（入力上限）
    concurrency_per_llm: int = 1  # チャンクのレビューの、LLM サーバ 1 台あたりの同時実行数（全体ではこの値 × 台数）
    max_findings_per_call: int = 30  # 1 回の応答に書かせる指摘の数。超える分は続きとして依頼する（件数の上限ではない）
    max_continuations: int = 5       # 続きの依頼の最大回数（1 範囲あたり）
    max_split_depth: int = 2         # 応答が収まらないときに範囲を分けて読み直す深さ（2 なら最大 4 分割）
    similar_examples: int = 3        # 同様の問題の例として示す位置の数
    max_images_per_chunk: int = 8
    image_dpi: int = 110
    max_image_bytes: int = 4_000_000
    student_id_pattern: str = r"^([A-Za-z0-9]+)"
    result_dir_name: str = "result"
    work_dir_name: str = "_work"


@dataclass
class ReferenceConfig:
    enabled: bool = True
    fetch: bool = True
    crossref: bool = True
    save_sources: bool = True
    per_host_delay: float = 1.0
    max_per_host: int = 0  # 0 = 自動（agent.published_max_pages の 2 倍）
    timeout: float = 20.0
    max_download_bytes: int = 20_000_000
    max_source_chars: int = 0  # 0 = 自動
    crossref_title_threshold: float = 0.8
    max_refs: int = 300
    fetch_concurrency: int = 1   # 違うサイトへの同時取得数（同一サイトは常に 1 本ずつ・間隔 1.0 秒以上。上限 8）
    verify_concurrency_per_llm: int = 1  # 引用内容の照合の、LLM サーバ 1 台あたりの同時実行数（全体ではこの値 × 台数）
    local_refs: bool = True      # 学生フォルダの refs/ にある提供資料を使う（仕様 9.6）
    local_refs_dir: str = "refs"


@dataclass
class AgentConfig:
    """Web アクセスに用いるエージェントの識別情報（仕様 9.5）。運用者ごとに設定する。

    説明ページ（agent-info）に記載した内容と一致させること。未設定なら Web 取得は行わない。
    """
    name: str = ""                 # エージェント名。robots.txt の名称を兼ねる（例: Example-Lab-Bot）
    version: str = "1.0"
    info_url: str = ""             # 説明ページの URL
    published_max_pages: int = 15  # 説明ページに記載した「1 回の分析で取得するページ数」
    excluded_hosts: list[str] = field(default_factory=list)  # 取得しないサイト（停止依頼への対応など）

    @property
    def configured(self) -> bool:
        return bool(self.name and self.info_url)

    @property
    def user_agent(self) -> str:
        return f"Mozilla/5.0 (compatible; {self.name}/{self.version}; +{self.info_url})"

    @property
    def robots_name(self) -> str:
        return self.name

    def problems(self) -> list[str]:
        out = []
        if self.name and not _AGENT_NAME_RE.match(self.name):
            out.append(f"agent.name に使えない文字があります（英数字と . _ - のみ）: {self.name}")
        if self.info_url and not re.match(r"^https?://", self.info_url):
            out.append(f"agent.info_url は http(s):// で始まる URL を指定してください: {self.info_url}")
        if bool(self.name) != bool(self.info_url):
            out.append("agent.name と agent.info_url は両方を設定してください")
        if self.published_max_pages < 1:
            out.append("agent.published_max_pages は 1 以上を指定してください")
        return out


@dataclass
class OutputConfig:
    format: str = "md"   # 学生ごとの結果ファイルの形式: md（Markdown）/ docx（Word）/ both


@dataclass
class LoggingConfig:
    save_llm_io: bool = False
    level: str = "INFO"


@dataclass
class Config:
    llm: LLMConfig = field(default_factory=LLMConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    references: ReferenceConfig = field(default_factory=ReferenceConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    profile: str = "default"
    rubric: str = ""
    style_rules: str = ""

    # ---- 派生値（仕様 7.2）
    @property
    def review_chars(self) -> int:
        """1 回のレビューで担当させる本文の上限。"""
        if self.review.max_review_chars > 0:
            return min(self.review.max_review_chars, self.llm.max_input_chars)
        per_char = self.review.finding_tokens * self.review.findings_per_1000_chars / 1000
        # 読書メモの出力、続きの依頼の印（more）、モデルによる書きぶりの差を見込んで、出力上限の半分で見積もる
        auto = int(self.llm.max_output_tokens * 0.5 / per_char) if per_char > 0 else self.llm.max_input_chars
        return max(2_000, min(auto, self.llm.max_input_chars))

    @property
    def overall_chars(self) -> int:
        return self.review.overall_max_chars or self.llm.max_input_chars

    @property
    def max_per_host(self) -> int:
        """1 文書あたりの同一サイトの取得上限（公開値の 2 倍。説明ページには記載しない）。"""
        return self.references.max_per_host or self.agent.published_max_pages * 2

    @property
    def web_enabled(self) -> bool:
        """参考文献の Web 取得・Crossref を行うか（識別情報が未設定なら行わない）。"""
        return self.references.enabled and self.references.fetch and self.agent.configured and not self.agent.problems()

    @property
    def review_workers(self) -> int:
        """チャンクのレビューを同時に送る数の合計（1 台あたりの数 × LLM サーバの台数）。"""
        return self.review.concurrency_per_llm * max(1, len(self.llm.base_urls))

    @property
    def verify_workers(self) -> int:
        """引用内容の照合を同時に送る数の合計（1 台あたりの数 × LLM サーバの台数）。"""
        return self.references.verify_concurrency_per_llm * max(1, len(self.llm.base_urls))

    @property
    def source_chars(self) -> int:
        return self.references.max_source_chars or max(4_000, self.llm.max_input_chars // 4)

    def to_public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if d["llm"]["api_key"]:
            d["llm"]["api_key"] = "***"
        return d

    def warnings(self) -> list[str]:
        out = []
        if self.references.enabled and self.references.fetch and not self.agent.configured:
            out.append("エージェントの識別情報（agent.name / agent.info_url）が未設定のため、"
                       "参考文献の Web 取得と Crossref への問い合わせは行いません")
        return out

    def validate(self) -> list[str]:
        errors = []
        for u in self.llm.base_urls:
            if not re.match(r"^https?://", u):
                errors.append(f"llm.base_url は http(s):// で始まる URL を指定してください: {u}")
        if not self.llm.base_urls:
            errors.append("llm.base_url が設定されていません（設定ファイル / --base-url / KAKIKATA_REVIEW_BASE_URL）")
        if not self.llm.model:
            errors.append("llm.model が設定されていません（設定ファイル / --model / KAKIKATA_REVIEW_MODEL）")
        if self.output.format not in ("md", "docx", "both"):
            errors.append(f"output.format は md・docx・both のいずれかを指定してください: {self.output.format}")
        for key in ("max_findings_per_call", "similar_examples"):
            if getattr(self.review, key) < 1:
                errors.append(f"review.{key} は 1 以上を指定してください")
        for key in ("max_continuations", "max_split_depth"):
            if getattr(self.review, key) < 0:
                errors.append(f"review.{key} は 0 以上を指定してください")
        if self.review.mode not in ("notes", "simple"):
            errors.append(f"review.mode は notes か simple を指定してください: {self.review.mode}")
        if self.llm.context_length <= self.llm.max_output_tokens + self.llm.prompt_reserve_tokens:
            errors.append("llm.context_length が max_output_tokens + prompt_reserve_tokens より小さすぎます")
        if not 1 <= self.references.fetch_concurrency <= MAX_FETCH_CONCURRENCY:
            errors.append(f"references.fetch_concurrency は 1〜{MAX_FETCH_CONCURRENCY} を指定してください")
        if self.references.verify_concurrency_per_llm < 1:
            errors.append("references.verify_concurrency_per_llm は 1 以上を指定してください")
        if self.review.concurrency_per_llm < 1:
            errors.append("review.concurrency_per_llm は 1 以上を指定してください")
        if not self.references.local_refs_dir.strip() or re.search(r"[\\/]", self.references.local_refs_dir):
            errors.append("references.local_refs_dir はフォルダ名（区切り文字なし）を指定してください")
        if self.references.max_per_host < 0:
            errors.append("references.max_per_host は 0（自動）以上を指定してください")
        errors += self.agent.problems()
        return errors


def _apply(obj: Any, data: dict[str, Any], prefix: str = "") -> None:
    known = {f.name: f for f in fields(obj)}
    for key, value in (data or {}).items():
        if key not in known:
            raise ConfigError(f"不明な設定項目: {prefix}{key}")
        current = getattr(obj, key)
        if is_dataclass(current):
            if not isinstance(value, dict):
                raise ConfigError(f"設定項目 {prefix}{key} はマッピングで指定してください")
            _apply(current, value, f"{prefix}{key}.")
        else:
            setattr(obj, key, value)


def find_config_file(explicit: str | os.PathLike | None = None) -> Path | None:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise ConfigError(f"設定ファイルが見つかりません: {p}")
        return p
    for name in DEFAULT_CONFIG_NAMES:
        p = Path.cwd() / name
        if p.is_file():
            return p
    return None


def load_config(path: str | os.PathLike | None = None,
                overrides: dict[str, Any] | None = None) -> Config:
    cfg = Config()
    file = find_config_file(path)
    if file:
        try:
            with open(file, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
        except yaml.YAMLError as e:
            raise ConfigError(f"設定ファイルを読めません: {file}: {e}") from e
        _apply(cfg, data)
    for var, key in (("KAKIKATA_REVIEW_BASE_URL", "base_url"), ("KAKIKATA_REVIEW_MODEL", "model")):
        if os.environ.get(var):
            setattr(cfg.llm, key, os.environ[var])
    if overrides:
        _apply(cfg, overrides)
    cfg.review.extensions = [e.lower() if e.startswith(".") else f".{e.lower()}"
                             for e in cfg.review.extensions]
    cfg.references.per_host_delay = max(MIN_PER_HOST_DELAY, float(cfg.references.per_host_delay))
    if isinstance(cfg.llm.base_url, (list, tuple)):
        cfg.llm.base_url = ", ".join(cfg.llm.base_urls)
    return cfg
