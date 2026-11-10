"""导出可滚动的 HTML：一页仍是 16:9 画布，装不下的内容在块内滚动查看。

PPTX 没有滚动条这个概念，超出画布的内容只能被裁掉或缩字；HTML 没有这个限制，
因此把它作为「完整查看」的导出格式：几何、字号、配色与 PPTX 同源（同一份
layout_tree / theme / 块样式），只是把每个块容器设成 overflow:auto。
"""

from __future__ import annotations

import base64
import html
from pathlib import Path

from app.domain.block_style import merge_text_style, resolve_box
from app.domain.content import (
    Block,
    BulletsBlock,
    CalloutBlock,
    CardsBlock,
    ChartBlock,
    Deck,
    ImageBlock,
    KpiBlock,
    Slide,
    TableBlock,
    TextBlock,
)
from app.domain.geometry import CANVAS_WIDTH_PT, Rect
from app.domain.slide_geometry import placed_by_block_id
from app.domain.theme import TextStyle, Theme

# 与 PPTX/Web 对齐的排版常量（pt）
BULLET_GAP_PT = 8.0
BULLET_INDENT_PT = 18.0
CARD_GAP_PT = 16.0
CARD_PAD_PT = 12.0
KPI_GAP_PT = 6.0
KPI_PAD_PT = 14.0
STACK_GAP_PT = 6.0

_FONT_FALLBACK = '"PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif'


def render_deck_to_html(deck: Deck, theme: Theme) -> str:
    slides = "\n".join(
        _render_slide(slide, theme, index) for index, slide in enumerate(deck.slides)
    )
    return _PAGE_TEMPLATE.format(
        title=html.escape(deck.title),
        font=_FONT_FALLBACK,
        background=theme.palette.background,
        ink=theme.palette.ink,
        ink_muted=theme.palette.ink_muted,
        line=theme.palette.line,
        slides=slides,
    )


def _render_slide(slide: Slide, theme: Theme, index: int) -> str:
    placements = placed_by_block_id(slide)
    blocks = []
    for block in slide.blocks:
        placed = placements.get(block.id)
        if placed is None:
            continue
        blocks.append(
            _render_block(block, placed.rect, placed.text_style, theme, slide_index=index)
        )
    notes = ""
    if slide.speaker_notes:
        notes = (
            '<details class="notes"><summary>讲稿备注</summary>'
            f"<p>{html.escape(slide.speaker_notes)}</p></details>"
        )
    return f"""
    <section class="slide" style="background:{theme.palette.background}">
      <div class="canvas">{''.join(blocks)}</div>
      <div class="pager">{index + 1}</div>
    </section>{notes}"""


def _render_block(
    block: Block,
    rect: Rect,
    text_style: str | None,
    theme: Theme,
    *,
    slide_index: int,
) -> str:
    box = resolve_box(theme, block.style)
    style = _rect_css(rect) + _box_css(theme, box) + _scroll_css()
    match block:
        case TextBlock():
            body = _text_html(block.text, theme, text_style or "body", block.style)
        case BulletsBlock():
            body = _bullets_html(block, theme, text_style or "bullet")
        case KpiBlock():
            body = _kpi_html(block, theme)
        case CardsBlock():
            body = _cards_html(block, theme)
        case TableBlock():
            body = _table_html(block, theme)
        case ImageBlock():
            body = _image_html(block)
        case ChartBlock():
            body = _chart_html(block, theme)
        case CalloutBlock():
            body = _callout_html(block, theme)
        case _:
            body = ""
    return f'<div class="block" style="{style}">{body}</div>'


def _rect_css(rect: Rect) -> str:
    return (
        f"left:{rect.x * 100:.4f}%;top:{rect.y * 100:.4f}%;"
        f"width:{rect.w * 100:.4f}%;height:{rect.h * 100:.4f}%;"
    )


def _box_css(theme: Theme, box) -> str:
    css = ""
    if box.has_fill:
        css += f"background:{box.fill};"
    if box.has_border:
        css += f"border:{_len(box.border_width_pt)} solid {box.border_color};"
    if box.radius_pt:
        css += f"border-radius:{_len(box.radius_pt)};"
    if box.padding_pt:
        css += f"padding:{_len(box.padding_pt)};"
    return css


