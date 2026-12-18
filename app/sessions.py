"""Reversible session tokens backed by encrypted PostgreSQL session storage.

The ordinary anonymization API deliberately remains irreversible.  A session is a
separate, explicitly authorised workflow: every value which is replaced by a token is
stored encrypted and may be restored only by the owner of that session before its TTL.
"""

import base64
import hashlib
import hmac
import json
import queue
import re
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.rows import dict_row

from app.config import Settings
from app.documents import process_document
from app.engine import DetectionEngine, Masker
from app.errors import ServiceError
from app.schemas import DocumentOptions, EntityType, ExcelSheetColumns, SessionContext


class SessionCipher:
    """AES-256-GCM envelope used for originals, mappings and user metadata."""

    def __init__(self, encoded_key: str):
        try:
            padded = encoded_key.strip() + "=" * (-len(encoded_key.strip()) % 4)
            key = base64.urlsafe_b64decode(padded.encode("ascii"))
        except (UnicodeEncodeError, ValueError) as exc:
            raise ValueError("invalid organization mapping key") from exc
        if len(key) != 32:
            raise ValueError("organization mapping key must contain exactly 32 bytes")
        self.key = key
        self.aead = AESGCM(key)

    def encrypt(self, value: str | bytes, aad: str) -> bytes:
        plaintext = value.encode("utf-8") if isinstance(value, str) else value
        nonce = secrets.token_bytes(12)
        return nonce + self.aead.encrypt(nonce, plaintext, aad.encode("utf-8"))

    def decrypt(self, value: bytes, aad: str) -> bytes:
        if len(value) < 12 + 16:
            raise ServiceError("session_storage_unavailable", 503)
        try:
            return self.aead.decrypt(value[:12], value[12:], aad.encode("utf-8"))
        except Exception as exc:
            raise ServiceError("session_storage_unavailable", 503) from exc

    def digest(self, namespace: str, value: str) -> bytes:
        return hmac.digest(self.key, f"{namespace}:{value}".encode(), "sha256")


class SessionMasker(Masker):
    """Create opaque reversible tokens for every finding in one session.

    Organization tokens are allocated before finalization, because a reviewed company
    has to receive one stable token across a workbook and subsequent LLM messages.
    Other entity values are allocated while the document is written.  The mapping is
    kept only in this request object and is encrypted before the worker completes.
    """

    def __init__(self, organization_tokens: dict[str, str], mode: str = "replace"):
        # ``redact`` is intentionally not supported for reversible sessions: a
        # redacted value cannot be decoded.  Session creation normalises the mode,
        # this guard also protects direct internal callers.
        super().__init__("replace" if mode == "redact" else mode)
        self.organization_tokens = organization_tokens
        self.token_values: dict[str, tuple[str, str]] = {}
        self._values: dict[tuple[str, str], str] = {}
        self._excel_context: str | None = None

    def set_excel_column(self, sheet_name: str, header: str | None) -> None:
        """Make XLSX placeholders visibly distinct for each source column.

        A short digest distinguishes equal headings on different sheets without
        putting a confidential full sheet name into the token.  The readable header
        fragment lets an employee identify the column in an LLM response.
        """
        source = f"{sheet_name}\x1f{header or 'column'}"
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:6].upper()
        self._excel_context = f"{_token_slug(header or 'column')}_{digest}"

    def clear_excel_column(self) -> None:
        self._excel_context = None

    def register_organizations(self, terms: list[str]) -> None:
        """Bind reviewed canonical organization values to their preallocated tokens."""
        for term in terms:
            token = self.organization_tokens.get(term.casefold())
            if token:
                self.token_values[token] = ("ORGANIZATION", term)

    def replacement(self, text, finding):
        value = text[finding.start : finding.end]
        entity_type = str(finding.entity_type)
        if entity_type == "ORGANIZATION" and self._excel_context is None:
            token = self.organization_tokens.get(value.casefold())
            if token:
                return token
        token_type = _xlsx_token_type(entity_type, self._excel_context)
        key = (token_type, value)
        token = self._values.get(key)
        if token is None:
            token = _new_token(token_type)
            self._values[key] = token
            self.token_values[token] = (token_type, value)
        return token


class OrganizationMasker(Masker):
    """Legacy organization-only masker used by non-session callers and tests.

    Reversible sessions use :class:`SessionMasker`; retaining this small class keeps
    the ordinary API's irreversible behaviour unchanged.
    """

    def __init__(self, organization_tokens: dict[str, str], mode: str = "replace"):
        super().__init__(mode)
        self.organization_tokens = organization_tokens

    def replacement(self, text, finding):
        if finding.entity_type == "ORGANIZATION" and self.mode != "redact":
            token = self.organization_tokens.get(text[finding.start : finding.end].casefold())
            if token:
                return token
        return super().replacement(text, finding)


