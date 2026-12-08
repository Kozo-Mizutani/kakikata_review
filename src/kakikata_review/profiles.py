"""評価プロファイル（評価観点・プロンプト）とルーブリックの読み込み。"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

import yaml

BUILTIN_PROFILE_DIR = Path(__file__).parent / "profiles"
BUILTIN_STYLE_DIR = Path(__file__).parent / "style_rules"


@dataclass
class Aspect:
    id: str
    name: str
    instruction: str


@dataclass
class Profile:
    id: str
    name: str
    description: str
    system_prompt: str
    aspects: list[Aspect]
    # 参考文献照合で得た指摘を入れる観点 id（空なら参考文献チェック自体を行わない）
    reference_aspect: str = ""
    extra_instructions: str = ""
    overall_instructions: str = ""
    overall_scale: list[str] = field(default_factory=lambda: ["A", "B", "C", "D"])
    comment_chars: int = 400

    def aspect(self, key: str) -> Aspect | None:
        for a in self.aspects:
            if key in (a.id, a.name):
                return a
        return None


def _list_yaml(dirs: list[Path]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for d in reversed(dirs):  # カレントの方が組み込みを上書き
        if d.is_dir():
            for p in sorted(d.glob("*.y*ml")):
                found[p.stem] = p
    return found


def list_profiles() -> dict[str, Path]:
    return _list_yaml([Path.cwd() / "profiles", BUILTIN_PROFILE_DIR])


def list_style_rules() -> dict[str, Path]:
    return _list_yaml([Path.cwd() / "style_rules", BUILTIN_STYLE_DIR])


def _resolve(name_or_path: str, available: dict[str, Path], kind: str) -> Path:
    p = Path(name_or_path)
    if p.is_file():
        return p
    if name_or_path in available:
        return available[name_or_path]
    raise FileNotFoundError(f"{kind}が見つかりません: {name_or_path}（利用可能: {', '.join(available) or 'なし'}）")


def _yaml(p: Path) -> dict:
    try:
        with open(p, encoding="utf-8") as f:
            d = yaml.safe_load(f) or {}
    except yaml.YAMLError as e:
        raise ValueError(f"YAML を読めません: {p}: {e}") from e
    if not isinstance(d, dict):
        raise ValueError(f"YAML の形式が不正です: {p}")
    return d


def describe_yaml(p: Path) -> dict[str, str]:
    try:
        d = _yaml(p)
    except ValueError:
        d = {}
    return {"id": p.stem, "name": str(d.get("name", p.stem)),
            "description": str(d.get("description", "")), "path": str(p)}


def load_profile(name_or_path: str) -> Profile:
    p = _resolve(name_or_path, list_profiles(), "プロファイル")
    d = _yaml(p)
    aspects = [Aspect(str(a["id"]), str(a["name"]), str(a.get("instruction", "")))
               for a in d.get("aspects", [])]
    if not aspects:
        raise ValueError(f"プロファイルに aspects がありません: {p}")
    prof = Profile(
        id=str(d.get("id", p.stem)),
        name=str(d.get("name", p.stem)),
        description=str(d.get("description", "")),
        system_prompt=str(d.get("system_prompt", "")).strip(),
        aspects=aspects,
        reference_aspect=str(d.get("reference_aspect", "") or ""),
        extra_instructions=str(d.get("extra_instructions", "") or "").strip(),
        overall_instructions=str(d.get("overall_instructions", "") or "").strip(),
        overall_scale=[str(x) for x in d.get("overall_scale", ["A", "B", "C", "D"])],
        comment_chars=int(d.get("comment_chars", 400)),
    )
    if prof.reference_aspect and not prof.aspect(prof.reference_aspect):
        raise ValueError(f"reference_aspect '{prof.reference_aspect}' が aspects にありません: {p}")
    return prof


# ---------------------------------------------------------------- rubric

@dataclass
class Level:
    label: str
    description: str


@dataclass
class Criterion:
    name: str
    description: str
    levels: list[Level]


@dataclass
class Rubric:
    name: str
    criteria: list[Criterion]
    overall_scale: list[str] = field(default_factory=list)
    overall_instructions: str = ""


def load_rubric(path: str | Path) -> Rubric:
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"ルーブリックが見つかりません: {p}")
    if p.suffix.lower() == ".csv":
        return _load_rubric_csv(p)
    d = _yaml(p)
    criteria = []
    for c in d.get("criteria", []):
        levels = c.get("levels", [])
        if isinstance(levels, dict):
            lv = [Level(str(k), str(v)) for k, v in levels.items()]
        else:
            lv = [Level(str(x["label"]), str(x.get("description", ""))) for x in levels]
        criteria.append(Criterion(str(c["name"]), str(c.get("description", "")), lv))
    if not criteria:
        raise ValueError(f"ルーブリックに criteria がありません: {p}")
    return Rubric(str(d.get("name", p.stem)), criteria,
                  [str(x) for x in d.get("overall_scale", [])],
                  str(d.get("overall_instructions", "") or "").strip())


def _load_rubric_csv(p: Path) -> Rubric:
    """CSV 形式: 1 行目 = 規準,説明,<レベル1>,<レベル2>,...  2 行目以降 = 各規準。"""
    from .extract import read_text_file

    rows = [r for r in csv.reader(read_text_file(p).splitlines()) if any(c.strip() for c in r)]
    if len(rows) < 2 or len(rows[0]) < 3:
        raise ValueError(f"ルーブリック CSV の形式が不正です（規準,説明,レベル...）: {p}")
    header = [h.strip() for h in rows[0]]
    criteria = []
    for r in rows[1:]:
        r = r + [""] * (len(header) - len(r))
        levels = [Level(header[i], r[i].strip()) for i in range(2, len(header))]
        criteria.append(Criterion(r[0].strip(), r[1].strip(), levels))
    return Rubric(p.stem, criteria)


# ---------------------------------------------------------------- style rules（仕様 8.4）

@dataclass
class PreferredForm:
    use: str
    avoid: list[str]


@dataclass
class StyleRules:
    name: str
    preferred: list[PreferredForm] = field(default_factory=list)
    style: str = ""          # "である" / "です・ます" / ""
    rules: list[str] = field(default_factory=list)  # 文脈が必要な規則（LLM へ渡す）

    def prompt_text(self) -> str:
        lines = []
        if self.style:
            lines.append(f"- 文体は「{self.style}」調に統一する")
        for pf in self.preferred:
            lines.append(f"- 「{pf.use}」と表記する（避ける表記: {'、'.join(pf.avoid)}）")
        lines += [f"- {r}" for r in self.rules]
        return "\n".join(lines)


def load_style_rules(name_or_path: str) -> StyleRules:
    p = _resolve(name_or_path, list_style_rules(), "表記ルール")
    d = _yaml(p)
    pref = []
    for x in d.get("preferred", []) or []:
        avoid = x.get("avoid", [])
        if isinstance(avoid, str):
            avoid = [avoid]
        pref.append(PreferredForm(str(x["use"]), [str(a) for a in avoid if str(a)]))
    style = str(d.get("style", "") or "")
    if style and style not in ("である", "です・ます"):
        raise ValueError(f"style は「である」か「です・ます」を指定してください: {p}")
    return StyleRules(str(d.get("name", p.stem)), pref, style, [str(r) for r in d.get("rules", []) or []])
