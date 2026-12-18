import hmac
import re
from contextlib import asynccontextmanager
from pathlib import PurePath
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Header, Request, Security, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import APIKeyHeader
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.config import Settings
from app.documents import restore_document_tokens
from app.engine import DetectionEngine
from app.errors import ServiceError
from app.jobs import JobManager
from app.schemas import (
    DictionaryEntries,
    DictionaryUpsert,
    DocumentOptions,
    EntityType,
    ExcelColumnsRequest,
    OrganizationReviewRequest,
    RestoreRequest,
    SessionActionRequest,
    SessionContext,
    SessionTermsRequest,
    SessionTextRequest,
    TextRequest,
    TextResponse,
)
from app.sessions import OrganizationSessionService, SessionStore, SessionTaskManager


def attachment_headers(filename: str) -> dict[str, str]:
    """Use RFC 5987 for Russian filenames and a safe ASCII fallback."""
    fallback = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("._") or "anonymization"
    return {"Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"}


def restored_filename(filename: str, extension: str) -> str:
    """Produce a download name without trusting a client-provided path."""
    name = re.split(r"[\\/]", filename)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().rstrip(".")
    stem = name.rsplit(".", 1)[0] if "." in name and not name.startswith(".") else name
    stem = re.sub(r'[<>:"|?*]', "_", stem).strip(" ._")[:180] or "document"
    return f"{stem}_restored.{extension}"


class BoundaryMiddleware:
    """Authenticate and bound the actual body before JSON/multipart parsing."""

    def __init__(self, app, settings):
        self.app, self.settings = app, settings

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        protected = scope["path"].startswith("/v1")
        headers = dict(scope["headers"])
        if protected:
            supplied = headers.get(b"x-api-key", b"")
            expected = self.settings.api_key.get_secret_value().encode()
            if not expected or not hmac.compare_digest(supplied, expected):
                return await JSONResponse({"error": "unauthorized"}, 401)(scope, receive, send)
        upload_path = scope["path"] in {
            "/v1/documents",
            "/v1/sessions/documents",
            "/v1/sessions/excel/preview",
            "/v1/xlsx/inspect",
        } or (scope["path"].startswith("/v1/sessions/") and scope["path"].endswith("/restore/document"))
        limit = (
            self.settings.max_upload_mb * 1024**2 + 128 * 1024
            if upload_path
            else self.settings.max_text_chars * 8 + 128 * 1024
        )
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > limit:
                return await JSONResponse({"error": "request_body_limit_exceeded"}, 413)(scope, receive, send)
            if not message.get("more_body", False):
                break
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        async def private_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message["headers"]) + [
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ]
            await send(message)

        await self.app(scope, bounded_receive, private_send)