class SessionStore:
    """Small synchronous PostgreSQL repository. Connections are short-lived by design."""

    def __init__(self, settings: Settings):
        url = settings.database_url.get_secret_value()
        key = settings.organization_mapping_key.get_secret_value()
        if not url or not key:
            raise ServiceError("organization_sessions_not_configured", 503)
        try:
            self.cipher = SessionCipher(key)
        except ValueError as exc:
            raise RuntimeError("Set ANON_ORGANIZATION_MAPPING_KEY to a base64url 32-byte key") from exc
        self.database_url = url
        self.ttl = settings.session_ttl_seconds
        self.download_ttl = settings.download_token_ttl_seconds
        self.processor = settings.service_mode

    def connect(self):
        try:
            return psycopg.connect(self.database_url, row_factory=dict_row)
        except psycopg.Error as exc:
            raise ServiceError("session_storage_unavailable", 503) from exc

    def initialize(self):
        try:
            with self.connect() as connection, connection.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS anon_report_sessions (
                        session_id UUID PRIMARY KEY,
                        owner_digest BYTEA NOT NULL,
                        chat_digest BYTEA,
                        email_ciphertext BYTEA,
                        filename_ciphertext BYTEA NOT NULL,
                        source_kind VARCHAR(8) NOT NULL,
                        processor VARCHAR(16) NOT NULL DEFAULT 'standard',
                        source_ciphertext BYTEA NOT NULL,
                        options_json JSONB NOT NULL,
                        status VARCHAR(32) NOT NULL,
                        result_ciphertext BYTEA,
                        result_mime TEXT,
                        result_extension VARCHAR(8),
                        error_code VARCHAR(80),
                        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        expires_at TIMESTAMPTZ NOT NULL,
                        finalized_at TIMESTAMPTZ
                    );
                    CREATE TABLE IF NOT EXISTS anon_session_organizations (
                        session_id UUID NOT NULL REFERENCES anon_report_sessions(session_id) ON DELETE CASCADE,
                        term_digest BYTEA NOT NULL,
                        term_ciphertext BYTEA NOT NULL,
                        source VARCHAR(16) NOT NULL,
                        token VARCHAR(32),
                        PRIMARY KEY (session_id, term_digest),
                        UNIQUE (session_id, token)
                    );
                    CREATE TABLE IF NOT EXISTS anon_session_tokens (
                        session_id UUID NOT NULL REFERENCES anon_report_sessions(session_id) ON DELETE CASCADE,
                        token VARCHAR(96) NOT NULL,
                        entity_type VARCHAR(40) NOT NULL,
                        value_digest BYTEA NOT NULL,
                        value_ciphertext BYTEA NOT NULL,
                        PRIMARY KEY (session_id, token),
                        UNIQUE (session_id, entity_type, value_digest)
                    );
                    CREATE TABLE IF NOT EXISTS anon_session_organization_exclusions (
                        session_id UUID NOT NULL REFERENCES anon_report_sessions(session_id) ON DELETE CASCADE,
                        term_digest BYTEA NOT NULL,
                        term_ciphertext BYTEA NOT NULL,
                        PRIMARY KEY (session_id, term_digest)
                    );
                    CREATE INDEX IF NOT EXISTS anon_report_sessions_expiry
                        ON anon_report_sessions (expires_at);
                    CREATE TABLE IF NOT EXISTS anon_session_download_tokens (
                        token_digest BYTEA PRIMARY KEY,
                        session_id UUID NOT NULL REFERENCES anon_report_sessions(session_id) ON DELETE CASCADE,
                        expires_at TIMESTAMPTZ NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS anon_session_download_tokens_expiry
                        ON anon_session_download_tokens (expires_at);
                    ALTER TABLE anon_report_sessions ADD COLUMN IF NOT EXISTS error_code VARCHAR(80);
                    ALTER TABLE anon_report_sessions ADD COLUMN IF NOT EXISTS processor VARCHAR(16) NOT NULL DEFAULT 'standard';
                    """
                )
        except ServiceError:
            raise
        except psycopg.Error as exc:
            raise ServiceError("session_storage_unavailable", 503) from exc

    def _purge(self, cursor):
        cursor.execute("DELETE FROM anon_report_sessions WHERE expires_at <= CURRENT_TIMESTAMP")
        cursor.execute("DELETE FROM anon_session_download_tokens WHERE expires_at <= CURRENT_TIMESTAMP")

    def create(
        self,
        context: SessionContext,
        kind: str,
        data: bytes,
        options: DocumentOptions,
        *,
        status: str = "detecting",
    ):
        session_id = uuid.uuid4()
        owner = self.cipher.digest("owner", context.user_id)
        expires_at = datetime.now(UTC) + timedelta(seconds=self.ttl)
        options_json = json.dumps(options.model_dump(mode="json"), separators=(",", ":"))
        try:
            with self.connect() as connection, connection.cursor() as cursor:
                self._purge(cursor)
                cursor.execute(
                    """
                    INSERT INTO anon_report_sessions (
                        session_id, owner_digest, chat_digest, email_ciphertext, filename_ciphertext,
                        source_kind, processor, source_ciphertext, options_json, status, expires_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                    """,
                    (
                        session_id,
                        owner,
                        self.cipher.digest("chat", context.chat_id) if context.chat_id else None,
                        self.cipher.encrypt(context.user_email, f"email:{session_id}") if context.user_email else None,
                        self.cipher.encrypt(context.filename, f"filename:{session_id}"),
                        kind,
                        self.processor,
                        self.cipher.encrypt(data, f"source:{session_id}"),
                        options_json,
                        status,
                        expires_at,
                    ),
                )
            return str(session_id), expires_at
        except ServiceError:
            raise
        except (psycopg.Error, ValueError, TypeError) as exc:
            raise ServiceError("session_storage_unavailable", 503) from exc

    def _insert_terms(self, cursor, session_id: uuid.UUID | str, terms: list[str], source: str):
        for value in _unique_terms(terms):
            digest = self.cipher.digest("organization", value.casefold())
            cursor.execute(
                """
                INSERT INTO anon_session_organizations (session_id, term_digest, term_ciphertext, source)
                VALUES (%s, %s, %s, %s) ON CONFLICT (session_id, term_digest) DO NOTHING
                """,
                (session_id, digest, self.cipher.encrypt(value, f"organization:{session_id}:{digest.hex()}"), source),
            )

    def _insert_exclusions(self, cursor, session_id: uuid.UUID | str, terms: list[str]):
        for value in _unique_terms(terms):
            digest = self.cipher.digest("organization", value.casefold())
            cursor.execute(
                """
                INSERT INTO anon_session_organization_exclusions (session_id, term_digest, term_ciphertext)
                VALUES (%s, %s, %s) ON CONFLICT (session_id, term_digest) DO NOTHING
                """,
                (session_id, digest, self.cipher.encrypt(value, f"organization-exclusion:{session_id}:{digest.hex()}")),
            )

    def add_terms(self, session_id: str, user_id: str, terms: list[str]):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"review"})
            for value in _unique_terms(terms):
                cursor.execute(
                    "DELETE FROM anon_session_organization_exclusions WHERE session_id = %s AND term_digest = %s",
                    (row["session_id"], self.cipher.digest("organization", value.casefold())),
                )
            self._insert_terms(cursor, row["session_id"], terms, "manual")
            return self._public(cursor, row)

    def remove_terms(self, session_id: str, user_id: str, terms: list[str]):
        """Remove false organization candidates before the employee confirms review."""
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"review"})
            for value in _unique_terms(terms):
                cursor.execute(
                    "DELETE FROM anon_session_organizations WHERE session_id = %s AND term_digest = %s",
                    (row["session_id"], self.cipher.digest("organization", value.casefold())),
                )
            self._insert_exclusions(cursor, row["session_id"], terms)
            return self._public(cursor, row)

    def review_terms(self, session_id: str, user_id: str, add: list[str], exclude: list[str]):
        """Apply one employee review message atomically before finalization."""
        excluded = _unique_terms(exclude)
        excluded_keys = {value.casefold() for value in excluded}
        added = [value for value in _unique_terms(add) if value.casefold() not in excluded_keys]
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"review"})
            for value in excluded:
                cursor.execute(
                    "DELETE FROM anon_session_organizations WHERE session_id = %s AND term_digest = %s",
                    (row["session_id"], self.cipher.digest("organization", value.casefold())),
                )
            self._insert_exclusions(cursor, row["session_id"], excluded)
            for value in added:
                cursor.execute(
                    "DELETE FROM anon_session_organization_exclusions WHERE session_id = %s AND term_digest = %s",
                    (row["session_id"], self.cipher.digest("organization", value.casefold())),
                )
            self._insert_terms(cursor, row["session_id"], added, "manual")
            return {**self._public(cursor, row), "added": added, "excluded": excluded}

    def get_public(self, session_id: str, user_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, _VISIBLE_STATES)
            return self._public(cursor, row)

    def active(self, user_id: str, chat_id: str):
        """List, rather than guess, all non-expired sessions for one chat context."""
        with self.connect() as connection, connection.cursor() as cursor:
            self._purge(cursor)
            cursor.execute(
                """
                SELECT * FROM anon_report_sessions
                WHERE owner_digest = %s AND chat_digest = %s AND status IN ('excel_configuring', 'detecting', 'review', 'finalizing', 'awaiting_llm')
                ORDER BY created_at DESC
                LIMIT 20
                """,
                (self.cipher.digest("owner", user_id), self.cipher.digest("chat", chat_id)),
            )
            return {"sessions": [self._public(cursor, row) for row in cursor.fetchall()]}

    def get_for_detection(self, session_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._internal(cursor, session_id, {"detecting"})
            return self._decode_row(cursor, row)

    def get_for_excel_configuration(self, session_id: str, user_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"excel_configuring"})
            if row["source_kind"] != "xlsx":
                raise ServiceError("excel_configuration_not_available", 409)
            return self._decode_row(cursor, row)

    def complete_excel_configuration(
        self, session_id: str, user_id: str, columns: list[ExcelSheetColumns]
    ):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"excel_configuring"})
            options = DocumentOptions.model_validate(row["options_json"])
            options = options.model_copy(update={"excel_columns": columns})
            cursor.execute(
                """
                UPDATE anon_report_sessions
                SET options_json = %s::jsonb, status = 'detecting', error_code = NULL
                WHERE session_id = %s
                """,
                (json.dumps(options.model_dump(mode="json"), separators=(",", ":")), row["session_id"]),
            )
            row["status"] = "detecting"
            return self._public(cursor, row)

    def revert_excel_configuration(self, session_id: str, user_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"detecting"})
            cursor.execute(
                "UPDATE anon_report_sessions SET status = 'excel_configuring' WHERE session_id = %s",
                (row["session_id"],),
            )

    def complete_detection(self, session_id: str, terms: list[str]):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._internal(cursor, session_id, {"detecting"})
            self._insert_terms(cursor, row["session_id"], terms, "detected")
            cursor.execute(
                "UPDATE anon_report_sessions SET status = 'review', error_code = NULL WHERE session_id = %s",
                (row["session_id"],),
            )

    def claim_finalization(self, session_id: str, user_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"review"})
            cursor.execute(
                "UPDATE anon_report_sessions SET status = 'finalizing', error_code = NULL WHERE session_id = %s",
                (row["session_id"],),
            )
            row["status"] = "finalizing"
            return self._public(cursor, row)

    def get_for_finalization(self, session_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._internal(cursor, session_id, {"finalizing"})
            return (
                self._decode_row(cursor, row),
                self._terms(cursor, row["session_id"]),
                self._excluded_terms(cursor, row["session_id"]),
            )

    def revert_finalization(self, session_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            cursor.execute(
                "UPDATE anon_report_sessions SET status = 'review' WHERE session_id = %s AND status = 'finalizing'",
                (session_id,),
            )

    def save_result(
        self,
        session_id: str,
        output: bytes,
        mime: str,
        extension: str,
        organization_tokens: dict[str, str],
        reversible_tokens: dict[str, tuple[str, str]],
    ):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._internal(cursor, session_id, {"finalizing"})
            self._save_organization_tokens(cursor, row["session_id"], organization_tokens)
            self._save_reversible_tokens(cursor, row["session_id"], reversible_tokens)
            cursor.execute(
                """
                UPDATE anon_report_sessions
                SET status = 'awaiting_llm', result_ciphertext = %s, result_mime = %s,
                    result_extension = %s, finalized_at = CURRENT_TIMESTAMP
                WHERE session_id = %s
                """,
                (self.cipher.encrypt(output, f"result:{row['session_id']}"), mime, extension, row["session_id"]),
            )

    def fail(self, session_id: str, code: str):
        try:
            with self.connect() as connection, connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE anon_report_sessions SET status = 'failed', error_code = %s
                    WHERE session_id = %s AND status IN ('detecting', 'finalizing')
                    """,
                    (code[:80], session_id),
                )
        except ServiceError:
            # There is no safe secondary persistence channel for an unavailable database.
            pass

    def result(self, session_id: str, user_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"awaiting_llm"})
            if not row["result_ciphertext"]:
                raise ServiceError("session_result_not_available", 409)
            return (
                self.cipher.decrypt(row["result_ciphertext"], f"result:{row['session_id']}"),
                row["result_mime"],
                _anonymized_filename(
                    self.cipher.decrypt(row["filename_ciphertext"], f"filename:{row['session_id']}").decode("utf-8"),
                    row["result_extension"],
                ),
            )

    def issue_download_token(self, session_id: str, user_id: str):
        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(seconds=self.download_ttl)
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"awaiting_llm"})
            if not row["result_ciphertext"]:
                raise ServiceError("session_result_not_available", 409)
            self._purge(cursor)
            cursor.execute(
                "INSERT INTO anon_session_download_tokens (token_digest, session_id, expires_at) VALUES (%s, %s, %s)",
                (self.cipher.digest("download", token), row["session_id"], expires_at),
            )
        return {"download_path": f"/downloads/{token}", "expires_at": expires_at.isoformat()}

    def consume_download_token(self, token: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            raise ServiceError("download_not_found_or_expired", 410)
        with self.connect() as connection, connection.cursor() as cursor:
            self._purge(cursor)
            cursor.execute(
                """
                DELETE FROM anon_session_download_tokens
                WHERE token_digest = %s AND expires_at > CURRENT_TIMESTAMP
                RETURNING session_id
                """,
                (self.cipher.digest("download", token),),
            )
            item = cursor.fetchone()
            if item is None:
                raise ServiceError("download_not_found_or_expired", 410)
            cursor.execute("SELECT * FROM anon_report_sessions WHERE session_id = %s", (item["session_id"],))
            row = cursor.fetchone()
            if row is None or row["status"] != "awaiting_llm" or not row["result_ciphertext"]:
                raise ServiceError("download_not_found_or_expired", 410)
            return (
                self.cipher.decrypt(row["result_ciphertext"], f"result:{row['session_id']}"),
                row["result_mime"],
                _anonymized_filename(
                    self.cipher.decrypt(row["filename_ciphertext"], f"filename:{row['session_id']}").decode("utf-8"),
                    row["result_extension"],
                ),
            )

    def restore_tokens(self, session_id: str, user_id: str) -> dict[str, str]:
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, {"awaiting_llm"})
            token_map = self._tokens(cursor, row["session_id"])
        return token_map

    def restore(self, session_id: str, user_id: str, text: str):
        token_map = self.restore_tokens(session_id, user_id)
        if not token_map:
            return text
        pattern = re.compile("|".join(re.escape(token) for token in sorted(token_map, key=len, reverse=True)))
        return pattern.sub(lambda match: token_map[match.group(0)], text)

    def cancel(self, session_id: str, user_id: str):
        with self.connect() as connection, connection.cursor() as cursor:
            row = self._authorized(cursor, session_id, user_id, _VISIBLE_STATES)
            cursor.execute("DELETE FROM anon_report_sessions WHERE session_id = %s", (row["session_id"],))

    def _authorized(self, cursor, session_id: str, user_id: str, states: set[str]):
        try:
            parsed = uuid.UUID(session_id)
        except ValueError as exc:
            raise ServiceError("session_not_found_or_expired", 404) from exc
        self._purge(cursor)
        cursor.execute(
            "SELECT * FROM anon_report_sessions WHERE session_id = %s AND owner_digest = %s",
            (parsed, self.cipher.digest("owner", user_id)),
        )
        row = cursor.fetchone()
        if row is None:
            raise ServiceError("session_not_found_or_expired", 404)
        if row["status"] not in states:
            raise ServiceError("session_action_not_allowed", 409)
        return row

    def _internal(self, cursor, session_id: str, states: set[str]):
        try:
            parsed = uuid.UUID(session_id)
        except ValueError as exc:
            raise ServiceError("session_not_found_or_expired", 404) from exc
        self._purge(cursor)
        cursor.execute("SELECT * FROM anon_report_sessions WHERE session_id = %s", (parsed,))
        row = cursor.fetchone()
        if row is None:
            raise ServiceError("session_not_found_or_expired", 404)
        if row["status"] not in states:
            raise ServiceError("session_action_not_allowed", 409)
        return row

    def _public(self, cursor, row):
        organizations = [item["term"] for item in self._terms(cursor, row["session_id"])]
        return {
            "session_id": str(row["session_id"]),
            "status": row["status"],
            "source_kind": row["source_kind"],
            "processor": row.get("processor", "standard"),
            "organizations": organizations,
            "organization_count": len(organizations),
            "expires_at": row["expires_at"].isoformat(),
            **({"error": row["error_code"]} if row.get("error_code") else {}),
        }

    def _decode_row(self, cursor, row):
        session_id = row["session_id"]
        return {
            "session_id": str(session_id),
            "kind": row["source_kind"],
            "processor": row.get("processor", "standard"),
            "data": self.cipher.decrypt(row["source_ciphertext"], f"source:{session_id}"),
            "filename": self.cipher.decrypt(row["filename_ciphertext"], f"filename:{session_id}").decode("utf-8"),
            "options": DocumentOptions.model_validate(row["options_json"]),
        }

    def _terms(self, cursor, session_id):
        cursor.execute(
            "SELECT term_digest, term_ciphertext, source FROM anon_session_organizations WHERE session_id = %s ORDER BY source, term_digest",
            (session_id,),
        )
        return [
            {
                "term": self.cipher.decrypt(
                    item["term_ciphertext"], f"organization:{session_id}:{bytes(item['term_digest']).hex()}"
                ).decode("utf-8"),
                "source": item["source"],
                "digest": bytes(item["term_digest"]),
            }
            for item in cursor.fetchall()
        ]

    def _excluded_terms(self, cursor, session_id):
        cursor.execute(
            "SELECT term_digest, term_ciphertext FROM anon_session_organization_exclusions WHERE session_id = %s",
            (session_id,),
        )
        return [
            self.cipher.decrypt(
                item["term_ciphertext"], f"organization-exclusion:{session_id}:{bytes(item['term_digest']).hex()}"
            ).decode("utf-8")
            for item in cursor.fetchall()
        ]

    def _save_organization_tokens(self, cursor, session_id, token_map: dict[str, str]):
        for term, token in token_map.items():
            digest = self.cipher.digest("organization", term.casefold())
            cursor.execute(
                "UPDATE anon_session_organizations SET token = %s WHERE session_id = %s AND term_digest = %s",
                (token, session_id, digest),
            )

    def _save_reversible_tokens(self, cursor, session_id, token_map: dict[str, tuple[str, str]]):
        """Persist mappings encrypted with per-token authenticated data.

        A digest prevents duplicate plaintext storage without making values visible in
        database indexes.  The raw value is never stored in a JSON session payload.
        """
        for token, (entity_type, value) in token_map.items():
            digest = self.cipher.digest(f"token:{entity_type}", value)
            cursor.execute(
                """
                INSERT INTO anon_session_tokens (
                    session_id, token, entity_type, value_digest, value_ciphertext
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (session_id, token) DO UPDATE
                SET entity_type = EXCLUDED.entity_type,
                    value_digest = EXCLUDED.value_digest,
                    value_ciphertext = EXCLUDED.value_ciphertext
                """,
                (
                    session_id,
                    token,
                    entity_type,
                    digest,
                    self.cipher.encrypt(value, f"token:{session_id}:{token}"),
                ),
            )

    def _tokens(self, cursor, session_id):
        cursor.execute(
            """
            SELECT token, value_ciphertext
            FROM anon_session_tokens
            WHERE session_id = %s
            """,
            (session_id,),
        )
        result = {
            item["token"]: self.cipher.decrypt(
                item["value_ciphertext"], f"token:{session_id}:{item['token']}"
            ).decode("utf-8")
            for item in cursor.fetchall()
        }
        # Sessions created before reversible PII was introduced have only this
        # legacy organization table.  Keep them decodable until their TTL expires.
        cursor.execute(
            "SELECT token, term_digest, term_ciphertext FROM anon_session_organizations WHERE session_id = %s AND token IS NOT NULL",
            (session_id,),
        )
        result.update(
            {
                item["token"]: self.cipher.decrypt(
                item["term_ciphertext"], f"organization:{session_id}:{bytes(item['term_digest']).hex()}"
                ).decode("utf-8")
                for item in cursor.fetchall()
                if item["token"] not in result
            }
        )
        return result


