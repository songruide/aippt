"""生成后的页面自检与自动修复：检测 → 修复 →（必要时）拆页 → 记录结论。

放在服务层是因为它要读写页面行；检测与修复本身都在 domain 层，是纯函数。
顺序上刻意「先修版面，再决定拆页」：

- 修版面只改布局树与字号，不丢一个字，代价最低；
- 修不好才拆页，拆页是不可逆的内容重排，代价最高；
- 拆页失败也不让整份生成失败，只在页面上留一条可读的告警。

单页修复次数、单页可拆成的页数都由配置封顶，因此不存在无限循环。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from app.domain.slide_quality import SlideQuality
from app.domain.slide_repair import RepairResult, repair_slide
from app.domain.theme import Theme
from app.domain.validation import StructureIssue
from app.services.deck import refresh_slide_issues, to_content_slide
from app.services.page_split import split_until_fits

logger = logging.getLogger(__name__)

# 修复记录写进 issues 的 code，前端可按 code 决定是否展示
CODE_UNRESOLVED = "auto_repair_failed"


@dataclass
class RepairSummary:
    """一次页面自检的结果，供编排层拼进度文案与日志。"""

    detected: int = 0
    steps: list[str] = field(default_factory=list)
    split_ids: list[uuid.UUID] = field(default_factory=list)
    unresolved: bool = False
    reason: str | None = None

    @property
    def changed(self) -> bool:
        return bool(self.steps) or bool(self.split_ids)

    @property
    def message_suffix(self) -> str:
        """追加在「第 N 页已完成」后面的说明，没有变化时为空。"""
        if self.split_ids:
            return f"，内容较多已自动拆成 {len(self.split_ids) + 1} 页"
        if self.steps:
            return "，已自动调整版面"
        if self.unresolved:
            return "，内容偏多建议人工精简"
        return ""


async def validate_and_repair_slide(
    project_id: uuid.UUID,
    slide_id: uuid.UUID,
    *,
    theme: Theme,
    page_role: str = "content",
    page_number: int = 0,
    max_attempts: int = 2,
    max_pages: int = 3,
    allow_split: bool = True,
) -> RepairSummary:
    """检测并修复一页；返回结论，不抛异常给调用方做流程控制。"""
    from app.core.db import async_session_factory
    from app.models.slide import Slide as SlideRow

    summary = RepairSummary()
    result: RepairResult | None = None
    plan_split = False

    async with async_session_factory() as session:
        row = await session.get(SlideRow, slide_id, with_for_update=True)
        if row is None or row.status != "ready":
            return summary

        content = to_content_slide(row)
        result = repair_slide(
            content,
            theme=theme,
            page_role=page_role,
            max_attempts=max_attempts,
        )
        summary.detected = len((result.initial or result.quality).overflow_elements)
        summary.steps = [step.detail for step in result.steps]
        summary.reason = result.reason

        if result.quality.is_valid:
            if result.changed:
                _apply(row, result)
                logger.info(
                    "页面自动修复成功：project=%s slide=%s page=%s 动作=%s",
                    project_id,
                    slide_id,
                    page_number,
                    "；".join(summary.steps),
                )
            await session.commit()
            return summary

        if result.needs_split and allow_split:
            # 修不好但能拆：不落库临时缩小的字号，让拆出来的页面保持原始字号
            plan_split = True
            await session.commit()
        else:
            # 拆不动（单块本身超高、或固定布局）：保留最好的那一版并留告警
            if result.changed:
                _apply(row, result)
            summary.unresolved = True
            await session.commit()

    if not plan_split:
        await _record_unresolved(slide_id, theme, summary, page_number, result.quality)
        return summary

    summary.split_ids = await split_until_fits(project_id, slide_id, max_pages=max_pages)
    if summary.split_ids:
        logger.info(
            "页面自动分页：project=%s slide=%s page=%s 新增 %d 页",
            project_id,
            slide_id,
            page_number,
            len(summary.split_ids),
        )
        return summary

    # 想拆但拆不动：把最好的那一版落库，避免页面停在溢出状态却没有记录
    await _apply_best_effort(slide_id, result)
    summary.unresolved = True
    await _record_unresolved(slide_id, theme, summary, page_number, result.quality)
    return summary


def _apply(row, result: RepairResult) -> None:
    row.blocks = [block.model_dump(mode="json") for block in result.slide.blocks]
    if result.slide.layout_mode == "flex" and result.slide.layout_tree is not None:
        row.layout_mode = "flex"
        row.layout_tree = result.slide.layout_tree.model_dump(mode="json")
    row.revision += 1


async def _apply_best_effort(slide_id: uuid.UUID, result: RepairResult) -> None:
    from app.core.db import async_session_factory
    from app.models.slide import Slide as SlideRow

    if not result.changed:
        return
    async with async_session_factory() as session:
        row = await session.get(SlideRow, slide_id, with_for_update=True)
        if row is None:
            return
        _apply(row, result)
        await session.commit()


async def _record_unresolved(
    slide_id: uuid.UUID,
    theme: Theme,
    summary: RepairSummary,
    page_number: int,
    quality: SlideQuality,
) -> None:
    """把「修不好」的原因写进页面告警，供编辑器与质量报告展示。"""
    from app.core.db import async_session_factory
    from app.models.slide import Slide as SlideRow

    async with async_session_factory() as session:
        row = await session.get(SlideRow, slide_id, with_for_update=True)
        if row is None:
            return
        # 先按落库后的内容重算结构与溢出告警，再补一条「自动修复未通过」
        refresh_slide_issues(row, theme=theme)
        issues = list(row.issues or [])
        issues.append(
            StructureIssue(
                severity="warning",
                slide_id=str(slide_id),
                slot_id=None,
                message=(
                    f"第 {page_number} 页自动修复 {len(summary.steps)} 次后仍未完全适配"
                    f"（剩余 {len(quality.overflow_elements)} 处）："
                    f"{summary.reason or '内容偏多'}"
                ),
                code=CODE_UNRESOLVED,
            ).model_dump(mode="json")
        )
        row.issues = issues
        await session.commit()
