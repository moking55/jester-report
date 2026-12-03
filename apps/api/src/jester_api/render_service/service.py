"""RenderService: the pipeline public-api calls (SPEC-render-service.md)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import io
import json
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from psycopg_pool import AsyncConnectionPool
from pypdf import PdfReader

from ..auth import Principal
from ..binder import Bound
from ..binder.environment import MAX_OUTPUT_BYTES
from ..engine_client import EngineClient, EngineError, EngineResult, RenderFile
from ..report_definition import DefinitionInput, load_definition
from ..report_definition.lint import engine_font_candidates
from ..report_definition.loader import ReportDefinition
from ..report_definition.model import parse_report_json
from ..report_definition.problems import Problem, error, has_errors
from ..tags import TagError, normalize_tags
from ..template_store import StoredDefinition, StoreError, TemplateStore
from .document_files import DocumentFiles
from .fonts import EngineFonts
from .header_images import HeaderImageTooLarge, inline_images
from .runs import (
    Caller,
    DocumentStorageError,
    DocumentSummary,
    NewDocument,
    NewRun,
    Retention,
    Run,
    Runs,
    canonical_sha256,
)
from .worker import WorkerTimeout, prepare_in_worker, run_in_worker

log = logging.getLogger("jester.api")


@dataclass(frozen=True)
class RenderSettings:
    bind_timeout_s: float = 10.0
    max_concurrent: int = 6  # per API process; matches Gotenberg's default --chromium-max-concurrency
    queue_wait_s: float = 10.0
    engine_image: str = "jester/gotenberg:9.4.1-th1"
    definition_cache: int = 64
    max_output_bytes: int = MAX_OUTPUT_BYTES  # v1.19: rendered HTML, the same limit as the engine request
    asset_cache_bytes: int = 64 * 1024 * 1024


@dataclass(frozen=True)
class RenderOutcome:
    pdf: bytes
    run_id: str
    version: int | None  # None for a draft preview
    filename: str
    problems: list[Problem] = field(default_factory=list)  # warnings only


def _checked_tags(tags: Sequence[str] | None) -> list[str] | None:
    """None stays None (copy the template's tags); a list is normalised or rejected with 422."""
    if tags is None:
        return None
    try:
        return normalize_tags(tags)
    except TagError as exc:
        raise RenderError("INPUT_INVALID", 422, exc.message) from None


class RenderError(Exception):
    def __init__(
        self,
        code: str,
        http_status: int,
        message: str,
        *,
        retryable: bool = False,
        problems: list[Problem] | None = None,
        run_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code, self.http_status, self.message = code, http_status, message
        self.retryable, self.problems, self.run_id = retryable, problems or [], run_id


# engine-client code -> (contract code, HTTP status, retryable)
_ENGINE_ERRORS: dict[str, tuple[str, int, bool]] = {
    "RENDER_TIMEOUT": ("RENDER_TIMEOUT", 504, True),
    "SERVICE_UNAVAILABLE": ("SERVICE_UNAVAILABLE", 503, True),
    "RENDER_RESOURCE_FAILED": ("RENDER_RESOURCE_FAILED", 502, False),
    "ENGINE_MISCONFIGURED": ("ENGINE_MISCONFIGURED", 502, False),
    "RENDER_INPUT_INVALID": ("RENDER_INPUT_INVALID", 502, False),  # the engine refused what we built: our bug
    "RENDER_FAILED": ("RENDER_FAILED", 502, False),
}


def caller_of(principal: Principal) -> Caller:
    if principal.kind == "user" and principal.user is not None:
        return Caller("user", str(principal.user.id), principal.user.username)
    return Caller("api-key", str(principal.api_key_id), principal.name)


def count_pages(pdf: bytes) -> int | None:
    try:
        return len(PdfReader(io.BytesIO(pdf)).pages)
    except Exception:  # an odd PDF must not fail a render that already succeeded
        return None


class _Lru:
    """Small LRU by entry count and total size (stdlib only)."""

    def __init__(self, max_items: int, max_bytes: int | None = None) -> None:
        self._items: OrderedDict[str, Any] = OrderedDict()
        self._sizes: dict[str, int] = {}
        self._max_items, self._max_bytes = max_items, max_bytes

    def get(self, key: str) -> Any:
        if key in self._items:
            self._items.move_to_end(key)
            return self._items[key]
        return None

    def put(self, key: str, value: Any, size: int = 0) -> None:
        self._items[key], self._sizes[key] = value, size
        self._items.move_to_end(key)
        while len(self._items) > self._max_items or (
            self._max_bytes is not None and sum(self._sizes.values()) > self._max_bytes
        ):
            old, _ = self._items.popitem(last=False)
            del self._sizes[old]


class RenderService:
    def __init__(
        self,
        store: TemplateStore,
        engine: EngineClient,
        db: AsyncConnectionPool,
        settings: RenderSettings | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        documents: DocumentFiles | None = None,
    ) -> None:
        self._store, self._engine, self._db = store, engine, db
        self._settings = settings or RenderSettings()
        self._now = clock
        self._runs = Runs(db, clock, documents)
        self._fonts = EngineFonts(engine)
        self._slots = asyncio.Semaphore(self._settings.max_concurrent)
        self._definitions = _Lru(self._settings.definition_cache)
        self._assets = _Lru(10_000, self._settings.asset_cache_bytes)
        self._engine_version: str | None = None

    # ---- building blocks -------------------------------------------------------------------------------
    @contextlib.asynccontextmanager
    async def _slot(self) -> AsyncIterator[None]:
        try:
            await asyncio.wait_for(self._slots.acquire(), self._settings.queue_wait_s)
        except TimeoutError:
            raise RenderError(
                "SERVICE_UNAVAILABLE", 503, "too many renders at once; retry shortly", retryable=True
            ) from None
        try:
            yield
        finally:
            self._slots.release()

    async def _resolve(self, template_id: str, ref: Literal["draft", "published"] | int) -> StoredDefinition:
        try:
            return await self._store.definition_input(template_id, ref)
        except StoreError as exc:
            if exc.code == "NOT_FOUND":
                raise RenderError("NOT_FOUND", 404, exc.message) from None
            if exc.code == "ARCHIVED":
                raise RenderError("TEMPLATE_ARCHIVED", 410, "the template is archived") from None
            raise

    async def _definition(self, stored: StoredDefinition) -> tuple[ReportDefinition | None, list[Problem]]:
        """load_definition with the engine's real fonts; published versions are cached by sha256."""
        cacheable = stored.version is not None
        if cacheable and (hit := self._definitions.get(stored.sha256)) is not None:
            return hit
        report, _ = (
            parse_report_json(stored.files["report.json"]) if "report.json" in stored.files else (None, [])
        )
        fonts = await self._fonts.known(engine_font_candidates(stored.files, report))
        result = load_definition(DefinitionInput(stored.files, stored.assets, fonts))
        answer = (result.definition, result.problems)
        if cacheable and result.definition is not None and fonts is not None:  # unverified fonts: ask again
            self._definitions.put(stored.sha256, answer)
        return answer

    async def _asset(self, sha256: str) -> bytes:
        if (hit := self._assets.get(sha256)) is not None:
            return hit
        data = await self._store.asset_bytes(sha256)
        self._assets.put(sha256, data, len(data))
        return data

    async def _engine_version_cached(self) -> str | None:
        if self._engine_version is None:
            with contextlib.suppress(EngineError):
                self._engine_version = (await self._engine.health()).version
        return self._engine_version

    async def _bound(
        self, stored: StoredDefinition, params: Mapping[str, Any], data: Any, meta: Mapping[str, Any]
    ) -> tuple[Bound, list[Problem]]:
        definition, problems = await self._definition(stored)
        if definition is None and stored.version is None:  # the user's own draft: fix and retry
            raise RenderError("DRAFT_INVALID", 422, "the draft does not validate", problems=problems)
        if definition is None:
            # a published version that no longer loads, e.g. a font was removed from the engine
            code = "FONT_MISSING" if any(p.code == "FONT_MISSING" for p in problems) else "RENDER_FAILED"
            raise RenderError(code, 502, "the template cannot be used with this engine", problems=problems)
        try:
            result = await run_in_worker(
                definition,
                stored.files,
                stored.assets,
                params,
                data,
                meta,
                timeout_s=self._settings.bind_timeout_s,
                max_output_bytes=self._settings.max_output_bytes,
            )
        except WorkerTimeout:
            raise RenderError(
                "RENDER_TIMEOUT", 504, "preparing the document took too long", retryable=True
            ) from None
        warnings = [p for p in problems if p.severity == "warning"]
        if result.bound is None:
            if any(p.code == "RENDER_FAILED" for p in result.problems):
                raise RenderError(
                    "RENDER_FAILED", 502, "the document could not be prepared", problems=result.problems
                )
            raise RenderError(
                "INPUT_INVALID", 422, "params or data do not fit the template", problems=result.problems
            )
        return result.bound, [*warnings, *result.problems]

    async def _convert(self, bound: Bound, stored: StoredDefinition, index_html: bytes) -> EngineResult:
        contents = {n: await self._asset(stored.assets[n].sha256) for n in bound.asset_names}
        files = [*bound.files, *[RenderFile(n, data) for n, data in contents.items()]]
        images = {n: (stored.assets[n].content_type, data) for n, data in contents.items()}
        try:
            header_html = inline_images(bound.header_html, images)
            footer_html = inline_images(bound.footer_html, images)
        except HeaderImageTooLarge as exc:
            raise RenderError("INPUT_INVALID", 422, str(exc)) from None
        try:
            return await self._engine.convert_html(
                index_html,
                page=bound.page,
                header_html=header_html,
                footer_html=footer_html,
                assets=files,
            )
        except EngineError as exc:
            code, status, retryable = _ENGINE_ERRORS.get(exc.code, ("RENDER_FAILED", 502, False))
            raise RenderError(code, status, exc.message, retryable=retryable) from None

    async def _provenance(
        self,
        stored: StoredDefinition,
        params: Any,
        data: Any,
        result: EngineResult | None,
        bound: Bound | None,
    ) -> dict[str, Any]:
        fonts = [
            {"name": name, "sha256": info.sha256}
            for name, info in sorted(stored.assets.items())
            if info.font_family and bound is not None and name in bound.asset_names
        ]
        return {
            "templateSha256": stored.sha256,
            "paramsSha256": canonical_sha256(params),
            "dataSha256": canonical_sha256(data),
            "engineVersion": await self._engine_version_cached(),
            "engineImage": self._settings.engine_image,
            "fonts": fonts,
            "options": result.options if result else {},
            "outputSha256": hashlib.sha256(result.pdf).hexdigest() if result else None,
            "engineTrace": result.trace if result else None,
        }

    # ---- render ----------------------------------------------------------------------------------------
    async def render(
        self,
        template_id: str,
        version: int | Literal["published"],
        params: Mapping[str, Any],
        data: Any,
        caller: Principal,
        request_id: str | None = None,
        filename: str | None = None,
        tags: Sequence[str] | None = None,
        *,
        blank: bool = False,
    ) -> RenderOutcome:
        checked = _checked_tags(tags)  # before anything else: a bad tag costs no run row and no file
        if caller.templates is not None and template_id not in caller.templates:
            # before the store and the queue: the same answer whether the template exists or not
            exc = RenderError("TEMPLATE_NOT_ALLOWED", 403, "this API key cannot render this template")
            exc.run_id = await self._record(
                "render",
                template_id,
                None,
                caller,
                request_id,
                time.monotonic(),
                params,
                data,
                None,
                None,
                exc,
            )
            raise exc
        return await self._run(
            "render",
            template_id,
            version,
            dict(params or {}),
            data,
            caller,
            request_id,
            filename,
            watermark=False,
            tags=checked,
            blank=blank,
        )

    async def _run(
        self,
        kind: Literal["render", "preview"],
        template_id: str,
        ref: Literal["draft", "published"] | int,
        params: dict[str, Any],
        data: Any,
        caller: Principal,
        request_id: str | None,
        filename: str | None,
        *,
        watermark: bool,
        tags: list[str] | None = None,
        blank: bool = False,
    ) -> RenderOutcome:
        started = time.monotonic()
        stored: StoredDefinition | None = None
        bound: Bound | None = None
        result: EngineResult | None = None
        try:
            async with self._slot():
                stored = await self._resolve(template_id, ref)
                meta = {
                    "templateId": template_id,
                    "version": stored.version,
                    "renderedAt": self._now().isoformat(),
                    "blank": blank,  # the worker reads it for prepare(blank=...)
                }
                bound, warnings = await self._bound(stored, params, data, meta)
                index_html = _with_watermark(bound.index_html) if watermark else bound.index_html
                result = await self._convert(bound, stored, index_html)
        except RenderError as exc:
            exc.run_id = await self._record(
                kind, template_id, stored, caller, request_id, started, params, data, None, bound, exc
            )
            raise
        default_name = (
            f"{template_id}-v{stored.version}.pdf"
            if stored.version
            else f"{template_id}-draft-r{stored.revision}.pdf"
        )
        name = filename or default_name
        # v1.5: every successful render of a published version is kept; previews of drafts are not
        document = NewDocument(name, params, data, result.pdf, tags) if kind == "render" else None
        try:
            run_id = await self._record(
                kind,
                template_id,
                stored,
                caller,
                request_id,
                started,
                params,
                data,
                result,
                bound,
                None,
                warnings,
                document,
            )
        except DocumentStorageError as exc:
            log.error("render %s: the document could not be stored: %s", template_id, exc)
            failure = RenderError(
                "SERVICE_UNAVAILABLE", 503, "the document could not be stored; retry shortly", retryable=True
            )
            failure.run_id = await self._record(
                kind, template_id, stored, caller, request_id, started, params, data, None, bound, failure
            )
            raise failure from None
        return RenderOutcome(result.pdf, run_id, stored.version, name, warnings)

    async def _record(
        self,
        kind: Literal["render", "preview"],
        template_id: str,
        stored: StoredDefinition | None,
        caller: Principal,
        request_id: str | None,
        started: float,
        params: Any,
        data: Any,
        result: EngineResult | None,
        bound: Bound | None,
        failure: RenderError | None,
        warnings: list[Problem] | None = None,
        document: NewDocument | None = None,
    ) -> str:
        provenance = await self._provenance(stored, params, data, result, bound) if stored else {}
        return await self._runs.record(
            NewRun(
                kind=kind,
                template_id=template_id,
                caller=caller_of(caller),
                status="failed" if failure else "succeeded",
                version=stored.version if stored else None,
                draft_revision=stored.revision if stored else None,
                request_id=request_id,
                error_code=failure.code if failure else None,
                pages=count_pages(result.pdf) if result else None,
                duration_ms=int((time.monotonic() - started) * 1000),
                provenance=provenance,
                problems=failure.problems if failure else (warnings or []),
                document=document,
            )
        )

    # ---- preview and validate --------------------------------------------------------------------------
    async def preview(
        self,
        template_id: str,
        params: Mapping[str, Any] | None,
        data: Any | None,
        sample_file: str | None,
        caller: Principal,
        *,
        blank: bool = False,
    ) -> RenderOutcome:
        """The draft through the same pipeline as render, with a DRAFT watermark; no data = a sample file."""
        if data is None:
            stored = await self._resolve(template_id, "draft")
            data = _load_sample(stored.files, sample_file or "sample.json")
        return await self._run(
            "preview",
            template_id,
            "draft",
            dict(params or {}),
            data,
            caller,
            None,
            None,
            watermark=True,
            blank=blank,
        )

    async def prepared(
        self,
        template_id: str,
        params: Mapping[str, Any] | None,
        data: Any | None,
        sample_file: str | None,
        *,
        blank: bool = False,
    ) -> tuple[dict[str, Any], list[Problem]]:
        """The draft's view model for Studio (data-prep only); errors match preview, no run is recorded."""
        async with self._slot():
            stored = await self._resolve(template_id, "draft")
            if data is None:
                data = _load_sample(stored.files, sample_file or "sample.json")
            definition, problems = await self._definition(stored)
            if definition is None:
                raise RenderError("DRAFT_INVALID", 422, "the draft does not validate", problems=problems)
            meta = {
                "templateId": template_id,
                "version": None,
                "renderedAt": self._now().isoformat(),
                "blank": blank,
            }
            try:
                result = await prepare_in_worker(
                    definition, dict(params or {}), data, meta, timeout_s=self._settings.bind_timeout_s
                )
            except WorkerTimeout:
                raise RenderError(
                    "RENDER_TIMEOUT", 504, "preparing the data took too long", retryable=True
                ) from None
        if result.view is None:
            if any(p.code == "RENDER_FAILED" for p in result.problems):
                raise RenderError(
                    "RENDER_FAILED", 502, "the data could not be prepared", problems=result.problems
                )
            raise RenderError(
                "INPUT_INVALID", 422, "params or data do not fit the template", problems=result.problems
            )
        warnings = [p for p in problems if p.severity == "warning"]
        return result.view, [*warnings, *result.problems]

    async def validate(self, template_id: str) -> ValidationResult:
        """load_definition plus a trial bind of every sample, for the draft at one revision."""
        async with self._slot():
            stored = await self._resolve(template_id, "draft")
            definition, problems = await self._definition(stored)
            if definition is not None:
                params = placeholder_params(definition)
                for sample_name in definition.report.data.samples:
                    problems += await self._trial_bind(stored, definition, sample_name, params)
        return ValidationResult(not has_errors(problems), stored.revision or 0, problems)

    async def _trial_bind(
        self, stored: StoredDefinition, definition: ReportDefinition, sample_name: str, params: dict[str, Any]
    ) -> list[Problem]:
        data = json.loads(stored.files[sample_name], parse_float=Decimal)  # load_definition checked it parses
        meta = {"templateId": stored.template_id, "version": None, "renderedAt": self._now().isoformat()}
        try:
            result = await run_in_worker(
                definition,
                stored.files,
                stored.assets,
                params,
                data,
                meta,
                timeout_s=self._settings.bind_timeout_s,
                max_output_bytes=self._settings.max_output_bytes,
            )
        except WorkerTimeout:
            return [
                error(
                    "RENDER_TIMEOUT",
                    f"rendering {sample_name} took longer than {self._settings.bind_timeout_s:g} s",
                    file="template.html",
                )
            ]
        # data problems point into the sample, so say which sample
        return [p if p.file else dataclasses.replace(p, file=sample_name) for p in result.problems]

    # ---- runs, retention, health -----------------------------------------------------------------------
    async def list_runs(
        self, template_id: str | None, status: str | None, limit: int = 50, before: str | None = None
    ) -> tuple[list[Run], str | None]:
        return await self._runs.list(template_id, status, limit, before)

    async def list_documents(
        self,
        template_id: str | None,
        q: str | None,
        limit: int = 50,
        before: str | None = None,
        tags: list[str] | None = None,
    ) -> tuple[list[DocumentSummary], str | None]:
        try:
            return await self._runs.list_documents(template_id, q, limit, before, tags)
        except ValueError as exc:
            raise RenderError("INPUT_INVALID", 422, str(exc)) from None

    async def set_document_tags(self, run_id: str, tags: Sequence[str]) -> list[str]:
        """Replaces the tags of an issued document (the PDF and everything else stay as issued)."""
        stored = await self._runs.set_document_tags(run_id, _checked_tags(tags) or [])
        if stored is None:
            raise RenderError("NOT_FOUND", 404, "document not found")
        return stored

    async def document_pdf(self, run_id: str) -> tuple[str, bytes]:
        """(filename, the PDF bytes that were sent); a lost or changed file is a 404, never wrong bytes."""
        stored = await self._runs.document(run_id)
        if stored is None:
            raise RenderError("NOT_FOUND", 404, "document not found")
        try:
            pdf = await self._runs.documents.get(run_id)
        except StoreError:
            pdf = None
        if pdf is None or hashlib.sha256(pdf).hexdigest() != stored.pdf_sha256:
            log.error("document %s: the PDF is missing from storage or does not match its sha256", run_id)
            raise RenderError("NOT_FOUND", 404, "the document's PDF is missing from storage")
        return stored.filename, pdf

    async def get_run(self, run_id: str) -> Run:
        run = await self._runs.get(run_id)
        if run is None:
            raise RenderError("NOT_FOUND", 404, "run not found")
        return run

    async def last_runs(self, template_ids: list[str]) -> dict[str, Run]:
        return await self._runs.last(template_ids)

    async def retention(self, preview_days: int | None = None) -> Retention:
        try:
            return await self._runs.retention(preview_days)
        except ValueError as exc:
            raise RenderError("INPUT_INVALID", 422, str(exc)) from None

    async def set_retention(self, days: int | None, set_by: str) -> Retention:
        try:
            return await self._runs.set_retention(days, set_by)
        except ValueError as exc:
            raise RenderError("INPUT_INVALID", 422, str(exc)) from None

    async def health(self) -> Health:
        try:
            async with self._db.connection() as conn:
                await conn.execute("SELECT 1")
            database = "up"
        except Exception:  # any failure is "down" for health; details are in the database logs
            database = "down"
        storage = "up" if await self._store.storage_up() else "down"
        try:
            engine = await self._engine.health()
            engine_status, engine_version = ("up" if engine.up else "down"), engine.version
        except EngineError:
            engine_status, engine_version = "down", None
        if database == "down":
            status = "down"
        elif storage == "down" or engine_status == "down":
            status = "degraded"
        else:
            status = "up"
        return Health(status, database, storage, engine_status, engine_version)


_WATERMARK = (
    '<div aria-hidden="true" style="position: fixed; top: 40%; left: 0; width: 100%; text-align: center; '
    "font-size: 96pt; color: rgba(200, 0, 0, 0.15); transform: rotate(-30deg); pointer-events: none; "
    'z-index: 9999;">DRAFT</div>'
)


def _with_watermark(index_html: bytes) -> bytes:
    """Chromium prints position: fixed elements on every page; the user's template is not touched."""
    text = index_html.decode("utf-8")
    cut = text.rfind("</body>")
    return (text[:cut] + _WATERMARK + text[cut:] if cut != -1 else text + _WATERMARK).encode("utf-8")


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    revision: int
    problems: list[Problem]


@dataclass(frozen=True)
class Health:
    status: Literal["up", "degraded", "down"]
    database: str
    object_storage: str
    engine: str
    engine_version: str | None


# trial binds of samples need params; required ones without a default get a stand-in of the right type
_PLACEHOLDERS: dict[str, Any] = {
    "string": "SAMPLE",
    "integer": 1,
    "decimal": Decimal("1"),
    "boolean": False,
    "date": "2000-01-01",
}


def placeholder_params(definition: ReportDefinition) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, spec in definition.report.parameters.items():
        if spec.required:
            out[name] = (spec.values or [""])[0] if spec.type == "enum" else _PLACEHOLDERS[spec.type]
    return out


def _load_sample(files: Mapping[str, str], name: str) -> Any:
    if name not in files:
        raise RenderError(
            "INPUT_INVALID",
            422,
            f"{name} is not in the draft",
            problems=[error("FILE_MISSING", f"{name} is not in the draft")],
        )
    try:
        return json.loads(files[name], parse_float=Decimal)
    except json.JSONDecodeError as exc:
        raise RenderError(
            "INPUT_INVALID",
            422,
            f"{name} is not valid JSON",
            problems=[error("JSON_INVALID", exc.msg, file=name, line=exc.lineno, column=exc.colno)],
        ) from None
