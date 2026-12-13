"""第3段階：文書全体の整合性の確認と原文による裏付け（仕様 7.3）。"""
from __future__ import annotations

import logging
import re
import unicodedata
from collections import defaultdict
from typing import Any, Callable

from . import prompts
from .events import Cancelled
from .extract import Document, Loc
from .llm import ChatModel
from .notes import LocFmt, detect_style_violations, detect_variants, fit_notes, loc_text, to_locs
from .profiles import Profile, StyleRules

log = logging.getLogger(__name__)

MAX_CANDIDATES = 80
MAX_VARIANT_GROUPS = 30


def excerpt_for(doc: Document, loc: Loc, needles: list[str], max_chars: int = 700) -> str:
    """位置（と探す語）から原文の該当箇所を取り出す。"""
    page, para = loc
    if para is not None and doc.unit:
        return doc.excerpt(page, para, radius=1, max_chars=max_chars)
    if page is None:
        return ""
    idx = [i for i, b in enumerate(doc.blocks) if b.page == page]
    if needles:
        hit = [i for i in idx if any(n and n in doc.blocks[i].text for n in needles)]
        if hit:
            idx = sorted({j for i in hit[:3] for j in (i - 1, i, i + 1) if j in idx})
    text = doc.render([doc.blocks[i] for i in idx])
    if needles and len(text) > max_chars:
        pos = min((text.find(n) for n in needles if n and n in text), default=0)
        start = max(0, pos - max_chars // 3)
        return ("……" if start else "") + text[start:start + max_chars] + "……"
    return text if len(text) <= max_chars else text[:max_chars] + "……"


def _norm_subject(s: str) -> str:
    return re.sub(r"[\s（）()「」、。の]", "", unicodedata.normalize("NFKC", s or "").lower())


def deterministic_candidates(doc: Document, notes: dict[str, list], style: StyleRules | None,
                             fmt: LocFmt = loc_text) -> list[dict[str, Any]]:
    """機械的な検出と読書メモの規則による候補。位置は内部の形（Loc）、説明の文の中の位置は fmt で書く。"""
    cands: list[dict[str, Any]] = []
    # 表記ゆれ（機械的検出）
    groups = sorted(detect_variants(doc), key=lambda g: -sum(len(f["locs"]) for f in g["forms"]))
    for g in groups[:MAX_VARIANT_GROUPS]:
        desc = "と".join(f"「{f['form']}」（{len(f['locs'])}箇所）" for f in g["forms"]) + "の表記が混在している"
        locs = [l for f in g["forms"] for l in f["locs"][:2]]
        cands.append({"type": "表記ゆれ", "description": desc, "locs": locs,
                      "needles": [f["form"] for f in g["forms"]], "origin": "機械的検出"})
    # 表記ルール違反
    for v in detect_style_violations(doc, style):
        cands.append({**v, "needles": [v.get("avoid", "")] if v.get("avoid") else [], "origin": "表記ルール"})
    # 読書メモの用語で表記が複数あるもの
    for t in notes.get("terms", []):
        forms = t.get("forms", [])
        if len(forms) > 1:
            desc = f"用語「{t['term']}」が " + "、".join(f"「{f['form']}」" for f in forms) + " の複数の表記で書かれている"
            cands.append({"type": "表記ゆれ", "description": desc,
                          "locs": [l for f in forms for l in f.get("locs", [])[:2]],
                          "needles": [f["form"] for f in forms], "origin": "読書メモ"})
    # 図表番号
    nums: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    for f in notes.get("figures", []):
        m = re.match(r"\s*(図|表|Fig(?:ure)?\.?|Table)\s*([0-9０-９]+)", str(f.get("label", "")), re.I)
        if m:
            nums[m.group(1).lower()].append((int(unicodedata.normalize("NFKC", m.group(2))), f))
        if not f.get("loc") and f.get("referenced_at"):
            cands.append({"type": "図表番号", "description": f"{f['label']} は本文で参照されているが、図表そのものが見当たらない",
                          "locs": to_locs(f.get("referenced_at"))[:3], "needles": [str(f["label"])], "origin": "読書メモ"})
    for kind, items in nums.items():
        ns = sorted(n for n, _ in items)
        dup = sorted({n for n in ns if ns.count(n) > 1})
        missing = [n for n in range(1, max(ns) + 1) if n not in ns] if ns else []
        if dup or missing:
            label = items[0][1]["label"][:len(kind)] if items else kind
            desc = f"{label}の番号に" + ("重複（" + "、".join(map(str, dup)) + "）" if dup else "") + \
                   ("欠番（" + "、".join(map(str, missing[:10])) + "）" if missing else "") + "がある"
            cands.append({"type": "図表番号", "description": desc,
                          "locs": to_locs([f.get("loc") for _, f in items if f.get("loc")])[:4],
                          "needles": [label], "origin": "読書メモ"})
    # 略語
    for a in notes.get("abbreviations", []):
        if a.get("used_before_definition"):
            d = fmt(a["defined_at"]) if a.get("defined_at") else "なし"
            cands.append({"type": "略語・用語", "description": f"略語「{a['abbr']}」が定義（{d}）より前に使われている",
                          "locs": to_locs(a["used_before_definition"])[:3] + to_locs(a.get("defined_at")),
                          "needles": [str(a["abbr"])], "origin": "読書メモ"})
    # 数値の矛盾
    facts: dict[str, list[dict]] = defaultdict(list)
    for f in notes.get("facts", []):
        facts[_norm_subject(str(f.get("subject", "")))].append(f)
    for key, fs in facts.items():
        values = {re.sub(r"\s", "", str(f.get("value", ""))) for f in fs}
        if key and len(values) > 1:
            desc = f"「{fs[0].get('subject')}」の値が " + "、".join(
                f"{f.get('value')}（{fmt(f['loc']) if f.get('loc') else '位置不明'}）" for f in fs[:5]) + " と異なる"
            cands.append({"type": "数値の矛盾", "description": desc,
                          "locs": to_locs([f.get("loc") for f in fs[:4]]),
                          "needles": [str(f.get("value", "")) for f in fs[:4]], "origin": "読書メモ"})
    return cands


def check_consistency(llm: ChatModel, profile: Profile, doc: Document, notes: dict[str, list],
                      cross_issues: list[dict[str, Any]], style: StyleRules | None, budget: int,
                      progress: Callable[[int, int], None] | None = None,
                      fmt: LocFmt = loc_text) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """候補を集めて原文で確認し、(確定した指摘の生データ, 候補と判定の記録) を返す。

    候補の位置は内部の形（Loc）で持つ。LLM への依頼文に書く位置は fmt で作る。
    """
    cands = deterministic_candidates(doc, notes, style, fmt)
    for c in cross_issues:
        if isinstance(c, dict) and c.get("description"):
            cands.append({"type": str(c.get("type", "その他")), "description": str(c["description"]),
                          "locs": to_locs(c.get("locs")), "needles": [], "origin": "精読"})
    if any(notes.values()):
        try:
            res = llm.chat_json(prompts.global_check_messages(profile, doc, fit_notes(notes, budget, fmt), style),
                                task="consistency:global")
            for c in res.get("candidates") or []:
                if isinstance(c, dict) and c.get("description"):
                    cands.append({"type": str(c.get("type", "その他")), "description": str(c["description"]),
                                  "locs": to_locs(c.get("locs")), "needles": [], "origin": "読書メモの突き合わせ"})
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001  一部の失敗で全体を止めない
            log.warning("全体の整合性の候補抽出に失敗しました: %s", e)

    # 同じ内容の候補をまとめる
    seen: set[str] = set()
    uniq = []
    for c in cands:
        k = re.sub(r"\W", "", c["description"])[:60]
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    if len(uniq) > MAX_CANDIDATES:
        log.info("整合性の候補が多いため %d 件に絞ります（%d 件中）", MAX_CANDIDATES, len(uniq))
        uniq = uniq[:MAX_CANDIDATES]

    for c in uniq:
        c["locs"] = list(dict.fromkeys(c["locs"]))  # 同じ位置の重複を除く
        c["excerpts"] = []
        for loc in c["locs"][:4]:
            t = excerpt_for(doc, loc, c.get("needles", []))
            if t:
                c["excerpts"].append({"loc": loc, "label": fmt(loc), "text": t})

    # 原文による裏付け（バッチ）
    confirmed: list[dict[str, Any]] = []
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    size = 0
    for c in uniq:
        csize = len(c["description"]) + sum(len(e["text"]) for e in c["excerpts"]) + 100
        if cur and (size + csize > budget or len(cur) >= 15):
            batches.append(cur)
            cur, size = [], 0
        cur.append(c)
        size += csize
    if cur:
        batches.append(cur)
    for bi, batch in enumerate(batches):
        if progress:
            progress(bi + 1, len(batches))
        try:
            res = llm.chat_json(prompts.verify_messages(profile, doc, batch, style), task=f"consistency:verify{bi + 1}")
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("整合性の裏付けに失敗しました（%d/%d）: %s", bi + 1, len(batches), e)
            for c in batch:
                c["result"] = {"confirmed": None, "error": str(e)}
            continue
        by_index = {r.get("index"): r for r in res.get("results") or [] if isinstance(r, dict)}
        for i, c in enumerate(batch):
            r = by_index.get(i) or {}
            c["result"] = r
            if r.get("confirmed") is True:
                confirmed.append(r)
    record = [{k: v for k, v in c.items() if k != "needles"} for c in uniq]
    return confirmed, record
