import base64

import pytest

from app.schemas import EntityType, Finding, Options
from app.sessions import (
    OrganizationMasker,
    SessionCipher,
    SessionMasker,
    _anonymized_filename,
    _new_token,
    parse_organization_review,
)


def test_session_cipher_encrypts_and_binds_context():
    cipher = SessionCipher(base64.urlsafe_b64encode(b"x" * 32).decode().rstrip("="))
    encrypted = cipher.encrypt("ООО Альфа", "organization:session-a")
    assert "ООО Альфа".encode() not in encrypted
    assert cipher.decrypt(encrypted, "organization:session-a") == "ООО Альфа".encode()


def test_organization_terms_are_reversible_while_pii_stays_masked(engine):
    text = "ООО Альфа: director@example.org"
    options = Options(entities=[EntityType.ORGANIZATION, EntityType.EMAIL])
    findings = engine.detect(text, options, organization_terms=["ООО Альфа"])
    masker = OrganizationMasker({"ооо альфа": "[ORG_A1B2C3D4]"})
    masked = masker.apply(text, findings)
    assert masked.startswith("[ORG_A1B2C3D4]: [EMAIL_")
    assert "ООО Альфа" not in masked
    assert "director@example.org" not in masked


def test_session_masker_makes_every_entity_reversible():
    text = "Ivan, +7 900 123-45-67, 123-456-789 00"
    findings = [
        Finding(start=0, end=4, entity_type="PERSON", score=1, sources=["test"]),
        Finding(start=6, end=22, entity_type="PHONE", score=1, sources=["test"]),
        Finding(start=24, end=len(text), entity_type="SNILS", score=1, sources=["test"]),
    ]
    masker = SessionMasker({})
    output = masker.apply(text, findings)
    assert output.count("[") == 3
    assert {kind for kind, _ in masker.token_values.values()} == {"PERSON", "PHONE", "SNILS"}
    restored = output
    for token, (_, value) in masker.token_values.items():
        restored = restored.replace(token, value)
    assert restored == text


def test_session_masker_uses_distinct_tokens_for_excel_columns():
    finding = Finding(start=0, end=5, entity_type="ORGANIZATION", score=1, sources=["test"])
    masker = SessionMasker({})
    masker.set_excel_column("Data", "Supplier")
    supplier = masker.apply("North", [finding])
    masker.clear_excel_column()
    masker.set_excel_column("Data", "Buyer")
    buyer = masker.apply("North", [finding])
    masker.clear_excel_column()
    assert supplier.startswith("[ORG_SUPPLIER_")
    assert buyer.startswith("[ORG_BUYER_")
    assert supplier != buyer
    labels = {kind for kind, value in masker.token_values.values() if value == "North"}
    assert any(label.startswith("ORG_SUPPLIER_") for label in labels)
    assert any(label.startswith("ORG_BUYER_") for label in labels)


def test_reviewed_organization_wins_over_overlapping_model_finding(engine, monkeypatch):
    text = "Деан"
    original_detect = engine.rules.analyze

    def conflicting_detect(value, entities, artifacts):
        result = original_detect(value, entities, artifacts)
        return [type("Result", (), {"start": 0, "end": 4, "entity_type": "PERSON", "score": 0.9})(), *result]

    monkeypatch.setattr(engine.rules, "analyze", conflicting_detect)
    options = Options(entities=[EntityType.PERSON, EntityType.ORGANIZATION])
    findings = engine.detect(text, options, organization_terms=["Деан"])
    assert [(item.entity_type, item.start, item.end) for item in findings] == [("ORGANIZATION", 0, 4)]


def test_excluded_organization_is_not_replaced_by_a_generic_model_mask(engine, monkeypatch):
    text = "Розничные магазины"

    class GenericModel:
        name = "generic-model"

        @staticmethod
        def analyze_custom(value, entities, labels):
            return [type("Result", (), {"start": 0, "end": len(value), "entity_type": "ORGANIZATION", "score": 0.9})()]

    monkeypatch.setattr(engine, "gliner", GenericModel())
    findings = engine.detect(
        text,
        Options(profile="gliner", entities=[EntityType.ORGANIZATION]),
        excluded_terms=["Розничные магазины"],
    )
    assert findings == []


def test_unreviewed_organization_falls_back_to_irreversible_mask():
    text = "ООО Альфа"
    masker = OrganizationMasker({})
    finding = Finding(start=0, end=len(text), entity_type="ORGANIZATION", score=1, sources=["test"])
    assert masker.replacement(text, finding) == "[ORGANIZATION_1]"


def test_organization_tokens_are_opaque_and_nonsequential():
    first, second = _new_token(), _new_token()
    assert first.startswith("[ORG_") and first.endswith("]")
    assert first != second


def test_result_filename_preserves_stem_and_uses_actual_output_extension():
    assert _anonymized_filename("Отчёт за декабрь.xlsx", "xlsx") == "Отчёт за декабрь_anonymization.xlsx"
    # PDF is intentionally converted to a DOCX output, and a client-supplied
    # path must never become part of the server's download name.
    assert _anonymized_filename("..\\contracts/report.pdf", "docx") == "report_anonymization.docx"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Добавить: ЭТМ, РАЭК", (["ЭТМ", "РАЭК"], [])),
        ("ИСКЛЮЧИТЬ: Инфраструктура; Электрика", ([], ["Инфраструктура", "Электрика"])),
        (
            'Добавить: "ООО Ромашка, Север", АО Альфа. Исключить: ЦКГ «Розничные магазины»',
            (["ООО Ромашка, Север", "АО Альфа"], ["ЦКГ «Розничные магазины»"]),
        ),
        (
            "Добавить:\nООО Пример\nАО Другая компания\nИсключить:\nИнфраструктура",
            (["ООО Пример", "АО Другая компания"], ["Инфраструктура"]),
        ),
    ],
)
def test_organization_review_parser_accepts_one_line_and_legacy_formats(message, expected):
    assert parse_organization_review(message) == expected


def test_organization_review_parser_deduplicates_terms():
    assert parse_organization_review("Добавить: ЭТМ, этм\nИсключить: ЦКГ, ЦКГ") == (["ЭТМ"], ["ЦКГ"])


def test_session_api_requires_database_configuration(client):
    response = client.post(
        "/v1/sessions/text",
        json={"user_id": "employee-42", "filename": "message.txt", "text": "ООО Альфа"},
    )
    assert response.status_code == 503
    assert response.json() == {"error": "organization_sessions_not_configured"}


def test_active_sessions_requires_database_configuration(client):
    response = client.get("/v1/sessions/active", headers={"X-User-Id": "employee-42", "X-Chat-Id": "chat-1"})
    assert response.status_code == 503
    assert response.json() == {"error": "organization_sessions_not_configured"}
