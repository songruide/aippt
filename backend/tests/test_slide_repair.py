"""自动修复：有上限、有优先级、绝不丢内容。

覆盖的失败形态都来自真实生成结果：一整段长文、十几条要点、超长标题、
图文混排挤在一起，以及「怎么修都修不动」的极端页。
"""

from __future__ import annotations

from app.domain.content import (
    Block,
    BulletsBlock,
    ImageBlock,
    Slide,
    TextBlock,
)
from app.domain.flex_fit import fit_tree_to_content
from app.domain.flex_layout import FlexContainer, FlexLeaf
from app.domain.flex_width import fit_row_widths
from app.domain.slide_quality import inspect_slide, min_font_pt
from app.domain.slide_repair import repair_slide
from app.domain.theme import get_theme
from app.services.page_split import (
    plan_overflow_split,
    split_block_in_half,
    split_until_fits,  # noqa: F401  (存在性由 test_page_split 覆盖)
)

THEME = get_theme("ivory")

LONG_ITEM = "Redis 的持久化分 RDB 与 AOF 两条路径：RDB 是快照，恢复快但可能丢最后一次写入"

LONG_PARAGRAPH = (
    "缓存穿透指的是查询一个根本不存在的数据，请求绕过缓存直接打到数据库。"
    "常见做法是缓存空值并设置较短过期时间，或者用布隆过滤器提前拦掉不存在的键。"
    "缓存击穿则是某个热点键过期瞬间大量并发涌入，需要互斥重建或逻辑过期来兜住。"
    "缓存雪崩是大量键同时过期，解决办法是给过期时间加随机抖动并做多级缓存。"
)


def _style(block: Block) -> str:
    """标题块走 title 样式，正文块走 body/bullet 样式，与真实生成的映射一致。"""
    if block.id.endswith("-title"):
        return "title"
    return "body" if block.type == "text" else "bullet"


def flex_slide(blocks: list[Block], *, slide_id: str = "slide-1") -> Slide:
    tree = FlexContainer(
        type="column",
        id="root",
        gap_pt=16.0,
        children=[
            FlexLeaf(id=f"leaf-{index}", block_id=block.id, grow=1.0, text_style=_style(block))
            for index, block in enumerate(blocks)
        ],
    )
    widened = fit_row_widths(tree, blocks, theme=THEME)
    fitted = fit_tree_to_content(widened, blocks, theme=THEME, page_role="content")
    return Slide(
        id=slide_id,
        layout_id="bullets",
        layout_mode="flex",
        blocks=blocks,
        layout_tree=fitted,
    )


def title_block(text: str = "Redis 核心特性") -> TextBlock:
    return TextBlock(id="slide-1-title", slot_id="slide-1-title", text=text)


def bullets_block(items: list[str]) -> BulletsBlock:
    return BulletsBlock(id="slide-1-body", slot_id="slide-1-body", items=items)


def text_block(text: str) -> TextBlock:
    return TextBlock(id="slide-1-body", slot_id="slide-1-body", text=text)


def test_normal_page_is_left_untouched() -> None:
    """场景一：正常页面不产生任何修复动作。"""
    slide = flex_slide([title_block(), bullets_block(["先定类型再赋值", "循环先写终止条件"])])

    result = repair_slide(slide, theme=THEME)

    assert result.quality.is_valid
    assert result.steps == []
    assert result.changed is False


def test_long_paragraph_is_split_at_sentence_boundary() -> None:
    """场景二：一整段没有分段的长文本，按句子边界拆开，不按字符硬切。"""
    parts = split_block_in_half(text_block(LONG_PARAGRAPH))

    assert parts is not None
    head, tail = parts
    assert head.text and tail.text
    assert head.text + tail.text == LONG_PARAGRAPH
    # 每一半都结束在句号上，不会把一句话劈成两半
    assert head.text.endswith("。")
    assert tail.text.endswith("。")


def test_paragraph_without_sentence_boundary_is_not_chopped() -> None:
    """没有语义边界时宁可不拆，也不能按字符数截断。"""
    assert split_block_in_half(text_block("甲" * 400)) is None


def test_long_paragraph_page_splits_into_two_valid_pages() -> None:
    """长段落页面：拆完两页都装得下，文字一字不少。"""
    slide = flex_slide([title_block(), text_block(LONG_PARAGRAPH * 6)])

    plan = plan_overflow_split(
        slide,
        THEME,
        page_role="content",
        moved_prefix="slide-2",
        continuation_title="Redis 核心特性（续）",
    )

    assert plan is not None
    # 标题块（含续页标题）不算正文，比对正文时排除
    body_kept = "".join(
        block.text
        for block in plan.kept_blocks
        if block.type == "text" and "-title" not in block.id
    )
    body_moved = "".join(
        block.text
        for block in plan.moved_blocks
        if block.type == "text" and "-title" not in block.id
    )
    assert body_kept + body_moved == LONG_PARAGRAPH * 6