class OrganizationSessionService:
    def __init__(self, store: SessionStore, engine: DetectionEngine):
        self.store = store
        self.engine = engine

    def begin(self, context: SessionContext, data: bytes, kind: str, options: DocumentOptions):
        # Organizations are opt-in in the ordinary API but mandatory in a reversible
        # session.  A session always emits tokens, never ``[REDACTED]``, because
        # every detected value must be recoverable for the authorised owner.
        entities = list(dict.fromkeys([*options.entities, EntityType.ORGANIZATION]))
        session_options = options.model_copy(update={"entities": entities, "mode": "replace"})
        session_id, _ = self.store.create(context, kind, data, session_options)
        return self.store.get_public(session_id, context.user_id)

    def begin_excel_preview(self, context: SessionContext, data: bytes, options: DocumentOptions, preview: dict):
        """Persist a validated XLSX and wait for the employee's column choices."""
        entities = list(dict.fromkeys([*options.entities, EntityType.ORGANIZATION]))
        session_options = options.model_copy(
            update={"entities": entities, "excel_columns": [], "mode": "replace"}
        )
        session_id, _ = self.store.create(
            context, "xlsx", data, session_options, status="excel_configuring"
        )
        return {**self.store.get_public(session_id, context.user_id), "excel": preview}

    def configure_excel_columns(self, session_id: str, user_id: str, columns: list[ExcelSheetColumns]):
        from app.documents import validate_xlsx_column_policy

        session = self.store.get_for_excel_configuration(session_id, user_id)
        validate_xlsx_column_policy(session["data"], columns, self.engine.settings)
        return self.store.complete_excel_configuration(session_id, user_id, columns)

    def review_organizations(self, session_id: str, user_id: str, message: str):
        add, exclude = parse_organization_review(message)
        return self.store.review_terms(session_id, user_id, add, exclude)

    def revert_excel_configuration(self, session_id: str, user_id: str):
        self.store.revert_excel_configuration(session_id, user_id)

    def detect(self, session_id: str):
        from app.documents import detect_xlsx_organizations, extract

        session = self.store.get_for_detection(session_id)
        with self.engine.gate:
            if session["kind"] == "xlsx":
                terms = detect_xlsx_organizations(session["data"], session["options"], self.engine)
            else:
                extracted = extract(session["data"], session["kind"], self.engine.settings)
                source = "\n".join(segment.text for segment in extracted.segments)
                findings = self.engine.detect(source, session["options"])
                terms = [source[item.start : item.end] for item in findings if item.entity_type == "ORGANIZATION"]
        self.store.complete_detection(session_id, terms)

    def claim_finalization(self, session_id: str, user_id: str):
        return self.store.claim_finalization(session_id, user_id)

    def finalize(self, session_id: str):
        session, entries, exclusions = self.store.get_for_finalization(session_id)
        terms = [item["term"] for item in entries]
        # XLSX has an explicit employee-selected column policy.  Allocate reviewed
        # organization tokens lazily per column so, for example, Supplier and Buyer
        # remain distinguishable to the external LLM.  Other formats keep one
        # stable organization token across the whole document.
        tokens = {} if session["kind"] == "xlsx" else {term.casefold(): _new_token() for term in terms}
        masker = SessionMasker(tokens, session["options"].mode)
        if tokens:
            masker.register_organizations(terms)
        with self.engine.gate:
            output, report = process_document(
                session["data"],
                session["kind"],
                session["options"],
                self.engine,
                masker=masker,
                organization_terms=terms,
                excluded_terms=exclusions,
            )
        self.store.save_result(
            session_id,
            output,
            report["output_mime"],
            report["output_name"].rsplit(".", 1)[-1],
            tokens,
            masker.token_values,
        )
        return report


