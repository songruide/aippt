"""大纲阶段的页面负载规划：把「一页装太多」挡在调用正文模型之前。

生成期再做溢出检测，代价已经花掉了：模型写完一整页、图片也取好了，
才发现装不下只能拆页或重写。大纲阶段只有标题、目标和几条要点，
用很便宜的估算就能提前判断这一页是否超载，超了就拆成两页。

估算刻意保守：宁可偶尔多拆一页，也不要把明显装不下的页留给生成期。
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass

from app.domain.outline import OutlinePageDraft

logger = logging.getLogger(__name__)

# 内容页「要点行数」预算。已经把标题、引言、配图/图表的位置留出来，
# 所以不是画布能塞多少行，而是要点最多占多少行才不会把别的块挤出去。
_CAPACITY_LINES: dict[str, int] = {
    "concise": 6,
    "medium": 8,
    "detailed": 10,
}

# 一行能放下的中文字数：bullet 16pt、含缩进与标点，取保守值
_CHARS_PER_LINE = 42

# 少于这个要点数不拆：拆完每页只剩一两条，反而不如让模型压缩措辞
_MIN_POINTS_TO_SPLIT = 4

# 续页标题后缀，与生成期自动分页保持一致
CONTINUATION_SUFFIX = "（续）"

# 这些页型是节奏页，内容天然少，不做负载拆分
_RHYTHM_ROLES = frozenset({"cover", "toc", "section", "summary"})

_PUNCT = re.compile(r"\s+")


@dataclass(frozen=True)
class PageLoad:
    """一页的预估负载。"""

    lines: int
    capacity: int
    chars: int
    overloaded: bool
    reason: str | None = None


def estimate_page_load(
    page: OutlinePageDraft,
    *,
    content_density: str = "medium",
) -> PageLoad:
    """按要点条数与字数估算这页要占多少行。"""
    capacity = _CAPACITY_LINES.get(content_density, _CAPACITY_LINES["medium"])
    chars = sum(len(_PUNCT.sub("", point)) for point in page.key_points)
    lines = 0
    for point in page.key_points:
        text = _PUNCT.sub("", point)
        # 每条要点至少一行；超长条目按折行累加
        lines += max(1, math.ceil(len(text) / _CHARS_PER_LINE))

    if page.page_role in _RHYTHM_ROLES:
        return PageLoad(lines=lines, capacity=capacity, chars=chars, overloaded=False)

    if lines <= capacity:
        return PageLoad(lines=lines, capacity=capacity, chars=chars, overloaded=False)

    if len(page.key_points) < _MIN_POINTS_TO_SPLIT:
        # 条目少但每条都超长：拆页会把一条要点劈成两半，交给生成期压缩措辞
        return PageLoad(
            lines=lines,
            capacity=capacity,
            chars=chars,
            overloaded=False,
            reason="单条要点过长，拆页会切断语义",
        )

    return PageLoad(
        lines=lines,
        capacity=capacity,
        chars=chars,
        overloaded=True,
        reason=f"预计 {lines} 行，超过内容页容量 {capacity} 行",
    )


def plan_outline_pages(
    pages: list[OutlinePageDraft],
    *,
    content_density: str = "medium",
    max_pages: int | None = None,
) -> list[OutlinePageDraft]:
    """把超载的大纲页拆成两页，返回新的大纲页列表。

    拆分只在条目边界做：前几条留原页，后几条进续页，两页都至少保留两条。
    来源引用与布局沿用原页——它们描述的是「这页讲什么」，不是「讲多少」。
    """
    limit = max_pages if max_pages is not None else len(pages) + max(1, len(pages) // 3)
    planned: list[OutlinePageDraft] = []
    for page in pages:
        load = estimate_page_load(page, content_density=content_density)
        if not load.overloaded or len(planned) + 1 >= limit:
            planned.append(page)
            continue
        head, tail = _split_page(page)
        logger.info(
            "大纲阶段拆页：%s → %s / %s（%s）",
            page.title,
            head.title,
            tail.title,
            load.reason,
        )
        planned.extend([head, tail])
    return planned


def _split_page(page: OutlinePageDraft) -> tuple[OutlinePageDraft, OutlinePageDraft]:
    points = list(page.key_points)
    cut = _balanced_index([len(point) for point in points])
    cut = max(2, min(cut, len(points) - 2))
    head = page.model_copy(update={"key_points": points[:cut]})
    tail = page.model_copy(
        update={
            "title": _continuation_title(page.title),
            "key_points": points[cut:],
            # 配图只放第一页：续页再配一张，整份文稿的图会明显偏多
            "visual": None,
        }
    )
    return head, tail


def _balanced_index(weights: list[int]) -> int:
    total = sum(weights)
    if total <= 0:
        return len(weights) // 2
    running = 0
    best_index = len(weights) // 2
    best_gap = float("inf")
    for index, weight in enumerate(weights[:-1], start=1):
        running += weight
        gap = abs(total - 2 * running)
        if gap < best_gap:
            best_gap = gap
            best_index = index
    return best_index


def _continuation_title(title: str) -> str:
    base = title.strip()
    # 标题有长度上限，续页标题不能因为加后缀而越界
    if base.endswith(CONTINUATION_SUFFIX):
        return base
    if len(base) + len(CONTINUATION_SUFFIX) <= 100:
        return f"{base}{CONTINUATION_SUFFIX}"
    return f"{base[: 100 - len(CONTINUATION_SUFFIX)]}{CONTINUATION_SUFFIX}"