def _scroll_css() -> str:
    # 关键差异：块内容超出时滚动而不是溢出到画布外
    return "overflow:auto;scrollbar-width:thin;overscroll-behavior:contain;"


def _len(pt: float) -> str:
    """pt → cqw：画布宽度等于 100cqw，缩略图与全屏都等比。"""
    return f"{pt / CANVAS_WIDTH_PT * 100:.4f}cqw"


def _text_css(style: TextStyle, theme: Theme) -> str:
    family = theme.fonts.display if style.font == "display" else theme.fonts.body
    css = (
        f'font-family:{family.web}, "Apple Color Emoji", "Segoe UI Emoji", '
        '"Noto Color Emoji";'
        f"font-size:{_len(style.size_pt)};"
        f"line-height:{style.line_height};"
        f"font-weight:{style.weight};"
        f"color:{theme.color(style.color)};"
        "margin:0;"
    )
    if style.italic:
        css += "font-style:italic;"
    if style.letter_spacing_pt:
        css += f"letter-spacing:{_len(style.letter_spacing_pt)};"
    return css


def _text_html(text: str, theme: Theme, name: str, block_style) -> str:
    style = merge_text_style(theme, name, block_style)
    align = block_style.align if block_style else None
    align_css = f"text-align:{align};" if align else ""
    return (
        f'<p style="{_text_css(style, theme)}{align_css}white-space:pre-wrap">'
        f"{html.escape(text)}</p>"
    )


def _bullets_html(block: BulletsBlock, theme: Theme, name: str) -> str:
    style = merge_text_style(theme, name, block.style)
    marker = theme.shape.bullet_marker
    color = theme.color("accent") if marker == "rule" else theme.color(style.color)
    items = []
    for index, item in enumerate(block.items, start=1):
        if marker == "index":
            lead = (
                f'<span class="marker index" style="color:{theme.color("accent")};'
                f'{_text_css(style, theme)}">{index}</span>'
            )
        elif marker == "dot":
            lead = f'<span class="marker dot" style="background:{color}"></span>'
        else:
            lead = f'<span class="marker rule" style="background:{color}"></span>'
        items.append(
            f'<li style="gap:{_len(10)};margin-bottom:{_len(BULLET_GAP_PT)}">'
            f"{lead}<span>{html.escape(item)}</span></li>"
        )
    return f'<ul style="{_text_css(style, theme)}">{"".join(items)}</ul>'


def _kpi_html(block: KpiBlock, theme: Theme) -> str:
    value = merge_text_style(theme, "kpi_value", block.style)
    label = merge_text_style(theme, "kpi_label", block.style)
    parts = [f'<div style="{_text_css(value, theme)}">{html.escape(block.value)}</div>']
    parts.append(
        f'<div style="{_text_css(label, theme)};margin-top:{_len(KPI_GAP_PT)}">'
        f"{html.escape(block.label)}</div>"
    )
    if block.note:
        note = merge_text_style(theme, "kpi_note", block.style)
        parts.append(
            f'<div style="{_text_css(note, theme)};margin-top:{_len(KPI_GAP_PT)}">'
            f"{html.escape(block.note)}</div>"
        )
    return f'<div style="padding:{_len(KPI_PAD_PT)}">{"".join(parts)}</div>'


def _cards_html(block: CardsBlock, theme: Theme) -> str:
    title = merge_text_style(theme, "subtitle", block.style)
    body = merge_text_style(theme, "body", block.style)
    cards = []
    for item in block.items:
        icon = f"<span>{html.escape(item.icon)}</span>" if item.icon else ""
        cards.append(
            f'<div class="card" style="padding:{_len(CARD_PAD_PT)};'
            f'background:{theme.palette.surface};'
            f'border-radius:{_len(theme.shape.radius_pt)}">'
            f'<div style="display:flex;gap:{_len(6)};align-items:flex-start">'
            f'{icon}<span style="{_text_css(title, theme)}">{html.escape(item.title)}</span></div>'
            f'<p style="{_text_css(body, theme)};margin-top:{_len(STACK_GAP_PT)}">'
            f"{html.escape(item.desc)}</p></div>"
        )
    return (
        f'<div style="display:flex;gap:{_len(CARD_GAP_PT)};align-items:stretch">'
        f'{"".join(cards)}</div>'
    )


