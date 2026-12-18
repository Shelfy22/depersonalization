import io
import re
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.table import Table

from app.documents import (
    export_pdf_with_layout,
    extract,
    inspect_xlsx_route,
    preview_xlsx_headers,
    process_document,
    restore_document_tokens,
    validate_xlsx_column_policy,
)
from app.engine import Masker
from app.errors import ServiceError
from app.schemas import DocumentOptions, ExcelSheetColumns, Finding
from app.sessions import OrganizationMasker


def test_docx_split_runs_tables_headers_and_hidden_metadata(engine):
    document = Document()
    paragraph = document.add_heading("Styled heading", level=1)
    paragraph = document.add_paragraph()
    paragraph.add_run("test@")
    paragraph.add_run("example.ru")
    table = document.add_table(rows=1, cols=1)
    table.style = "Table Grid"
    table.cell(0, 0).text = "other@example.ru"
    document.sections[0].header.paragraphs[0].text = "header@example.ru"
    document.core_properties.author = "secret-author"
    stream = io.BytesIO()
    document.save(stream)
    output, report = process_document(stream.getvalue(), "docx", DocumentOptions(output="document"), engine)
    with zipfile.ZipFile(io.BytesIO(output)) as archive:
        content = b"\n".join(archive.read(n) for n in archive.namelist())
        assert not any(name.startswith("docProps/thumbnail.") for name in archive.namelist())
        assert b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"' in archive.read(
            "[Content_Types].xml"
        )
        assert b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"' in archive.read(
            "_rels/.rels"
        )
    for secret in [b"test@example.ru", b"other@example.ru", b"header@example.ru", b"secret-author"]:
        assert secret not in content
    cleaned = Document(io.BytesIO(output))
    assert len(cleaned.tables) == 1
    assert cleaned.tables[0].cell(0, 0).text.startswith("[EMAIL_")
    assert cleaned.paragraphs[0].style.name == "Heading 1"
    assert report["counts"]["EMAIL"] == 3


def test_docx_business_code_column_is_not_masked_as_an_inn(engine):
    document = Document()
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Код"
    table.cell(0, 1).text = "Игрок"
    # Valid INN checksum, but this document declares the column to be a business code.
    table.cell(1, 0).text = "7707083893"
    table.cell(1, 1).text = "Тестовая компания"
    document.add_paragraph("В описании повторяется бизнес-код 7707083893.")
    stream = io.BytesIO()
    document.save(stream)
    output, report = process_document(
        stream.getvalue(), "docx", DocumentOptions(profile="rules", output="document"), engine
    )
    cleaned = Document(io.BytesIO(output))
    assert cleaned.tables[0].cell(1, 0).text == "7707083893"
    assert "7707083893" in cleaned.paragraphs[-1].text
    assert "INN" not in report["counts"]


def test_docx_images_are_removed_without_blocking_text_anonymization(engine):
    fitz = pytest.importorskip("pymupdf")
    document = Document()
    document.add_paragraph("contact@example.ru")
    image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 10, 10), False)
    image.clear_with(255)
    document.add_picture(io.BytesIO(image.tobytes("png")))
    stream = io.BytesIO()
    document.save(stream)
    output, report = process_document(stream.getvalue(), "docx", DocumentOptions(output="document"), engine)
    with zipfile.ZipFile(io.BytesIO(output)) as archive:
        assert not any(name.startswith("word/media/") for name in archive.namelist())
    assert "contact@example.ru" not in "\n".join(p.text for p in Document(io.BytesIO(output)).paragraphs)
    assert "office_media_charts_and_embeddings_removed" in report["warnings"]


def test_xlsx_hidden_sheets_and_literals(engine):
    workbook = Workbook()
    workbook.active["A1"] = "hello@example.ru"
    hidden = workbook.create_sheet("person@example.ru")
    hidden.sheet_state = "hidden"
    hidden["C3"] = "private@example.ru"
    workbook.active["B2"] = "=literal"
    workbook.active["B2"].data_type = "s"
    stream = io.BytesIO()
    workbook.save(stream)
    output, report = process_document(stream.getvalue(), "xlsx", DocumentOptions(output="document"), engine)
    cleaned = load_workbook(io.BytesIO(output))
    assert cleaned.sheetnames == ["Sheet", "Sheet 2"]
    assert "person@example.ru" not in cleaned.sheetnames
    assert cleaned.worksheets[0]["A1"].value.startswith("[EMAIL_")
    assert cleaned.worksheets[1]["C3"].value.startswith("[EMAIL_")
    assert cleaned.worksheets[0]["B2"].data_type == "s"
    assert report["counts"]["EMAIL"] == 2


