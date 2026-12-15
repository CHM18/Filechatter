"""Helpers for loading supported document types into plain text.

Readers fall into three groups:
- rich formats with dedicated parsers: .pdf, .docx, .doc, .xlsx, .pptx
- markup that is stripped to text: .html/.htm
- everything else (plain text, markdown, code, config) read as UTF-8 text

Extensions are organized into categories (Office / Text / Web / Data & Config
/ Code) that the web UI uses to offer grouped, then individual, selection.

OCR (Tesseract, via pytesseract) is an opt-in, per-collection feature: when a
collection has ocr_enabled=True, scanned PDFs (no text layer) and image files
are run through OCR instead of / in addition to their normal reader, and
embedded pictures inside .docx/.pptx/.xlsx are OCR'd inline as well.
"""
from __future__ import annotations

import base64
import hashlib
import html as html_module
import importlib.util
from importlib.metadata import PackageNotFoundError, version
import io
import json
import logging
import re
import shutil
import warnings
from urllib.parse import urlparse
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
import sys
from typing import Any

import requests

import config
from structured_extraction import (
    EXTRACTION_VERSION, companion_paths, file_sha256, read_pdf_units, replace_pdf_body, render_units,
    wrapped_pdf_bytes,
)
from exif_keywords import capture_datetime, derive_exif_keywords, gps_position, locate
from xmp_iptc import dedupe_keywords, deduplicate_against, extract_xmp_iptc, normalize
logger = logging.getLogger(__name__)

try:  # enables HEIC/HEIF in Pillow
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    pass


def _has_module(module_name: str) -> bool:
    return importlib.util.find_spec(module_name) is not None


# ----------------------------------------------------------------------
# OCR (Tesseract via pytesseract) - optional, gated per collection
# ----------------------------------------------------------------------

_MIN_TEXT_LAYER_CHARS = 20  # below this, a PDF page/document is treated as "scanned"
_MAX_OCR_IMAGE_DIMENSION_PX = 3500  # cap OCR input size: bounds runtime/memory on huge scans
_OSD_PROBE_MAX_DIMENSION_PX = 1000  # orientation detection runs on a small downscaled probe
_MIN_EMBEDDED_OCR_IMAGE_DIMENSION_PX = 80
_MIN_OCR_WORD_CONFIDENCE = 50.0
_MIN_SINGLE_WORD_OCR_CONFIDENCE = 70.0


def _has_tesseract_binary() -> bool:
    configured = str(getattr(config, "OCR_TESSERACT_CMD", "") or "").strip()
    if configured:
        return Path(configured).is_file()
    return shutil.which("tesseract") is not None


def is_ocr_available() -> bool:
    """Whether OCR can actually run: pytesseract installed AND the tesseract binary is reachable."""
    return _has_module("pytesseract") and _has_tesseract_binary()


def _configured_tesseract():
    import pytesseract

    configured = str(getattr(config, "OCR_TESSERACT_CMD", "") or "").strip()
    if configured:
        pytesseract.pytesseract.tesseract_cmd = configured
    return pytesseract


def _cap_image_dimensions(image):
    """Downscale oversized images before OCR to bound runtime/memory (e.g. huge historical scans)."""
    if max(image.size) > _MAX_OCR_IMAGE_DIMENSION_PX:
        scale = _MAX_OCR_IMAGE_DIMENSION_PX / max(image.size)
        new_size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
        return image.resize(new_size)
    return image


def _correct_orientation(pytesseract, image):
    """Cheap OSD pass on a small downscaled probe to auto-correct sideways/upside-down scans."""
    probe = image
    if max(image.size) > _OSD_PROBE_MAX_DIMENSION_PX:
        scale = _OSD_PROBE_MAX_DIMENSION_PX / max(image.size)
        probe = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    try:
        osd = pytesseract.image_to_osd(probe, output_type=pytesseract.Output.DICT)
        rotation = int(osd.get("rotate", 0)) % 360
    except Exception as exc:
        # OSD needs a minimum amount of legible text; small/blank images routinely fail this.
        logger.debug("OSD orientation detection skipped: %s", exc)
        return image
    return image.rotate(-rotation, expand=True) if rotation else image


def _ocr_pil_image(image) -> str:
    if not is_ocr_available():
        raise RuntimeError(
            "OCR requires the optional dependency 'pytesseract' and a Tesseract OCR "
            "installation on the host (the binary cannot be installed via pip)."
        )
    pytesseract = _configured_tesseract()
    image = _correct_orientation(pytesseract, image)
    from PIL import ImageOps

    image = ImageOps.autocontrast(image.convert("L"))
    if max(image.size) < 1200:
        scale = min(2.0, 1600 / max(image.size))
        image = image.resize((int(image.width * scale), int(image.height * scale)))

    data = pytesseract.image_to_data(
        image,
        lang=config.OCR_LANGUAGE,
        output_type=pytesseract.Output.DICT,
    )
    lines: dict[tuple[str, str, str], list[str]] = {}
    accepted_confidences: list[float] = []
    for index, text in enumerate(data.get("text", [])):
        word = text.strip()
        if not word:
            continue
        try:
            confidence = float(data["conf"][index])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if confidence < _MIN_OCR_WORD_CONFIDENCE:
            continue
        line_key = tuple(
            str(data.get(key, ["0"] * len(data["text"]))[index])
            for key in ("block_num", "par_num", "line_num")
        )
        lines.setdefault(line_key, []).append(word)
        accepted_confidences.append(confidence)

    if not accepted_confidences:
        return ""
    if len(accepted_confidences) == 1 and accepted_confidences[0] < _MIN_SINGLE_WORD_OCR_CONFIDENCE:
        return ""
    return "\n".join(" ".join(words) for words in lines.values())


def _ocr_image_bytes(data: bytes) -> str:
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("OCR requires the optional dependency 'Pillow'.") from exc
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as image:
            rgb = _cap_image_dimensions(image.convert("RGB"))
    return _ocr_pil_image(rgb)


# ----------------------------------------------------------------------
# Readers
# ----------------------------------------------------------------------


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def _read_html(path: Path) -> str:
    raw = path.read_text(encoding="utf-8", errors="ignore")
    raw = _SCRIPT_STYLE_RE.sub(" ", raw)
    text = html_module.unescape(_TAG_RE.sub(" ", raw))
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("Reading .pdf files requires the optional dependency 'pypdf'.") from exc
    reader = PdfReader(str(path))
    return "\n\n".join((page.extract_text() or "") for page in reader.pages)


