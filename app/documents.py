"""Extract text and export anonymized documents without retaining sensitive metadata."""

import io
import re
import zipfile
from collections import Counter
from copy import copy
from dataclasses import dataclass, field
from datetime import date, datetime
from xml.sax.saxutils import escape as xml_escape

from defusedxml import ElementTree

from app.config import Settings
from app.engine import DetectionEngine, Masker
from app.errors import ServiceError
from app.schemas import DocumentOptions, Finding

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
DOCX_TEXT_NODES = {W + "t", W + "delText"}
DOCX_BREAK_NODES = {W + "tab", W + "br", W + "cr"}
DOCX_REMOVED_PART_PREFIXES = ("word/media/", "word/embeddings/", "word/charts/", "word/diagrams/", "word/activeX/")
DOCX_VISUAL_TAG_SUFFIXES = ("}drawing", "}pict", "}object", "}oleObject", "}AlternateContent")


@dataclass
class Segment:
    text: str
    location: tuple = ()
    field_name: str | None = None
    is_table_header: bool = False
    business_codes: set[str] = field(default_factory=set)


@dataclass
class Extracted:
    kind: str
    segments: list[Segment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(
        self,
        text,
        location,
        settings,
        *,
        field_name: str | None = None,
        is_table_header: bool = False,
        business_codes: set[str] | None = None,
    ):
        # Limit while reading rather than after joining a potentially huge document.
        if len(text) + getattr(self, "_chars", 0) + 1 > settings.max_document_chars:
            raise ServiceError("document_text_limit_exceeded", 413)
        self._chars = len(text) + getattr(self, "_chars", 0) + 1
        self.segments.append(Segment(text, location, field_name, is_table_header, business_codes or set()))


@dataclass
class XlsxCellInput:
    cell: object
    display: str
    start: int
    end: int
    header: str | None
    forced_entity: str | None
    sheet_name: str
    column_role: str | None = None


def check_zip(data: bytes, settings: Settings):
    archive = zipfile.ZipFile(io.BytesIO(data))
    members = archive.infolist()
    if len(members) > 10_000 or sum(m.file_size for m in members) > settings.max_unpacked_mb * 1024**2:
        archive.close()
        raise ServiceError("archive_unpacked_limit_exceeded", 413)
    if any(m.flag_bits & 1 for m in members):
        archive.close()
        raise ServiceError("encrypted_document_not_supported")
    if len({m.filename for m in members}) != len(members):
        archive.close()
        raise ServiceError("duplicate_archive_members")
    return archive


def _check_xlsx_dimensions(sheet, settings: Settings) -> None:
    if (sheet.max_row or 0) > settings.max_xlsx_rows:
        raise ServiceError("workbook_row_limit_exceeded", 413)
    if (sheet.max_row or 0) * (sheet.max_column or 0) > settings.max_cells:
        raise ServiceError("workbook_cell_limit_exceeded", 413)


def extract_docx(data: bytes, settings: Settings):
    result = Extracted(
        "docx",
        warnings=["docx_layout_preserved_with_run_level_replacement", "docx_thumbnail_removed"],
    )
    with check_zip(data, settings) as archive:
        names = archive.namelist()
        if "word/document.xml" not in names:
            raise ServiceError("invalid_docx")
        if any(n.startswith(DOCX_REMOVED_PART_PREFIXES) or "vbaProject" in n for n in names):
            result.warnings.append("office_media_charts_and_embeddings_removed")
        # Includes tables, headers, footers, comments, footnotes, deleted/hidden text.
        parts = ["word/document.xml"] + sorted(
            n
            for n in names
            if re.fullmatch(r"word/(?:header\d*|footer\d*|footnotes|endnotes|comments)\.xml", n)
        )
        for name in parts:
            root = ElementTree.fromstring(archive.read(name))
            if any(node.tag.endswith(("}altChunk", "}txbxContent")) for node in root.iter()):
                raise ServiceError("unsupported_office_content")
            table_context = _docx_table_context(root)
            for index, paragraph in enumerate(root.iter(W + "p")):
                text = _docx_paragraph_text(paragraph)
                if text:
                    field_name, is_table_header = table_context.get(id(paragraph), (None, False))
                    result.add(
                        text,
                        (name, index),
                        settings,
                        field_name=field_name,
                        is_table_header=is_table_header,
                    )
    return result


def extract_xlsx(data: bytes, settings: Settings):
    from openpyxl import load_workbook

    result = Extracted(
        "xlsx",
        warnings=[
            "workbook_rebuilt_without_styles_links_comments_or_metadata",
            "sheet_names_replaced_with_generic_names",
        ],
    )
    with check_zip(data, settings) as archive:
        if any(
            n.startswith(("xl/media/", "xl/embeddings/", "xl/drawings/", "xl/charts/")) or "vbaProject" in n
            for n in archive.namelist()
        ):
            result.warnings.append("workbook_media_charts_and_embeddings_removed")
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    cached_workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        visited = 0
        has_formulas = False
        for sheet_index, (sheet, cached_sheet) in enumerate(
            zip(workbook.worksheets, cached_workbook.worksheets, strict=True)
        ):
            # Treat names as input text too, but never reuse them in output workbook metadata.
            result.add(sheet.title, (sheet_index, 0, 0), settings)
            # Declared dimensions are attacker controlled; never iterate a full XFD x 1M sheet.
            _check_xlsx_dimensions(sheet, settings)
            header_row = _xlsx_header_row(sheet)
            headers = {
                cell.column: str(cell.value).strip()
                for cell in sheet[header_row]
                if cell.value is not None and str(cell.value).strip()
            } if header_row else {}
            for row in sheet.iter_rows():
                for cell in row:
                    visited += 1
                    if visited > settings.max_cells:
                        raise ServiceError("workbook_cell_limit_exceeded", 413)
                    if cell.data_type == "f":
                        has_formulas = True
                        # The rebuilt result never contains formulas: they can contain
                        # source values or external links that must not survive export.
                        # Use an Excel-saved cached result when available instead.
                        value = cached_sheet[cell.coordinate].value
                        if value is None:
                            raise ServiceError("formulas_require_cached_values")
                    else:
                        value = cell.value
                    if value is not None:
                        result.add(
                            str(value),
                            (sheet_index, cell.row, cell.column),
                            settings,
                            field_name=headers.get(cell.column),
                            is_table_header=cell.row == header_row,
                        )
        if has_formulas:
            result.warnings.append("formulas_replaced_with_cached_values")
    finally:
        workbook.close()
        cached_workbook.close()
    return result


def pdf_module():
    try:
        import pymupdf

        return pymupdf
    except ImportError as exc:
        raise ServiceError("pdf_extra_not_installed", 503) from exc


def extract_pdf(data: bytes, settings: Settings):
    fitz = pdf_module()
    result = Extracted(
        "pdf",
        warnings=[
            "pdf_text_extraction_requires_review_of_reading_order",
            "pdf_converted_to_docx_layout_best_effort",
        ],
    )
    with fitz.open(stream=data, filetype="pdf") as document:
        if document.needs_pass:
            raise ServiceError("encrypted_document_not_supported")
        if document.page_count > settings.max_pages:
            raise ServiceError("pdf_page_limit_exceeded", 413)
        for page in document:
            if page.get_images(full=True) and "pdf_media_removed" not in result.warnings:
                result.warnings.append("pdf_media_removed")
            text, word_spans = _pdf_word_spans(page)
            if not text.strip():
                raise ServiceError("pdf_empty_or_scanned_page_requires_ocr")
            result.add(text, (page.number,), settings, business_codes=_pdf_business_codes(word_spans))
    return result


def extract(data: bytes, kind: str, settings: Settings):
    try:
        if kind == "txt":
            text = data.decode("utf-8-sig", errors="strict")
            if "\x00" in text:
                raise ServiceError("text_must_be_utf8_without_null_bytes")
            result = Extracted("txt")
            result.add(text, (), settings)
        elif kind == "docx":
            result = extract_docx(data, settings)
        elif kind == "xlsx":
            result = extract_xlsx(data, settings)
        elif kind == "pdf":
            result = extract_pdf(data, settings)
        else:
            raise ServiceError("unsupported_file_type", 415)
        if not any(s.text.strip() for s in result.segments):
            raise ServiceError("document_contains_no_text")
        return result
    except ServiceError:
        raise
    except Exception as exc:
        # Parser errors can contain original text, paths, filenames or XML.
        raise ServiceError("invalid_or_unsupported_document") from exc


def export_pdf_with_layout(data: bytes, extracted: Extracted, findings, masker: Masker):
    """Erase detected text in place, preserving pages, tables, vector lines and layout.

    PDF text has no editable paragraph model. Redaction annotations physically remove
    source glyphs; replacement labels are then drawn in the same rectangles. If a
    value cannot be located, fail closed rather than return a document with a leak.
    """
    fitz = pdf_module()
    document = fitz.open(stream=data, filetype="pdf")
    try:
        if document.page_count != len(extracted.segments):
            raise ServiceError("pdf_page_mapping_failed")
        if document.embfile_count():
            for index in range(document.embfile_count() - 1, -1, -1):
                document.embfile_del(index)
        if document.get_xml_metadata():
            document.del_xml_metadata()
        document.set_metadata({key: "" for key in document.metadata})

        segment_start = 0
        verification_regions: list[tuple[int, object, str]] = []
        for segment in extracted.segments:
            page = document[segment.location[0]]
            if page.first_annot or page.first_widget:
                raise ServiceError("pdf_annotations_or_forms_require_separate_processing")
            segment_end = segment_start + len(segment.text)
            labels: list[tuple[object, str]] = []
            for finding in findings:
                if finding.end <= segment_start or finding.start >= segment_end:
                    continue
                start = max(0, finding.start - segment_start)
                end = min(len(segment.text), finding.end - segment_start)
                if not segment.text[start:end].strip():
                    continue
                replacement = masker.replacement("\n".join(s.text for s in extracted.segments), finding)
                rectangles = _pdf_rectangles_for_span(page, segment.text, start, end)
                label_rectangle = None
                for rectangle, words in rectangles:
                    page.add_redact_annot(rectangle, fill=(1, 1, 1), cross_out=False)
                    label_rectangle = _union_rectangles(label_rectangle, rectangle)
                    verification_regions.extend((page.number, rectangle, word) for word in words)
                if label_rectangle is not None:
                    labels.append((label_rectangle, replacement))
            if labels and not page.apply_redactions(images=0, graphics=0, text=0):
                raise ServiceError("pdf_redaction_failed")
            for rectangle, replacement in labels:
                _write_pdf_mask(page, rectangle, replacement)
            segment_start = segment_end + 1

        output = document.tobytes(garbage=4, deflate=True, clean=True)
    finally:
        document.close()

    # Confirm the source text is absent from the exact redaction rectangles. A
    # document-wide string check is unsafe: an equal word on another page may be
    # non-sensitive or may be an independently missed entity, neither of which
    # proves that this particular redaction failed.
    with fitz.open(stream=output, filetype="pdf") as cleaned:
        for page_number, rectangle, word in verification_regions:
            if word and word.casefold() in cleaned[page_number].get_textbox(rectangle).casefold():
                raise ServiceError("pdf_redaction_verification_failed")
    return output


def _pdf_rectangles_for_span(page, text: str, start: int, end: int):
    """Map one text offset span to its own PDF word rectangles.

    ``Page.search_for(value)`` returns *every* equal value on a page, losing the
    occurrence selected by a detector. The same word sequence is used both for
    extraction and here, so offsets cannot drift when a page repeats a value. A
    partial word is redacted as a whole word, which is fail-closed for PII.
    """
    extracted, word_spans = _pdf_word_spans(page)
    if extracted != text:
        raise ServiceError("pdf_coordinate_mapping_failed")

    selected = [span for span in word_spans if span[0] < end and span[1] > start]
    if not selected:
        raise ServiceError("pdf_redaction_location_not_found")

    rectangles = []
    current = None
    current_words: list[str] = []
    current_block_line = None
    for _, _, coords, block, line, word in selected:
        rectangle = page.rect.__class__(coords)
        block_line = (block, line)
        # Adjacent words on one rendered line form one readable replacement.
        if (
            current is not None
            and block_line == current_block_line
            and rectangle.x0 - current.x1 <= max(8.0, rectangle.height)
        ):
            current.include_rect(rectangle)
            current_words.append(word)
        else:
            if current is not None:
                rectangles.append((current, current_words))
            current = rectangle
            current_words = [word]
            current_block_line = block_line
    if current is not None:
        rectangles.append((current, current_words))
    return rectangles


def _pdf_word_spans(page):
    """Return a stable page text and word-to-character-coordinate mapping.

    PDF ``text`` and ``words`` extractors may use different spacing for columns,
    repeated words and line wrapping. Building both detector input and redaction
    mapping from ``words`` removes that ambiguous re-alignment step.
    """
    pieces: list[str] = []
    spans = []
    cursor = 0
    previous_block_line = None
    for x0, y0, x1, y1, word, block, line, _ in page.get_text("words", sort=True):
        block_line = (block, line)
        if previous_block_line is not None:
            # A change of rendered line inside one PDF block is usually a soft
            # wrap. NER needs the logical sentence/cell, not two fragments such
            # as ``Розничные`` and ``магазины``. Separate actual blocks instead.
            separator = " " if block == previous_block_line[0] else "\n"
            pieces.append(separator)
            cursor += len(separator)
        start = cursor
        cursor += len(word)
        pieces.append(word)
        spans.append((start, cursor, (x0, y0, x1, y1), block, line, word))
        previous_block_line = block_line
    return "".join(pieces), spans


def _pdf_business_codes(word_spans) -> set[str]:
    """Find ten/twelve digit values beneath a tabular ``Код`` header on one page."""
    rows = {}
    for _, _, coords, _, _, word in word_spans:
        key = round(coords[1] / 3) * 3
        rows.setdefault(key, []).append((coords, word))
    codes = set()
    for items in rows.values():
        words = {word.casefold() for _, word in items}
        header = next((coords for coords, word in items if word.casefold() in {"код", "code"}), None)
        if header is None or not words & {"регион", "region", "территория", "territory", "игрок", "player", "цкг", "category"}:
            continue
        next_columns = sorted(coords[0] for coords, _ in items if coords[0] > header[0] + 1)
        right_edge = next_columns[0] if next_columns else float("inf")
        for _, _, coords, _, _, word in word_spans:
            value = _digits(word)
            if coords[1] > header[3] and header[0] - 4 <= coords[0] < right_edge - 2 and len(value) in {10, 12}:
                codes.add(value)
    return codes


def _union_rectangles(first, second):
    if first is None:
        return second
    first.include_rect(second)
    return first


def _write_pdf_mask(page, rectangle, replacement: str):
    """Write reversible organization tokens; never silently replace them with a black box."""
    font_size = min(8.0, max(4.0, rectangle.height * 0.72))
    is_organization = replacement.startswith(("[ORG_", "[O_"))
    while font_size >= 4.0:
        result = page.insert_textbox(
            rectangle,
            replacement,
            fontname="helv",
            fontsize=font_size,
            color=(0, 0, 0),
            align=0,
            overlay=True,
        )
        if result >= 0:
            return
        font_size -= 0.5
    if is_organization:
        raise ServiceError("pdf_organization_token_does_not_fit")
    result = page.insert_textbox(
        rectangle,
        "[PII]",
        fontname="helv",
        fontsize=3.0,
        color=(0, 0, 0),
        align=0,
        overlay=True,
    )
    if result >= 0:
        return
    # The original text was physically removed even if there is no room for a label.
    page.draw_rect(rectangle, color=None, fill=(0, 0, 0), overlay=True)


def export_docx_with_layout(data: bytes, extracted: Extracted, masked_segments: list[str]):
    """Edit existing Word paragraphs in place so tables, styles and section layout survive.

    A replacement may cross Word runs. The first text run receives the replacement
    and all remaining textual runs in that paragraph are cleared. This intentionally
    favours preservation of document structure over character-level run styling.
    """
    replacements = {segment.location: value for segment, value in zip(extracted.segments, masked_segments, strict=True)}
    stream = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as target:
        parts = {location[0] for location in replacements}
        for member in source.infolist():
            # Office previews can be a screenshot of the original first page.
            # Never keep it after text anonymization.
            if _docx_part_removed(member.filename):
                continue
            content = source.read(member.filename)
            if member.filename in parts:
                root = ElementTree.fromstring(content)
                _remove_docx_visual_nodes(root)
                for index, paragraph in enumerate(root.iter(W + "p")):
                    replacement = replacements.get((member.filename, index))
                    if replacement is not None:
                        _replace_docx_paragraph_text(paragraph, replacement)
                content = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
            elif member.filename in {"docProps/core.xml", "docProps/custom.xml"}:
                root = ElementTree.fromstring(content)
                for node in root.iter():
                    if node.text:
                        node.text = ""
                content = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
            elif member.filename.endswith(".rels"):
                content = _remove_docx_media_relationships(_remove_thumbnail_relationship(content))
            elif member.filename == "[Content_Types].xml":
                content = _remove_docx_media_content_types(_remove_thumbnail_content_type(content))
            target.writestr(member, content)
    return stream.getvalue()


def _remove_thumbnail_relationship(content: bytes) -> bytes:
    """Remove only the thumbnail node without rewriting package-level namespaces.

    ``[Content_Types].xml`` and ``_rels/.rels`` are package root files. Some
    office suites are sensitive to namespace-prefix rewrites in those files even
    when the resulting XML is technically valid, so XML serialization is avoided.
    """
    return re.sub(
        rb"<Relationship\b[^>]*\bTarget=[\"']/?docProps/thumbnail\.[^\"']+[\"'][^>]*/>",
        b"",
        content,
    )


def _remove_thumbnail_content_type(content: bytes) -> bytes:
    return re.sub(
        rb"<Override\b[^>]*\bPartName=[\"']/docProps/thumbnail\.[^\"']+[\"'][^>]*/>",
        b"",
        content,
    )


def _docx_part_removed(name: str) -> bool:
    return name.startswith("docProps/thumbnail.") or name.startswith(DOCX_REMOVED_PART_PREFIXES) or "vbaProject" in name


def _remove_docx_visual_nodes(root):
    for parent in list(root.iter()):
        for node in list(parent):
            if node.tag.endswith(DOCX_VISUAL_TAG_SUFFIXES):
                parent.remove(node)


def _remove_docx_media_relationships(content: bytes) -> bytes:
    return re.sub(
        rb"<Relationship\b(?=[^>]*(?:Type|Target)=[\"'][^\"']*(?:image|chart|oleObject|package|diagram|vbaProject|media|embeddings)[^\"']*[\"'])[^>]*/>",
        b"",
        content,
        flags=re.IGNORECASE,
    )


def _remove_docx_media_content_types(content: bytes) -> bytes:
    return re.sub(
        rb"<Override\b[^>]*\bPartName=[\"']/word/(?:media|embeddings|charts|diagrams|activeX)/[^\"']+[\"'][^>]*/>",
        b"",
        content,
        flags=re.IGNORECASE,
    )


def _docx_table_context(root):
    """Return paragraph metadata derived from the first row of each Word table."""
    context = {}
    for table in root.iter(W + "tbl"):
        rows = table.findall(W + "tr")
        if not rows:
            continue
        header_cells = rows[0].findall(W + "tc")
        headers = [_docx_cell_text(cell).strip() for cell in header_cells]
        has_recognized_header = any(_normalize_field_name(value) in _TABLE_HEADER_NAMES for value in headers)
        for row_index, row in enumerate(rows):
            for column, cell in enumerate(row.findall(W + "tc")):
                field_name = headers[column] if column < len(headers) else None
                for paragraph in cell.iter(W + "p"):
                    context.setdefault(id(paragraph), (field_name, has_recognized_header and row_index == 0))
    return context


def _docx_cell_text(cell):
    return "\n".join(_docx_paragraph_text(paragraph) for paragraph in cell.iter(W + "p"))


def _xlsx_header_row(sheet):
    """Use a conventional early header row without scanning the entire workbook twice."""
    fallback = None
    for row in sheet.iter_rows(min_row=1, max_row=min(sheet.max_row or 0, 20)):
        values = [str(cell.value).strip().casefold() for cell in row if cell.value is not None]
        if any(
            value in {"код", "регион", "территория", "игрок", "цкг"} or _PERSONAL_XLSX_HEADER.search(value)
            for value in values
        ):
            return row[0].row
        # A custom export may have entirely unfamiliar headers. This fallback is
        # used only when there was no known Russian business/PII header above;
        # it lets the employee explicitly select columns during XLSX preview.
        if fallback is None and (len(values) >= 2 or (sheet.max_column or 0) == 1) and values:
            fallback = row[0].row
    return fallback


_TABLE_HEADER_NAMES = {"код", "code", "код объекта", "код игрока", "id", "регион", "территория", "дивизион", "игрок", "цкг"}
_BUSINESS_CODE_HEADERS = {"код", "code", "код объекта", "код игрока", "id"}
_STRUCTURED_IDENTIFIER_TYPES = {
    "INN",
    "IIN",
    "SNILS",
    "OGRN",
    "OGRNIP",
    "PASSPORT",
    "PHONE",
    "BANK_ACCOUNT",
    "BANK_CARD",
    "EMPLOYEE_ID",
}


def filter_document_context_findings(extracted: Extracted, findings, known_business_codes: set[str] | None = None):
    """Do not interpret table labels or declared business-code columns as PII values."""
    source = "\n".join(item.text for item in extracted.segments)
    ranges = []
    cursor = 0
    for segment in extracted.segments:
        end = cursor + len(segment.text)
        ranges.append((cursor, end, segment))
        cursor = end + 1
    # A document can repeat the same code in a table and later in prose. Once a
    # value is declared as a business code in a recognised ``Код`` column, keep
    # that classification across this document instead of treating a valid
    # checksum coincidentally as a personal INN in another paragraph.
    business_codes = {
        _digits(segment.text)
        for _, _, segment in ranges
        if segment.field_name
        and _normalize_field_name(segment.field_name) in _BUSINESS_CODE_HEADERS
        and _digits(segment.text)
    }
    business_codes.update(code for _, _, segment in ranges for code in segment.business_codes)
    business_codes.update(known_business_codes or set())
    kept = []
    for finding in findings:
        segment = next(
            (item for start, end, item in ranges if start <= finding.start and finding.end <= end),
            None,
        )
        if segment and segment.is_table_header:
            continue
        if (
            segment
            and segment.field_name
            and _normalize_field_name(segment.field_name) in _BUSINESS_CODE_HEADERS
            and finding.entity_type in _STRUCTURED_IDENTIFIER_TYPES
        ):
            continue
        if finding.entity_type in {"INN", "IIN"} and _digits(source[finding.start : finding.end]) in business_codes:
            continue
        kept.append(finding)
    return kept


def _normalize_field_name(value: str) -> str:
    return " ".join(value.casefold().split())


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def _docx_paragraph_text(paragraph):
    return "".join(
        (node.text or "") if node.tag in DOCX_TEXT_NODES else "\t" if node.tag == W + "tab" else "\n"
        for node in paragraph.iter()
        if node.tag in DOCX_TEXT_NODES | DOCX_BREAK_NODES
    )


def _replace_docx_paragraph_text(paragraph, replacement: str):
    text_nodes = [node for node in paragraph.iter() if node.tag in DOCX_TEXT_NODES]
    if not text_nodes:
        if replacement:
            raise ServiceError("docx_text_location_not_found")
        return
    first, *rest = text_nodes
    # Deleted text must not retain its deleted marker after becoming a replacement.
    first.tag = W + "t"
    first.text = replacement
    if replacement[:1].isspace() or replacement[-1:].isspace():
        first.set(XML_SPACE, "preserve")
    else:
        first.attrib.pop(XML_SPACE, None)
    for node in rest:
        node.text = ""


def export_document(extracted: Extracted, masked_segments: list[str], text: str, settings: Settings):
    stream = io.BytesIO()
    if extracted.kind == "xlsx":
        from openpyxl import Workbook

        workbook = Workbook()
        workbook.remove(workbook.active)
        workbook.properties.creator = ""
        workbook.properties.lastModifiedBy = ""
        sheets = {}
        for segment, value in zip(extracted.segments, masked_segments, strict=True):
            index, row, column = segment.location
            if index not in sheets:
                sheets[index] = workbook.create_sheet(f"Sheet {index + 1}")
            if row:
                cell = sheets[index].cell(row, column, value)
                # Literal strings starting with '=' must never become formulas.
                cell.data_type = "s"
        workbook.save(stream)
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        return text.encode("utf-8"), "text/plain; charset=utf-8", "txt"
    return stream.getvalue(), mime, extracted.kind


_PERSONAL_XLSX_HEADER = re.compile(
    r"(?:фио|фамил|имя|отчеств|дата\s*рожд|д\.\s*р\.?|инн|иин|снилс|паспорт|телефон|"
    r"e-?mail|почт|адрес|сч[её]т|карт|водитель|удостоверен|табельн|employee\s*id|"
    r"страхов|биометр|омс)",
    re.IGNORECASE,
)


def _xlsx_headers(sheet):
    header_row = _xlsx_header_row(sheet)
    if not header_row:
        return None, {}
    return (
        header_row,
        {
            cell.column: str(cell.value).strip()
            for cell in sheet[header_row]
            if cell.value is not None and str(cell.value).strip()
        },
    )


def _xlsx_data_ranges(sheet, header_row: int | None, headers: dict[int, str]) -> list[tuple[int, int, int, int]]:
    """Return data-only bounds for a detected header row.

    Prefer native Excel Table refs: unlike a visual layout they explicitly
    distinguish the header, data rows and explanatory text before/after a
    table. For ordinary exports without a Table object, use the contiguous
    non-empty block below the header as a conservative fallback.
    """
    if not header_row or not headers:
        return []
    from openpyxl.utils.cell import range_boundaries

    bounds = []
    for table in sheet.tables.values():
        min_column, min_row, max_column, max_row = range_boundaries(table.ref)
        if min_row != header_row:
            continue
        data_end = max_row - (1 if getattr(table, "totalsRowShown", False) else 0)
        if data_end > min_row:
            bounds.append((min_row + 1, data_end, min_column, max_column))
    if bounds:
        return bounds

    # A blank separator normally marks the end of a plain exported table. Do
    # not continue into footnotes or a second layout block merely because the
    # same column letter is used there.
    columns = sorted(headers)
    start = header_row + 1
    end = start - 1
    for row in range(start, sheet.max_row + 1):
        if not any(sheet.cell(row, column).value is not None for column in columns):
            break
        end = row
    return [(start, end, min(columns), max(columns))] if end >= start else []


def _xlsx_in_data_ranges(cell, ranges: list[tuple[int, int, int, int]]) -> bool:
    return any(min_row <= cell.row <= max_row and min_col <= cell.column <= max_col for min_row, max_row, min_col, max_col in ranges)


def _xlsx_display(value) -> str:
    if isinstance(value, (datetime, date)):
        return value.strftime("%d.%m.%Y")
    return str(value)


def _is_xlsx_personal_field(header: str | None) -> bool:
    return bool(header and _PERSONAL_XLSX_HEADER.search(header))


def _xlsx_forced_entity(header: str | None, value: str) -> str | None:
    normalized = _normalize_field_name(header or "")
    if re.search(r"(?:кратк\w*\s+)?фио|фамил|имя|отчеств", normalized):
        return "PERSON"
    if re.search(r"дата\s*рожд|д\.\s*р\.?", normalized):
        return "DATE_OF_BIRTH"
    if "паспорт" in normalized:
        return "PASSPORT"
    if "снилс" in normalized or "страхов" in normalized:
        return "SNILS"
    if "иин" in normalized:
        return "IIN"
    if "инн" in normalized:
        return "INN"
    if re.search(r"телефон|моб", normalized):
        return "PHONE"
    if re.search(r"e-?mail|почт", normalized):
        return "EMAIL"
    if "адрес" in normalized:
        return "ADDRESS"
    if re.search(r"табельн|employee\s*id", normalized):
        return "EMPLOYEE_ID"
    if re.search(r"водитель|удостоверен", normalized):
        return "DRIVER_LICENSE"
    if re.search(r"сч[её]т|карт", normalized):
        return "BANK_ACCOUNT"
    digits = _digits(value)
    if len(digits) == 20:
        return "BANK_ACCOUNT"
    if re.fullmatch(r"\d{2}[\s-]?\d{2}[\s-]?\d{6}", value.strip()):
        return "DRIVER_LICENSE"
    return None


def _xlsx_personal_finance(header: str | None, value: str) -> bool:
    return bool(
        re.search(r"(?:оклад|зарплат|личн\w*\s+доход|долг|задолжен)", f"{header or ''} {value}", re.IGNORECASE)
    )


def _xlsx_media_present(data: bytes, settings: Settings) -> bool:
    with check_zip(data, settings) as archive:
        return any(
            name.startswith(("xl/media/", "xl/embeddings/", "xl/drawings/", "xl/charts/")) or "vbaProject" in name
            for name in archive.namelist()
        )


def preview_xlsx_headers(data: bytes, settings: Settings) -> dict:
    """Return workbook structure without returning any cell values.

    This is the safe first stage of the XLSX chat flow. It verifies the ZIP
    limits before parsing and exposes only worksheet names, the inferred header
    row and column labels needed for the employee's selection.
    """
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    with check_zip(data, settings) as archive:
        names = set(archive.namelist())
        if "xl/workbook.xml" not in names:
            raise ServiceError("invalid_xlsx")
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except Exception as exc:
        raise ServiceError("invalid_xlsx") from exc
    try:
        sheets = []
        visited = 0
        for sheet in workbook.worksheets:
            _check_xlsx_dimensions(sheet, settings)
            header_row, headers = _xlsx_headers(sheet)
            visited += (sheet.max_row or 0) * (sheet.max_column or 0)
            if visited > settings.max_cells:
                raise ServiceError("workbook_cell_limit_exceeded", 413)
            sheets.append(
                {
                    "name": sheet.title,
                    "header_row": header_row,
                    "columns": [
                        {"name": header, "column": get_column_letter(column), "index": column}
                        for column, header in headers.items()
                    ],
                }
            )
        return {"sheets": sheets}
    finally:
        workbook.close()


def inspect_xlsx_route(data: bytes, settings: Settings) -> dict:
    """Read workbook dimensions only, before choosing a processing worker."""
    from openpyxl import load_workbook

    with check_zip(data, settings) as archive:
        if "xl/workbook.xml" not in set(archive.namelist()):
            raise ServiceError("invalid_xlsx")
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except Exception as exc:
        raise ServiceError("invalid_xlsx") from exc
    try:
        sheets = [
            {
                "name": sheet.title,
                "rows": sheet.max_row or 0,
                "columns": sheet.max_column or 0,
                "declared_cells": (sheet.max_row or 0) * (sheet.max_column or 0),
            }
            for sheet in workbook.worksheets
        ]
        max_rows = max((item["rows"] for item in sheets), default=0)
        return {
            "sheets": sheets,
            "max_rows": max_rows,
            "recommended_processor": "large_xlsx"
            if max_rows > settings.xlsx_large_route_rows
            else "standard",
            "large_xlsx_threshold_rows": settings.xlsx_large_route_rows,
        }
    finally:
        workbook.close()


def validate_xlsx_column_policy(data: bytes, columns, settings: Settings) -> None:
    """Reject non-existent or ambiguous user selections before persisting them."""
    preview = preview_xlsx_headers(data, settings)
    available = {
        item["name"]: {" ".join(column["name"].split()).casefold() for column in item["columns"]}
        for item in preview["sheets"]
    }
    for selection in columns:
        headers = available.get(selection.sheet)
        if headers is None:
            raise ServiceError("excel_sheet_not_found")
        for header in (
            *selection.organization_columns,
            *selection.pii_columns,
            *selection.preserve_columns,
        ):
            if " ".join(header.split()).casefold() not in headers:
                raise ServiceError("excel_column_not_found")


def _xlsx_column_role(sheet_name: str, header: str | None, selections) -> str | None:
    if not header:
        return None
    normalized = _normalize_field_name(header)
    for selection in selections or []:
        if selection.sheet != sheet_name:
            continue
        if normalized in {_normalize_field_name(value) for value in selection.preserve_columns}:
            return "preserve"
        if normalized in {_normalize_field_name(value) for value in selection.organization_columns}:
            return "organization"
        if normalized in {_normalize_field_name(value) for value in selection.pii_columns}:
            return "pii"
    return None


def _xlsx_inputs(workbook, settings: Settings, excel_columns=None, organization_terms=None):
    entries: list[XlsxCellInput] = []
    business_codes: set[str] = set()
    pieces: list[str] = []
    cursor = 0
    visited = 0
    reviewed_patterns = [
        re.compile(re.escape(value), re.IGNORECASE)
        for value in _unique_text(organization_terms or [])
    ]
    for sheet in workbook.worksheets:
        _check_xlsx_dimensions(sheet, settings)
        header_row, headers = _xlsx_headers(sheet)
        data_ranges = _xlsx_data_ranges(sheet, header_row, headers)
        for row in sheet.iter_rows():
            for cell in row:
                visited += 1
                if visited > settings.max_cells:
                    raise ServiceError("workbook_cell_limit_exceeded", 413)
                if cell.value is None or cell.data_type == "f" or cell.row == header_row:
                    continue
                header = headers.get(cell.column)
                value = cell.value
                column_role = _xlsx_column_role(sheet.title, header, excel_columns)
                # In a guided flow the employee selected a *table column*, not
                # every cell below the same coordinate. Native Table bounds
                # prevent captions and footnotes under a table from becoming
                # artificial PII values.
                if (
                    excel_columns
                    and column_role in {"pii", "organization"}
                    and not _xlsx_in_data_ranges(cell, data_ranges)
                ):
                    continue
                # The employee may explicitly preserve business keys, metrics or
                # another non-sensitive reference column. Do not send those
                # cells to either regexes or NER.
                if column_role == "preserve":
                    continue
                if _normalize_field_name(header or "") in _BUSINESS_CODE_HEADERS:
                    business_codes.add(_digits(str(value)))
                    continue
                # Numeric business metrics must never be handed to NER. Numeric
                # identifiers are analysed only when their column explicitly says
                # that it is personal data.
                if (
                    isinstance(value, (int, float))
                    and not _is_xlsx_personal_field(header)
                    and column_role not in {"organization", "pii"}
                ):
                    continue
                display = _xlsx_display(value)
                if not display:
                    continue
                # Large guided workbooks must not concatenate every ordinary
                # business cell into a single NER source string.  Keep the
                # selected PII/organization columns plus cells that contain a
                # reviewed organization, preserving the intentional global
                # replacement without making a 500k-row workbook exceed the
                # text limit before any value is changed.
                if (
                    excel_columns
                    and column_role not in {"pii", "organization"}
                    and not any(pattern.search(display) for pattern in reviewed_patterns)
                ):
                    continue
                # In the guided workflow header aliases are informative only.
                # They become a masking instruction solely when the employee
                # explicitly selected this column as PII; otherwise a heading
                # such as "ФИО" inside an instruction sheet must not alter
                # nearby ordinary text.
                forced_entity = (
                    _xlsx_forced_entity(header, display)
                    if not excel_columns or column_role == "pii"
                    else None
                )
                if column_role == "pii":
                    # A selected free-form column is confidential even when its
                    # header is unknown to the built-in Russian aliases.
                    forced_entity = forced_entity or "CUSTOM"
                prefix = f"{header}: " if header else ""
                start = cursor + len(prefix)
                end = start + len(display)
                pieces.extend((prefix, display, "\n\x1e\n"))
                cursor = end + 3
                entries.append(
                    XlsxCellInput(cell, display, start, end, header, forced_entity, sheet.title, column_role)
                )
    source = "".join(pieces)
    if not excel_columns and len(source) > settings.max_document_chars:
        raise ServiceError("document_text_limit_exceeded", 413)
    return source, entries, business_codes


def _xlsx_reviewed_organization_findings(source: str, terms, excluded_terms) -> list[Finding]:
    """Use only exact reviewed values in the guided XLSX flow.

    Employees deliberately choose the organization columns before this step.
    Running generic NER through every other spreadsheet cell would make prose,
    dates and business context vulnerable to false positives.
    """
    excluded = {value.strip().casefold() for value in excluded_terms or []}
    findings = []
    for term in sorted(_unique_text(terms or []), key=len, reverse=True):
        if term.casefold() in excluded:
            continue
        for match in re.finditer(re.escape(term), source, re.IGNORECASE):
            findings.append(
                Finding(
                    start=match.start(),
                    end=match.end(),
                    entity_type="ORGANIZATION",
                    score=1,
                    sources=["xlsx_session_review"],
                )
            )
    # Longest exact value wins in an overlap, mirroring the regular reviewed
    # organization policy while avoiding a model call.
    selected = []
    for finding in sorted(findings, key=lambda item: (item.start, -(item.end - item.start), item.end)):
        if not any(finding.start < item.end and item.start < finding.end for item in selected):
            selected.append(finding)
    return selected


def _xlsx_findings(workbook, options: DocumentOptions, engine: DetectionEngine, organization_terms, excluded_terms):
    source, entries, business_codes = _xlsx_inputs(
        workbook, engine.settings, options.excel_columns, organization_terms
    )
    if options.excel_columns:
        findings = _xlsx_reviewed_organization_findings(source, organization_terms, excluded_terms)
    else:
        findings = engine.detect(
            source,
            options,
            organization_terms=organization_terms,
            excluded_terms=excluded_terms,
        )
        findings = [
            item
            for item in findings
            if not (
                item.entity_type
                in {"INN", "IIN", "OGRN", "OGRNIP", "PHONE", "BANK_CARD", "IP_ADDRESS", "SENSITIVE"}
                and _digits(source[item.start : item.end]) in business_codes
            )
        ]
    by_cell: dict[int, list[Finding]] = {id(item.cell): [] for item in entries}
    for item in findings:
        for entry in entries:
            if entry.start <= item.start and item.end <= entry.end:
                if item.entity_type == "FINANCIAL_AMOUNT" and not _xlsx_personal_finance(entry.header, entry.display):
                    break
                by_cell[id(entry.cell)].append(
                    item.model_copy(update={"start": item.start - entry.start, "end": item.end - entry.start})
                )
                break
    for entry in entries:
        if entry.forced_entity:
            by_cell[id(entry.cell)] = [
                Finding(
                    start=0,
                    end=len(entry.display),
                    entity_type=entry.forced_entity,
                    score=1,
                    sources=["xlsx_header_policy"],
                )
            ]
    return source, entries, by_cell


def detect_xlsx_organizations(data: bytes, options: DocumentOptions, engine: DetectionEngine) -> list[str]:
    """Find organization candidates per cell, never across adjacent spreadsheet cells."""
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=False, data_only=False, keep_links=False)
    try:
        _, entries, by_cell = _xlsx_findings(workbook, options, engine, None, None)
        terms = []
        for entry in entries:
            if entry.column_role == "organization" or _normalize_field_name(entry.header or "") == "игрок":
                terms.append(entry.display)
            for finding in by_cell[id(entry.cell)]:
                if finding.entity_type == "ORGANIZATION":
                    terms.append(entry.display[finding.start : finding.end])
        return _unique_text(terms)
    finally:
        workbook.close()