class SessionTaskManager:
    """Bounded one-worker queue; model inference remains serialized by engine.gate."""

    def __init__(self, sessions: OrganizationSessionService, settings: Settings):
        self.sessions = sessions
        self.pending = queue.Queue(maxsize=settings.queue_size)
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._work, daemon=True, name="organization-session-worker")
        self.thread.start()

    def submit_detection(self, session_id: str):
        self._submit("detect", session_id)

    def submit_finalization(self, session_id: str):
        self._submit("finalize", session_id)

    def _submit(self, action: str, session_id: str):
        if self.stopping.is_set():
            raise ServiceError("session_queue_unavailable", 503)
        try:
            self.pending.put_nowait((action, session_id))
        except queue.Full as exc:
            raise ServiceError("session_queue_full", 429) from exc

    def _work(self):
        while not self.stopping.is_set():
            try:
                action, session_id = self.pending.get(timeout=1)
            except queue.Empty:
                continue
            try:
                if action == "detect":
                    self.sessions.detect(session_id)
                else:
                    self.sessions.finalize(session_id)
            except ServiceError as exc:
                self.sessions.store.fail(session_id, exc.code)
            except Exception:
                self.sessions.store.fail(session_id, "session_processing_failed")
            finally:
                self.pending.task_done()

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=5)
        while True:
            try:
                self.pending.get_nowait()
                self.pending.task_done()
            except queue.Empty:
                break