def test_xlsx_charts_are_removed_without_blocking_text_anonymization(engine):
    from openpyxl.chart import BarChart, Reference

    workbook = Workbook()
    workbook.active.append(["email", "value"])
    workbook.active.append(["chart@example.ru", 10])
    chart = BarChart()
    chart.add_data(Reference(workbook.active, min_col=2, min_row=1, max_row=2), titles_from_data=True)
    workbook.active.add_chart(chart, "D1")
    stream = io.BytesIO()
    workbook.save(stream)
    output, report = process_document(stream.getvalue(), "xlsx", DocumentOptions(output="document"), engine)
    with zipfile.ZipFile(io.BytesIO(output)) as archive:
        assert not any(name.startswith(("xl/drawings/", "xl/charts/")) for name in archive.namelist())
    assert "workbook_media_charts_and_embeddings_removed" in report["warnings"]


def test_xlsx_preview_and_employee_column_policy(engine, monkeypatch):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Выгрузка"
    sheet.append(["Внутренний ключ", "Поставщик", "Закрытая заметка", "Показатель"])
    # This happens to be a valid ten-digit INN, but the employee protects the
    # column as a business key before it reaches any detector.
    sheet.append(["7707083893", "АО Луна", "Внутренний резерв", 12345])
    instructions = workbook.create_sheet("Инструкция")
    instructions.append(["ФИО"])
    instructions.append(["Ожидаемое значение"])
    stream = io.BytesIO()
    workbook.save(stream)

    preview = preview_xlsx_headers(stream.getvalue(), engine.settings)
    assert preview == {
        "sheets": [
            {
                "name": "Выгрузка",
                "header_row": 1,
                "columns": [
                    {"name": "Внутренний ключ", "column": "A", "index": 1},
                    {"name": "Поставщик", "column": "B", "index": 2},
                    {"name": "Закрытая заметка", "column": "C", "index": 3},
                    {"name": "Показатель", "column": "D", "index": 4},
                ],
            },
            {
                "name": "Инструкция",
                "header_row": 1,
                "columns": [{"name": "ФИО", "column": "A", "index": 1}],
            },
        ]
    }
    columns = [
        ExcelSheetColumns(
            sheet="Выгрузка",
            organization_columns=["Поставщик"],
            pii_columns=["Закрытая заметка"],
            preserve_columns=["Внутренний ключ", "Показатель"],
        )
    ]
    validate_xlsx_column_policy(stream.getvalue(), columns, engine.settings)

    def reject_generic_detection(*args, **kwargs):
        raise AssertionError("Guided XLSX must not call generic NER")

    monkeypatch.setattr(engine, "detect", reject_generic_detection)
    output, report = process_document(
        stream.getvalue(),
        "xlsx",
        DocumentOptions(output="document", excel_columns=columns),
        engine,
        masker=OrganizationMasker({"ао луна": "[ORG_A1B2C3D4E5F60708]"}),
        organization_terms=["АО Луна"],
    )
    cleaned = load_workbook(io.BytesIO(output))
    assert cleaned.active["A2"].value == "7707083893"
    assert cleaned.active["B2"].value == "[ORG_A1B2C3D4E5F60708]"
    assert cleaned.active["C2"].value == "[CUSTOM_1]"
    assert cleaned.active["D2"].value == 12345
    assert cleaned["Инструкция"]["A2"].value == "Ожидаемое значение"
    assert report["counts"]["ORGANIZATION"] == 1
    assert report["profile"] == "xlsx_column_policy"
    assert "xlsx_guided_column_policy_no_ner" in report["warnings"]


def test_xlsx_column_policy_rejects_unknown_header(engine):
    workbook = Workbook()
    workbook.active.append(["Поставщик"])
    workbook.active.append(["АО Луна"])
    stream = io.BytesIO()
    workbook.save(stream)
    with pytest.raises(ServiceError, match="excel_column_not_found"):
        validate_xlsx_column_policy(
            stream.getvalue(),
            [ExcelSheetColumns(sheet="Sheet", organization_columns=["Неизвестная колонка"])],
            engine.settings,
        )


def test_xlsx_inspector_routes_by_row_threshold(settings):
    workbook = Workbook()
    workbook.active.append(["Код"])
    workbook.active.append(["1"])
    stream = io.BytesIO()
    workbook.save(stream)
    settings.xlsx_large_route_rows = 1
    inspection = inspect_xlsx_route(stream.getvalue(), settings)
    assert inspection["max_rows"] == 2
    assert inspection["recommended_processor"] == "large_xlsx"


