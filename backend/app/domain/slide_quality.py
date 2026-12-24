"""单页版面质量检测：把「会不会画到框外」收敛成一份可判定的报告。

检测口径与导出侧完全同源（同一个 text_metrics、同一套 padding 与样式合并），
因此「这里报溢出」和「导出后真的溢出」是同一件事，不会出现告警与成品不一致。

四类问题各有明确的修复方向：

- out_of_canvas：几何真的越界，只能重排版面；
- text_overflow：文字装不下，先试缩字号，缩到底仍不行就拆页；
- font_below_min：已经缩到可读性下限以下，继续缩没有意义，必须拆页；
- overlap：两块内容压在一起，需要重新分配位置。

本模块只读，不改内容，也不碰数据库，方便在生成期、导出前和单测里复用。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.domain.block_style import content_rect_pt, merge_text_style, resolve_box
from app.domain.content import Block, Deck, Slide
from app.domain.geometry import CANVAS_HEIGHT_PT, CANVAS_WIDTH_PT
from app.domain.slide_geometry import PlacedBlock, resolve_slide_geometry
from app.domain.text_metrics import measure_bullets, measure_text
from app.domain.theme import Theme, get_theme
from app.domain.validation import StructureIssue

OverflowReason = Literal["out_of_canvas", "text_overflow", "font_below_min", "overlap"]
Suggestion = Literal["none", "refit_layout", "switch_layout", "shrink_font", "split"]

# 字号下限：相对主题字号的这个比例与绝对下限取大者。
# 缩到这个比例以下，投影时后排已经读不清，属于「内容超载」而不是「排版问题」。
MIN_FONT_RATIO = 0.62
ABS_MIN_FONT_PT = 9.0

# 容量比（可用高度 / 需要高度）低于此值视为严重超载：缩字号救不回来，应该拆页
SEVERE_CAPACITY_RATIO = 0.72

# 轻微超出：容量比高于此值时优先缩字号/调间距，不动布局
LIGHT_CAPACITY_RATIO = 0.9

# 重叠面积占较小元素面积的比例超过此值才判重叠，避免相邻块的亚点误差误报
OVERLAP_RATIO = 0.35

# 归一化坐标的边界容差（约 1pt），吸收求解器的浮点误差
_EDGE_EPS = 0.002

# 只有文字类块能做「文字是否装得下」的度量
_TEXT_TYPES = frozenset({"text", "bullets"})


class OverflowElement(BaseModel):
    """单个出问题的元素，定位到块与槽位。"""

    block_id: str | None = None
    slot_id: str | None = None
    block_type: str | None = None
    reason: OverflowReason
    detail: str
    needed_pt: float | None = None
    available_pt: float | None = None
    # 装下所需的最小字号比例（1.0 = 不用缩），供修复策略直接用
    required_scale: float | None = None
    # 当前生效字号（已合并主题与块覆盖），缩字时以此为准
    current_font_pt: float | None = None


class SlideQuality(BaseModel):
    """一页的检测结论。"""

    slide_index: int
    slide_id: str
    is_valid: bool
    overflow: bool
    overflow_elements: list[OverflowElement] = Field(default_factory=list)
    suggestion: Suggestion = "none"
    # 没有任何块拿到几何位置时说明布局树坏了，单独标出来
    geometry_ok: bool = True

    @property
    def worst_capacity_ratio(self) -> float:
        ratios = [
            element.required_scale
            for element in self.overflow_elements
            if element.required_scale is not None
        ]
        return min(ratios) if ratios else 1.0


def min_font_pt(size_pt: float) -> float:
    """某个字号允许缩到的最小值。"""
    return max(ABS_MIN_FONT_PT, size_pt * MIN_FONT_RATIO)


def _measure_block(
    block: Block,
    placed: PlacedBlock,
    theme: Theme,
) -> tuple[float, float, float] | None:
    """返回 (需要高度, 可用高度, 当前字号)；非文字块返回 None。"""
    if block.type not in _TEXT_TYPES:
        return None

    _x, _y, width_pt, height_pt = placed.rect.to_points()
    box = resolve_box(theme, block.style)
    avail_w, avail_h = content_rect_pt(width_pt, height_pt, padding_pt=box.padding_pt)

    if block.type == "text":
        style = merge_text_style(theme, placed.text_style or "body", block.style)
        needed = measure_text(
            block.text, style=style, width_pt=avail_w, height_pt=avail_h
        ).height_pt
    else:
        style = merge_text_style(theme, placed.text_style or "bullet", block.style)
        needed = measure_bullets(
            block.items, style=style, width_pt=avail_w, height_pt=avail_h
        ).height_pt
    return needed, avail_h, style.size_pt


def _bounds_element(block: Block, placed: PlacedBlock) -> OverflowElement | None:
    rect = placed.rect
    right = rect.x + rect.w
    bottom = rect.y + rect.h
    if (
        rect.x < -_EDGE_EPS
        or rect.y < -_EDGE_EPS
        or right > 1.0 + _EDGE_EPS
        or bottom > 1.0 + _EDGE_EPS
    ):
        return OverflowElement(
            block_id=block.id,
            slot_id=block.slot_id or block.id,
            block_type=block.type,
            reason="out_of_canvas",
            detail=(
                f"元素超出画布（右 {right * CANVAS_WIDTH_PT:.0f} pt / "
                f"下 {bottom * CANVAS_HEIGHT_PT:.0f} pt，"
                f"画布 {CANVAS_WIDTH_PT:.0f}×{CANVAS_HEIGHT_PT:.0f} pt）"
            ),
        )
    return None


def _text_elements(
    block: Block,
    placed: PlacedBlock,
    theme: Theme,
) -> list[OverflowElement]:
    measured = _measure_block(block, placed, theme)
    if measured is None:
        return []

    needed, available, size_pt = measured
    if needed <= available + 0.5:
        return []

    # 需要的缩放比例：字号线性缩放，行高按同一比例走，高度近似等比
    scale = max(0.0, available / needed) if needed > 0 else 1.0
    floor_pt = min_font_pt(size_pt)
    scaled_pt = size_pt * scale
    elements = [
        OverflowElement(
            block_id=block.id,
            slot_id=block.slot_id or block.id,
            block_type=block.type,
            reason="text_overflow",
            detail=(
                f"文字装不下：需要 {needed:.0f} pt，可用 {available:.0f} pt"
                f"（需缩到原字号的 {scale:.0%}）"
            ),
            needed_pt=needed,
            available_pt=available,
            required_scale=scale,
            current_font_pt=size_pt,
        )
    ]
    if scaled_pt < floor_pt - 0.05:
        elements.append(
            OverflowElement(
                block_id=block.id,
                slot_id=block.slot_id or block.id,
                block_type=block.type,
                reason="font_below_min",
                detail=(f"缩到可读下限（{floor_pt:.0f} pt）仍装不下，应拆分内容而不是继续缩字号"),
                needed_pt=needed,
                available_pt=available,
                required_scale=scale,
                current_font_pt=size_pt,
            )
        )
    return elements


def _overlap_elements(
    slide: Slide,
    placements: list[PlacedBlock],
) -> list[OverflowElement]:
    block_by_id = {block.id: block for block in slide.blocks}
    elements: list[OverflowElement] = []
    for index, left in enumerate(placements):
        left_block = block_by_id.get(left.block_id)
        if left_block is None:
            continue
        for right in placements[index + 1 :]:
            right_block = block_by_id.get(right.block_id)
            if right_block is None:
                continue
            area = _intersection_area(left, right)
            if area <= 0:
                continue
            smaller = min(_rect_area(left), _rect_area(right))
            if smaller <= 0 or area / smaller < OVERLAP_RATIO:
                continue
            elements.append(
                OverflowElement(
                    block_id=right_block.id,
                    slot_id=right_block.slot_id or right_block.id,
                    block_type=right_block.type,
                    reason="overlap",
                    detail=(
                        f"与块 {left_block.id} 重叠约 {area / smaller:.0%}，需要重新分配元素位置"
                    ),
                )
            )
    return elements


def _rect_area(placed: PlacedBlock) -> float:
    return max(0.0, placed.rect.w) * max(0.0, placed.rect.h)


def _intersection_area(left: PlacedBlock, right: PlacedBlock) -> float:
    width = min(left.rect.x + left.rect.w, right.rect.x + right.rect.w) - max(
        left.rect.x, right.rect.x
    )
    height = min(left.rect.y + left.rect.h, right.rect.y + right.rect.h) - max(
        left.rect.y, right.rect.y
    )
    if width <= 0 or height <= 0:
        return 0.0
    return width * height


def _suggest(elements: list[OverflowElement]) -> Suggestion:
    """按修复代价从低到高给一个方向，不在这里真的动手。"""
    reasons = {element.reason for element in elements}
    if "out_of_canvas" in reasons:
        return "refit_layout"
    if "overlap" in reasons:
        return "refit_layout"
    if "font_below_min" in reasons:
        return "split"

    ratios = [
        element.required_scale
        for element in elements
        if element.reason == "text_overflow" and element.required_scale is not None
    ]
    if not ratios:
        return "none"
    worst = min(ratios)
    if worst < SEVERE_CAPACITY_RATIO:
        # 缩到 72% 以下才装得下：已经影响观感，优先拆页
        return "split"
    if worst >= LIGHT_CAPACITY_RATIO:
        return "shrink_font"
    return "switch_layout"


def inspect_slide(
    slide: Slide,
    *,
    theme: Theme,
    slide_index: int = 1,
) -> SlideQuality:
    """检测单页版面，返回统一结构的质量报告。"""
    try:
        placements = resolve_slide_geometry(slide)
    except Exception as error:  # 布局引用缺失/求解失败都算几何不可用
        return SlideQuality(
            slide_index=slide_index,
            slide_id=slide.id,
            is_valid=False,
            overflow=False,
            overflow_elements=[
                OverflowElement(
                    reason="out_of_canvas",
                    detail=f"无法解析页面几何：{error}",
                )
            ],
            suggestion="refit_layout",
            geometry_ok=False,
        )

    elements: list[OverflowElement] = []
    for placed in placements:
        block = next((item for item in slide.blocks if item.id == placed.block_id), None)
        if block is None:
            continue
        bounds = _bounds_element(block, placed)
        if bounds is not None:
            elements.append(bounds)
        elements.extend(_text_elements(block, placed, theme))

    elements.extend(_overlap_elements(slide, placements))

    return SlideQuality(
        slide_index=slide_index,
        slide_id=slide.id,
        is_valid=not elements,
        overflow=bool(elements),
        overflow_elements=elements,
        suggestion=_suggest(elements),
    )


def inspect_deck(deck: Deck, *, theme: Theme | None = None) -> list[SlideQuality]:
    """整份检测，页码从 1 开始，便于直接展示给用户。"""
    resolved = theme
    if resolved is None:
        try:
            resolved = get_theme(deck.theme_id)
        except KeyError:
            resolved = get_theme("ivory")
    return [
        inspect_slide(slide, theme=resolved, slide_index=index)
        for index, slide in enumerate(deck.slides, start=1)
    ]


def quality_to_issues(quality: SlideQuality) -> list[StructureIssue]:
    """把检测结果转成页面级告警，复用现有 issues 通道展示。

    只有「缩字号也救不回来」才升级为 error：这类页面导出后一定被裁切，
    轻微超出仍然只是 warning，由导出侧的 autofit 兜住。
    """
    issues: list[StructureIssue] = []
    for element in quality.overflow_elements:
        blocking = element.reason in {"out_of_canvas", "font_below_min"}
        code = {
            "out_of_canvas": "overflow",
            "text_overflow": "overflow",
            "font_below_min": "overflow",
            "overlap": "layout_overlap",
        }[element.reason]
        issues.append(
            StructureIssue(
                severity="error" if blocking else "warning",
                slide_id=quality.slide_id,
                slot_id=element.slot_id,
                message=f"第 {quality.slide_index} 页：{element.detail}",
                code=code,
            )
        )
    return issues