def test_many_bullets_are_split_without_losing_items() -> None:
    """场景三：十几条知识点拆成多页，每条都完整保留、顺序不变。"""
    items = [
        f"第 {index} 个知识点：说明这条机制为什么重要以及常见误区在哪里" for index in range(1, 16)
    ]
    slide = flex_slide([title_block(), bullets_block(items)])

    plan = plan_overflow_split(
        slide,
        THEME,
        page_role="content",
        moved_prefix="slide-2",
        continuation_title="Redis 核心特性（续）",
    )

    assert plan is not None
    kept = [block for block in plan.kept_blocks if block.type == "bullets"]
    moved = [block for block in plan.moved_blocks if block.type == "bullets"]
    assert kept and moved
    recovered = [item for block in [*kept, *moved] for item in block.items]
    assert recovered == items
    # 每页至少两条，避免拆出「一条一页」的碎片
    assert all(len(block.items) >= 2 for block in [*kept, *moved])


def test_long_title_is_shrunk_not_truncated() -> None:
    """场景四：超长标题只缩字号，文本一个字都不能少。"""
    long_title = (
        "面向高并发场景的缓存架构设计原则与落地路径的完整说明以及常见误区与团队协作规范的补充说明"
    )
    slide = flex_slide([title_block(long_title), bullets_block([LONG_ITEM] * 10)])

    result = repair_slide(slide, theme=THEME, max_attempts=2)

    title = next(block for block in result.slide.blocks if block.id == "slide-1-title")
    assert title.text == long_title
    if title.style is not None and title.style.size_pt is not None:
        assert title.style.size_pt >= min_font_pt(THEME.text_style("title").size_pt)


def test_repair_stops_at_max_attempts_and_reports_unresolved() -> None:
    """场景六：修不动的页面在达到上限后停下，不进入死循环。"""
    huge = [LONG_ITEM * 50] * 3
    slide = flex_slide([title_block(), bullets_block(huge)])

    result = repair_slide(slide, theme=THEME, max_attempts=2)

    assert result.quality.is_valid is False
    assert len(result.steps) <= 2
    assert result.unresolved or result.needs_split
    if result.unresolved:
        assert result.reason


def test_repair_never_removes_blocks() -> None:
    """修复只动几何与字号，不允许因为装不下就把内容删掉。"""
    blocks = [title_block(), bullets_block([LONG_ITEM] * 12)]
    slide = flex_slide(blocks)

    result = repair_slide(slide, theme=THEME, max_attempts=2)

    assert [block.id for block in result.slide.blocks] == [block.id for block in blocks]
    assert all(
        after.text == before.text
        for after, before in zip(result.slide.blocks, blocks, strict=True)
        if isinstance(before, TextBlock)
    )


def test_image_text_mix_reports_text_overflow_and_keeps_image() -> None:
    """场景五：图文混排时文字装不下要被检出，图片不能被挤掉。"""
    image = ImageBlock(
        id="slide-1-visual",
        slot_id="slide-1-visual",
        url=None,
        alt="缓存分层示意",
        source="placeholder",
    )
    slide = flex_slide([title_block(), image, bullets_block([LONG_ITEM] * 14)])

    quality = inspect_slide(slide, theme=THEME)
    result = repair_slide(slide, theme=THEME, max_attempts=2)

    assert any(block.type == "image" for block in result.slide.blocks)
    if quality.overflow:
        assert any(item.block_id == "slide-1-body" for item in quality.overflow_elements)
        # 要么修到不溢出，要么明确建议拆页，不能默默放行
        assert result.quality.is_valid or result.needs_split or result.unresolved


def test_attempts_are_capped_even_with_many_problems() -> None:
    """问题再多也只修固定次数：修复次数是常量，不随问题数量增长。"""
    slide = flex_slide(
        [
            title_block(),
            bullets_block([LONG_ITEM] * 20),
            TextBlock(id="slide-1-lead", slot_id="slide-1-lead", text=LONG_PARAGRAPH * 2),
        ]
    )

    result = repair_slide(slide, theme=THEME, max_attempts=2)

    assert len(result.steps) <= 2
