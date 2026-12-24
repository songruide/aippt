"""页面自动修复：在「不缩字号到不可读」的前提下，按代价从低到高试几招。

修复顺序刻意固定，且每一步都重新检测而不是假设已经修好：

1. 重排版面 / 换预设布局 —— 只动几何，不动一个字，代价最低；
2. 缩字号 —— 有下限（见 slide_quality.min_font_pt），缩不到就不缩；
3. 拆页 —— 交给分页服务处理，属于内容规划，不在本模块内做。

单页最多修 max_attempts 次（默认 2）。用完仍然不通过就如实返回
unresolved，由调用方记录原因；绝不允许无限重试，也不因此重做整份 PPT。

本模块是纯函数：只返回新的 Slide 对象，不落库、不调模型。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from app.domain.block_style import BlockStyle
from app.domain.content import Block, Slide
from app.domain.flex_fit import fit_tree_to_content
from app.domain.flex_layout import FlexContainer
from app.domain.flex_presets import (
    BlockRef,
    alternate_preset_trees,
    seed_layout_for_blocks,
)
from app.domain.flex_width import fit_row_widths
from app.domain.slide_quality import SlideQuality, inspect_slide, min_font_pt
from app.domain.theme import Theme

RepairAction = Literal["refit_layout", "switch_layout", "shrink_font"]

# 换预设布局时最多试几棵备选树：多试能提高成功率，但每棵都要跑一次求解与度量
MAX_LAYOUT_CANDIDATES = 3

# 缩字号留 2% 余量，避免刚好卡在边界上因浮点误差再次判溢出
_SHRINK_SAFETY = 0.98

# 一次缩字的幅度上限：缩得太狠观感断崖，宁可多拆一页
_MIN_STEP_RATIO = 0.5


@dataclass(frozen=True)
class RepairStep:
    """一次实际生效的修复动作，用于日志与页面告警文案。"""

    attempt: int
    action: RepairAction
    detail: str


@dataclass
class RepairResult:
    slide: Slide
    quality: SlideQuality
    # 修复前的检测结果，用于对比「修了几处、有没有变好」
    initial: SlideQuality | None = None
    steps: list[RepairStep] = field(default_factory=list)
    needs_split: bool = False
    unresolved: bool = False
    reason: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.steps)


def repair_slide(
    slide: Slide,
    *,
    theme: Theme,
    page_role: str = "content",
    max_attempts: int = 2,
) -> RepairResult:
    """尝试把一页修到不溢出；修不动就给出拆页建议。"""
    quality = inspect_slide(slide, theme=theme)
    if quality.is_valid:
        return RepairResult(slide=slide, quality=quality, initial=quality)

    initial = quality
    steps: list[RepairStep] = []
    current = slide
    attempt = 0

    while attempt < max_attempts and not quality.is_valid:
        attempt += 1
        if attempt == 1:
            candidate = _best_layout(current, theme=theme, page_role=page_role)
            if candidate is None:
                steps.append(
                    RepairStep(
                        attempt=attempt,
                        action="refit_layout",
                        detail="现有内容没有更合适的预设布局，保持原版式",
                    )
                )
                continue
            action: RepairAction = (
                "switch_layout"
                if _tree_signature(candidate) != _tree_signature(current)
                else "refit_layout"
            )
            before = len(quality.overflow_elements)
            current = candidate
            quality = inspect_slide(current, theme=theme)
            steps.append(
                RepairStep(
                    attempt=attempt,
                    action=action,
                    detail=f"调整版面：问题 {before} → {len(quality.overflow_elements)} 处",
                )
            )
            continue

        shrunk = _shrink_font(current, quality)
        if shrunk is None:
            steps.append(
                RepairStep(
                    attempt=attempt,
                    action="shrink_font",
                    detail="已到可读字号下限，不再继续缩字",
                )
            )
            break
        current = _refit(shrunk, theme=theme, page_role=page_role)
        quality = inspect_slide(current, theme=theme)
        steps.append(
            RepairStep(attempt=attempt, action="shrink_font", detail=_shrink_detail(shrunk))
        )

    if quality.is_valid:
        return RepairResult(slide=current, quality=quality, initial=initial, steps=steps)

    needs_split = _should_split(quality)
    return RepairResult(
        slide=current,
        quality=quality,
        initial=initial,
        steps=steps,
        needs_split=needs_split,
        unresolved=not needs_split,
        reason=_reason(quality),
    )


def _should_split(quality: SlideQuality) -> bool:
    """还修不好的时候，值不值得再试一次拆页。

    纯几何越界（布局引用坏了）拆页也救不回来，那种情况直接判失败，
    免得拆出一堆同样错位的页面。
    """
    if not quality.geometry_ok:
        return False
    if any(element.reason == "out_of_canvas" for element in quality.overflow_elements):
        return False
    return True


def _reason(quality: SlideQuality) -> str | None:
    if not quality.overflow_elements:
        return None
    if not quality.geometry_ok:
        return "页面几何无法解析，需要重新生成"
    reasons = {element.reason for element in quality.overflow_elements}
    if "out_of_canvas" in reasons:
        return "元素越出画布，重排后仍越界"
    if "font_below_min" in reasons:
        return "缩到可读字号下限仍装不下，需要拆页"
    return "版面仍偏挤，建议人工调整或拆页"


def _tree_signature(slide: Slide) -> str:
    tree = slide.layout_tree
    if tree is None:
        return ""
    return tree.model_dump_json(exclude={"grow"})


def _refit(slide: Slide, *, theme: Theme, page_role: str) -> Slide:
    """重算列宽与行高：宽度决定折行，折行决定高度，两步都不能省。"""
    if slide.layout_mode != "flex" or slide.layout_tree is None:
        return slide
    widened = fit_row_widths(slide.layout_tree, slide.blocks, theme=theme)
    fitted = fit_tree_to_content(widened, slide.blocks, theme=theme, page_role=page_role)
    return slide.model_copy(update={"layout_tree": fitted})


def _score(quality: SlideQuality) -> tuple[int, float]:
    """越小越好：先看问题条数，再看最差容量比（装得越松越好）。"""
    return (len(quality.overflow_elements), -quality.worst_capacity_ratio)


def _best_layout(slide: Slide, *, theme: Theme, page_role: str) -> Slide | None:
    """在现有块组合上重选布局，返回质量最好的那一版；没有改善则返回 None。

    候选包括当前树（只重算尺寸）与若干备选预设。用真实文字度量打分，
    而不是用「哪棵树更矮」这种间接指标——矮不一定代表文字装得下。
    """
    if slide.layout_mode != "flex" or slide.layout_tree is None:
        # 固定布局的槽位由版式定义，自动换版式会破坏用户选定的观感
        return None

    refs = [BlockRef(id=block.id, type=block.type) for block in slide.blocks]
    seed = seed_layout_for_blocks(refs, page_role=page_role)
    trees: list[FlexContainer] = [seed]
    trees.extend(alternate_preset_trees(refs, exclude_tree=seed, limit=MAX_LAYOUT_CANDIDATES))
    trees.append(slide.layout_tree)

    baseline = _score(inspect_slide(slide, theme=theme))
    best: tuple[tuple[int, float], Slide] | None = None
    for tree in trees:
        candidate = _refit(
            slide.model_copy(update={"layout_tree": tree}), theme=theme, page_role=page_role
        )
        score = _score(inspect_slide(candidate, theme=theme))
        if best is None or score < best[0]:
            best = (score, candidate)

    if best is None or best[0] >= baseline:
        return None
    return best[1]


def _shrink_font(slide: Slide, quality: SlideQuality) -> Slide | None:
    """按检测结果缩字号，缩到可读下限为止。

    只缩真正溢出的文字块，其余块保持原字号，避免整页观感被一起拖小。
    """
    targets = {
        element.block_id: element
        for element in quality.overflow_elements
        if element.reason in {"text_overflow", "font_below_min"}
        and element.block_id is not None
        and element.required_scale is not None
        and element.current_font_pt is not None
    }
    if not targets:
        return None

    blocks: list[Block] = []
    changed = False
    for block in slide.blocks:
        element = targets.get(block.id)
        if element is None or element.required_scale is None or element.current_font_pt is None:
            blocks.append(block)
            continue
        current_pt = element.current_font_pt
        floor = min_font_pt(current_pt)
        wanted = current_pt * max(element.required_scale * _SHRINK_SAFETY, _MIN_STEP_RATIO)
        # 半磅对齐：既好读，也避免出现 11.37pt 这种奇怪的覆盖值
        new_pt = max(floor, math.floor(wanted * 2) / 2)
        if new_pt >= current_pt - 0.05:
            blocks.append(block)
            continue
        blocks.append(block.model_copy(update={"style": _with_size(block, new_pt)}))
        changed = True

    if not changed:
        return None
    return slide.model_copy(update={"blocks": blocks})


def _shrink_detail(slide: Slide) -> str:
    sizes = [
        f"{block.style.size_pt:g}pt"
        for block in slide.blocks
        if block.style is not None and block.style.size_pt is not None
    ]
    shown = "、".join(sizes[:3])
    return f"缩小字号至 {shown}" + ("…" if len(sizes) > 3 else "")


def _with_size(block: Block, size_pt: float) -> BlockStyle:
    base = block.style.model_dump(exclude_none=True) if block.style is not None else {}
    base["size_pt"] = size_pt
    return BlockStyle.model_validate(base)