def _table_html(block: TableBlock, theme: Theme) -> str:
    body = merge_text_style(theme, "body", block.style)
    line = theme.color("line")
    head = "".join(
        f'<th style="border-bottom:{_len(1)} solid {line};text-align:left;'
        f'padding:{_len(6)} 0">{html.escape(cell)}</th>'
        for cell in block.header
    )
    rows = "".join(
        "<tr>"
        + "".join(
            f'<td style="border-bottom:{_len(1)} solid {line};'
            f'padding:{_len(6)} 0">{html.escape(cell)}</td>'
            for cell in row
        )
        + "</tr>"
        for row in block.rows
    )
    return (
        f'<table style="border-collapse:collapse;width:100%;{_text_css(body, theme)}">'
        f"<thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>"
    )


def _image_html(block: ImageBlock) -> str:
    src = _inline_image(block.url)
    if src:
        return (
            f'<img src="{src}" alt="{html.escape(block.alt)}" '
            'style="width:100%;height:100%;object-fit:cover;display:block">'
        )
    return (
        '<div class="placeholder" style="width:100%;height:100%;display:flex;'
        'align-items:center;justify-content:center;text-align:center;padding:8%;'
        'font-size:3cqw;opacity:.55">'
        f"{html.escape(block.alt)}</div>"
    )


def _inline_image(url: str | None) -> str | None:
    """本地媒体转 data URI，导出的单文件换台机器也能看。"""
    if not url:
        return None
    if url.startswith(("http://", "https://", "data:")):
        return url
    from app.services.media import MEDIA_URL_PREFIX, load_image

    if not url.startswith(MEDIA_URL_PREFIX):
        return None
    key = url[len(MEDIA_URL_PREFIX) :]
    try:
        data = load_image(key)
    except Exception:
        return None
    mime = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(Path(key).suffix.lower(), "image/png")
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def _chart_html(block: ChartBlock, theme: Theme) -> str:
    if block.chart_type == "pie":
        return _pie_html(block, theme)

    colors = theme.palette.chart_series or [theme.palette.accent]
    series = block.series[: len(colors)] or block.series[:1]
    values = [value for item in series for value in item.values]
    if not values:
        return ""
    low = min(0.0, min(values))
    high = max(values) if max(values) > 0 else 1.0
    span = (high - low) or 1.0
    count = max(len(block.categories), 1)
    group = len(series)

    parts: list[str] = []
    for index, item in enumerate(series):
        color = colors[index % len(colors)]
        for position, value in enumerate(item.values):
            height = abs(value - low) / span * 78
            width = 70 / count / group
            x = 8 + position * (70 / count) + index * width
            y = 88 - height
            parts.append(
                f'<rect x="{x:.2f}" y="{y:.2f}" width="{width * 0.86:.2f}" '
                f'height="{height:.2f}" rx="0.6" fill="{color}"/>'
            )
    for position, label in enumerate(block.categories):
        x = 8 + position * (70 / count) + 35 / count
        parts.append(
            f'<text x="{x:.2f}" y="95" font-size="3.4" text-anchor="middle" '
            f'fill="{theme.palette.ink_muted}">{html.escape(label[:8])}</text>'
        )
    legend = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:4px;'
        f'font-size:2.6cqw;color:{theme.palette.ink_muted}">'
        f'<i style="width:8px;height:8px;border-radius:2px;background:'
        f'{colors[index % len(colors)]};display:inline-block"></i>'
        f"{html.escape(item.name)}</span>"
        for index, item in enumerate(series)
    )
    return (
        '<div style="height:100%;display:flex;flex-direction:column">'
        '<svg viewBox="0 0 100 100" preserveAspectRatio="none" '
        'style="width:100%;flex:1;min-height:0">'
        f'{"".join(parts)}</svg>'
        f'<div style="display:flex;gap:12px;justify-content:center;padding-top:2%">{legend}</div>'
        "</div>"
    )


