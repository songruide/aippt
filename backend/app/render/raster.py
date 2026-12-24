"""渲染级检测：把 PPTX 真的画出来，看文字有没有被裁到页面外。

静态几何只能判断「形状框在不在画布内」，判断不了「框里的字有没有画出去」。
这里补上另一半：用 LibreOffice 把 PPTX 转成 PDF，再读 PDF 里每个字符的实际
坐标——字符落到页面外就是被裁掉了，这跟观众看到的结果是一致的。

依赖是外部程序（soffice），因此全程可选：没装就返回 None，调用方跳过这一层，
绝不因为「装了没装」影响正常导出。
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from threading import Lock

from pptx import Presentation

logger = logging.getLogger(__name__)

# 转换超时：LibreOffice 首次启动会加载配置，给足时间但不无限等
CONVERT_TIMEOUT_SECONDS = 120

# 字符框超出页面多少 pt 才判定为被裁切（吸收 PDF 取整误差）
_PAGE_EDGE_TOLERANCE_PT = 1.5

# 文字底边低于这个高度就贴着纸边了：即使没出界，投影时也容易被切
_NEAR_BOTTOM_PT = 10.0
_PDFIUM_LOCK = Lock()
_MIN_MATCHED_PREFIX = 8
_MIN_MISSING_TAIL = 2

# 常见安装位置：Windows 不一定会把 soffice 加进 PATH
_WINDOWS_CANDIDATES = (
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
)


@dataclass(frozen=True)
class RenderedTextIssue:
    """一条渲染级问题：某页某个字符落到了不该在的位置。"""

    page_index: int
    char: str
    left_pt: float
    bottom_pt: float
    right_pt: float
    top_pt: float
    reason: str
    detail: str


def find_soffice() -> str | None:
    """定位 LibreOffice 可执行文件；找不到返回 None。"""
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    for candidate in _WINDOWS_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def render_check_available() -> bool:
    return find_soffice() is not None


def convert_to_pdf(data: bytes, *, timeout: int = CONVERT_TIMEOUT_SECONDS) -> bytes | None:
    """把 PPTX 字节流转成 PDF；没有 LibreOffice 或转换失败时返回 None。"""
    soffice = find_soffice()
    if soffice is None:
        return None

    with tempfile.TemporaryDirectory(prefix="aippt-render-") as workdir:
        source = Path(workdir) / "deck.pptx"
        source.write_bytes(data)
        try:
            subprocess.run(
                [
                    soffice,
                    f"-env:UserInstallation={(Path(workdir) / 'profile').as_uri()}",
                    "--headless",
                    "--norestore",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    workdir,
                    str(source),
                ],
                check=True,
                timeout=timeout,
                capture_output=True,
            )
        except (subprocess.SubprocessError, OSError) as error:
            logger.warning("LibreOffice 转换失败，跳过渲染级检测：%s", error)
            return None

        pdf_path = Path(workdir) / "deck.pdf"
        if not pdf_path.is_file():
            logger.warning("LibreOffice 未产出 PDF，跳过渲染级检测")
            return None
        return pdf_path.read_bytes()


def inspect_text_bounds(
    pdf: bytes, expected: list[list[str]] | None = None
) -> list[RenderedTextIssue]:
    """逐字符检查是否落到页面外，按「页 + 问题类型」聚合后返回。

    只看文字，不看装饰：氛围层的光晕本来就要出血到画布边缘，
    把它算成溢出会让每一页都报警。

    聚合是必要的：一段被裁掉的文字会产生几十个字符级命中，
    逐条上报只会把质量问题淹没。
    """
    import pypdfium2 as pdfium

    raw: list[RenderedTextIssue] = []
    clipped: list[RenderedTextIssue] = []
    document = pdfium.PdfDocument(pdf)
    try:
        if expected is not None and len(document) != len(expected):
            raise ValueError("渲染页数与 PPTX 不一致")
        for page_index in range(len(document)):
            page = document[page_index]
            width_pt, height_pt = page.get_size()
            textpage = page.get_textpage()
            try:
                if expected is not None:
                    actual = _normalize_text(textpage.get_text_bounded(0, 0, width_pt, height_pt))
                    for paragraph in expected[page_index]:
                        tail = _missing_tail(_normalize_text(paragraph), actual)
                        if tail:
                            sample = tail[:24]
                            clipped.append(
                                RenderedTextIssue(
                                    page_index + 1,
                                    sample,
                                    0,
                                    0,
                                    0,
                                    0,
                                    "text_missing_tail",
                                    f"渲染后未显示文字「{sample}」，请调整版式或拆成续页",
                                )
                            )
                            break
                for index in range(textpage.count_chars()):
                    left, bottom, right, top = textpage.get_charbox(index)
                    char = textpage.get_text_range(index, 1)
                    if not char.strip():
                        continue
                    reason = _classify(left, bottom, right, top, width_pt, height_pt)
                    if reason is None:
                        continue
                    raw.append(
                        RenderedTextIssue(
                            page_index=page_index + 1,
                            char=char,
                            left_pt=left,
                            bottom_pt=bottom,
                            right_pt=right,
                            top_pt=top,
                            reason=reason,
                            detail="",
                        )
                    )
            finally:
                textpage.close()
            page.close()
    finally:
        document.close()

    clipped_pages = {item.page_index for item in clipped}
    return clipped + [
        item
        for item in _aggregate(raw)
        if item.reason != "text_outside_page" or item.page_index not in clipped_pages
    ]


def _normalize_text(text: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFKC", text) if char.isalnum())


def _missing_tail(expected: str, actual: str) -> str:
    """Only flag a missing tail when the rendered prefix identifies the paragraph."""
    if len(expected) < _MIN_MATCHED_PREFIX + _MIN_MISSING_TAIL or expected in actual:
        return ""
    prefix = expected[:_MIN_MATCHED_PREFIX]
    longest = 0
    start = actual.find(prefix)
    while start != -1:
        end = len(prefix)
        while end < len(expected) and actual[start + end : start + end + 1] == expected[end]:
            end += 1
        longest = max(longest, end)
        start = actual.find(prefix, start + 1)
    tail = expected[longest:]
    if longest and len(tail) >= _MIN_MISSING_TAIL and tail not in actual:
        return tail
    return ""


def _classify(
    left: float,
    bottom: float,
    right: float,
    top: float,
    width_pt: float,
    height_pt: float,
) -> str | None:
    if (
        left < -_PAGE_EDGE_TOLERANCE_PT
        or bottom < -_PAGE_EDGE_TOLERANCE_PT
        or right > width_pt + _PAGE_EDGE_TOLERANCE_PT
        or top > height_pt + _PAGE_EDGE_TOLERANCE_PT
    ):
        return "text_outside_page"
    if bottom < _NEAR_BOTTOM_PT:
        return "text_near_bottom"
    return None


def _aggregate(raw: list[RenderedTextIssue]) -> list[RenderedTextIssue]:
    groups: dict[tuple[int, str], list[RenderedTextIssue]] = {}
    for item in raw:
        groups.setdefault((item.page_index, item.reason), []).append(item)

    aggregated: list[RenderedTextIssue] = []
    for (page_index, reason), items in groups.items():
        first = items[0]
        sample = first.char if first.char.strip() else "字符"
        if reason == "text_outside_page":
            detail = (
                f"第 {page_index} 页有 {len(items)} 个字符被画到页面外"
                f"（如「{sample}」位于 {first.left_pt:.0f},{first.bottom_pt:.0f}），导出后会被裁切"
            )
        else:
            detail = (
                f"第 {page_index} 页有 {len(items)} 个字符贴到页面底边"
                f"（最低距底 {min(item.bottom_pt for item in items):.0f} pt），建议留出边距"
            )
        aggregated.append(
            RenderedTextIssue(
                page_index=page_index,
                char=sample,
                left_pt=first.left_pt,
                bottom_pt=first.bottom_pt,
                right_pt=first.right_pt,
                top_pt=first.top_pt,
                reason=reason,
                detail=detail,
            )
        )
    return aggregated


def run_render_check(data: bytes) -> list[RenderedTextIssue] | None:
    """转 PDF，检查渲染文字边界与截断段落；不可用时返回 None。"""
    pdf = convert_to_pdf(data)
    if pdf is None:
        return None
    try:
        expected = [
            [
                paragraph.text
                for shape in slide.shapes
                if shape.has_text_frame
                for paragraph in shape.text_frame.paragraphs
                if paragraph.text.strip()
            ]
            for slide in Presentation(BytesIO(data)).slides
        ]
        with _PDFIUM_LOCK:
            return inspect_text_bounds(pdf, expected)
    except Exception:
        logger.exception("无法核对 PPTX 渲染结果")
        return None
