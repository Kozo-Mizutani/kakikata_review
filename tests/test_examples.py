"""examples/ のファイルが読み込めること、マニュアルの例とファイルが一致していること。"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from kakikata_review.config import load_config
from kakikata_review.profiles import load_profile, load_rubric, load_style_rules

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
MANUAL = ROOT / "docs" / "manual"


def test_config_example_loads():
    cfg = load_config(EXAMPLES / "kakikata_review.example.yaml")
    assert cfg.review.mode in ("notes", "simple")


@pytest.mark.parametrize("path", sorted((EXAMPLES / "profiles").glob("*.yaml")), ids=lambda p: p.name)
def test_profile_examples_load(path):
    prof = load_profile(str(path))
    assert prof.id == path.stem  # --profile <ファイル名> で指定できるように id とファイル名を揃える


@pytest.mark.parametrize("path", sorted((EXAMPLES / "style_rules").glob("*.yaml")), ids=lambda p: p.name)
def test_style_rule_examples_load(path):
    assert load_style_rules(str(path)).preferred


@pytest.mark.parametrize("path", sorted((EXAMPLES / "rubrics").glob("*.*")), ids=lambda p: p.name)
def test_rubric_examples_load(path):
    assert load_rubric(path).criteria


def _manual_examples():
    """マニュアルの「ファイル: `パス`」の直後のコードブロックと、そのファイルの組。抜粋は除く。"""
    out = []
    for md in ("profile.md", "style-rules.md", "rubric.md"):
        text = (MANUAL / md).read_text(encoding="utf-8")
        for m in re.finditer(r"ファイル: `([^`]+)`(.*?)\n```[a-z]*\n(.*?)```", text, re.S):
            if "抜粋" not in m.group(2):
                out.append(pytest.param(ROOT / m.group(1), m.group(3), id=f"{md}:{m.group(1)}"))
    return out


@pytest.mark.parametrize("path,block", _manual_examples())
def test_manual_examples_match_files(path, block):
    assert path.read_text(encoding="utf-8") == block