def _pie_html(block: ChartBlock, theme: Theme) -> str:
    colors = theme.palette.chart_series or [theme.palette.accent]
    values = block.series[0].values if block.series else []
    total = sum(abs(value) for value in values) or 1.0
    stops: list[str] = []
    cursor = 0.0
    for index, value in enumerate(values):
        share = abs(value) / total * 100
        color = colors[index % len(colors)]
        stops.append(f"{color} {cursor:.2f}% {cursor + share:.2f}%")
        cursor += share
    return (
        '<div style="height:100%;display:flex;align-items:center;gap:4%;padding:2%">'
        f'<div style="aspect-ratio:1;height:88%;border-radius:50%;'
        f'background:conic-gradient({",".join(stops)})"></div>'
        f'<div style="display:flex;flex-direction:column;gap:4px;font-size:2.8cqw;'
        f'color:{theme.palette.ink_muted}">'
        + "".join(
            f'<span><i style="display:inline-block;width:8px;height:8px;border-radius:2px;'
            f'background:{colors[index % len(colors)]};margin-right:6px"></i>'
            f"{html.escape(block.categories[index] if index < len(block.categories) else '')}"
            f" {value:g}{html.escape(block.unit or '')}</span>"
            for index, value in enumerate(values)
        )
        + "</div></div>"
    )


def _callout_html(block: CalloutBlock, theme: Theme) -> str:
    if block.variant == "source":
        name = "caption"
        fill = theme.palette.surface
    else:
        name = "body"
        fill = theme.palette.accent_soft
    style = merge_text_style(theme, name, block.style)
    icon = f"<span>{html.escape(block.icon)}</span>" if block.icon else ""
    return (
        f'<div style="display:flex;gap:8px;align-items:flex-start;padding:2% 3%;'
        f"background:{fill};border-radius:{_len(theme.shape.radius_pt)}\">"
        f'{icon}<span style="{_text_css(style, theme)}">{html.escape(block.text)}</span></div>'
    )


_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 32px 16px 64px; background: #ECEAE4;
    font-family: {font};
  }}
  .deck {{ display: flex; flex-direction: column; gap: 28px; align-items: center; }}
  .slide {{
    position: relative; width: min(94vw, 1180px); aspect-ratio: 16 / 9;
    container-type: size; overflow: hidden;
    box-shadow: 0 18px 40px rgba(20, 20, 20, .18);
    border-radius: 6px;
  }}
  .canvas {{ position: absolute; inset: 0; }}
  .block {{ position: absolute; }}
  .block::-webkit-scrollbar {{ width: 6px; height: 6px; }}
  .block::-webkit-scrollbar-thumb {{ background: rgba(0,0,0,.22); border-radius: 3px; }}
  .block ul {{ list-style: none; padding: 0; }}
  .block li {{ display: flex; align-items: flex-start; }}
  .marker.rule {{ flex: 0 0 auto; width: 14px; height: 2px; margin-top: .62em; }}
  .marker.dot {{ flex: 0 0 auto; width: 6px; height: 6px; border-radius: 50%; margin-top: .55em; }}
  .marker.index {{ flex: 0 0 auto; width: 1.4em; opacity: .75; }}
  .card {{ flex: 1 1 0; min-width: 0; min-height: 100%; }}
  .placeholder {{ border: 1px dashed rgba(0,0,0,.18); border-radius: 4px; }}
  .pager {{
    position: absolute; right: 2.4%; bottom: 2.2%;
    font-size: 2.2cqw; color: {ink_muted}; opacity: .7;
  }}
  .notes {{
    width: min(94vw, 1180px); margin-top: 6px; font-size: 13px; color: {ink_muted};
    background: #fff; border: 1px solid {line}; border-radius: 6px; padding: 8px 12px;
  }}
  .notes summary {{ cursor: pointer; }}
  .notes p {{ margin: 8px 0 0; line-height: 1.6; color: {ink}; }}
  @media print {{
    body {{ background: #fff; padding: 0; }}
    .slide {{ width: 100%; box-shadow: none; border-radius: 0; page-break-after: always; }}
    .notes {{ display: none; }}
  }}
</style>
</head>
<body>
<div class="deck">{slides}
</div>
</body>
</html>
"""