def test_xlsx_row_limit_has_dedicated_error(engine):
    workbook = Workbook()
    workbook.active.append(["Код"])
    workbook.active.append(["1"])
    stream = io.BytesIO()
    workbook.save(stream)
    engine.settings.max_xlsx_rows = 1
    with pytest.raises(ServiceError, match="workbook_row_limit_exceeded"):
        process_document(stream.getvalue(), "xlsx", DocumentOptions(output="document"), engine)


def test_guided_xlsx_masks_only_data_rows_of_native_table(engine, monkeypatch):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Сотрудники"
    sheet["A1"] = "СОТРУДНИКИ • ИСКУССТВЕННЫЕ ПДн"
    sheet["A3"] = "Все значения вымышлены"
    sheet.append([])
    sheet.append(["ID строки", "ФИО"])
    sheet.append(["EMP-001", "Иванов Иван"])
    sheet.add_table(Table(displayName="Staff", ref="A5:B6"))
    sheet["A8"] = "Предупреждение о синтетических данных"
    stream = io.BytesIO()
    workbook.save(stream)
    columns = [ExcelSheetColumns(sheet="Сотрудники", pii_columns=["ID строки", "ФИО"])]

    monkeypatch.setattr(engine, "detect", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError()))
    output, _ = process_document(
        stream.getvalue(), "xlsx", DocumentOptions(output="document", excel_columns=columns), engine
    )
    cleaned = load_workbook(io.BytesIO(output))
    assert cleaned["Сотрудники"]["A1"].value == "СОТРУДНИКИ • ИСКУССТВЕННЫЕ ПДн"
    assert cleaned["Сотрудники"]["A3"].value == "Все значения вымышлены"
    assert cleaned["Сотрудники"]["A6"].value == "[CUSTOM_1]"
    assert cleaned["Сотрудники"]["B6"].value == "[PERSON_1]"
    assert cleaned["Сотрудники"]["A8"].value == "Предупреждение о синтетических данных"


def test_xlsx_formulas_rejected(engine):
    workbook = Workbook()
    workbook.active["A1"] = '=HYPERLINK("https://private.example.ru")'
    stream = io.BytesIO()
    workbook.save(stream)
    with pytest.raises(ServiceError, match="formulas_require_cached_values"):
        process_document(stream.getvalue(), "xlsx", DocumentOptions(), engine)


def test_xlsx_formulas_are_preserved(engine):
    workbook = Workbook()
    workbook.active["A1"] = "=1+2"
    stream = io.BytesIO()
    workbook.save(stream)
    # openpyxl does not calculate formulas. Simulate an Excel-saved cached value.
    cached = io.BytesIO()
    with zipfile.ZipFile(stream) as source, zipfile.ZipFile(cached, "w", zipfile.ZIP_DEFLATED) as target:
        for member in source.infolist():
            content = source.read(member.filename)
            if member.filename == "xl/worksheets/sheet1.xml":
                content = content.replace(b"<f>1+2</f><v></v>", b"<f>1+2</f><v>3</v>")
            target.writestr(member, content)
    output, report = process_document(cached.getvalue(), "xlsx", DocumentOptions(output="document"), engine)
    cleaned = load_workbook(io.BytesIO(output), data_only=False)
    assert cleaned.active["A1"].value == "=1+2"
    assert "xlsx_structure_preserved_with_cell_level_replacement" in report["warnings"]
    assert "xlsx_formulas_recalculate_on_open" in report["warnings"]
    assert cleaned.calculation.fullCalcOnLoad and cleaned.calculation.forceFullCalc


def test_xlsx_formulas_without_calc_properties_are_preserved(engine):
    workbook = Workbook()
    workbook.active["A1"] = "=1+2"
    stream = io.BytesIO()
    workbook.save(stream)
    # A workbook is valid without workbookPr/calcPr. openpyxl represents the
    # absent calculation settings as None after loading it.
    without_calc_properties = io.BytesIO()
    with zipfile.ZipFile(stream) as source, zipfile.ZipFile(without_calc_properties, "w", zipfile.ZIP_DEFLATED) as target:
        for member in source.infolist():
            content = source.read(member.filename)
            if member.filename == "xl/workbook.xml":
                content = re.sub(br"<calcPr[^>]*/>", b"", content)
            target.writestr(member, content)
    output, report = process_document(
        without_calc_properties.getvalue(), "xlsx", DocumentOptions(output="document"), engine
    )
    cleaned = load_workbook(io.BytesIO(output), data_only=False)
    assert cleaned.active["A1"].value == "=1+2"
    assert cleaned.calculation.fullCalcOnLoad and cleaned.calculation.forceFullCalc
    assert "xlsx_formulas_recalculate_on_open" in report["warnings"]


