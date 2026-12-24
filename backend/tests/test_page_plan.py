"""大纲阶段的页面负载规划：超载页在调模型之前就拆开。"""

from __future__ import annotations

from app.domain.outline import OutlineDraft, OutlinePageDraft
from app.domain.page_plan import (
    CONTINUATION_SUFFIX,
    estimate_page_load,
    plan_outline_pages,
)

# 一条「装不下」的要点：约 90 字，单页五条就会超过内容页容量
HEAVY_POINT = (
    "缓存穿透的成因与兜底方案：空值缓存要设置较短的过期时间并做好空值标记，"
    "布隆过滤器要接受一定的误判率，两种方案的代价、适用边界与线上验证方式都要写清楚"
)


def _page(
    *,
    points: list[str],
    title: str = "缓存架构",
    role: str = "content",
    visual: str | None = None,
) -> OutlinePageDraft:
    return OutlinePageDraft(
        title=title,
        objective="说明缓存的分层与失效策略",
        key_points=points,
        source_refs=["S1:1"],
        layout_id="bullets",
        page_role=role,
        visual=visual,
    )


def test_normal_page_is_left_alone() -> None:
    page = _page(points=["缓存穿透用空值兜住", "缓存击穿用互斥重建"])

    load = estimate_page_load(page)

    assert load.overloaded is False
    assert plan_outline_pages([page]) == [page]


def test_overloaded_page_is_split_keeping_all_points() -> None:
    points = [f"第 {index} 条：{HEAVY_POINT}" for index in range(1, 6)]
    page = _page(points=points)

    assert estimate_page_load(page).overloaded is True
    planned = plan_outline_pages([page])

    assert len(planned) == 2
    recovered = [point for item in planned for point in item.key_points]
    assert recovered == points
    assert all(len(item.key_points) >= 2 for item in planned)
    assert planned[1].title.endswith(CONTINUATION_SUFFIX)
    # 来源引用与布局跟着内容走，不能因为拆页就丢
    assert planned[0].source_refs == planned[1].source_refs == ["S1:1"]
    assert planned[0].layout_id == planned[1].layout_id


def test_visual_stays_on_first_page() -> None:
    page = _page(
        points=[f"第 {index} 条：{HEAVY_POINT}" for index in range(1, 6)],
        visual="分层缓存示意",
    )

    planned = plan_outline_pages([page])

    assert planned[0].visual == "分层缓存示意"
    assert planned[1].visual is None


def test_single_long_point_is_not_split() -> None:
    """条目太少时不拆：拆了会把一条要点劈成两半。"""
    page = _page(points=["很长的一条要点" * 60, "另一条要点"])

    load = estimate_page_load(page)

    assert load.overloaded is False
    assert load.reason is not None


def test_rhythm_pages_are_never_split() -> None:
    for role in ("cover", "toc", "section", "summary"):
        page = _page(points=["甲" * 200, "乙" * 200, "丙" * 200, "丁" * 200], role=role)
        assert estimate_page_load(page).overloaded is False


def test_max_pages_caps_growth() -> None:
    heavy = [
        _page(
            points=[
                f"第 {index} 条要点：说明机制、适用场景、代价与常见误区" for index in range(1, 6)
            ]
        )
        for _ in range(3)
    ]

    planned = plan_outline_pages(heavy, max_pages=3)

    assert len(planned) <= 3


def test_outline_workflow_plans_pages_without_calling_model_twice() -> None:
    """负载规划是大纲工作流的一步，纯规则，不会多调一次模型。"""
    import asyncio

    from app.llm.base import OutlineGenerationInput
    from app.workflows.outline import build_outline_workflow

    class FakeGenerator:
        def __init__(self, draft: OutlineDraft) -> None:
            self.draft = draft
            self.calls = 0

        async def generate(self, payload: OutlineGenerationInput) -> OutlineDraft:
            self.calls += 1
            return self.draft

    heavy_page = _page(points=[f"第 {index} 条：{HEAVY_POINT}" for index in range(1, 6)])
    generator = FakeGenerator(OutlineDraft(pages=[heavy_page]))
    workflow = build_outline_workflow(generator)
    payload = OutlineGenerationInput(
        title="缓存架构",
        tone="professional",
        page_count=1,
        sections=[],
    )

    result = asyncio.run(workflow.ainvoke({"input": payload}))

    assert generator.calls == 1
    assert len(result["draft"].pages) == 2
