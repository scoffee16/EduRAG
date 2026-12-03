"""Document parser dispatch for supported ingestion formats."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from edurage.core.config import Settings, get_settings
from edurage.ingest.docx_parser import parse_docx
from edurage.ingest.figure_describer import FigureSegment, build_figure_describer
from edurage.ingest.ocr import OCRProvider, build_ocr_provider
from edurage.ingest.pdf_parser import TextSegment, parse_pdf
from edurage.ingest.pptx_parser import parse_pptx


class ParsedDocumentPage(TypedDict):
    """Text extracted from one document page, slide, or DOCX section."""

    page: int
    text: str
    source_type: Literal["pdf", "pptx", "docx"]
    text_sources: NotRequired[list[str]]
    ocr_confidence: NotRequired[float | None]
    ocr_error: NotRequired[str | None]
    text_segments: NotRequired[list[TextSegment]]
    page_used_ocr: NotRequired[bool]
    figures: NotRequired[list[FigureSegment]]


def detect_file_type(path: str | Path) -> Literal["pdf", "pptx", "docx"]:
    """Return the supported ingestion file type for a path."""

    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix == ".pptx":
        return "pptx"
    if suffix == ".docx":
        return "docx"
    raise ValueError(f"Unsupported document extension: {Path(path).suffix or '<none>'}")


def parse_document(
    path: str | Path,
    *,
    settings: Settings | None = None,
    ocr_provider: OCRProvider | None = None,
) -> list[ParsedDocumentPage]:
    """Parse using application settings, also for callers such as the dry-run CLIs."""

    document_path = Path(path)
    file_type = detect_file_type(document_path)
    if file_type == "pdf":
        # Provider-only callers keep their existing opt-in behavior.
        if settings is None and ocr_provider is None:
            settings = get_settings()
        if settings is None:
            pages = (
                parse_pdf(document_path, ocr_provider=ocr_provider)
                if ocr_provider is not None
                else parse_pdf(document_path)
            )
        else:
            effective_ocr_provider = ocr_provider
            if effective_ocr_provider is None and settings.ocr_enabled:
                effective_ocr_provider = build_ocr_provider(
                    settings.ocr_enabled,
                    settings.ocr_engine,
                    tesseract_cmd=settings.ocr_tesseract_cmd,
                )
            pages = parse_pdf(
                document_path,
                ocr_provider=effective_ocr_provider,
                ocr_enabled=settings.ocr_enabled,
                ocr_dpi=settings.ocr_dpi,
                ocr_min_text_chars=settings.ocr_min_text_chars,
                ocr_min_image_ratio=settings.ocr_min_image_ratio,
                ocr_language=settings.ocr_language,
                ocr_max_pages=settings.ocr_max_pages,
                figure_describer=build_figure_describer(settings),
                figure_min_image_ratio=settings.vlm_figure_min_image_ratio,
                figure_max_text_chars=settings.vlm_figure_max_text_chars,
                figure_max_images_per_page=settings.vlm_max_images_per_page,
            )
    elif file_type == "docx":
        pages = parse_docx(document_path)
    else:
        pages = parse_pptx(document_path)
    result: list[ParsedDocumentPage] = []
    for page in pages:
        normalized = dict(page, source_type=file_type)
        normalized.setdefault(
            "page_used_ocr",
            "ocr" in (page.get("text_sources") or []) or bool(page.get("ocr_error")),
        )
        if "text_sources" in page:
            normalized["text_sources"] = page["text_sources"]
            normalized["ocr_confidence"] = page.get("ocr_confidence")
        if "ocr_error" in page:
            normalized["ocr_error"] = page["ocr_error"]
        if "figures" in page:
            normalized["figures"] = page["figures"]
        result.append(normalized)
    return result
