"""Multi-format knowledge-base document parsers using existing project dependencies.

Supports:
- Excel (.xlsx) -> per-sheet Markdown pipe tables (openpyxl, bounded rows/cols)
- PowerPoint (.pptx) -> slide headings, body text, tables & speaker notes (zipfile + lxml)
- HTML (.html / .htm) -> cleaned Markdown (reuses ``web_extract.extract_web_content``)
- Images (.png/.jpg/.jpeg/.webp/.bmp/.gif) -> OCR (file_parser) + optional VLM (vision_bridge)
- PDF (.pdf) -> text extraction with per-page scanned-image OCR/VLM fallback (pypdf)
"""

from __future__ import annotations

import base64
import io
import mimetypes
import os
import posixpath
import re
import tempfile
import zipfile
from contextlib import suppress
from typing import Any, Callable

from .file_parser import (
    MAX_IMAGE_PIXELS,
    MAX_PDF_FILE_BYTES,
    MAX_PDF_PAGES,
    recognize_image_text,
    validate_zip_archive,
)

MAX_EXCEL_SHEETS = 20
MAX_EXCEL_ROWS_PER_SHEET = 500
MAX_EXCEL_COLS = 40
MAX_PPTX_SLIDES = 200
MAX_PDF_SCAN_OCR_PAGES = 20
MAX_PDF_SCAN_IMAGE_BYTES = 15 * 1024 * 1024
MIN_PDF_PAGE_TEXT_CHARS = 20

IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "webp", "bmp", "gif"})

OcrFn = Callable[[str], str | None]
VlmDescriberFn = Callable[[bytes, str, str], str | None]

_SLIDE_XML_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_PPTX_NS = {
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}