def process_xlsx_document(
    data: bytes,
    options: DocumentOptions,
    engine: DetectionEngine,
    *,
    masker: Masker | None,
    organization_terms,
    excluded_terms,
):
    """Anonymize only cell values while retaining the original workbook structure."""
    from openpyxl import load_workbook

    media_present = _xlsx_media_present(data, engine.settings)
    workbook = load_workbook(io.BytesIO(data), read_only=False, data_only=False, keep_links=False)
    masker = masker or Masker(options.mode)
    try:
        source, entries, by_cell = _xlsx_findings(workbook, options, engine, organization_terms, excluded_terms)
        masked_values = []
        all_findings = []
        formula_count = 0
        for sheet in workbook.worksheets:
            formula_count += sum(1 for row in sheet.iter_rows() for cell in row if cell.data_type == "f")
        for entry in entries:
            findings = by_cell[id(entry.cell)]
            all_findings.extend(findings)
            if findings:
                # A reversible session masker receives the current sheet/header
                # so values selected in different Excel columns do not collapse
                # into visually indistinguishable generic tokens.  Duck typing
                # avoids a documents<->sessions import cycle.
                set_column = getattr(masker, "set_excel_column", None)
                clear_column = getattr(masker, "clear_excel_column", None)
                if callable(set_column):
                    set_column(entry.sheet_name, entry.header)
                try:
                    value = masker.apply(entry.display, findings)
                finally:
                    if callable(clear_column):
                        clear_column()
                entry.cell.value = value
                if value.startswith("["):
                    alignment = copy(entry.cell.alignment)
                    alignment.wrap_text = True
                    entry.cell.alignment = alignment
                    if entry.cell.parent.row_dimensions[entry.cell.row].height is None:
                        entry.cell.parent.row_dimensions[entry.cell.row].height = 30
                masked_values.append(value)
            else:
                masked_values.append(entry.display)
        # Workbook rebuild through openpyxl retains tables, formulas, styles,
        # merges, widths, freeze panes and conditional formatting. Media is
        # intentionally removed before saving so it cannot leave the contour.
        for sheet in workbook.worksheets:
            sheet._images.clear()
            sheet._charts.clear()
        # Retain ordinary corporate sheet names, but never leak a structured PII
        # value (for example an email address) through workbook metadata.
        for index, sheet in enumerate(workbook.worksheets, start=1):
            if engine.rules.analyze(sheet.title, [str(entity) for entity in options.entities], None):
                sheet.title = f"Sheet {index}"
        if formula_count:
            # Some valid workbooks omit calcPr entirely. openpyxl exposes that
            # as None, so create it before requesting a recalculation instead
            # of failing the whole anonymization after every cell is processed.
            if workbook.calculation is None:
                from openpyxl.workbook.properties import CalcProperties

                workbook.calculation = CalcProperties()
            workbook.calculation.fullCalcOnLoad = True
            workbook.calculation.forceFullCalc = True
            workbook.calculation.calcMode = "auto"
        if not options.excel_columns:
            engine.assert_no_residual_structured_identifiers("\n".join(masked_values), options)
        stream = io.BytesIO()
        workbook.save(stream)
    finally:
        workbook.close()
    warnings = ["xlsx_structure_preserved_with_cell_level_replacement"]
    if media_present:
        warnings.append("workbook_media_charts_and_embeddings_removed")
    if formula_count:
        warnings.append("xlsx_formulas_recalculate_on_open")
    if options.excel_columns:
        warnings.append("xlsx_guided_column_policy_no_ner")
    elif engine.resolve(options) == "rules":
        warnings.append("rules_only_does_not_detect_names_or_addresses")
    if any(item.entity_type == "SENSITIVE" for item in all_findings):
        warnings.append("overlapping_entity_types_masked_as_union")
    return (
        stream.getvalue(),
        {
            "profile": "xlsx_column_policy" if options.excel_columns else engine.resolve(options),
            "counts": dict(Counter(item.entity_type for item in all_findings)),
            "finding_count": len(all_findings),
            "characters": len(source),
            "warnings": warnings,
            "output_name": "anonymized.xlsx",
            "output_mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        },
    )


def _unique_text(values):
    result = {}
    for value in values:
        stripped = value.strip()
        if stripped:
            result.setdefault(stripped.casefold(), stripped)
    return list(result.values())


def convert_pdf_to_docx(data: bytes) -> bytes:
    """Use a purpose-built local converter before applying the DOCX sanitizer.

    The converter reconstructs paragraphs, tables and basic formatting from the
    original PDF. It is not a cloud service and works solely on the supplied
    bytes. The converted DOCX is then passed through the normal, layout-safe
    DOCX-to-DOCX anonymization path.
    """
    from pdf2docx import Converter

    output = io.BytesIO()
    converter = Converter(stream=data)
    try:
        converter.convert(output)
    finally:
        converter.close()
    return output.getvalue()


def restore_document_tokens(
    data: bytes, kind: str, token_map: dict[str, str], settings: Settings
) -> tuple[bytes, str, str]:
    """Restore session tokens in an employee-supplied result file.

    The function only knows opaque tokens from an already authorised session.  It
    never performs NER, regex detection or a best-effort guess of a person's data.
    DOCX, XLSX and PPTX are edited as Open XML packages so tables, slides, formulas
    and layout remain in place.  PDF has no safe general in-place text editing model;
    consistent with anonymization, it is converted to DOCX before restoration.
    """
    if kind == "txt":
        try:
            source = data.decode("utf-8-sig", errors="strict")
        except UnicodeDecodeError as exc:
            raise ServiceError("text_must_be_utf8_without_null_bytes") from exc
        if "\x00" in source:
            raise ServiceError("text_must_be_utf8_without_null_bytes")
        return _restore_text_tokens(source, token_map).encode("utf-8"), "text/plain; charset=utf-8", "txt"
    if kind == "pdf":
        # We intentionally return a DOCX: overwriting a PDF content stream can
        # re-expose removed glyphs or corrupt its visual layout.
        converted = convert_pdf_to_docx(data)
        output = _restore_ooxml_tokens(converted, {"docx"}, token_map, settings)
        return output, "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"
    if kind not in {"docx", "xlsx", "pptx"}:
        raise ServiceError("unsupported_restore_file_type", 415)
    output = _restore_ooxml_tokens(data, {kind}, token_map, settings)
    mime = {
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }[kind]
    return output, mime, kind


def _restore_text_tokens(value: str, token_map: dict[str, str]) -> str:
    if not token_map:
        return value
    pattern = re.compile("|".join(re.escape(token) for token in sorted(token_map, key=len, reverse=True)))
    return pattern.sub(lambda match: token_map[match.group(0)], value)


def _restore_ooxml_tokens(data: bytes, expected_kinds: set[str], token_map: dict[str, str], settings: Settings) -> bytes:
    """Replace exact tokens in XML text nodes without rebuilding the Office file.

    Session tokens are ASCII and the anonymizer writes each one as a contiguous text
    node.  Raw XML replacement retains every untouched package part byte-for-byte;
    XML-escaping the restored source value keeps a literal ``&`` or ``<`` valid.
    """
    expected = {
        "docx": "word/document.xml",
        "xlsx": "xl/workbook.xml",
        "pptx": "ppt/presentation.xml",
    }
    with check_zip(data, settings) as source:
        names = set(source.namelist())
        if not any(expected[kind] in names for kind in expected_kinds):
            raise ServiceError("invalid_or_unsupported_document")
        stream = io.BytesIO()
        replacements = [
            (token.encode("ascii"), xml_escape(value).encode("utf-8"))
            for token, value in sorted(token_map.items(), key=lambda item: len(item[0]), reverse=True)
        ]
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as target:
            for member in source.infolist():
                content = source.read(member.filename)
                if member.filename.endswith(".xml"):
                    for token, value in replacements:
                        content = content.replace(token, value)
                target.writestr(member, content)
    return stream.getvalue()


def process_document(
    data: bytes,
    kind: str,
    options: DocumentOptions,
    engine: DetectionEngine,
    *,
    masker: Masker | None = None,
    organization_terms: list[str] | None = None,
    excluded_terms: list[str] | None = None,
    known_business_codes: set[str] | None = None,
):
    if kind == "xlsx" and options.output == "document":
        return process_xlsx_document(
            data,
            options,
            engine,
            masker=masker,
            organization_terms=organization_terms,
            excluded_terms=excluded_terms,
        )
    if kind == "pdf" and options.output == "document":
        # Validate source PDF before conversion (page limits, scan/image policy).
        pdf_extracted = extract_pdf(data, engine.settings)
        business_codes = {code for segment in pdf_extracted.segments for code in segment.business_codes}
        output, report = process_document(
            convert_pdf_to_docx(data),
            "docx",
            options,
            engine,
            masker=masker,
            organization_terms=organization_terms,
            excluded_terms=excluded_terms,
            known_business_codes=business_codes,
        )
        report["warnings"] = list(
            dict.fromkeys(["pdf_converted_by_pdf2docx", *pdf_extracted.warnings, *report["warnings"]])
        )
        return output, report
    extracted = extract(data, kind, engine.settings)
    source = "\n".join(s.text for s in extracted.segments)
    findings = engine.detect(
        source,
        options,
        organization_terms=organization_terms,
        excluded_terms=excluded_terms,
    )
    findings = filter_document_context_findings(extracted, findings, known_business_codes)
    masker = masker or Masker(options.mode)
    masked_text = masker.apply(source, findings)
    engine.assert_no_residual_structured_identifiers(masked_text, options)
    # Reconstruct cells/paragraphs using global findings, including spans crossing boundaries.
    masked_segments = []
    cursor = 0
    finding_index = 0
    for segment in extracted.segments:
        end = cursor + len(segment.text)
        while finding_index < len(findings) and findings[finding_index].end <= cursor:
            finding_index += 1
        pieces = []
        position = 0
        for index in range(finding_index, len(findings)):
            f = findings[index]
            if f.start >= end:
                break
            start = max(0, f.start - cursor)
            pieces.append(segment.text[position:start])
            pieces.append(masker.replacement(source, f))
            position = min(end, f.end) - cursor
        pieces.append(segment.text[position:])
        masked_segments.append("".join(pieces))
        cursor = end + 1
    if options.output == "document":
        if kind == "docx":
            output, mime, extension = (
                export_docx_with_layout(data, extracted, masked_segments),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "docx",
            )
        else:
            output, mime, extension = export_document(
                extracted, masked_segments, masked_text, engine.settings
            )
    else:
        output, mime, extension = masked_text.encode("utf-8"), "text/plain; charset=utf-8", "txt"
    if len(output) > engine.settings.max_upload_mb * 4 * 1024**2:
        raise ServiceError("output_size_limit_exceeded", 413)
    warnings = list(extracted.warnings)
    if engine.resolve(options) == "rules":
        warnings.append("rules_only_does_not_detect_names_or_addresses")
    if any(f.entity_type == "SENSITIVE" for f in findings):
        warnings.append("overlapping_entity_types_masked_as_union")
    # The report deliberately excludes source values and original filenames.
    report = {
        "profile": engine.resolve(options),
        "counts": dict(Counter(f.entity_type for f in findings)),
        "finding_count": len(findings),
        "characters": len(source),
        "warnings": warnings,
        "output_name": f"anonymized.{extension}",
        "output_mime": mime,
    }
    return output, report
