"""渲染级检测：把成品画成 PDF，按字符坐标判断有没有被裁掉。

这一层依赖外部 LibreOffice，所以用例分两半：不依赖 soffice 的坐标判定
一定跑；真正调 soffice 的用例在没装时跳过。
"""

from __future__ import annotations

from io import BytesIO

import pytest
from reportlab.pdfgen import canvas

from app.render.raster import (
    find_soffice,
    inspect_text_bounds,
    render_check_available,
    run_render_check,
)


def _pdf(*lines: tuple[float, float, str]) -> bytes:
    buffer = BytesIO()
    document = canvas.Canvas(buffer, pagesize=(960, 540))
    for x, y, text in lines:
        document.drawString(x, y, text)
    document.save()
    return buffer.getvalue()


def test_text_inside_page_is_not_flagged() -> None:
    pdf = _pdf((100, 300, "inside page text"))

    assert inspect_text_bounds(pdf) == []


def test_missing_paragraph_tail_with_all_visible_text_in_bounds() -> None:
    pdf = _pdf((100, 300, "A sufficiently distinctive first line"))

    issues = inspect_text_bounds(
        pdf, [["A sufficiently distinctive first line and a missing ending"]]
    )

    assert [(issue.page_index, issue.reason) for issue in issues] == [(1, "text_missing_tail")]


def test_wrapped_paragraph_is_not_flagged() -> None:
    pdf = _pdf((100, 300, "A sufficiently distinctive first line"), (100, 285, "and its ending."))

    assert (
        inspect_text_bounds(pdf, [["A sufficiently distinctive first line and its ending."]]) == []
    )


def test_text_outside_page_is_flagged_once_per_page() -> None:
    """一段被裁掉的文字会产生很多字符命中，必须聚合成一条。"""
    pdf = _pdf((100, 300, "inside page text"), (100, -30, "outside page text"))

    issues = inspect_text_bounds(pdf)

    outside = [item for item in issues if item.reason == "text_outside_page"]
    assert len(outside) == 1
    assert outside[0].page_index == 1
    assert "个字符被画到页面外" in outside[0].detail


def test_text_near_bottom_is_reported_as_warning_level() -> None:
    pdf = _pdf((100, 4, "too close to the edge"))

    issues = inspect_text_bounds(pdf)

    assert any(item.reason == "text_near_bottom" for item in issues)


def test_render_check_reports_missing_soffice_as_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """没装 LibreOffice 时返回 None（表示没查），而不是假装查过了。"""
    monkeypatch.setattr("app.render.raster.find_soffice", lambda: None)

    assert run_render_check(b"not-a-real-pptx") is None


def test_render_check_availability_matches_find_soffice() -> None:
    assert render_check_available() == (find_soffice() is not None)


@pytest.mark.skipif(not render_check_available(), reason="未安装 LibreOffice，跳过真实渲染")
def test_real_pptx_render_has_no_clipped_text() -> None:
    """正常页面渲染后不应出现被裁切的文字。"""
    from app.domain.content import BulletsBlock, Deck, Slide, TextBlock
    from app.domain.theme import get_theme
    from app.render.pptx import render_deck_to_pptx

    deck = Deck(
        id="deck",
        title="渲染检测",
        theme_id="ivory",
        slides=[
            Slide(
                id="s1",
                layout_id="bullets",
                layout_mode="fixed",
                blocks=[
                    TextBlock(id="t", slot_id="title", text="渲染检测"),
                    BulletsBlock(id="b", slot_id="bullets", items=["要点一", "要点二"]),
                ],
            )
        ],
    )
    buffer = render_deck_to_pptx(deck, theme=get_theme("ivory"))

    issues = run_render_check(buffer.getvalue())

    assert issues is not None
    assert not [
        item for item in issues if item.reason in {"text_outside_page", "text_missing_tail"}
    ]