def _read_pdf_with_ocr(path: Path, text_pages: list[str]) -> tuple[str, dict[str, Any]]:
    """OCR pages that need it: fully rasterize pages with no usable text layer, and
    additionally OCR any embedded raster images on otherwise-text pages (e.g. a
    background photo of a bill with a thin real text layer on top of it), without
    re-rendering/re-OCRing the whole page in that second case."""
    try:
        import fitz  # PyMuPDF
    except ImportError as exc:
        raise RuntimeError("Scanned-PDF OCR requires the optional dependency 'pymupdf'.") from exc

    parts: list[str] = []
    ocr_pages = 0
    ocr_image_count = 0
    page_results: list[dict[str, Any]] = []
    payload = wrapped_pdf_bytes(path)
    document = fitz.open(stream=payload, filetype="pdf") if payload is not None else fitz.open(str(path))
    try:
        for index, page in enumerate(document):
            seen_image_hashes: set[str] = set()
            existing_text = text_pages[index] if index < len(text_pages) else ""
            if len(existing_text.strip()) < _MIN_TEXT_LAYER_CHARS:
                # Likely a fully scanned page: OCR the whole rendered page. Cap the
                # render DPI so physically large pages (e.g. historical A3 scans)
                # don't blow up into huge, slow-to-OCR pixmaps.
                long_side_inches = max(page.rect.width, page.rect.height) / 72.0
                dpi = 300
                if long_side_inches > 0:
                    dpi = max(100, min(300, int(_MAX_OCR_IMAGE_DIMENSION_PX / long_side_inches)))
                pixmap = page.get_pixmap(dpi=dpi)
                try:
                    ocr_text = _ocr_image_bytes(pixmap.tobytes("png"))
                except Exception as exc:
                    raise RuntimeError(f"OCR failed on {path} page {index + 1}: {exc}") from exc
                ocr_pages += 1
                parts.append(ocr_text)
                page_results.append({"text": ocr_text, "extraction_method": "ocr", "ocr_used": True})
                continue

            # Page already has a usable text layer; only OCR embedded raster
            # images (e.g. a background photo) to catch any extra text in them.
            page_parts = [existing_text]
            for image_info in page.get_images(full=True):
                xref = image_info[0]
                if max(image_info[2], image_info[3]) < _MIN_EMBEDDED_OCR_IMAGE_DIMENSION_PX:
                    continue
                try:
                    image_bytes = document.extract_image(xref)["image"]
                    image_hash = hashlib.sha256(image_bytes).hexdigest()
                    if image_hash in seen_image_hashes:
                        continue
                    seen_image_hashes.add(image_hash)
                    ocr_text = _ocr_image_bytes(image_bytes)
                except Exception as exc:
                    raise RuntimeError(
                        f"Embedded-image OCR failed on {path} page {index + 1}: {exc}"
                    ) from exc
                if ocr_text:
                    ocr_image_count += 1
                    page_parts.append(f"[Image OCR]: {ocr_text}")
            parts.append("\n".join(page_parts))
            page_results.append({
                "text": parts[-1], "extraction_method": "mixed" if len(page_parts) > 1 else "pypdf_layout",
                "ocr_used": len(page_parts) > 1,
            })
    finally:
        document.close()

    metadata: dict[str, Any] = {}
    if ocr_pages or ocr_image_count:
        metadata = {
            "extraction_method": "ocr" if ocr_pages == len(parts) and not ocr_image_count else "mixed",
            "ocr_used": True,
            "ocr_language": config.OCR_LANGUAGE,
            "ocr_pages": ocr_pages,
            "ocr_image_count": ocr_image_count,
        }
    metadata["page_results"] = page_results
    return "\n\n".join(parts), metadata


def _classify_empty_pdf_pages(path: Path, pages: list[dict[str, Any]]) -> None:
    candidates = [page for page in pages if not page["text"].strip()]
    if not candidates:
        return
    for page in candidates:
        page["page_status"] = "review_required"
        page["page_status_reason"] = "No text detected; page requires review."
    try:
        import fitz

        payload = wrapped_pdf_bytes(path)
        with (fitz.open(stream=payload, filetype="pdf") if payload is not None
              else fitz.open(str(path))) as document:
            if len(document) != len(pages):
                raise ValueError(f"PDF page count mismatch: {len(pages)} extracted, {len(document)} rendered")
            for unit in candidates:
                if (unit.get("error") or unit.get("extraction_warnings")
                        or unit.get("original_text", "").strip()):
                    continue
                page = document[unit["page"] - 1]
                if (page.get_bboxlog() or page.get_images(full=True) or page.get_links()
                        or any(page.annots() or ()) or any(page.widgets() or ())):
                    unit["page_status_reason"] = "No text detected; PDF contains page objects."
                    continue
                long_side = max(page.rect.width, page.rect.height)
                if long_side <= 0:
                    raise ValueError(f"Invalid dimensions for PDF page {unit['page']}")
                scale = min(150 / 72, _MAX_OCR_IMAGE_DIMENSION_PX / long_side)
                pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB,
                                         alpha=False, annots=True)
                pixels = pixmap.samples
                if pixels and pixels.count(255) == len(pixels):
                    unit["page_status"] = "blank"
                    unit["page_status_reason"] = "No PDF page objects; rendered page is uniformly white."
                    unit["page_status_method"] = "pdf_objects_and_white_render"
                else:
                    unit["page_status_reason"] = "No text detected; rendered page is not uniformly white."
    except Exception as exc:
        logger.warning("Cannot assess empty PDF pages in %s: %s", path, exc)
        for unit in candidates:
            if unit["page_status"] != "blank":
                unit["page_status_reason"] = f"Page assessment failed; review required: {exc}"