def create_app(settings: Settings | None = None, engine: DetectionEngine | None = None):
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(application):
        if len(settings.api_key.get_secret_value()) < 24:
            raise RuntimeError("Set ANON_API_KEY to a random secret of at least 24 characters")
        # Loading failure stops startup: never silently fall back to regex-only filtering.
        application.state.engine = engine or await run_in_threadpool(DetectionEngine, settings)
        application.state.jobs = JobManager(application.state.engine)
        database_url = settings.database_url.get_secret_value()
        mapping_key = settings.organization_mapping_key.get_secret_value()
        if bool(database_url) != bool(mapping_key):
            raise RuntimeError("Set both ANON_DATABASE_URL and ANON_ORGANIZATION_MAPPING_KEY for session mode")
        application.state.sessions = None
        application.state.session_tasks = None
        if database_url:
            store = await run_in_threadpool(SessionStore, settings)
            await run_in_threadpool(store.initialize)
            application.state.sessions = OrganizationSessionService(store, application.state.engine)
            application.state.session_tasks = SessionTaskManager(application.state.sessions, settings)
        yield
        if application.state.session_tasks is not None:
            application.state.session_tasks.close()
        application.state.jobs.close()

    application = FastAPI(
        title="Russian PII Filter",
        version="0.1.0",
        lifespan=lifespan,
        dependencies=[Security(APIKeyHeader(name="X-API-Key", auto_error=False))],
    )
    application.add_middleware(BoundaryMiddleware, settings=settings)

    @application.exception_handler(ServiceError)
    async def service_error(request, exc):
        return JSONResponse({"error": exc.code}, status_code=exc.status)

    @application.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # FastAPI's default errors echo rejected input; this API handles confidential input.
        return JSONResponse(
            {"error": "invalid_request", "types": sorted({e["type"] for e in exc.errors()})}, status_code=422
        )

    @application.exception_handler(Exception)
    async def unexpected_error(request, exc):
        return JSONResponse({"error": "processing_failed"}, status_code=500)

    @application.get("/health/live")
    def live():
        return {"status": "ok"}

    @application.get("/health/ready")
    def ready(request: Request):
        return {"status": "ready" if hasattr(request.app.state, "engine") else "starting"}

    @application.get("/v1/capabilities")
    def capabilities(request: Request):
        detector = request.app.state.engine
        profiles = ["rules"]
        if detector.rubert is not None:
            profiles.append("rubert")
        if detector.gliner is not None:
            profiles.append("gliner")
        if detector.rubert is not None and detector.gliner is not None:
            profiles.append("hybrid")
        return {
            "profiles": profiles,
            "default_profile": settings.default_profile,
            "entities": [str(e) for e in EntityType],
            "formats": ["txt", "docx", "xlsx", "pdf (requires pdf extra)"],
            "ocr": False,
            "unsupported_without_media_pipeline": ["BIOMETRIC_DATA"],
            "dictionary_api": "/v1/dictionaries",
            "organization_session_api": "/v1/sessions" if request.app.state.sessions else None,
            "session_restore_document_api": "/v1/sessions/{session_id}/restore/document"
            if request.app.state.sessions
            else None,
            "excel_preview_api": "/v1/sessions/excel/preview" if request.app.state.sessions else None,
            "xlsx_inspect_api": "/v1/xlsx/inspect",
            "service_mode": settings.service_mode,
            "max_xlsx_rows": settings.max_xlsx_rows,
            "max_document_chars": settings.max_document_chars,
            "models": {
                "rubert": settings.rubert_model if detector.rubert else None,
                "gliner": settings.gliner_model if detector.gliner else None,
            },
        }

    @application.get("/v1/dictionaries")
    def dictionaries(request: Request):
        """List dictionary metadata. Terms are confidential and are never returned."""
        return {"dictionaries": request.app.state.engine.dictionaries.list_metadata()}

    @application.put("/v1/dictionaries/{name}")
    def replace_dictionary(request: Request, name: str, payload: DictionaryUpsert):
        """Create or completely replace a dictionary. Use the entries endpoint to add terms."""
        return request.app.state.engine.dictionaries.replace(name, payload)

    @application.post("/v1/dictionaries/{name}/entries")
    def append_dictionary_entries(request: Request, name: str, payload: DictionaryEntries):
        return request.app.state.engine.dictionaries.append(name, payload)

    def run_text(request, payload, analyze=False):
        detector = request.app.state.engine
        if len(payload.text) > settings.max_text_chars:
            raise ServiceError("text_limit_exceeded", 413)
        if not detector.gate.acquire(blocking=False):
            raise ServiceError("inference_busy_retry_later", 429)
        try:
            result = detector.anonymize(payload.text, payload)
            if analyze:
                return result.model_dump(exclude={"text"})
            return result
        except ServiceError:
            raise
        except Exception as exc:
            raise ServiceError("inference_failed", 503) from exc
        finally:
            detector.gate.release()

    @application.post("/v1/anonymize", response_model=TextResponse)
    def anonymize(request: Request, payload: TextRequest):
        return run_text(request, payload)

    @application.post("/v1/analyze")
    def analyze(request: Request, payload: TextRequest):
        return run_text(request, payload, analyze=True)

    def session_service(request: Request):
        service = request.app.state.sessions
        if service is None:
            raise ServiceError("organization_sessions_not_configured", 503)
        return service

    def session_tasks(request: Request):
        tasks = request.app.state.session_tasks
        if tasks is None:
            raise ServiceError("organization_sessions_not_configured", 503)
        return tasks

    @application.post("/v1/sessions/text", status_code=201)
    def start_text_session(request: Request, payload: SessionTextRequest):
        context = SessionContext.model_validate(payload.model_dump(include=set(SessionContext.model_fields)))
        options = DocumentOptions.model_validate(payload.model_dump(include=set(DocumentOptions.model_fields)))
        service = session_service(request)
        result = service.begin(context, payload.text.encode("utf-8"), "txt", options)
        try:
            session_tasks(request).submit_detection(result["session_id"])
        except ServiceError:
            service.store.cancel(result["session_id"], context.user_id)
            raise
        return result

    @application.post("/v1/sessions/documents", status_code=201)
    async def start_document_session(
        request: Request,
        file: UploadFile = File(...),
        context: str = Form(...),
        options: str = Form("{}"),
    ):
        try:
            if len(context) > 4_000 or len(options) > 64_000:
                raise ServiceError("options_limit_exceeded", 413)
            try:
                parsed_context = SessionContext.model_validate_json(context)
                parsed_options = DocumentOptions.model_validate_json(options)
            except (ValidationError, ValueError) as exc:
                raise ServiceError("invalid_document_options") from exc
            kind = PurePath(file.filename or "").suffix.lower().lstrip(".")
            if kind not in {"txt", "docx", "xlsx", "pdf"}:
                raise ServiceError("unsupported_file_type", 415)
            data = await file.read(settings.max_upload_mb * 1024**2 + 1)
            if len(data) > settings.max_upload_mb * 1024**2:
                raise ServiceError("upload_limit_exceeded", 413)
            if not data:
                raise ServiceError("empty_file")
            service = session_service(request)
            result = await run_in_threadpool(service.begin, parsed_context, data, kind, parsed_options)
            try:
                session_tasks(request).submit_detection(result["session_id"])
            except ServiceError:
                service.store.cancel(result["session_id"], parsed_context.user_id)
                raise
            return result
        finally:
            await file.close()

    @application.post("/v1/xlsx/inspect")
    async def inspect_xlsx(file: UploadFile = File(...)):
        """Route a workbook before creating a session or loading it for editing."""
        try:
            if PurePath(file.filename or "").suffix.lower() != ".xlsx":
                raise ServiceError("xlsx_file_required", 415)
            data = await file.read(settings.max_upload_mb * 1024**2 + 1)
            if len(data) > settings.max_upload_mb * 1024**2:
                raise ServiceError("upload_limit_exceeded", 413)
            if not data:
                raise ServiceError("empty_file")
            from app.documents import inspect_xlsx_route

            return await run_in_threadpool(inspect_xlsx_route, data, settings)
        finally:
            await file.close()

    @application.post("/v1/sessions/excel/preview", status_code=201)
    async def preview_excel_session(
        request: Request,
        file: UploadFile = File(...),
        context: str = Form(...),
        options: str = Form("{}"),
    ):
        """Store an XLSX and return headings before any PII/organization detection."""
        try:
            if len(context) > 4_000 or len(options) > 64_000:
                raise ServiceError("options_limit_exceeded", 413)
            try:
                parsed_context = SessionContext.model_validate_json(context)
                parsed_options = DocumentOptions.model_validate_json(options)
            except (ValidationError, ValueError) as exc:
                raise ServiceError("invalid_document_options") from exc
            if PurePath(file.filename or "").suffix.lower() != ".xlsx":
                raise ServiceError("xlsx_file_required", 415)
            data = await file.read(settings.max_upload_mb * 1024**2 + 1)
            if len(data) > settings.max_upload_mb * 1024**2:
                raise ServiceError("upload_limit_exceeded", 413)
            if not data:
                raise ServiceError("empty_file")
            from app.documents import preview_xlsx_headers

            preview = await run_in_threadpool(preview_xlsx_headers, data, settings)
            service = session_service(request)
            return await run_in_threadpool(
                service.begin_excel_preview,
                parsed_context,
                data,
                parsed_options.model_copy(update={"output": "document"}),
                preview,
            )
        finally:
            await file.close()

    # This fixed route must precede /v1/sessions/{session_id}; otherwise the
    # literal word "active" would be treated as an invalid session UUID.
    @application.get("/v1/sessions/active")
    def active_sessions(
        request: Request,
        user_id: str = Header(..., alias="X-User-Id"),
        chat_id: str = Header(..., alias="X-Chat-Id"),
    ):
        return session_service(request).store.active(user_id, chat_id)

    @application.get("/v1/sessions/{session_id}")
    def session_status(request: Request, session_id: str, user_id: str = Header(..., alias="X-User-Id")):
        return session_service(request).store.get_public(session_id, user_id)

    @application.post("/v1/sessions/{session_id}/excel-columns", status_code=202)
    def configure_excel_columns(request: Request, session_id: str, payload: ExcelColumnsRequest):
        service = session_service(request)
        result = service.configure_excel_columns(session_id, payload.user_id, payload.columns)
        try:
            session_tasks(request).submit_detection(session_id)
        except ServiceError:
            service.revert_excel_configuration(session_id, payload.user_id)
            raise
        return {"session_id": session_id, "status": result["status"], "status_url": f"/v1/sessions/{session_id}"}

    @application.post("/v1/sessions/{session_id}/organizations")
    def add_session_organizations(request: Request, session_id: str, payload: SessionTermsRequest):
        return session_service(request).store.add_terms(session_id, payload.user_id, payload.terms)

    @application.delete("/v1/sessions/{session_id}/organizations")
    def remove_session_organizations(request: Request, session_id: str, payload: SessionTermsRequest):
        return session_service(request).store.remove_terms(session_id, payload.user_id, payload.terms)

    @application.post("/v1/sessions/{session_id}/organizations/review")
    def review_session_organizations(request: Request, session_id: str, payload: OrganizationReviewRequest):
        """Accept one human-friendly Add/Exclude message for a reviewed session."""
        return session_service(request).review_organizations(session_id, payload.user_id, payload.message)

    @application.post("/v1/sessions/{session_id}/finalize", status_code=202)
    def finalize_session(request: Request, session_id: str, payload: SessionActionRequest):
        service = session_service(request)
        result = service.claim_finalization(session_id, payload.user_id)
        try:
            session_tasks(request).submit_finalization(session_id)
        except ServiceError:
            service.store.revert_finalization(session_id)
            raise
        return {
            "session_id": session_id,
            "status": result["status"],
            "status_url": f"/v1/sessions/{session_id}",
        }

    @application.get("/v1/sessions/{session_id}/result")
    def session_result(request: Request, session_id: str, user_id: str = Header(..., alias="X-User-Id")):
        output, mime, filename = session_service(request).store.result(session_id, user_id)
        return Response(
            output,
            media_type=mime,
            headers=attachment_headers(filename),
        )

    @application.post("/v1/sessions/{session_id}/download-link")
    def session_download_link(request: Request, session_id: str, payload: SessionActionRequest):
        return session_service(request).store.issue_download_token(session_id, payload.user_id)

    @application.post("/v1/sessions/{session_id}/restore")
    def restore_session(request: Request, session_id: str, payload: RestoreRequest):
        return {"text": session_service(request).store.restore(session_id, payload.user_id, payload.text)}

    @application.post("/v1/sessions/{session_id}/restore/document")
    async def restore_session_document(
        request: Request,
        session_id: str,
        file: UploadFile = File(...),
        user_id: str = Form(...),
    ):
        """Restore all reversible session tokens in TXT, DOCX, XLSX, PPTX or PDF.

        A PDF is converted to DOCX before replacement, matching the existing PDF
        anonymization flow.  The owner check occurs before any token mapping is read.
        """
        try:
            kind = PurePath(file.filename or "").suffix.lower().lstrip(".")
            if kind not in {"txt", "docx", "xlsx", "pptx", "pdf"}:
                raise ServiceError("unsupported_restore_file_type", 415)
            data = await file.read(settings.max_upload_mb * 1024**2 + 1)
            if len(data) > settings.max_upload_mb * 1024**2:
                raise ServiceError("upload_limit_exceeded", 413)
            if not data:
                raise ServiceError("empty_file")
            store = session_service(request).store
            token_map = await run_in_threadpool(store.restore_tokens, session_id, user_id)
            output, mime, extension = await run_in_threadpool(
                restore_document_tokens, data, kind, token_map, settings
            )
            return Response(output, media_type=mime, headers=attachment_headers(restored_filename(file.filename or "document", extension)))
        finally:
            await file.close()

    @application.delete("/v1/sessions/{session_id}", status_code=204)
    def cancel_session(request: Request, session_id: str, payload: SessionActionRequest):
        session_service(request).store.cancel(session_id, payload.user_id)
        return Response(status_code=204)

    @application.get("/downloads/{token}")
    def download_session_result(request: Request, token: str):
        """One-time opaque download URL; authorization occurred when the link was minted."""
        output, mime, filename = session_service(request).store.consume_download_token(token)
        return Response(
            output,
            media_type=mime,
            headers=attachment_headers(filename),
        )

    @application.post("/v1/documents", status_code=202)
    async def documents(request: Request, file: UploadFile = File(...), options: str = Form("{}")):
        try:
            if len(options) > 64_000:
                raise ServiceError("options_limit_exceeded", 413)
            try:
                parsed = DocumentOptions.model_validate_json(options)
            except (ValidationError, ValueError) as exc:
                raise ServiceError("invalid_document_options") from exc
            kind = PurePath(file.filename or "").suffix.lower().lstrip(".")
            if kind not in {"txt", "docx", "xlsx", "pdf"}:
                raise ServiceError("unsupported_file_type", 415)
            data = await file.read(settings.max_upload_mb * 1024**2 + 1)
            if len(data) > settings.max_upload_mb * 1024**2:
                raise ServiceError("upload_limit_exceeded", 413)
            if not data:
                raise ServiceError("empty_file")
            job = request.app.state.jobs.submit(data, kind, parsed)
            return {
                **job,
                "status_url": f"/v1/jobs/{job['id']}",
                "result_url": f"/v1/jobs/{job['id']}/result",
            }
        finally:
            await file.close()

    @application.get("/v1/jobs/{job_id}")
    def job_status(request: Request, job_id: str):
        return request.app.state.jobs.get(job_id).public()

    @application.get("/v1/jobs/{job_id}/result")
    def job_result(request: Request, job_id: str):
        job = request.app.state.jobs.get(job_id)
        if job.status != "succeeded":
            raise ServiceError("job_result_not_available", 409)
        return Response(
            job.output,
            media_type=job.report["output_mime"],
            headers={"Content-Disposition": f'attachment; filename="{job.report["output_name"]}"'},
        )

    @application.delete("/v1/jobs/{job_id}", status_code=204)
    def delete_job(request: Request, job_id: str):
        request.app.state.jobs.delete(job_id)
        return Response(status_code=204)

    return application


app = create_app()