def _unique_terms(values: list[str]):
    unique = {}
    for value in values:
        stripped = value.strip()
        if stripped:
            unique.setdefault(stripped.casefold(), stripped)
    return list(unique.values())


_REVIEW_COMMAND = re.compile(r"(?iu)(?<![\w])(?P<command>добавить|исключить)\s*:")


def parse_organization_review(message: str) -> tuple[list[str], list[str]]:
    """Parse Add/Exclude commands without an LLM.

    Commas, semicolons and new lines separate values. A comma inside double or
    Russian guillemet quotes is retained as part of the organization name.
    Commands may appear on one line or separate lines; the old multi-line form
    therefore remains valid.
    """
    matches = list(_REVIEW_COMMAND.finditer(message))
    if not matches:
        raise ServiceError("organization_review_command_not_found")
    groups = {"добавить": [], "исключить": []}
    for index, match in enumerate(matches):
        value = message[match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(message)]
        groups[match.group("command").casefold()].extend(_split_review_terms(value))
    add, exclude = _unique_terms(groups["добавить"]), _unique_terms(groups["исключить"])
    if not add and not exclude:
        raise ServiceError("organization_review_terms_not_found")
    for value in [*add, *exclude]:
        if len(value) > 200 or "\r" in value or "\n" in value:
            raise ServiceError("invalid_organization_review_term")
    return add, exclude