def test_cross_paragraph_entity_uses_same_placeholder(engine):
    document = Document()
    document.add_paragraph("Иван")
    document.add_paragraph("Иванов")
    stream = io.BytesIO()
    document.save(stream)
    output, _ = process_document(
        stream.getvalue(), "docx", DocumentOptions(output="document", dictionary=["Иван\nИванов"]), engine
    )
    cleaned = Document(io.BytesIO(output))
    assert [p.text for p in cleaned.paragraphs] == ["[CUSTOM_1]", "[CUSTOM_1]"]


def test_document_size_and_encoding_failures(settings):
    settings.max_document_chars = 10
    with pytest.raises(ServiceError, match="document_text_limit"):
        extract(b"a" * 100, "txt", settings)
    with pytest.raises(ServiceError, match="invalid_or_unsupported_document"):
        extract(b"\xff\xfe", "txt", settings)


def test_archive_expansion_limit(settings):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", "x" * (2 * 1024**2))
    settings.max_unpacked_mb = 1
    with pytest.raises(ServiceError, match="archive_unpacked_limit"):
        extract(stream.getvalue(), "docx", settings)


def test_pdf_converts_to_docx_and_removes_sensitive_text(engine):
    fitz = pytest.importorskip("pymupdf")
    original = fitz.open()
    page = original.new_page()
    page.insert_text((50, 50), "Mail: hello@example.ru")
    page.draw_rect(fitz.Rect(40, 70, 300, 150), color=(0, 0, 0), width=1)
    page.draw_line((170, 70), (170, 150), color=(0, 0, 0), width=1)
    page.draw_line((40, 110), (300, 110), color=(0, 0, 0), width=1)
    page.insert_text((50, 95), "invoice@example.ru")
    page.insert_text((180, 95), "value")
    original.set_metadata({"author": "private-author"})
    original.embfile_add("secret.txt", b"secret attachment")
    output, report = process_document(original.tobytes(), "pdf", DocumentOptions(output="document"), engine)
    text = "\n".join(paragraph.text for paragraph in Document(io.BytesIO(output)).paragraphs)
    assert "hello@example.ru" not in text and "invoice@example.ru" not in text
    assert "[EMAIL_" in text
    assert len(Document(io.BytesIO(output)).tables) == 1
    assert Document(io.BytesIO(output)).tables[0].cell(0, 0).text.startswith("[EMAIL_")
    assert report["counts"]["EMAIL"] == 2
    assert report["output_name"] == "anonymized.docx"
    assert "pdf_converted_by_pdf2docx" in report["warnings"]


def test_pdf_redacts_only_the_detected_repeated_occurrence(engine):
    """A detector offset must not make search_for redact every equal page value."""
    fitz = pytest.importorskip("pymupdf")
    original = fitz.open()
    page = original.new_page()
    page.insert_text((50, 50), "First: duplicate@example.ru")
    page.insert_text((50, 90), "Second: duplicate@example.ru")
    data = original.tobytes()
    extracted = extract(data, "pdf", engine.settings)
    source = "\n".join(segment.text for segment in extracted.segments)
    value = "duplicate@example.ru"
    finding = Finding(
        start=source.index(value),
        end=source.index(value) + len(value),
        entity_type="EMAIL",
        score=1,
        sources=["test"],
    )
    output = export_pdf_with_layout(data, extracted, [finding], Masker())
    with fitz.open(stream=output, filetype="pdf") as cleaned:
        text = cleaned[0].get_text()
    assert text.count(value) == 1
    assert "[EMAIL_1]" in text


def test_pdf_writes_reversible_organization_token(engine):
    fitz = pytest.importorskip("pymupdf")
    original = fitz.open()
    page = original.new_page()
    page.insert_text((50, 50), "Company Test")
    data = original.tobytes()
    output, report = process_document(
        data,
        "pdf",
        DocumentOptions(output="document", entities=["ORGANIZATION"]),
        engine,
        masker=OrganizationMasker({"company test": "[ORG_A1B2C3D4]"}),
        organization_terms=["Company Test"],
    )
    text = "\n".join(paragraph.text for paragraph in Document(io.BytesIO(output)).paragraphs)
    assert "Company Test" not in text
    assert "[ORG_A1B2C3D4]" in text
    assert report["output_name"] == "anonymized.docx"