def _escape_md_cell(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text.replace("|", "\\|")


def _rows_to_markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    if width == 0:
        return ""
    padded = [r + [""] * (width - len(r)) for r in rows]
    header = "| " + " | ".join(padded[0]) + " |"
    sep = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join([header, sep, *body])


def extract_xlsx_text(
    content: bytes,
    *,
    max_sheets: int = MAX_EXCEL_SHEETS,
    max_rows_per_sheet: int = MAX_EXCEL_ROWS_PER_SHEET,
    max_cols: int = MAX_EXCEL_COLS,
) -> str:
    """Extract multi-sheet Excel (.xlsx) workbooks as bounded Markdown pipe tables."""
    validate_zip_archive(content)
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    sections: list[str] = []
    try:
        sheet_names = list(wb.sheetnames or [])[:max_sheets]
        total_sheets = len(wb.sheetnames or [])
        for sheet_name in sheet_names:
            ws = wb[sheet_name]
            rows: list[list[str]] = []
            truncated_rows = False
            for raw_row in ws.iter_rows(values_only=True):
                cells = [_escape_md_cell(v) for v in raw_row[:max_cols]]
                if not any(cells):
                    continue
                if len(rows) >= max_rows_per_sheet:
                    truncated_rows = True
                    break
                rows.append(cells)
            if not rows:
                continue
            table_md = _rows_to_markdown_table(rows)
            block = [f"## Sheet: {sheet_name}", "", table_md]
            if truncated_rows:
                block.append("")
                block.append(
                    f"> 注：该工作表数据超过 {max_rows_per_sheet} 行已截断显示；如需全量聚合统计，请使用 `query_table` 对原文件执行 SQL 查询。"
                )
            sections.append("\n".join(block))
        if total_sheets > max_sheets:
            sections.append(
                f"> 注：工作簿共 {total_sheets} 个工作表，仅索引前 {max_sheets} 个。"
            )
    finally:
        with suppress(Exception):
            wb.close()
    return "\n\n".join(sections)


def _xml_parser():
    from lxml import etree

    return etree.XMLParser(resolve_entities=False, no_network=True, recover=True)


def _extract_a_paragraphs(container: Any) -> list[str]:
    lines: list[str] = []
    for p_el in container.xpath(".//a:p", namespaces=_PPTX_NS):
        texts = [str(t) for t in p_el.xpath(".//a:t/text()", namespaces=_PPTX_NS)]
        joined = "".join(texts).strip()
        if joined:
            lines.append(joined)
    return lines


def _extract_pptx_table(tbl_el: Any) -> str:
    rows: list[list[str]] = []
    for tr_el in tbl_el.xpath("./a:tr", namespaces=_PPTX_NS):
        cells: list[str] = []
        for tc_el in tr_el.xpath("./a:tc", namespaces=_PPTX_NS):
            p_texts = _extract_a_paragraphs(tc_el)
            cells.append(_escape_md_cell(" ".join(p_texts)))
        if any(cells):
            rows.append(cells)
    return _rows_to_markdown_table(rows)


def _resolve_notes_target(archive: zipfile.ZipFile, slide_num: str, parser: Any) -> str | None:
    rels_path = f"ppt/slides/_rels/slide{slide_num}.xml.rels"
    if rels_path not in archive.namelist():
        return None
    from lxml import etree

    try:
        rels_root = etree.fromstring(archive.read(rels_path), parser=parser)
    except Exception:
        return None
    for rel in rels_root:
        rel_type = str(rel.get("Type") or "")
        target = str(rel.get("Target") or "").strip()
        if "notesSlide" not in rel_type or not target:
            continue
        if target.startswith("/"):
            candidate = posixpath.normpath(target.lstrip("/"))
        else:
            candidate = posixpath.normpath(posixpath.join("ppt/slides", target))
        if candidate.startswith("ppt/") and candidate in archive.namelist():
            return candidate
    return None


def extract_pptx_text(content: bytes, *, max_slides: int = MAX_PPTX_SLIDES) -> str:
    """Extract titles, body text, tables, and speaker notes from PowerPoint (.pptx)."""
    validate_zip_archive(content)
    from lxml import etree

    parser = _xml_parser()
    slide_entries: list[tuple[int, str]] = []
    sections: list[str] = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        for name in archive.namelist():
            m = _SLIDE_XML_RE.match(name)
            if m:
                slide_entries.append((int(m.group(1)), name))
        slide_entries.sort(key=lambda item: item[0])
        total_slides = len(slide_entries)
        for slide_num, slide_path in slide_entries[:max_slides]:
            try:
                root = etree.fromstring(archive.read(slide_path), parser=parser)
            except Exception:
                continue
            title_parts: list[str] = []
            body_parts: list[str] = []
            table_blocks: list[str] = []

            for sp_el in root.xpath(".//p:sp", namespaces=_PPTX_NS):
                ph_types = sp_el.xpath(".//p:nvPr/p:ph/@type", namespaces=_PPTX_NS)
                is_title = any(str(t) in {"title", "ctrTitle"} for t in ph_types)
                p_texts = _extract_a_paragraphs(sp_el)
                if not p_texts:
                    continue
                if is_title and not title_parts:
                    title_parts.extend(p_texts)
                else:
                    body_parts.extend(p_texts)

            for tbl_el in root.xpath(".//a:tbl", namespaces=_PPTX_NS):
                md_tbl = _extract_pptx_table(tbl_el)
                if md_tbl:
                    table_blocks.append(md_tbl)

            notes_text: list[str] = []
            notes_path = _resolve_notes_target(archive, str(slide_num), parser)
            if notes_path:
                with suppress(Exception):
                    notes_root = etree.fromstring(archive.read(notes_path), parser=parser)
                    for sp_el in notes_root.xpath(".//p:sp", namespaces=_PPTX_NS):
                        ph_types = sp_el.xpath(".//p:nvPr/p:ph/@type", namespaces=_PPTX_NS)
                        if any(str(t) == "sldNum" for t in ph_types):
                            continue
                        notes_text.extend(_extract_a_paragraphs(sp_el))

            if not title_parts and not body_parts and not table_blocks and not notes_text:
                continue

            heading = (
                f"## Slide {slide_num}: {' '.join(title_parts)}"
                if title_parts
                else f"## Slide {slide_num}"
            )
            block: list[str] = [heading]
            if body_parts:
                block.append("\n".join(body_parts))
            if table_blocks:
                block.extend(table_blocks)
            if notes_text:
                block.append("> 备注：" + " ".join(notes_text))
            sections.append("\n\n".join(block))

        if total_slides > max_slides:
            sections.append(f"> 注：演示文稿共 {total_slides} 页，仅索引前 {max_slides} 页。")
    return "\n\n".join(sections)


def extract_html_text(content: bytes, *, max_chars: int = 2_000_000) -> str:
    """Convert HTML bytes into cleaned Markdown by reusing ``web_extract``."""
    from .web_extract import extract_web_content

    result = extract_web_content(content, content_type="text/html", max_chars=max_chars)
    title = str(result.get("title") or "").strip()
    body = str(result.get("markdown") or result.get("text") or "").strip()
    if title and body and not body.startswith(f"# {title}") and not body.startswith(title):
        return f"# {title}\n\n{body}"
    return body or title


def _default_vlm_describe(image_bytes: bytes, mime_type: str, filename: str) -> str | None:
    try:
        from .bot_manager import bot_manager
        from .vision_bridge import describe_images_with_vlm

        llm_cfg = bot_manager.get_llm_config()
        vision_cfg = getattr(llm_cfg, "vision", None)
        if not vision_cfg or not bool(getattr(vision_cfg, "enabled", False)):
            return None
        b64 = base64.b64encode(image_bytes).decode("ascii")
        data_url = f"data:{mime_type};base64,{b64}"
        desc, _err = describe_images_with_vlm(
            llm_cfg,
            [{"type": "image_url", "image_url": {"url": data_url}}],
            prompt_hint=f"请提取知识库图片《{filename}》中的全部文字、表格、结构关系与关键结论。",
            timeout=35.0,
        )
        return str(desc).strip() if desc else None
    except Exception:
        return None


def _run_ocr_on_bytes(image_bytes: bytes, ext: str, ocr_fn: OcrFn | None) -> str | None:
    runner = ocr_fn if callable(ocr_fn) else lambda path: recognize_image_text(path, max_chars=8000)
    suffix = f".{ext}" if ext else ".png"
    fd, tmp_path = tempfile.mkstemp(prefix="rag_ocr_", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(image_bytes)
        with suppress(OSError):
            os.chmod(tmp_path, 0o600)
        text = runner(tmp_path)
        return str(text).strip() if text and str(text).strip() else None
    except Exception:
        return None
    finally:
        with suppress(OSError):
            os.remove(tmp_path)


def extract_image_text(
    filename: str,
    content: bytes,
    *,
    ocr_fn: OcrFn | None = None,
    vlm_describer: VlmDescriberFn | None = None,
) -> str:
    """Extract text from an image using local OCR and optional VLM vision description."""
    from PIL import Image

    with Image.open(io.BytesIO(content)) as img:
        width, height = img.size
        if width * height > MAX_IMAGE_PIXELS:
            raise ValueError(f"图片像素总量超过 {MAX_IMAGE_PIXELS:,} 限制")
        img_format = str(img.format or "").upper()

    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "png"
    mime_type = mimetypes.guess_type(filename)[0] or f"image/{'jpeg' if ext in {'jpg', 'jpeg'} else ext}"
    ocr_text = _run_ocr_on_bytes(content, ext, ocr_fn)
    vlm_fn = vlm_describer if callable(vlm_describer) else _default_vlm_describe
    vlm_text: str | None = None
    with suppress(Exception):
        raw_vlm = vlm_fn(content, mime_type, filename)
        vlm_text = str(raw_vlm).strip() if raw_vlm and str(raw_vlm).strip() else None

    if not ocr_text and not vlm_text:
        raise ValueError(
            "未能从图片中提取到有效文字或视觉描述；请确认图片清晰或在「系统配置 → 模型配置」开启 VLM 视觉模型"
        )

    parts = [f"# 图片：{filename}（{width}x{height} {img_format or ext.upper()}）"]
    if vlm_text:
        parts.extend(["", "## 视觉内容描述", vlm_text])
    if ocr_text:
        parts.extend(["", "## OCR 文字识别", ocr_text])
    return "\n".join(parts)


def extract_pdf_text(
    content: bytes,
    *,
    ocr_fn: OcrFn | None = None,
    vlm_describer: VlmDescriberFn | None = None,
    max_scan_ocr_pages: int = MAX_PDF_SCAN_OCR_PAGES,
) -> str:
    """Extract PDF text with per-page scanned-image OCR/VLM fallback."""
    import pypdf

    if len(content) > MAX_PDF_FILE_BYTES:
        raise ValueError(f"PDF 文件超过 {MAX_PDF_FILE_BYTES // (1024 * 1024)} MiB 限制")
    reader = pypdf.PdfReader(io.BytesIO(content))
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ValueError(f"PDF 页数超过 {MAX_PDF_PAGES} 页限制")

    pages_out: list[str] = []
    scanned_processed = 0
    vlm_fn = vlm_describer if callable(vlm_describer) else _default_vlm_describe

    for idx, page in enumerate(reader.pages):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        if len(text) >= MIN_PDF_PAGE_TEXT_CHARS:
            pages_out.append(f"--- [第 {idx + 1} 页] ---\n{text}")
            continue

        # Per-page fallback for scanned / image-heavy PDF pages
        recognized = ""
        if scanned_processed < max_scan_ocr_pages:
            try:
                page_images = list(getattr(page, "images", None) or [])
            except Exception:
                page_images = []
            best_img_data: bytes | None = None
            best_img_name = f"page_{idx + 1}.png"
            for img_obj in page_images:
                try:
                    raw_data = bytes(getattr(img_obj, "data", b"") or b"")
                except Exception:
                    continue
                if not raw_data or len(raw_data) > MAX_PDF_SCAN_IMAGE_BYTES:
                    continue
                if best_img_data is None or len(raw_data) > len(best_img_data):
                    best_img_data = raw_data
                    img_name = str(getattr(img_obj, "name", "") or "").strip()
                    if img_name:
                        best_img_name = img_name
            if best_img_data is not None:
                scanned_processed += 1
                img_ext = best_img_name.rsplit(".", 1)[-1].lower() if "." in best_img_name else "png"
                ocr_part = _run_ocr_on_bytes(best_img_data, img_ext, ocr_fn)
                vlm_part: str | None = None
                if not ocr_part:
                    mime_type = mimetypes.guess_type(best_img_name)[0] or "image/png"
                    with suppress(Exception):
                        raw_vlm = vlm_fn(best_img_data, mime_type, best_img_name)
                        vlm_part = str(raw_vlm).strip() if raw_vlm and str(raw_vlm).strip() else None
                recognized = "\n\n".join(p for p in (ocr_part, vlm_part) if p).strip()

        if recognized:
            combined = f"{text}\n\n{recognized}".strip() if text else recognized
            pages_out.append(f"--- [第 {idx + 1} 页（扫描识别）] ---\n{combined}")
        elif text:
            pages_out.append(f"--- [第 {idx + 1} 页] ---\n{text}")

    return "\n\n".join(pages_out)


__all__ = [
    "IMAGE_EXTENSIONS",
    "MAX_EXCEL_COLS",
    "MAX_EXCEL_ROWS_PER_SHEET",
    "MAX_EXCEL_SHEETS",
    "MAX_PDF_SCAN_OCR_PAGES",
    "MAX_PPTX_SLIDES",
    "extract_html_text",
    "extract_image_text",
    "extract_pdf_text",
    "extract_pptx_text",
    "extract_xlsx_text",
]
