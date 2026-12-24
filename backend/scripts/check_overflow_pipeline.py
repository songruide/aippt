"""溢出自检与自动修复的端到端演示。

不依赖数据库、不调用模型：本地造一页「装不下」的版面，走一遍
检测 → 修复 → 语义分页 → 导出 → 回读验证，把结果写成一份 PPTX，
便于人工确认「拆完之后到底长什么样」。

用法：
    uv run python scripts/check_overflow_pipeline.py --out ../outputs/overflow_demo.pptx
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.domain.content import BulletsBlock, Deck, Slide, TextBlock
from app.domain.flex_fit import fit_tree_to_content
from app.domain.flex_layout import FlexContainer, FlexLeaf
from app.domain.flex_width import fit_row_widths
from app.domain.slide_quality import inspect_slide
from app.domain.slide_repair import repair_slide
from app.domain.theme import get_theme
from app.render.pptx import render_deck_to_pptx
from app.render.verify import verify_pptx
from app.services.page_split import plan_overflow_split

THEME_ID = "ivory"

ITEMS = [
    "数据结构：String 适合计数与缓存对象，List 做队列，Hash 存对象字段，ZSet 做排行榜",
    "持久化：RDB 是快照，恢复快但可能丢最后一次写入；AOF 追加日志，更安全但体积大",
    "高可用：主从复制负责读扩展，哨兵负责故障转移，切换期间会有一段写入不可用窗口",
    "集群：16384 个槽位分片，客户端按 key 路由，跨槽位的多键操作需要用 hash tag",
    "性能：单线程处理命令，慢命令会阻塞整个实例，大 key 与热 key 都要提前治理",
    "缓存策略：旁路缓存最常见，先更新数据库再删缓存，配合过期时间兜底一致性",
    "常见误区：把 Redis 当消息队列做可靠投递，或用 keys 扫描线上全量键空间",
    "容量规划：按峰值 QPS 与平均 value 大小估算内存，再留 30% 给碎片与复制缓冲",
    "监控：关注命中率、慢查询、内存碎片率与主从延迟，异常时先看是否大 key 抖动",
    "演进路径：先单机加持久化，再主从读扩展，最后上集群分片，别一步到位上复杂度",
    "选型边界：需要强一致或复杂查询时不要硬上 Redis，把它当缓存与轻量结构存储更合适",
    "过期策略：惰性删除加定期采样，过期键在内存里可能滞留一段时间，容量要按最坏情况留",
    "事务：MULTI/EXEC 只保证命令打包执行，不回滚，失败后要由业务补偿而不是依赖数据库语义",
    "Lua 脚本：把多步操作变成一次原子执行，但脚本要短、要幂等，避免在里面做重计算",
    "客户端：连接池要按并发线程数配置，超时与重试必须显式设置，否则故障时会放大流量",
    "压测：先压单实例拿到基线 QPS，再按分片数线性外推，最后用真实流量灰度验证",
    "故障演练：主动杀掉主节点观察切换耗时，把哨兵与客户端的超时配置一起调优",
]


def _slide(slide_id: str, title: str, items: list[str]) -> Slide:
    blocks = [
        TextBlock(id=f"{slide_id}-title", slot_id=f"{slide_id}-title", text=title),
        BulletsBlock(id=f"{slide_id}-body", slot_id=f"{slide_id}-body", items=items),
    ]
    tree = FlexContainer(
        type="column",
        id="root",
        gap_pt=16.0,
        children=[
            FlexLeaf(id="leaf-title", block_id=blocks[0].id, grow=0.6, text_style="title"),
            FlexLeaf(id="leaf-body", block_id=blocks[1].id, grow=2.0, text_style="bullet"),
        ],
    )
    widened = fit_row_widths(tree, blocks, theme=get_theme(THEME_ID))
    fitted = fit_tree_to_content(widened, blocks, theme=get_theme(THEME_ID), page_role="content")
    return Slide(
        id=slide_id,
        layout_id="bullets",
        layout_mode="flex",
        blocks=blocks,
        layout_tree=fitted,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="溢出自检与自动修复演示")
    parser.add_argument("--out", default="overflow_demo.pptx", help="输出 PPTX 路径")
    parser.add_argument("--html", default="", help="可选：同时输出可滚动的 HTML 预览")
    args = parser.parse_args()

    theme = get_theme(THEME_ID)
    heavy = _slide("slide-1", "Redis 核心特性", ITEMS)

    before = inspect_slide(heavy, theme=theme)
    print(
        f"[检测] 溢出={before.overflow} 问题={len(before.overflow_elements)} "
        f"建议={before.suggestion} 最差容量比={before.worst_capacity_ratio:.2f}"
    )
    for element in before.overflow_elements:
        print(f"       - {element.reason}: {element.detail}")

    repaired = repair_slide(heavy, theme=theme, page_role="content", max_attempts=2)
    print(
        f"[修复] 动作={[step.action for step in repaired.steps]} "
        f"结果溢出={not repaired.quality.is_valid} 建议拆页={repaired.needs_split}"
    )

    # 与线上一致：修版面没成功时不落库临时缩小的字号，直接从原始内容拆页，
    # 拆出来的页面保持主题字号，不会出现「先缩字再拆页」的双重降级。
    source = heavy if repaired.needs_split else repaired.slide
    plan = plan_overflow_split(
        source,
        theme,
        page_role="content",
        moved_prefix="slide-2",
        continuation_title="Redis 核心特性（续）",
    )
    if plan is None:
        print("[分页] 未拆分（内容已装得下，或单块无法在语义边界拆开）")
        pages = [repaired.slide]
    else:
        print(
            f"[分页] 保留 {len(plan.kept_blocks)} 块 / 移出 {len(plan.moved_blocks)} 块；"
            f"条目 {sum(len(getattr(b, 'items', [])) for b in plan.kept_blocks)}"
            f" + {sum(len(getattr(b, 'items', [])) for b in plan.moved_blocks)}"
        )
        pages = [
            source.model_copy(update={"blocks": plan.kept_blocks, "layout_tree": plan.kept_tree}),
            source.model_copy(
                update={
                    "id": "slide-2",
                    "blocks": plan.moved_blocks,
                    "layout_tree": plan.moved_tree,
                }
            ),
        ]

    for index, page in enumerate(pages, start=1):
        quality = inspect_slide(page, theme=theme, slide_index=index)
        print(f"[复核] 第 {index} 页 溢出={quality.overflow} 问题={len(quality.overflow_elements)}")

    deck = Deck(id="demo", title="溢出自检演示", theme_id=THEME_ID, slides=pages)
    buffer = render_deck_to_pptx(deck, theme=theme)
    payload = buffer.getvalue()

    report = verify_pptx(payload, deck)
    print(f"[回读] 通过={report.passed} 页数={report.slide_count} 问题={len(report.issues)}")
    for issue in report.issues:
        print(f"       - {issue.check}: {issue.message}")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(payload)
    print(f"[输出] {out.resolve()}")

    if args.html:
        from app.render.html import render_deck_to_html

        html_path = Path(args.html)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_deck_to_html(deck, theme), encoding="utf-8")
        print(f"[输出] {html_path.resolve()}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