def _read_docx(path: Path, ocr_enabled: bool = False) -> tuple[str, dict[str, Any]]:
    try:
        from docx import Document as DocxDocument
        from docx.oxml.ns import qn
        from docx.text.paragraph import Paragraph
    except ImportError as exc:
        raise RuntimeError("Reading .docx files requires the optional dependency 'python-docx'.") from exc
    document = DocxDocument(str(path))
    use_ocr = ocr_enabled and is_ocr_available()
    ocr_image_count = 0
    mc = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
    w14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
    supported_choice_namespaces = {
        "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
        "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup",
        "http://schemas.microsoft.com/office/word/2010/wordml",
        "http://schemas.openxmlformats.org/drawingml/2006/main",
        "http://schemas.openxmlformats.org/drawingml/2006/picture",
        "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "urn:schemas-microsoft-com:vml",
    }

    def heading_level(element: Any) -> int | None:
        properties = element.find(qn("w:pPr"))
        outline = properties.find(qn("w:outlineLvl")) if properties is not None else None
        if outline is not None:
            value = outline.get(qn("w:val"), "")
            return min(int(value) + 1, 6) if value.isdigit() and int(value) < 9 else None
        style = Paragraph(element, document).style
        seen: set[str] = set()
        while style is not None and style.style_id not in seen:
            seen.add(style.style_id)
            if style.style_id == "Title":
                return 1
            properties = style.element.find(qn("w:pPr"))
            outline = properties.find(qn("w:outlineLvl")) if properties is not None else None
            if outline is not None:
                value = outline.get(qn("w:val"), "")
                return min(int(value) + 1, 6) if value.isdigit() and int(value) < 9 else None
            style = style.base_style
        return None

    def checkbox_state(element: Any, tag: str, attribute: str) -> str:
        checked = element.find(tag)
        value = checked.get(attribute, "1") if checked is not None else "0"
        return "[ ]" if value.lower() in {"0", "false", "off"} else "[x]"

    def render(element: Any, part: Any) -> str:
        nonlocal ocr_image_count
        tag = element.tag
        if tag in {qn("w:pPr"), qn("w:rPr"), qn("w:tblPr"), qn("w:trPr"),
                   qn("w:tcPr"), qn("w:sdtPr"), qn("w:del"), qn("w:moveFrom"),
                   qn("w:instrText"), qn("w:delText")}:
            return ""
        if tag == mc + "AlternateContent":
            # Modern drawings often have a VML copy: consume exactly one branch.
            for choice in element.findall(mc + "Choice"):
                required = choice.get("Requires", "").split()
                if required and all(choice.nsmap.get(prefix) in supported_choice_namespaces for prefix in required):
                    return render(choice, part)
            fallback = element.find(mc + "Fallback")
            if fallback is not None:
                return render(fallback, part)
            logger.warning("No supported DOCX alternate-content branch in %s", path)
            return ""
        if tag in {qn("w:t"), qn("a:t")}:
            return element.text or ""
        if tag == qn("w:tab"):
            return "\t"
        if tag in {qn("w:br"), qn("w:cr")}:
            return "\n"
        if tag == qn("w:noBreakHyphen"):
            return "-"
        if tag == qn("w:checkBox"):
            checked = element.find(qn("w:checked"))
            state_tag = "w:checked" if checked is not None else "w:default"
            return checkbox_state(element, qn(state_tag), qn("w:val")) + " "
        if tag == qn("a:blip") and use_ocr:
            relationship_id = element.get(qn("r:embed"))
            if not relationship_id:
                return ""
            try:
                image_part = part.related_parts[relationship_id]
                ocr_text = _ocr_image_bytes(image_part.blob)
            except Exception as exc:
                raise RuntimeError(f"Embedded-image OCR failed in {path}: {exc}") from exc
            if ocr_text:
                ocr_image_count += 1
                return f"\n\n[Image OCR]: {ocr_text}\n\n"
            return ""
        if tag == qn("w:sdt"):
            content = element.find(qn("w:sdtContent"))
            text = render(content, part) if content is not None else ""
            checkbox = element.find(f"{qn('w:sdtPr')}/{w14}checkbox")
            if checkbox is not None:
                # Word usually stores a display glyph as well as the state.
                state = checkbox_state(checkbox, w14 + "checked", w14 + "val")
                text = re.sub("[\u2610\u2611\u2612]", "", text)
                return state + " " + text.lstrip()
            return text
        if tag == qn("w:tr"):
            cells = [render(child, part).strip() for child in element
                     if child.tag != qn("w:trPr")]
            return (" | ".join(cells) + "\n\n") if any(cells) else ""
        text = "".join(render(child, part) for child in element)
        if tag in {qn("w:p"), qn("a:p")}:
            text = text.strip()
            if not text:
                return ""
            level = heading_level(element) if tag == qn("w:p") else None
            if level is not None:
                text = "#" * level + " " + text
            return text + "\n\n"
        if tag == qn("w:tc"):
            return text.strip()
        if tag == qn("w:txbxContent") and text.strip():
            return "\n\n" + text
        return text

    parts = [render(document.element.body, document.part).strip()]
    # Linked sections share header/footer parts; visit each relationship only once.
    seen_parts: set[str] = set()
    for relationship in document.part.rels.values():
        if relationship.reltype.rsplit("/", 1)[-1] not in {"header", "footer"} or relationship.is_external:
            continue
        part = relationship.target_part
        if str(part.partname) in seen_parts:
            continue
        seen_parts.add(str(part.partname))
        text = render(part.element, part).strip()
        if text:
            label = relationship.reltype.rsplit("/", 1)[-1].title()
            parts.append(f"# {label}\n\n{text}")

    metadata: dict[str, Any] = {}
    if ocr_image_count:
        metadata = {
            "extraction_method": "mixed",
            "ocr_used": True,
            "ocr_language": config.OCR_LANGUAGE,
            "ocr_image_count": ocr_image_count,
        }
    return "\n\n".join(parts), metadata


def _read_doc(path: Path) -> str:
    try:
        import win32com.client  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("Reading .doc files requires pywin32 and Microsoft Word on Windows.") from exc
    word = win32com.client.Dispatch("Word.Application")
    word.Visible = False
    word.DisplayAlerts = 0
    document = None
    try:
        document = word.Documents.Open(str(path.resolve()))
        return document.Content.Text
    finally:
        if document is not None:
            document.Close(False)
        word.Quit()


def _read_xlsx(path: Path, ocr_enabled: bool = False) -> tuple[str, dict[str, Any]]:
    try:
        import openpyxl
    except ImportError as exc:
        raise RuntimeError("Reading .xlsx files requires the optional dependency 'openpyxl'.") from exc

    # read_only mode is faster but doesn't expose embedded images, so only pay
    # for a full-load pass when OCR was actually requested and is available.
    use_ocr = ocr_enabled and is_ocr_available()
    workbook = openpyxl.load_workbook(str(path), read_only=not use_ocr, data_only=True)
    parts: list[str] = []
    ocr_image_count = 0
    try:
        for worksheet in workbook.worksheets:
            parts.append(f"# Sheet: {worksheet.title}")
            images_by_row: dict[int, list[Any]] = {}
            if use_ocr:
                for image in getattr(worksheet, "_images", []):
                    anchor_row = getattr(getattr(image, "anchor", None), "_from", None)
                    row_index = getattr(anchor_row, "row", None)
                    images_by_row.setdefault(row_index if row_index is not None else -1, []).append(image)

            for row_index, row in enumerate(worksheet.iter_rows(values_only=True)):
                cells = [str(cell) for cell in row if cell is not None]
                if cells:
                    parts.append(" | ".join(cells))
                for image in images_by_row.pop(row_index, []):
                    try:
                        ocr_text = _ocr_image_bytes(image._data())
                    except Exception as exc:
                        raise RuntimeError(f"Embedded-image OCR failed in {path}: {exc}") from exc
                    if ocr_text:
                        ocr_image_count += 1
                        parts.append(f"[Image OCR @ row {row_index + 1}]: {ocr_text}")
            # Images anchored beyond the last data row (or with an unknown anchor).
            for remaining in images_by_row.values():
                for image in remaining:
                    try:
                        ocr_text = _ocr_image_bytes(image._data())
                    except Exception as exc:
                        raise RuntimeError(f"Embedded-image OCR failed in {path}: {exc}") from exc
                    if ocr_text:
                        ocr_image_count += 1
                        parts.append(f"[Image OCR]: {ocr_text}")
    finally:
        workbook.close()

    metadata: dict[str, Any] = {}
    if ocr_image_count:
        metadata = {
            "extraction_method": "mixed",
            "ocr_used": True,
            "ocr_language": config.OCR_LANGUAGE,
            "ocr_image_count": ocr_image_count,
        }
    return "\n".join(parts), metadata