def test_pdf_business_code_column_preserves_repeated_values(engine):
    fitz = pytest.importorskip("pymupdf")
    original = fitz.open()
    page = original.new_page()
    page.insert_text((50, 50), "Code")
    page.insert_text((150, 50), "Player")
    page.insert_text((250, 50), "Category")
    page.insert_text((50, 75), "7707083893")
    page.insert_text((50, 105), "Repeated: 7707083893")
    output, report = process_document(
        original.tobytes(), "pdf", DocumentOptions(profile="rules", output="document"), engine
    )
    text = "\n".join(paragraph.text for paragraph in Document(io.BytesIO(output)).paragraphs)
    assert text.count("7707083893") == 2
    assert "INN" not in report["counts"]


def test_pdf_redacts_every_detected_repeated_medical_value(engine):
    fitz = pytest.importorskip("pymupdf")
    original = fitz.open()
    for page_number in range(2):
        page = original.new_page()
        page.insert_font(fontname="arial", fontfile="C:/Windows/Fonts/arial.ttf")
        page.insert_text(
            (50, 50),
            f"Диагноз пациента {page_number + 1}: сахарный диабет второго типа.",
            fontname="arial",
        )
    output, report = process_document(
        original.tobytes(), "pdf", DocumentOptions(profile="rules", output="document"), engine
    )
    text = "\n".join(paragraph.text for paragraph in Document(io.BytesIO(output)).paragraphs)
    assert "сахарный диабет" not in text.casefold()
    assert report["counts"]["MEDICAL_INFO"] == 2


def test_pdf_images_and_empty_pages_rejected(engine):
    fitz = pytest.importorskip("pymupdf")
    document = fitz.open()
    document.new_page()
    with pytest.raises(ServiceError, match="requires_ocr"):
        process_document(document.tobytes(), "pdf", DocumentOptions(), engine)
    page = document[0]
    page.insert_text((50, 50), "some text")
    image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 10, 10), False)
    image.clear_with(255)
    page.insert_image(fitz.Rect(50, 80, 100, 130), pixmap=image)
    output, report = process_document(document.tobytes(), "pdf", DocumentOptions(output="document"), engine)
    with zipfile.ZipFile(io.BytesIO(output)) as archive:
        assert not any(name.startswith("word/media/") for name in archive.namelist())
    assert "pdf_media_removed" in report["warnings"]


def test_restore_tokens_in_docx_and_xlsx(engine):
    tokens = {
        "[PERSON_A1B2C3D4]": "Ivan Petrov",
        "[PHONE_E5F60708]": "+7 900 123-45-67",
    }
    document = Document()
    document.add_paragraph("Owner: [PERSON_A1B2C3D4], phone [PHONE_E5F60708]")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "[PERSON_A1B2C3D4]"
    source = io.BytesIO()
    document.save(source)
    output, mime, extension = restore_document_tokens(source.getvalue(), "docx", tokens, engine.settings)
    restored = Document(io.BytesIO(output))
    assert mime.endswith("wordprocessingml.document") and extension == "docx"
    assert restored.paragraphs[0].text == "Owner: Ivan Petrov, phone +7 900 123-45-67"
    assert restored.tables[0].cell(0, 0).text == "Ivan Petrov"

    workbook = Workbook()
    workbook.active["A1"] = "[PERSON_A1B2C3D4]"
    workbook.active["B1"] = "[PHONE_E5F60708]"
    source = io.BytesIO()
    workbook.save(source)
    output, mime, extension = restore_document_tokens(source.getvalue(), "xlsx", tokens, engine.settings)
    restored = load_workbook(io.BytesIO(output))
    assert mime.endswith("spreadsheetml.sheet") and extension == "xlsx"
    assert restored.active["A1"].value == "Ivan Petrov"
    assert restored.active["B1"].value == "+7 900 123-45-67"


def test_restore_tokens_in_pptx_xml_and_escapes_source_text(engine):
    source = io.BytesIO()
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("ppt/presentation.xml", '<p:presentation xmlns:p="urn:test"/>')
        archive.writestr(
            "ppt/slides/slide1.xml",
            '<p:sld xmlns:p="urn:test"><p:t>[PERSON_A1B2C3D4]</p:t></p:sld>',
        )
    output, mime, extension = restore_document_tokens(
        source.getvalue(), "pptx", {"[PERSON_A1B2C3D4]": "A & B"}, engine.settings
    )
    with zipfile.ZipFile(io.BytesIO(output)) as archive:
        content = archive.read("ppt/slides/slide1.xml")
    assert b"A &amp; B" in content
    assert mime.endswith("presentationml.presentation") and extension == "pptx"