def _split_review_terms(value: str) -> list[str]:
    values, current = [], []
    closing_quote = None
    for char in value.rstrip(" \t\r\n;."):
        if char == '"':
            closing_quote = None if closing_quote == '"' else '"'
            current.append(char)
        elif char == "«":
            closing_quote = "»"
            current.append(char)
        elif char == "»" and closing_quote == "»":
            closing_quote = None
            current.append(char)
        elif char in {",", ";", "\n", "\r"} and closing_quote is None:
            item = "".join(current).strip(" \t;,.")
            if item:
                values.append(_strip_syntax_quotes(item))
            current = []
        else:
            current.append(char)
    item = "".join(current).strip(" \t;,.")
    if item:
        values.append(_strip_syntax_quotes(item))
    return values


def _strip_syntax_quotes(value: str) -> str:
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        return value[1:-1].strip()
    return value


def _new_token(entity_type: str = "ORGANIZATION"):
    """Create an opaque token which still conveys its data category to the reviewer."""
    label = re.sub(r"[^A-Z0-9_]", "_", str(entity_type).upper())[:40] or "SENSITIVE"
    if label == "ORGANIZATION":
        label = "ORG"
    return f"[{label}_{secrets.token_hex(8).upper()}]"


_CYRILLIC_TOKEN_SLUG = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
        "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
        "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c",
        "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
        "я": "ya",
    }
)


