"""文書を LLM に渡す範囲（チャンク）に分割する。仕様 7.2。

ページ境界（ページ情報がなければブロック境界）で区切り、1 チャンクの本文が max_chars を超えないようにする。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .extract import Block, Document, PageImage


@dataclass
class Chunk:
    index: int
    blocks: list[Block]
    text: str
    images: list[tuple[str, PageImage]] = field(default_factory=list)  # (位置, 画像)
    skipped_images: int = 0

    def range_label(self, doc: Document) -> str:
        a, b = self.blocks[0], self.blocks[-1]
        if doc.has_pages:
            if doc.unit:
                return f"p.{a.page} {doc.unit}{a.no} 〜 p.{b.page} {doc.unit}{b.no}"
            return f"p.{a.page}" if a.page == b.page else f"p.{a.page}〜p.{b.page}"
        return f"{doc.unit}{a.no}〜{doc.unit}{b.no}"

    def range_marker(self, doc: Document) -> str:
        """学生向けの注意事項に書く範囲（内部の目印 @1〜@40。結果ファイルを作るときに利用者向けの表記にする）。"""
        a, b = self.blocks[0], self.blocks[-1]
        if not doc.unit:
            return self.range_label(doc)
        return f"@{a.no}" if a.no == b.no else f"@{a.no}〜@{b.no}"

    def info(self, doc: Document) -> dict:
        return {"index": self.index + 1, "range": self.range_label(doc), "chars": len(self.text),
                "blocks": len(self.blocks), "images": len(self.images),
                "skipped_images": self.skipped_images}


def _split_block(b: Block, limit: int) -> list[Block]:
    if len(b.text) <= limit:
        return [b]
    parts = [b.text[i:i + limit] for i in range(0, len(b.text), limit)]
    out = [Block(b.no, b.page, p, heading=b.heading) for p in parts]
    out[0].image_count, out[0].images = b.image_count, b.images
    return out


def _build(doc: Document, index: int, blocks: list[Block], max_images: int) -> Chunk:
    images: list[tuple[str, PageImage]] = []
    skipped = 0
    for b in blocks:
        for im in b.images:
            if len(images) < max_images:
                images.append((f"@{b.no}" if doc.unit else f"p.{b.page}", im))
            else:
                skipped += 1
    return Chunk(index, blocks, doc.render(blocks), images, skipped)


def split_chunk(doc: Document, chunk: Chunk, max_images: int = 0) -> list[Chunk]:
    """チャンクを前後 2 つに分ける（応答が出力の上限に収まらないときの読み直し用）。

    分けた後のチャンクは元の index を引き継ぐ。分けられない（極端に短い）場合は元のチャンクだけを返す。
    """
    blocks = chunk.blocks
    if len(blocks) == 1:
        b = blocks[0]
        if len(b.text) < 400:
            return [chunk]
        blocks = _split_block(b, (len(b.text) + 1) // 2)
    total = sum(len(b.text) for b in blocks)
    acc, cut = 0, 1
    for i, b in enumerate(blocks[:-1], start=1):
        acc += len(b.text)
        cut = i
        if acc >= total / 2:
            break
    return [_build(doc, chunk.index, blocks[:cut], max_images), _build(doc, chunk.index, blocks[cut:], max_images)]


def _cut_points(groups: list[list[Block]], n: int) -> set[int]:
    """範囲を n 個に分ける区切り（新しい範囲が始まるグループの位置）。

    字数がほぼ均等になる位置の前後（目標の 1/4 以内）に見出しで始まるグループがあれば、そこで区切る。
    """
    sizes = [sum(len(b.text) + 8 for b in g) for g in groups]
    cum = [0]
    for s in sizes:
        cum.append(cum[-1] + s)
    target = cum[-1] / n
    cuts: set[int] = set()
    last = 0
    for k in range(1, n):
        ideal = k * target
        js = [j for j in range(last + 1, len(groups)) if abs(cum[j] - ideal) <= target / 4]
        heads = [j for j in js if groups[j][0].heading]
        pool = heads or js or list(range(last + 1, len(groups)))
        if not pool:
            break
        j = min(pool, key=lambda j: abs(cum[j] - ideal))
        cuts.add(j)
        last = j
    return cuts


def make_chunks(doc: Document, max_chars: int, max_images: int = 0) -> list[Chunk]:
    # ページ単位（ページなしならブロック単位）のグループを作る
    groups: list[list[Block]] = []
    for b in doc.blocks:
        if doc.has_pages and groups and groups[-1][0].page == b.page:
            groups[-1].append(b)
        else:
            groups.append([b])

    # 範囲の数を先に決め、字数がほぼ均等になるように区切る。区切りはなるべく見出しの前に置く
    # （前から上限まで詰めると、最後の範囲だけが極端に小さくなるため）。
    # そのうえで、上限（字数・画像の数）を超える範囲は、従来どおり前から詰めて分ける
    total = sum(len(b.text) + 8 for b in doc.blocks)
    n_target = max(1, -(-total // max_chars))
    cuts = _cut_points(groups, n_target) if n_target > 1 else set()
    min_size = 0.3 * total / n_target   # 上限で区切った直後の予定の区切りは、小さすぎる範囲を作るなら使わない

    chunks: list[Chunk] = []
    cur: list[Block] = []
    size = 0
    n_img = 0

    def flush() -> None:
        nonlocal cur, size, n_img
        if cur:
            chunks.append(_build(doc, len(chunks), cur, max_images))
        cur, size, n_img = [], 0, 0

    for gi, g in enumerate(groups):
        g_size = sum(len(b.text) + 8 for b in g)
        g_img = sum(len(b.images) for b in g)
        if g_size > max_chars:
            # 1 ページが上限を超える場合はブロック単位で詰める
            flush()
            for b in g:
                for piece in _split_block(b, max_chars - 50):
                    if cur and size + len(piece.text) + 8 > max_chars:
                        flush()
                    cur.append(piece)
                    size += len(piece.text) + 8
            flush()
            continue
        if cur and ((gi in cuts and size >= min_size) or size + g_size > max_chars
                    or (max_images and n_img + g_img > max_images and n_img)):
            flush()
        cur.extend(g)
        size += g_size
        n_img += g_img
    flush()
    return chunks
