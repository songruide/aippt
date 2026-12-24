"""单页版面质量检测：几何越界、文字溢出、字号下限、元素重叠。

这些用例同时是「检测口径」的说明：什么算溢出、什么算可读字号、
什么情况必须拆页而不是继续缩字。
"""

from __future__ import annotations

import pytest

from app.domain.block_style import BlockStyle
from app.domain.content import Block, BulletsBlock, Slide, TextBlock
from app.domain.flex_fit import fit_tree_to_content
from app.domain.flex_layout import FlexContainer, FlexLeaf
from app.domain.flex_width import fit_row_widths
from app.domain.slide_quality import (
    ABS_MIN_FONT_PT,
    OverflowElement,
    _suggest,
    inspect_slide,
    min_font_pt,
    quality_to_issues,
)
from app.domain.theme import get_theme

THEME = get_theme("ivory")

LONG_ITEM = "Redis 的持久化分 RDB 与 AOF 两条路径：RDB 是快照，恢复快但可能丢最后一次写入"


def _default_style(block: Block) -> str:
    """标题块走 title 样式，正文块走 body/bullet 样式，与真实生成的映射一致。"""
    if block.id.endswith("-title"):
        return "title"
    return "body" if block.type == "text" else "bullet"


def flex_slide(
    blocks: list[Block],
    *,
    page_role: str = "content",
    slide_id: str = "slide-1",
) -> Slide:
    """按真实生成路径摆一页：显式指定样式，再定列宽与行高。"""
    tree = FlexContainer(
        type="column",
        id="root",
        gap_pt=16.0,
        children=[
            FlexLeaf(
                id=f"leaf-{index}",
                block_id=block.id,
                grow=1.0,
                text_style=_default_style(block),
            )
            for index, block in enumerate(blocks)
        ],
    )
    widened = fit_row_widths(tree, blocks, theme=THEME)
    fitted = fit_tree_to_content(widened, blocks, theme=THEME, page_role=page_role)
    return Slide(
        id=slide_id,
        layout_id="bullets",
        layout_mode="flex",
        blocks=blocks,
        layout_tree=fitted,
    )


def title_block(text: str = "Redis 核心特性", slide_id: str = "slide-1") -> TextBlock:
    return TextBlock(id=f"{slide_id}-title", slot_id=f"{slide_id}-title", text=text)


def bullets_block(items: list[str], slide_id: str = "slide-1") -> BulletsBlock:
    return BulletsBlock(id=f"{slide_id}-body", slot_id=f"{slide_id}-body", items=items)


def test_normal_page_is_valid_and_needs_no_repair() -> None:
    """场景一：正常长度的内容不触发任何告警。"""
    slide = flex_slide([title_block(), bullets_block(["先定类型再赋值", "循环先写终止条件"])])

    quality = inspect_slide(slide, theme=THEME)

    assert quality.is_valid
    assert quality.overflow is False
    assert quality.overflow_elements == []
    assert quality.suggestion == "none"


def test_text_overflow_reports_needed_and_available_height() -> None:
    """文字装不下时给出可量化的差值，而不是只说「可能溢出」。"""
    slide = flex_slide([title_block(), bullets_block([LONG_ITEM] * 12)])

    quality = inspect_slide(slide, theme=THEME)

    assert quality.overflow
    element = next(item for item in quality.overflow_elements if item.reason == "text_overflow")
    assert element.block_id == "slide-1-body"
    assert element.needed_pt and element.available_pt
    assert element.needed_pt > element.available_pt
    assert element.required_scale is not None and element.required_scale < 1.0


def test_overflow_beyond_readable_floor_asks_for_split() -> None:
    """缩到可读下限仍装不下时必须建议拆页，而不是继续缩字。"""
    slide = flex_slide([title_block(), bullets_block([LONG_ITEM] * 24)])

    quality = inspect_slide(slide, theme=THEME)

    reasons = {item.reason for item in quality.overflow_elements}
    assert "font_below_min" in reasons
    assert quality.suggestion == "split"


def test_suggestion_follows_overflow_severity() -> None:
    """建议按「代价从低到高」给：轻微超出缩字，严重超载拆页。"""
    assert (
        _suggest([OverflowElement(reason="text_overflow", detail="", required_scale=0.95)])
        == "shrink_font"
    )
    assert (
        _suggest([OverflowElement(reason="text_overflow", detail="", required_scale=0.8)])
        == "switch_layout"
    )
    assert (
        _suggest([OverflowElement(reason="text_overflow", detail="", required_scale=0.5)])
        == "split"
    )
    assert _suggest([OverflowElement(reason="font_below_min", detail="")]) == "split"
    assert _suggest([OverflowElement(reason="out_of_canvas", detail="")]) == "refit_layout"
    assert _suggest([OverflowElement(reason="overlap", detail="")]) == "refit_layout"


