import logging
from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.api.v1.deck._shared import SessionDep
from app.api.v1.projects import OwnedProject
from app.core.config import get_settings
from app.domain.export_check import ExportCheckReport, check_rendered_pptx
from app.domain.theme import resolve_project_theme
from app.render.html import render_deck_to_html
from app.render.pptx import PPTX_MEDIA_TYPE, render_deck_to_pptx
from app.render.verify import verify_pptx
from app.schemas.deck import DeckPublic
from app.services.deck import load_slides, to_deck_public
from app.services.quality import build_quality_report, project_to_content_deck

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects/{project_id}/deck", tags=["deck"])


@router.get("", response_model=DeckPublic)
async def get_deck(project: OwnedProject, session: SessionDep) -> DeckPublic:
    slides = await load_slides(session, project.id)
    return to_deck_public(project, slides)


@router.get("/quality", response_model=ExportCheckReport)
async def get_deck_quality(project: OwnedProject, session: SessionDep) -> ExportCheckReport:
    """导出前质量报告：分级 issues 与是否允许导出。检查逻辑见 build_quality_report。"""
    slides = await load_slides(session, project.id)
    return build_quality_report(project, slides)


@router.get("/export")
async def export_deck(project: OwnedProject, session: SessionDep) -> StreamingResponse:
    """同步导出项目 PPTX：检查 → 渲染 → 回读验证 → 返回文件流。"""
    slides = await load_slides(session, project.id)
    if not slides or any(slide.status != "ready" for slide in slides):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="页面尚未全部生成完成，无法导出",
        )

    quality = build_quality_report(project, slides)
    if not quality.export_allowed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "导出前检查未通过，存在必须修复的问题",
                "report": quality.model_dump(mode="json"),
            },
        )

    deck = project_to_content_deck(project, slides)
    try:
        buffer = render_deck_to_pptx(deck, theme=resolve_project_theme(project))
        payload = buffer.getvalue()
    except Exception as error:
        logger.exception("项目 %s 导出渲染失败", project.id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"PPTX 渲染失败：{error}",
        ) from error

    try:
        verified = verify_pptx(payload, deck)
    except Exception as error:
        logger.exception("项目 %s 导出回读验证异常", project.id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导出回读验证失败：{error}",
        ) from error

    if not verified.passed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "message": "导出回读验证未通过，未返回文件",
                "issues": [issue.model_dump(mode="json") for issue in verified.issues],
            },
        )

    rendered = (
        await run_in_threadpool(check_rendered_pptx, payload)
        if get_settings().render_check_enabled
        else None
    )
    if rendered:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "render_clipping",
                "message": "PPTX 放映时有文字未完整显示，未下载文件",
                "issues": [issue.model_dump(mode="json") for issue in rendered],
            },
        )

    filename = quote(f"{project.title}.pptx")
    return StreamingResponse(
        BytesIO(payload),
        media_type=PPTX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "X-PPTX-Render-Check": "unverified" if rendered is None else "passed",
        },
    )


@router.get("/export/html")
async def export_deck_html(project: OwnedProject, session: SessionDep) -> Response:
    """导出可滚动的 HTML：内容放不下时在块内滚动，而不是被画布裁掉。

    PPTX 是固定画布、没有滚动条，这里提供另一种「完整查看」的交付格式，
    几何与主题和 PPTX 同源，只是把每个块容器设成 overflow:auto。
    """
    slides = await load_slides(session, project.id)
    if not slides or any(slide.status != "ready" for slide in slides):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="页面尚未全部生成完成，无法导出",
        )

    deck = project_to_content_deck(project, slides)
    document = render_deck_to_html(deck, resolve_project_theme(project))
    filename = quote(f"{project.title}.html")
    return Response(
        content=document.encode("utf-8"),
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )
