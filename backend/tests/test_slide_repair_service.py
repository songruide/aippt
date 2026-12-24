"""页面自检服务：拆页、失败留痕、不把整份任务拖垮。

这些用例要读写真实的页面行，需要 MySQL；没有数据库时整组跳过，
不把「环境没起」伪装成「功能有问题」。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text

from app.core.db import async_session_factory
from app.domain.content import BulletsBlock, TextBlock
from app.domain.content import Slide as SlideContent
from app.domain.flex_fit import fit_tree_to_content
from app.domain.flex_layout import FlexContainer, FlexLeaf
from app.domain.flex_width import fit_row_widths
from app.domain.theme import get_theme, resolve_theme
from app.models.project import Project, ProjectOutline
from app.models.slide import Slide
from app.models.user import User
from app.services.deck import load_slides
from app.services.slide_repair import CODE_UNRESOLVED, validate_and_repair_slide

THEME = get_theme("ivory")

LONG_ITEM = "Redis 的持久化分 RDB 与 AOF 两条路径：RDB 是快照，恢复快但可能丢最后一次写入"


async def _require_db() -> None:
    try:
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001 - 任何连接失败都视为环境不可用
        pytest.skip("需要 MySQL 才能跑编排级用例")


def _content_slide(blocks) -> SlideContent:
    tree = FlexContainer(
        type="column",
        id="root",
        gap_pt=16.0,
        children=[
            FlexLeaf(
                id=f"leaf-{index}",
                block_id=block.id,
                grow=1.0,
                text_style="title" if block.id.endswith("-title") else "bullet",
            )
            for index, block in enumerate(blocks)
        ],
    )
    widened = fit_row_widths(tree, blocks, theme=THEME)
    fitted = fit_tree_to_content(widened, blocks, theme=THEME, page_role="content")
    return SlideContent(
        id="probe",
        layout_id="bullets",
        layout_mode="flex",
        blocks=blocks,
        layout_tree=fitted,
    )


async def _seed_slide(content: SlideContent) -> tuple[uuid.UUID, uuid.UUID]:
    """直接落一页「已生成但装不下」的页面，跳过模型调用。"""
    async with async_session_factory() as session:
        user = User(email=f"repair_{uuid.uuid4().hex}@example.com", password_hash="x")
        session.add(user)
        await session.flush()

        project = Project(
            user_id=user.id,
            title="自动修复用例",
            tone="professional",
            page_count=4,
            theme_id="ivory",
            theme_overrides={},
            layout_mode="flex",
            content_density="medium",
            status="generating",
        )
        session.add(project)
        await session.flush()

        page_id = uuid.uuid4()
        session.add(
            ProjectOutline(
                project_id=project.id,
                status="confirmed",
                pages=[
                    {
                        "id": str(page_id),
                        "title": "Redis 核心特性",
                        "objective": "说明持久化与高可用",
                        "key_points": ["要点一", "要点二"],
                        "source_refs": [],
                        "layout_id": "bullets",
                        "page_role": "content",
                    }
                ],
            )
        )

        row = Slide(
            project_id=project.id,
            outline_page_id=page_id,
            position=1,
            layout_id="bullets",
            layout_mode="flex",
            layout_tree=content.layout_tree.model_dump(mode="json"),
            title="Redis 核心特性",
            status="ready",
            blocks=[block.model_dump(mode="json") for block in content.blocks],
            issues=[],
            revision=1,
        )
        session.add(row)
        await session.commit()
        return project.id, row.id


@pytest.mark.asyncio
async def test_overflowing_slide_is_split_into_ready_pages() -> None:
    """装不下的页自动拆成两页，两页都 ready，内容一条不少。"""
    await _require_db()
    items = [
        f"第 {index} 个知识点：说明这条机制为什么重要以及常见误区在哪里" for index in range(1, 16)
    ]
    content = _content_slide(
        [
            TextBlock(id="slide-1-title", slot_id="slide-1-title", text="Redis 核心特性"),
            BulletsBlock(id="slide-1-body", slot_id="slide-1-body", items=items),
        ]
    )
    project_id, slide_id = await _seed_slide(content)

    summary = await validate_and_repair_slide(
        project_id,
        slide_id,
        theme=resolve_theme("ivory"),
        page_role="content",
        page_number=1,
        max_attempts=2,
        max_pages=3,
    )

    assert summary.split_ids
    async with async_session_factory() as session:
        rows = await load_slides(session, project_id)
    assert len(rows) == 1 + len(summary.split_ids)
    assert all(row.status == "ready" for row in rows)
    recovered = [
        item
        for row in rows
        for block in row.blocks
        if block["type"] == "bullets"
        for item in block["items"]
    ]
    assert recovered == items


@pytest.mark.asyncio
async def test_unfixable_slide_stays_ready_with_warning() -> None:
    """修不动的页仍然 ready，只是多一条告警：单页失败不该让整份重来。"""
    await _require_db()
    content = _content_slide(
        [
            TextBlock(id="slide-1-title", slot_id="slide-1-title", text="Redis 核心特性"),
            BulletsBlock(
                id="slide-1-body",
                slot_id="slide-1-body",
                items=[LONG_ITEM * 50] * 3,
            ),
        ]
    )
    project_id, slide_id = await _seed_slide(content)

    summary = await validate_and_repair_slide(
        project_id,
        slide_id,
        theme=resolve_theme("ivory"),
        page_role="content",
        page_number=1,
        max_attempts=2,
        max_pages=3,
    )

    assert summary.unresolved is True
    async with async_session_factory() as session:
        row = (await session.execute(select(Slide).where(Slide.id == slide_id))).scalar_one()
        assert row.status == "ready"
        codes = {issue.get("code") for issue in row.issues}
        assert CODE_UNRESOLVED in codes
        # 内容不能因为修不动就被删
        body = next(block for block in row.blocks if block["type"] == "bullets")
        assert len(body["items"]) == 3