def _read_pptx(path: Path, ocr_enabled: bool = False) -> tuple[str, dict[str, Any]]:
    try:
        from pptx import Presentation
        from pptx.enum.shapes import MSO_SHAPE_TYPE
    except ImportError as exc:
        raise RuntimeError("Reading .pptx files requires the optional dependency 'python-pptx'.") from exc
    presentation = Presentation(str(path))
    parts: list[str] = []
    use_ocr = ocr_enabled and is_ocr_available()
    ocr_image_count = 0
    for index, slide in enumerate(presentation.slides, start=1):
        parts.append(f"# Slide {index}")
        for shape in slide.shapes:
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    text = "".join(run.text for run in paragraph.runs)
                    if text.strip():
                        parts.append(text)
            if shape.has_table:
                for row in shape.table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            if use_ocr and shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    ocr_text = _ocr_image_bytes(shape.image.blob)
                except Exception as exc:
                    raise RuntimeError(f"Embedded-image OCR failed in {path}: {exc}") from exc
                if ocr_text:
                    ocr_image_count += 1
                    parts.append(f"[Image OCR]: {ocr_text}")

    metadata: dict[str, Any] = {}
    if ocr_image_count:
        metadata = {
            "extraction_method": "mixed",
            "ocr_used": True,
            "ocr_language": config.OCR_LANGUAGE,
            "ocr_image_count": ocr_image_count,
        }
    return "\n".join(parts), metadata


_IMAGE_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".avif": "image/avif",
    ".heic": "image/heic",
}