def _token_slug(value: str) -> str:
    transliterated = value.casefold().translate(_CYRILLIC_TOKEN_SLUG)
    slug = re.sub(r"[^a-z0-9]+", "_", transliterated).strip("_").upper()
    return slug[:20] or "COLUMN"


def _xlsx_token_type(entity_type: str, context: str | None) -> str:
    """Attach the explicit XLSX column identity while retaining the PII category."""
    base = "ORG" if entity_type == "ORGANIZATION" else re.sub(r"[^A-Z0-9_]", "_", entity_type.upper())
    # ``anon_session_tokens.entity_type`` is deliberately bounded.  Keep the
    # complete column context (including its collision-resistant suffix) and use
    # a concise semantic prefix for unusually long entity names.
    return f"{base[:12]}_{context}" if context else base


def _anonymized_filename(filename: str, extension: str | None) -> str:
    """Derive a safe, useful download name without exposing a supplied path."""
    name = re.split(r"[\\/]", filename)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().rstrip(".")
    # Keep readable Unicode letters in the UTF-8 filename parameter; the HTTP
    # layer also adds an ASCII fallback for older clients.
    stem = name.rsplit(".", 1)[0] if "." in name and not name.startswith(".") else name
    stem = re.sub(r"[<>:\"|?*]", "_", stem).strip(" ._")[:180] or "document"
    safe_extension = (extension or "bin").lower()
    if not re.fullmatch(r"[a-z0-9]{1,8}", safe_extension):
        safe_extension = "bin"
    return f"{stem}_anonymization.{safe_extension}"


_VISIBLE_STATES = {"excel_configuring", "detecting", "review", "finalizing", "awaiting_llm", "failed"}