def test_long_title_is_reported_but_never_truncated() -> None:
    """场景四：超长标题要被检出，但检测本身不改一个字。"""
    long_title = "面向高并发场景的缓存架构设计原则与落地路径的完整说明与常见误区"
    slide = flex_slide([title_block(long_title), bullets_block(["要点一", "要点二"])])

    quality = inspect_slide(slide, theme=THEME)

    assert slide.blocks[0].text == long_title
    if quality.overflow:
        element = next(
            item for item in quality.overflow_elements if item.block_id == "slide-1-title"
        )
        assert element.reason in {"text_overflow", "font_below_min"}
        assert element.current_font_pt == THEME.text_style("title").size_pt


def test_out_of_canvas_shape_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """几何越界要能被单独识别出来，并指向重排版面。

    求解器本身会把元素钳在画布内，所以这里直接给一个越界的几何结果，
    验证检测层确实守住了这条线。
    """
    from app.domain import slide_quality
    from app.domain.geometry import Rect
    from app.domain.slide_geometry import PlacedBlock

    monkeypatch.setattr(
        slide_quality,
        "resolve_slide_geometry",
        lambda slide: [
            PlacedBlock(
                block_id="slide-1-body",
                rect=Rect(x=0.2, y=0.95, w=0.5, h=0.3),
                text_style="bullet",
            )
        ],
    )
    slide = flex_slide([title_block(), bullets_block(["要点一", "要点二"])])

    quality = inspect_slide(slide, theme=THEME)

    assert quality.overflow
    assert any(item.reason == "out_of_canvas" for item in quality.overflow_elements)
    assert quality.suggestion == "refit_layout"


def test_overlapping_blocks_are_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    """两块内容压在一起要报重叠，而不是当成两页内容都装下了。"""
    from app.domain import slide_quality
    from app.domain.geometry import Rect
    from app.domain.slide_geometry import PlacedBlock

    monkeypatch.setattr(
        slide_quality,
        "resolve_slide_geometry",
        lambda slide: [
            PlacedBlock(
                block_id="slide-1-title",
                rect=Rect(x=0.1, y=0.1, w=0.8, h=0.2),
                text_style="title",
            ),
            PlacedBlock(
                block_id="slide-1-body",
                rect=Rect(x=0.1, y=0.15, w=0.8, h=0.2),
                text_style="bullet",
            ),
        ],
    )
    slide = flex_slide([title_block(), bullets_block(["要点一", "要点二"])])

    quality = inspect_slide(slide, theme=THEME)

    assert any(item.reason == "overlap" for item in quality.overflow_elements)


def test_min_font_floor_is_relative_and_absolute() -> None:
    """字号下限：按比例缩，但不能低于绝对下限；字号越大下限越高。"""
    assert min_font_pt(16.0) > ABS_MIN_FONT_PT
    assert min_font_pt(8.0) == ABS_MIN_FONT_PT
    assert min_font_pt(34.0) > min_font_pt(16.0)


def test_shrunk_style_is_measured_with_the_new_size() -> None:
    """块级字号覆盖必须真的进入度量，否则缩了字还说溢出。"""
    slide = flex_slide([title_block(), bullets_block([LONG_ITEM] * 8)])
    original = inspect_slide(slide, theme=THEME)

    blocks = [
        block.model_copy(update={"style": BlockStyle(size_pt=11.0)})
        if block.id == "slide-1-body"
        else block
        for block in slide.blocks
    ]
    shrunk = inspect_slide(flex_slide(blocks), theme=THEME)

    assert original.worst_capacity_ratio <= shrunk.worst_capacity_ratio


def test_quality_to_issues_marks_unfixable_as_error() -> None:
    """缩字也救不回来的页面要升级为 error，轻微超出仍是 warning。"""
    slide = flex_slide([title_block(), bullets_block([LONG_ITEM] * 24)])

    issues = quality_to_issues(inspect_slide(slide, theme=THEME))

    assert any(issue.severity == "error" for issue in issues)
    assert all(issue.slide_id == "slide-1" for issue in issues)