def _normalize_base_url(base_url: str | None) -> str:
    value = (base_url or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = f"http://{value.lstrip('/')}"
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return value.rstrip("/")


def _image_bytes_for_vision(path: Path) -> tuple[bytes, str]:
    data = path.read_bytes()
    mime = _IMAGE_MIME.get(path.suffix.lower(), "image/jpeg")
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise RuntimeError("Reading image orientation requires the optional dependency 'Pillow'.") from exc

    max_side = int(config.IMAGE_VISION_MAX_SIDE or 0)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as image:
            orientation = image.getexif().get(274)
            needs_rotation = orientation in range(2, 9)
            needs_resize = max_side > 0 and max(image.size) > max_side
            needs_convert = image.format not in {"JPEG", "PNG", "WEBP"}
            if not needs_rotation and not needs_resize and not needs_convert:
                return data, mime

            source_format = image.format
            corrected = ImageOps.exif_transpose(image) if needs_rotation else image.copy()
            if needs_resize:
                corrected.thumbnail((max_side, max_side), Image.LANCZOS)

            output = io.BytesIO()
            if source_format in {"JPEG", "PNG", "WEBP"}:
                save_format = source_format
                mime = f"image/{save_format.lower()}".replace("jpg", "jpeg")
            else:
                # TIFF/BMP/GIF/... are not reliably accepted by vision servers; PNG is.
                save_format = "PNG"
                mime = "image/png"
            if save_format == "JPEG" and corrected.mode not in {"RGB", "L"}:
                corrected = corrected.convert("RGB")
            elif save_format == "PNG" and corrected.mode not in {"RGB", "RGBA", "L", "LA"}:
                corrected = corrected.convert("RGB")
            save_options: dict[str, Any] = {"format": save_format}
            if save_format == "JPEG":
                save_options["quality"] = 92
            corrected.save(output, **save_options)
            return output.getvalue(), mime


_EXIF_ENUMS: dict[str, dict[int, str]] = {
    "ExposureProgram": {
        0: "not defined", 1: "manual", 2: "normal program", 3: "aperture priority",
        4: "shutter priority", 5: "creative program", 6: "action program",
        7: "portrait mode", 8: "landscape mode",
    },
    "ExposureMode": {0: "auto exposure", 1: "manual exposure", 2: "auto bracket"},
    "SceneCaptureType": {0: "standard", 1: "landscape", 2: "portrait", 3: "night scene"},
    "SubjectDistanceRange": {0: "unknown", 1: "macro", 2: "close view", 3: "distant view"},
}


def _exif_scalar(value: Any) -> Any:
    """Convert Pillow EXIF values (rationals, bytes, tuples) into plain JSON-friendly values."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore").replace("\x00", "").strip()
    if isinstance(value, str):
        return value.replace("\x00", "").strip()
    if isinstance(value, (list, tuple)):
        return [_exif_scalar(item) for item in value]
    if isinstance(value, (int, bool)):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError, ArithmeticError):
        return None if hasattr(value, "denominator") else str(value).strip()
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return round(number, 6)


def _format_exif_value(name: str, value: Any) -> Any:
    value = _exif_scalar(value)
    if value in (None, "", [], ()):
        return None
    if name == "ISOSpeedRatings" and isinstance(value, list):
        value = value[0] if value else None
    if name == "Flash" and isinstance(value, int):
        return "flash fired" if value & 1 else "no flash"
    if name in _EXIF_ENUMS and isinstance(value, int):
        return _EXIF_ENUMS[name].get(value)
    if name == "ExposureTime" and isinstance(value, float) and value > 0:
        return f"1/{round(1 / value)}" if value < 0.5 else f"{value:g}"
    if name in {"GPS:GPSLatitude", "GPS:GPSLongitude"} and isinstance(value, list) and len(value) == 3:
        try:
            degrees, minutes, seconds = (float(part) for part in value)
        except (TypeError, ValueError):
            return None
        return round(degrees + minutes / 60 + seconds / 3600, 6)
    if isinstance(value, list):
        return ", ".join(str(item) for item in value)
    return value


def _extract_image_exif(path: Path) -> dict[str, Any]:
    try:
        from PIL import ExifTags, Image
    except ImportError as exc:
        raise RuntimeError("Reading image EXIF requires the optional dependency 'Pillow'.") from exc

    with Image.open(path) as image:
        raw_exif = image.getexif()
        if not raw_exif:
            return {}

        # Most tags live in sub-IFDs, not in the base IFD0 directory.
        sources: list[tuple[str, dict[int, Any], dict[int, str]]] = [
            ("", dict(raw_exif), ExifTags.TAGS),
        ]
        for prefix, ifd, tag_names in (
            ("", ExifTags.IFD.Exif, ExifTags.TAGS),
            ("GPS:", ExifTags.IFD.GPSInfo, ExifTags.GPSTAGS),
        ):
            try:
                sub_ifd = dict(raw_exif.get_ifd(ifd))
            except Exception:
                sub_ifd = {}
            if sub_ifd:
                sources.append((prefix, sub_ifd, tag_names))

        wanted = set(config.IMAGE_EXIF_FIELDS)
        normalized: dict[str, Any] = {}
        for prefix, entries, tag_names in sources:
            for key, raw_value in entries.items():
                name = f"{prefix}{tag_names.get(key, key)}"
                if name not in wanted or name in normalized:
                    continue
                try:
                    value = _format_exif_value(name, raw_value)
                except Exception:
                    logger.debug("Skipping unreadable EXIF tag %s in %s", name, path, exc_info=True)
                    continue
                if value is not None:
                    normalized[name] = value
        return normalized


IMAGE_PROMPT_VERSION = "2"


def _build_vision_prompt(path: Path, context: str = "") -> str:
    language = str(config.IMAGE_VISION_LANGUAGE or "German").strip()
    prompt = (
        "Analyze this image for retrieval in a local RAG index. Answer in exactly this format:\n"
        f"Headline: a short, factual newspaper-style headline of 6-10 words, in {language}.\n"
        f"Description: a factual description in {language}, 4-8 sentences. Include visible entities, scene, "
        "activities, text shown in the image, and notable colors/objects.\n"
        "Searchable keywords: term one, term two, term three. "
        "Give concise terms for visible entities, scene, activities, readable text and notable colors/objects, "
        "each term in German and in English (e.g. Hund, dog, Strand, beach). "
        "Do not invent details.\n"
    )
    if config.IMAGE_VISION_CONTEXT and context.strip():
        prompt += (
            "\nUnverified context from the file metadata. Describe only what is visible. "
            "Use the context only to resolve ambiguity; do not repeat it and do not mention it "
            f"unless it is visible in the image:\n{context.strip()}\n"
        )
    return prompt


def _vision_sampling() -> dict[str, Any]:
    """Follow the 'Reproducible answers' switch of the chat endpoint (temperature 0 + fixed seed)."""
    try:
        import runtime  # lazy: runtime imports ingest_jobs, which imports this module

        llm = runtime.settings().get()["llm"]
    except Exception:
        return {"temperature": 0.2}
    if llm.get("reproducible"):
        return {"temperature": 0, "seed": int(llm.get("seed", 42))}
    return {"temperature": 0.2}


def _summarize_image_with_llm(path: Path, context: str = "") -> str:
    base_url = _normalize_base_url(config.IMAGE_VISION_BASE_URL)
    if not base_url:
        raise RuntimeError(
            "Image vision base URL is empty or invalid. Set IMAGE_VISION_BASE_URL (or LM_STUDIO_URL)."
        )

    model = str(config.IMAGE_VISION_MODEL or "").strip()
    if not model:
        raise RuntimeError("Image vision model is empty. Set IMAGE_VISION_MODEL.")

    image_data, mime = _image_bytes_for_vision(path)
    encoded = base64.b64encode(image_data).decode("ascii")
    prompt = _build_vision_prompt(path, context)

    headers = {"Content-Type": "application/json"}
    if config.IMAGE_VISION_API_KEY:
        headers["Authorization"] = f"Bearer {config.IMAGE_VISION_API_KEY}"

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{encoded}"},
                    },
                ],
            }
        ],
        "max_tokens": int(config.IMAGE_VISION_MAX_TOKENS),
        **_vision_sampling(),
    }

    try:
        response = requests.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json=payload,
            timeout=max(int(config.IMAGE_VISION_TIMEOUT), 30),
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not analyze image via vision model at {base_url}: {exc}") from exc

    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("Vision model returned no choices.")
    message = (choices[0] or {}).get("message") or {}
    finish_reason = (choices[0] or {}).get("finish_reason")
    content = message.get("content", "")
    if isinstance(content, list):
        content = "\n".join(
            str(item.get("text", "")).strip()
            for item in content
            if isinstance(item, dict) and item.get("type") in {None, "text"}
        )
    summary = re.sub(r"(?is)<think>.*?(</think>|$)", "", str(content or "")).strip()
    if not summary:
        reasoned = bool(message.get("reasoning_content") or message.get("reasoning"))
        hint = ""
        if finish_reason == "length":
            hint = (
                " The token limit was reached"
                + (" while the model was still thinking" if reasoned else "")
                + f"; raise IMAGE_VISION_MAX_TOKENS (now {int(config.IMAGE_VISION_MAX_TOKENS)}),"
                " e.g. to 4000, or disable thinking for this model in LM Studio."
            )
        raise RuntimeError(
            f"Vision model '{model}' returned an empty image summary (finish_reason={finish_reason}).{hint}"
        )
    return summary


def _parse_image_analysis(response: str) -> tuple[str, str, list[str]]:
    """Split a vision response into (headline, description, keywords)."""
    sections = re.split(r"(?im)^\s*searchable keywords\s*:\s*", response, maxsplit=1)
    body = sections[0]
    headline = ""
    match = re.search(r"(?im)^\s*headline\s*:\s*(.+)$", body)
    if match:
        headline = match.group(1).strip(" \t*\"")
        body = body[: match.start()] + body[match.end():]
    description = re.sub(r"(?im)^\s*description\s*:\s*", "", body, count=1).strip()
    keywords: list[str] = []
    if len(sections) > 1:
        seen: set[str] = set()
        for keyword in re.split(r"[,;]", sections[1].splitlines()[0]):
            cleaned = keyword.strip(" \t-*.")
            normalized = cleaned.casefold()
            if cleaned and normalized not in seen:
                keywords.append(cleaned)
                seen.add(normalized)
    return headline, description, keywords


def image_analysis_fingerprint() -> str:
    """Hash of everything that changes the stored analysis; a change triggers re-analysis."""
    parts = [
        IMAGE_PROMPT_VERSION,
        str(config.IMAGE_VISION_MODEL),
        str(config.IMAGE_VISION_MAX_SIDE),
        str(config.IMAGE_VISION_LANGUAGE),
        str(config.IMAGE_VISION_CONTEXT),
        ",".join(config.IMAGE_EXIF_FIELDS),
        ",".join(config.IMAGE_XMP_FIELDS),
        ",".join(config.IMAGE_METADATA_IGNORE_VALUES),
        str(config.IMAGE_EXIF_DERIVE_KEYWORDS),
        ",".join(config.IMAGE_KEYWORD_LANGUAGES),
        str(config.IMAGE_EXIF_GEOCODE),
    ]
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _vision_context(path: Path, exif: dict[str, Any], user_meta: dict[str, Any]) -> str:
    lines: list[str] = []
    moment = capture_datetime(exif) if exif else None
    if moment:
        lines.append(f"Date taken: {moment.date().isoformat()}")
    place = [value for value in (user_meta.get("city"), user_meta.get("country")) if value]
    position = gps_position(exif) if exif else None
    if not place and position and config.IMAGE_EXIF_GEOCODE:
        place = locate(*position)[:3]
    if place:
        lines.append(f"Place: {', '.join(place)}")
    folder = path.parent.name
    if folder and not re.fullmatch(r"[\d\W_]*", folder):
        lines.append(f"Folder name: {folder}")
    return "\n".join(lines)


def _read_image(path: Path) -> tuple[str, dict[str, Any]]:
    exif = _extract_image_exif(path)
    user_meta = extract_xmp_iptc(path)
    analysis = _summarize_image_with_llm(path, context=_vision_context(path, exif, user_meta))
    headline, summary, keywords = _parse_image_analysis(analysis)
    exif = deduplicate_against(
        {key: user_meta.get(key, "") for key in ("title", "description")}, exif
    )
    exif_keywords: list[str] = []
    capture_time = None
    creator_tool = user_meta.get("creator_tool", "")
    if config.IMAGE_EXIF_DERIVE_KEYWORDS and (exif or creator_tool):
        exif_keywords = derive_exif_keywords(exif, creator_tool)
        moment = capture_datetime(exif)
        capture_time = moment.isoformat() if moment else None

    place = [value for value in (user_meta.get("city"), user_meta.get("country")) if value]
    user_keywords, exif_keywords, keywords = dedupe_keywords(
        user_meta.get("keywords", []), [*exif_keywords], [*keywords]
    )
    exif_keywords = [k for k in exif_keywords if normalize(k) not in {normalize(p) for p in place}]
    keywords = [k for k in keywords if normalize(k) not in {normalize(p) for p in place}]

    lines = [
        f"Image file: {path.name}",
        f"Folder: {path.parent.name}",
        f"Full path: {path}",
    ]
    if user_meta.get("title"):
        lines.append(f"Title: {user_meta['title']}")
    if headline:
        lines.append(f"Headline: {headline}")
    if user_meta.get("description"):
        lines.append(f"Description: {user_meta['description']}")
    if user_keywords:
        lines.append(f"Tags: {', '.join(user_keywords)}")
    if user_meta.get("people"):
        lines.append(f"People: {', '.join(user_meta['people'])}")
    if place:
        lines.append(f"Place: {', '.join(place)}")
    lines += ["Vision summary:", summary]
    if keywords:
        lines.append(f"Searchable keywords: {', '.join(keywords)}")
    if exif_keywords:
        lines.append(f"Photo keywords: {', '.join(exif_keywords)}")
    if exif:
        lines.append("EXIF metadata:")
        for key in config.IMAGE_EXIF_FIELDS:
            value = exif.get(key)
            if value not in (None, ""):
                lines.append(f"- {key}: {value}")

    metadata = {
        "content_kind": "image",
        "image_summary": summary,
        "image_headline": headline,
        "image_keywords": keywords,
        "image_exif": exif,
        "image_exif_keywords": exif_keywords,
        "image_capture_time": capture_time,
        "image_title": user_meta.get("title", ""),
        "image_description": user_meta.get("description", ""),
        "image_user_keywords": user_keywords,
        "image_people": user_meta.get("people", []),
        "image_vision_model": config.IMAGE_VISION_MODEL,
        "image_analysis_fingerprint": image_analysis_fingerprint(),
    }
    return "\n".join(lines).strip(), metadata


def _read_image_ocr(path: Path) -> tuple[str, dict[str, Any]]:
    ocr_text = _ocr_pil_image(_open_image_rgb(path))

    lines = [
        f"Image file: {path.name}",
        f"Folder: {path.parent.name}",
        f"Full path: {path}",
        "OCR text:",
        ocr_text or "(no text detected)",
    ]

    metadata = {
        "content_kind": "image",
        "extraction_method": "ocr",
        "ocr_used": True,
        "ocr_language": config.OCR_LANGUAGE,
    }
    return "\n".join(lines).strip(), metadata


def _open_image_rgb(path: Path):
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("OCR requires the optional dependency 'Pillow'.") from exc
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
        with Image.open(path) as image:
            return _cap_image_dimensions(image.convert("RGB"))


# ----------------------------------------------------------------------
# Categories and reader registry
# ----------------------------------------------------------------------

FILE_TYPE_CATEGORIES: dict[str, list[str]] = {
    "Office": [".pdf", ".docx", ".doc", ".xlsx", ".pptx"],
    "Images": [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif", ".heic"],
    "Text": [".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".log"],
    "Web": [".html", ".htm", ".xml", ".css", ".scss", ".vue", ".svelte"],
    "Data & Config": [".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf"],
    "Code": [
        ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".java", ".c", ".cc",
        ".cpp", ".cxx", ".h", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".sh",
        ".bash", ".zsh", ".ps1", ".psm1", ".sql", ".swift", ".kt", ".kts", ".dart",
        ".scala", ".lua", ".pl", ".pm", ".r", ".groovy", ".gradle",
    ],
}

# Dedicated parsers; everything else in the catalog is read as plain text.
# Note: load_document() special-cases .pdf/.docx/.xlsx/.pptx directly (for OCR
# support) rather than calling through this dict; it stays here only for
# SUPPORTED_EXTENSIONS/availability bookkeeping below.
_SPECIAL_READERS = {
    ".pdf": _read_pdf,
    ".docx": _read_docx,
    ".doc": _read_doc,
    ".xlsx": _read_xlsx,
    ".pptx": _read_pptx,
    ".html": _read_html,
    ".htm": _read_html,
}

READERS: dict[str, Any] = {}
for _category, _extensions in FILE_TYPE_CATEGORIES.items():
    for _extension in _extensions:
        READERS[_extension] = _SPECIAL_READERS.get(_extension, _read_text)

SUPPORTED_EXTENSIONS = set(READERS)

# Optional-dependency requirements per extension (absent => always available).
_OPTIONAL_DEPENDENCIES: dict[str, tuple[str, str]] = {
    ".pdf": ("pypdf", "pypdf"),
    ".docx": ("python-docx", "docx"),
    ".doc": ("pywin32 + Microsoft Word (Windows)", "win32com"),
    ".xlsx": ("openpyxl", "openpyxl"),
    ".pptx": ("python-pptx", "pptx"),
    ".jpg": ("Pillow", "PIL"),
    ".jpeg": ("Pillow", "PIL"),
    ".png": ("Pillow", "PIL"),
    ".webp": ("Pillow", "PIL"),
    ".gif": ("Pillow", "PIL"),
    ".bmp": ("Pillow", "PIL"),
    ".tif": ("Pillow", "PIL"),
    ".tiff": ("Pillow", "PIL"),
    ".avif": ("Pillow", "PIL"),
    ".heic": ("Pillow", "PIL"),
}

CODE_EXTENSIONS = set(FILE_TYPE_CATEGORIES["Code"]) | set(FILE_TYPE_CATEGORIES["Data & Config"])
CODE_FILENAMES = {"dockerfile", "makefile"}


@dataclass(slots=True)
class LoadedDocument:
    path: Path
    content: str
    metadata: dict[str, Any]
    units: list[dict[str, Any]] = field(default_factory=list)
    pdf_pages: list[dict[str, Any]] = field(default_factory=list)
    dependencies: list[dict[str, str]] = field(default_factory=list)


def _extension_available(extension: str) -> bool:
    dependency = _OPTIONAL_DEPENDENCIES.get(extension)
    if dependency is None:
        return True
    if extension == ".doc":
        return sys.platform.startswith("win") and _has_module("win32com")
    return _has_module(dependency[1])


def get_document_support_status() -> dict[str, dict[str, Any]]:
    """Per-extension readiness (used by the get_document_support tool)."""
    category_of = {ext: cat for cat, exts in FILE_TYPE_CATEGORIES.items() for ext in exts}
    support: dict[str, dict[str, Any]] = {}
    for extension in sorted(SUPPORTED_EXTENSIONS):
        dependency = _OPTIONAL_DEPENDENCIES.get(extension)
        available = _extension_available(extension)
        support[extension] = {
            "available": available,
            "dependency": dependency[0] if dependency else None,
            "category": category_of.get(extension, "Other"),
            "message": (
                "Ready."
                if available
                else f"Requires the optional dependency '{dependency[0]}'."
                if dependency
                else "Ready."
            ),
            "status": "ready" if available else "missing_dependency",
        }
    return support


def file_type_catalog() -> list[dict[str, Any]]:
    """Categories with per-extension availability, for the UI selector."""
    catalog: list[dict[str, Any]] = []
    for category, extensions in FILE_TYPE_CATEGORIES.items():
        catalog.append(
            {
                "category": category,
                "extensions": [
                    {
                        "ext": extension,
                        "available": _extension_available(extension),
                        "dependency": (
                            _OPTIONAL_DEPENDENCIES[extension][0]
                            if extension in _OPTIONAL_DEPENDENCIES
                            else None
                        ),
                    }
                    for extension in extensions
                ],
            }
        )
    return catalog


def is_supported_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS


def infer_collection_name(path: Path) -> str:
    resolved_path = path.expanduser().resolve()
    name = resolved_path.name.lower()
    if name in CODE_FILENAMES or resolved_path.suffix.lower() in CODE_EXTENSIONS:
        return "code"
    return "documentation"


def _file_sha256(path: Path) -> str:
    return file_sha256(path)


def load_document(path: Path, *, ocr_enabled: bool = False) -> LoadedDocument:
    resolved_path = path.expanduser().resolve()
    if not is_supported_file(resolved_path):
        raise ValueError(f"Unsupported file type: {resolved_path.suffix or '<none>'}")

    extension = resolved_path.suffix.lower()
    fingerprinted = extension in {".pdf", ".docx", ".xlsx", ".pptx"} or extension in FILE_TYPE_CATEGORIES["Images"]
    source_hash = _file_sha256(resolved_path) if fingerprinted else None
    extra_metadata: dict[str, Any] = {}
    use_ocr = ocr_enabled and is_ocr_available()
    units: list[dict[str, Any]] = []
    pdf_pages: list[dict[str, Any]] = []
    dependencies: list[dict[str, str]] = []

    if extension in FILE_TYPE_CATEGORIES["Images"]:
        if use_ocr:
            content, extra_metadata = _read_image_ocr(resolved_path)
        else:
            content, extra_metadata = _read_image(resolved_path)
            if ocr_enabled:
                extra_metadata["ocr_requested_but_unavailable"] = True
    elif extension == ".pdf":
        if ocr_enabled and not use_ocr:
            raise RuntimeError(f"OCR requested for {resolved_path}, but Tesseract or pytesseract is unavailable")
        try:
            pdf_pages = read_pdf_units(resolved_path)
        except Exception as exc:
            logger.warning("PDF extraction failed for %s: %s", resolved_path, exc)
            extra_metadata["pdf_extraction_error"] = str(exc)
        units = [dict(page) for page in pdf_pages]
        if use_ocr and units:
            text_pages = ["" if page.get("error") or page.get("extraction_warnings") else page["text"]
                          for page in units]
            _, ocr_metadata = _read_pdf_with_ocr(resolved_path, text_pages)
            for unit, result in zip(units, ocr_metadata.pop("page_results"), strict=True):
                if result["ocr_used"]:
                    unit["original_text"] = unit["text"]
                    unit["ocr_language"] = config.OCR_LANGUAGE
                unit.update(result)
                if result["extraction_method"] == "ocr" and result["text"].strip():
                    unit["original_extraction_warnings"] = unit.pop("extraction_warnings", [])
                    if unit.get("error") and not unit["error"].startswith("Hyperlink extraction failed"):
                        unit["original_error"] = unit.pop("error")
                elif result["extraction_method"] == "ocr" and unit.get("original_text", "").strip():
                    unit["text"] = unit["original_text"]
                    unit["page_status"] = "review_required"
                    unit["page_status_reason"] = "OCR found no text; original text layer retained for review."
            extra_metadata.update(ocr_metadata)
        _classify_empty_pdf_pages(resolved_path, units)
        # Preserve physical PDF evidence separately from an Office replacement body.
        pdf_pages = [dict(page) for page in units]
        if pdf_pages and pdf_pages[0].get("pdf_recovery"):
            extra_metadata["pdf_recovery"] = pdf_pages[0]["pdf_recovery"]
        units, fallback, dependencies = replace_pdf_body(resolved_path, units)
        if fallback:
            extra_metadata["body_fallback"] = fallback
            extra_metadata["extraction_method"] = "pypdf_cover_office_body"
        extra_metadata.setdefault("extraction_method", "pypdf_layout")
        failed = [unit for unit in units if unit.get("error")
                  or (not unit["text"].strip() and unit.get("page_status") not in {"blank", "review_required"})]
        blank_pages = [str(page["page"]) for page in pdf_pages if page.get("page_status") == "blank"]
        review_pages = [str(unit["page"]) for unit in units if unit.get("page_status") == "review_required"]
        if not units or failed:
            locations = ", ".join(
                str(unit.get("source_location") or f"PDF page {unit['page']}")
                + (f" (text not detected: review required; {unit['page_status_reason']})"
                   if unit.get("page_status") == "review_required" else "")
                for unit in failed)
            if not units and extra_metadata.get("pdf_extraction_error"):
                locations = extra_metadata["pdf_extraction_error"]
            if blank_pages:
                locations += f"; blank PDF pages: {', '.join(blank_pages)}"
            raise ValueError(f"Document contains unassessed/failed text units: {resolved_path}: {locations}")
        if not any(unit["text"].strip() for unit in units):
            details = []
            if blank_pages:
                details.append(f"blank PDF pages: {', '.join(blank_pages)}")
            if review_pages:
                details.append(f"text not detected; review required on PDF pages: {', '.join(review_pages)}")
            raise ValueError(f"Document contains unassessed/failed text units: {resolved_path}: "
                             f"No extractable text; {'; '.join(details)}")
        page_statuses = [
            {"page": page["page"], "status": page["page_status"], "reason": page["page_status_reason"],
             **({"method": page["page_status_method"]} if page.get("page_status_method") else {})}
            for page in pdf_pages if page.get("page_status")
        ]
        if page_statuses:
            extra_metadata["pdf_page_statuses"] = page_statuses
        if review_pages:
            extra_metadata["extraction_status"] = "incomplete"
            extra_metadata["pdf_review_pages"] = [int(page) for page in review_pages]
        extra_metadata["extraction_warnings"] = [
            {"page": unit.get("page"), "message": warning}
            for unit in pdf_pages for warning in unit.get("extraction_warnings", [])
        ]
        body = render_units(units)
        content = (
            f"Source file: {resolved_path.name}\n"
            f"Source folder: {resolved_path.parent.name}\n"
            f"Full path: {resolved_path}\n"
            + (f"WARNING: Incomplete extraction; PDF pages require review: {', '.join(review_pages)}.\n"
               if review_pages else "")
            + "\n"
            f"{body.strip()}"
        ).strip()
    elif extension in (".docx", ".xlsx", ".pptx"):
        if ocr_enabled and not use_ocr:
            raise RuntimeError(f"OCR requested for {resolved_path}, but Tesseract or pytesseract is unavailable")
        reader = {".docx": _read_docx, ".xlsx": _read_xlsx, ".pptx": _read_pptx}[extension]
        body, extra_metadata = reader(resolved_path, ocr_enabled=use_ocr)
        extra_metadata.setdefault("extraction_method", "office")
        if not body.strip():
            raise ValueError(f"No extractable Office body text: {resolved_path}")
        content = (
            f"Source file: {resolved_path.name}\n"
            f"Source folder: {resolved_path.parent.name}\n"
            f"Full path: {resolved_path}\n\n"
            f"{body.strip()}"
        ).strip()
        units = [{"page": None, "source_path": str(resolved_path),
                  "source_location": extension[1:].upper() + " document", "text": body, "links": [],
                  "ocr_used": extra_metadata.get("ocr_used", False)}]
    else:
        reader = READERS[extension]
        body = reader(resolved_path).strip()
        content = (
            f"Source file: {resolved_path.name}\n"
            f"Source folder: {resolved_path.parent.name}\n"
            f"Full path: {resolved_path}\n\n"
            f"{body}"
        ).strip()
    stat = resolved_path.stat()
    changed_epoch = float(stat.st_mtime)
    changed_at = datetime.fromtimestamp(changed_epoch, tz=timezone.utc).isoformat()
    collection_name = infer_collection_name(resolved_path)
    metadata = {
        "source": str(resolved_path),
        "path": str(resolved_path),
        "filename": resolved_path.name,
        "extension": extension,
        "file_changed_at": changed_at,
        "file_changed_epoch": changed_epoch,
        "collection_name": collection_name,
        "content_type": collection_name,
    }
    metadata.update(extra_metadata)
    metadata.setdefault("ocr_used", False)
    if source_hash is not None:
        if _file_sha256(resolved_path) != source_hash:
            raise RuntimeError(f"File changed during extraction: {resolved_path}")
        settings = {
            "version": EXTRACTION_VERSION,
            "source_sha256": source_hash,
            "ocr_enabled": ocr_enabled,
            "ocr_available": use_ocr if ocr_enabled else False,
            "ocr_language": config.OCR_LANGUAGE if ocr_enabled else None,
            "fallback_policy": "unique_same_folder_attachment_replace_entire_body",
            "dependencies": dependencies,
            "ocr_command": str(getattr(config, "OCR_TESSERACT_CMD", "") or "") if ocr_enabled else None,
        }
        if extension == ".pdf":
            settings["pdf_blank_page_policy"] = "pdf_objects_and_uniform_white_render_v1"
            settings["pdf_review_page_policy"] = "partial_index_with_warning_v1"
            if metadata.get("pdf_recovery"):
                settings["pdf_recovery"] = metadata["pdf_recovery"]
        packages = {".pdf": "pypdf", ".docx": "python-docx", ".xlsx": "openpyxl", ".pptx": "python-pptx"}
        used_packages = {packages[extension]} if extension in packages else {"Pillow"}
        if extension == ".pdf":
            used_packages.add("pymupdf")
        used_packages.update(packages[Path(item["path"]).suffix.lower()] for item in dependencies)
        if use_ocr:
            used_packages.update({"pytesseract", "Pillow"})
            if extension == ".pdf":
                used_packages.add("pymupdf")
        versions = {}
        for package in sorted(used_packages):
            try:
                versions[package] = version(package)
            except PackageNotFoundError:
                versions[package] = "not-installed"
        settings["reader_versions"] = versions
        if extension in FILE_TYPE_CATEGORIES["Images"] and not use_ocr:
            settings["image_analysis_fingerprint"] = image_analysis_fingerprint()
        metadata["source_sha256"] = source_hash
        metadata["extraction_version"] = EXTRACTION_VERSION
        metadata["extraction_settings"] = settings
        metadata["extraction_fingerprint"] = hashlib.sha256(
            json.dumps(settings, sort_keys=True).encode("utf-8")
        ).hexdigest()
    if extension == ".pdf":
        current_dependencies = [{"path": str(other), "sha256": file_sha256(other)}
                                for other in companion_paths(resolved_path)]
        if current_dependencies != dependencies:
            raise RuntimeError(f"Office companions changed during extraction: {resolved_path}")
    return LoadedDocument(path=resolved_path, content=content, metadata=metadata, units=units,
                          pdf_pages=pdf_pages, dependencies=dependencies)


def discover_documents(directory: Path, recursive: bool = True) -> list[Path]:
    resolved_dir = directory.expanduser().resolve()
    iterator = resolved_dir.rglob("*") if recursive else resolved_dir.glob("*")
    return sorted(path for path in iterator if is_supported_file(path))


def load_documents_from_directory(directory: Path, recursive: bool = True) -> list[LoadedDocument]:
    loaded_documents: list[LoadedDocument] = []
    for path in discover_documents(directory, recursive=recursive):
        try:
            document = load_document(path)
        except Exception as exc:
            logger.warning("Skipping %s: %s", path, exc)
            continue
        if document.content.strip():
            loaded_documents.append(document)
    return loaded_documents
