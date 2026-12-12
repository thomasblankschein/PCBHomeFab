"""The jobs service: jobs of logged-in users with upload, queue, status and download.

Users log in at the identity provider (Keycloak); every request carries its access token, which is checked in
``auth.py``. A job belongs to the account that created it and is kept until the owner deletes it. This service owns
all state (job database, input and output files) and runs the workflow over the other services.
"""

from __future__ import annotations

import io
import json
import logging
import re
import secrets
import threading
import time
import zipfile
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from . import common
from .auth import OidcVerifier, TokenVerifier, User, authenticate
from .common import Problem
from .config import Settings
from .marks import MIN_MARGIN_MM, MIN_PANEL_MM, alignment_marks
from .panels import PanelSize, load_panels
from .report import build_report
from .services import PrinterError, Services, Unavailable, UserError
from .store import DONE, JobRecord, JobStore
from .worker import worker_loop

log = logging.getLogger("jobs.main")
JOB_ID = re.compile(r"^[A-Za-z0-9_-]{20,32}$")
SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]+")
#: Folders of the archive with all result files and what goes into them (the 3D view's copper picture is internal).
ARCHIVE_FOLDERS = {
    "exposure": ("exposure.pm3", "mask.png", "mask_preview.png"),
    "drill-mill": ("mill_preview.svg",),
}
INLINE_TYPES = {"image/png", "image/svg+xml", "text/plain; charset=utf-8"}
PROFILE_ID = r"^[a-z0-9-]{1,40}$"


class PreviewBoard(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,40}$")]
    width_mm: float = Field(gt=0, le=1000)
    height_mm: float = Field(gt=0, le=1000)
    count: int = Field(ge=1, le=1000)


class PreviewLayoutRequest(BaseModel):
    """Panel (id of a panel size), boards, copies and spacing of a job."""

    model_config = ConfigDict(extra="forbid")
    panel: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,40}$")]
    boards: list[PreviewBoard] = Field(min_length=1, max_length=50)
    gap_mm: float = Field(default=3.0, ge=0.5, le=20)
    margin_mm: float = Field(default=5.0, ge=0, le=20)


class SeriesRequest(BaseModel):
    """contracts/schemas/series-request.schema.json: a test exposure on a panel size of the list."""

    model_config = ConfigDict(extra="forbid")
    panel: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,40}$")]
    printer: Annotated[str, StringConstraints(pattern=PROFILE_ID)] = "photon-m3"
    shortest_s: int = Field(ge=1, le=3600)
    longest_s: int = Field(ge=2, le=3600)
    steps: int = Field(ge=2, le=10)
    frame_left_mm: float | None = Field(default=None, ge=0, le=20)
    frame_bottom_mm: float | None = Field(default=None, ge=0, le=20)
    mirror_x: bool | None = None


def _unavailable() -> Problem:
    return Problem(503, "jobs.upstream_unavailable", "A required service is not reachable. Try again later.")


def _current_user(request: Request) -> User:
    return authenticate(request.app.state.verifier, request.headers.get("authorization"))


#: The account that makes the request. Every endpoint of the API except the health check needs one.
CurrentUser = Annotated[User, Depends(_current_user)]


def _verifier(settings: Settings) -> TokenVerifier:
    if not settings.oidc_issuer or not settings.oidc_jwks_url:
        raise RuntimeError("OIDC_ISSUER and OIDC_JWKS_URL must be set: this service does not run without a login.")
    return OidcVerifier(settings.oidc_issuer, settings.oidc_jwks_url, settings.oidc_clients)


def _job_json(record: JobRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "status": record.status,
        "created": record.created,
        "expires": record.expires or None,
        "error": record.error,
        "params": record.params,
        "files": record.files,
    }


def _summary(record: JobRecord) -> dict[str, Any]:
    """What the list of jobs shows: no files and no full parameters."""
    params = record.params
    return {
        "id": record.id,
        "status": record.status,
        "created": record.created,
        "error": record.error,
        "boards": [{"name": b["name"], "count": b["count"]} for b in params.get("boards", [])],
        "panel": params.get("panel"),
        "exposure": bool(params.get("exposure")),
        "mill_gcode": bool(params.get("mill_gcode")),
    }


def _parse_drill_map(text: str | None) -> dict[str, float]:
    """``{"0.95": 1.0}``: hole diameter to the drill to use. Whether the drill exists is for ``mill`` to say."""
    if not text:
        return {}
    try:
        data = json.loads(text)
        mapping = {str(float(key)): float(value) for key, value in data.items()}
    except (ValueError, TypeError, AttributeError) as exc:
        raise Problem(422, "jobs.invalid_drill_map", "drill_map must be a JSON object of diameters in mm.") from exc
    if len(mapping) > 50 or any(not 0 < d < 50 for d in [*map(float, mapping), *mapping.values()]):
        raise Problem(422, "jobs.invalid_drill_map", "drill_map has too many entries or diameters out of range.")
    return mapping


def _unique_names(filenames: list[str]) -> list[str]:
    """Board ids from the file names: safe characters only, at most 40 characters, no duplicates."""
    names: list[str] = []
    for filename in filenames:
        base = SAFE_NAME.sub("_", Path(filename or "board.zip").stem)[:36] or "board"
        name, number = base, 1
        while name in names:
            number += 1
            name = f"{base}-{number}"
        names.append(name)
    return names


def _board_size(package: bytes) -> tuple[float, float]:
    """Width and height from ``board.json`` of a canonical package (the contract of ingest)."""
    try:
        with zipfile.ZipFile(io.BytesIO(package)) as archive:
            board = json.loads(archive.read("board.json"))
        return float(board["width_mm"]), float(board["height_mm"])
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError) as exc:
        raise _unavailable() from exc


def create_app(
    settings: Settings | None = None, services: Services | None = None, verifier: TokenVerifier | None = None
) -> FastAPI:
    settings = settings or Settings.from_env()
    verifier = verifier or _verifier(settings)
    services = services or Services(settings)
    store = JobStore(settings)
    panels = load_panels()
    stop = threading.Event()

    def find_panel(panel_id: str | None) -> PanelSize:
        found = panels.find(panel_id or "")
        if found is None:
            known = ", ".join(panel.id for panel in panels.active)
            raise Problem(422, "jobs.invalid_panel", f"Choose a panel size (one of: {known}).")
        return found

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # jobs that were running when the service stopped (an update, a crash) would otherwise stay "running" for ever
        if requeued := store.requeue_running():
            log.warning("%d interrupted job(s) put back into the queue", requeued)
        threads = [
            threading.Thread(
                target=worker_loop, args=(store, settings, services, stop), name=f"worker-{i}", daemon=True
            )
            for i in range(settings.workers)
        ]
        for thread in threads:
            thread.start()
        yield
        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    # the API documentation only when asked for (API_DOCS=1): the contracts in contracts/ describe the API
    docs = settings.api_docs
    app = FastAPI(
        title="PCBHomeFab jobs",
        version="1.0.0",
        lifespan=lifespan,
        root_path=settings.root_path,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    common.install(app, "jobs")
    app.state.store = store
    app.state.verifier = verifier
    requests: dict[str, dict[str, deque[float]]] = {"jobs": defaultdict(deque), "previews": defaultdict(deque)}
    rate_lock = threading.Lock()

    def check_rate(kind: str, user: User, limit: int, detail: str, retry_after: str) -> None:
        """At most ``limit`` requests of one kind per account and hour (kept in memory). Every request counts, also one
        that fails later or whose job is deleted again: each of them costs a call to another service."""
        windows = requests[kind]
        now = time.monotonic()
        with rate_lock:
            window = windows[user.id]
            while window and window[0] < now - 3600:
                window.popleft()
            if len(window) >= limit:
                raise Problem(429, "jobs.rate_limited", detail, {"Retry-After": retry_after})
            window.append(now)
            if len(windows) > 10000:  # forget clients that have been quiet for an hour
                for key in [k for k, w in windows.items() if not w or w[-1] < now - 3600]:
                    del windows[key]

    def check_preview_rate(user: User) -> None:
        """Previews cost a call to ingest or panel, so they get a limit of their own."""
        check_rate("previews", user, settings.preview_limit_per_hour, "Too many requests. Try again later.", "600")

    def check_job_quota(user: User) -> None:
        if settings.max_jobs_per_user and store.count_for(user.id) >= settings.max_jobs_per_user:
            raise Problem(
                403,
                "jobs.quota_exceeded",
                f"You have {settings.max_jobs_per_user} jobs, the limit. Delete jobs you no longer need.",
            )

    @app.get("/v1/tools")
    def tool_library(user: CurrentUser) -> dict[str, Any]:
        try:
            return services.get_json(f"{settings.mill_url}/v1/tools", secrets.token_hex(6))
        except Unavailable as exc:
            raise _unavailable() from exc

    @app.get("/v1/panels")
    def panel_sizes(user: CurrentUser) -> dict[str, Any]:
        return panels.to_dict()

    @app.get("/v1/profiles")
    def profiles(user: CurrentUser) -> dict[str, Any]:
        request_id = secrets.token_hex(6)
        try:
            printers = services.get_json(f"{settings.exposure_url}/v1/profiles", f"{request_id}-exposure")
            mills = services.get_json(f"{settings.mill_url}/v1/profiles", f"{request_id}-mill")
        except Unavailable as exc:
            raise _unavailable() from exc
        return {
            "printers": printers["printers"],
            "mills": mills["mills"],
            "limits": {
                "max_upload_mb": settings.max_upload_bytes // (1024 * 1024),
                "max_files": settings.max_files,
                "max_boards": settings.max_boards,
                "max_jobs_per_user": settings.max_jobs_per_user,
            },
        }

    @app.post("/v1/boards")
    async def board_info(user: CurrentUser, file: Annotated[UploadFile, File()]) -> dict[str, Any]:
        """Size, holes and contour of one uploaded Gerber ZIP, for the layout preview. Nothing is stored."""
        check_preview_rate(user)
        try:
            data = await common.read_limited(file, settings.max_upload_bytes)
        except Problem as exc:
            raise Problem(413, "jobs.upload_too_large", exc.detail) from exc
        [name] = _unique_names([file.filename or ""])
        try:
            package = await run_in_threadpool(services.ingest, data, name, f"{secrets.token_hex(6)}-ingest")
            with zipfile.ZipFile(io.BytesIO(package)) as archive:
                board: dict[str, Any] = json.loads(archive.read("board.json"))
        except UserError as exc:
            raise Problem(422, exc.code, exc.message) from exc
        except (Unavailable, zipfile.BadZipFile, KeyError, ValueError) as exc:
            raise _unavailable() from exc
        return board

    @app.post("/v1/layouts")
    def layout_preview(user: CurrentUser, body: PreviewLayoutRequest) -> dict[str, Any]:
        """Where the boards would sit on the panel. Asks the panel service, stores nothing."""
        check_preview_rate(user)
        if sum(b.count for b in body.boards) > settings.max_boards:
            raise Problem(422, "jobs.invalid_upload", f"At most {settings.max_boards} boards fit in one job.")
        panel = find_panel(body.panel)
        try:
            return services.panel(
                {
                    "panel": {"width_mm": panel.width_mm, "height_mm": panel.height_mm},
                    "gap_mm": body.gap_mm,
                    "margin_mm": body.margin_mm,
                    "boards": [b.model_dump() for b in body.boards],
                },
                f"{secrets.token_hex(6)}-panel",
            )
        except UserError as exc:
            raise Problem(422, exc.code, exc.message) from exc
        except Unavailable as exc:
            raise _unavailable() from exc

    def series_file(body: SeriesRequest) -> tuple[str, bytes]:
        """Name and content of the slice file of a test exposure, made by exposure."""
        panel = find_panel(body.panel)
        request: dict[str, Any] = {
            "printer": body.printer,
            "panel": {"width_mm": panel.width_mm, "height_mm": panel.height_mm},
            "shortest_s": body.shortest_s,
            "longest_s": body.longest_s,
            "steps": body.steps,
        }
        for key in ("frame_left_mm", "frame_bottom_mm", "mirror_x"):
            if getattr(body, key) is not None:
                request[key] = getattr(body, key)
        try:
            data = services.exposure_series(request, f"{secrets.token_hex(6)}-exposure")
        except UserError as exc:
            raise Problem(422, exc.code, exc.message) from exc
        except Unavailable as exc:
            raise _unavailable() from exc
        return f"exposure-series-{body.shortest_s}-{body.longest_s}s-{body.steps}.pm3", data

    def to_printer(name: str, data: bytes) -> dict[str, Any]:
        try:
            return services.send_to_printer(name, data, f"{secrets.token_hex(6)}-printer")
        except PrinterError as exc:
            raise Problem(exc.status, exc.code, exc.message) from exc
        except Unavailable as exc:
            raise _unavailable() from exc

    @app.post("/v1/exposure-series")
    def exposure_series(user: CurrentUser, body: SeriesRequest) -> Response:
        """The slice file of a test exposure with strips of different times. Asks exposure, stores nothing."""
        check_preview_rate(user)
        filename, data = series_file(body)
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/v1/exposure-series/printer")
    def exposure_series_to_printer(user: CurrentUser, body: SeriesRequest) -> dict[str, Any]:
        """The slice file of a test exposure, sent straight to the USB stick of the printer. Nothing is stored."""
        check_preview_rate(user)
        return to_printer(*series_file(body))

    @app.get("/v1/printer")
    def printer_status(user: CurrentUser) -> dict[str, Any]:
        """Whether .pm3 files can be sent to the printer (a USB stick simulator is set up and answers)."""
        return services.printer_status(f"{secrets.token_hex(6)}-printer")

    @app.post("/v1/jobs", status_code=201)
    async def post_job(
        user: CurrentUser,
        boards: Annotated[list[UploadFile], File(description="Gerber ZIP files, one per board design")],
        counts: Annotated[list[int] | None, Form(description="Copies per file, same order")] = None,
        printer: Annotated[str, Form(pattern=PROFILE_ID)] = "photon-m3",
        mill: Annotated[str, Form(pattern=PROFILE_ID)] = "3018pro",
        exposure: Annotated[bool, Form()] = True,
        mill_gcode: Annotated[bool, Form()] = True,
        exposure_s: Annotated[float, Form(ge=1, le=3600)] = 120.0,
        holes: Annotated[Literal["full", "center", "none"], Form()] = "full",
        gap_mm: Annotated[float, Form(ge=0.5, le=20)] = 3.0,
        # 5 mm like the editor: room for the positioning marks, which are on by default
        margin_mm: Annotated[float, Form(ge=0, le=20)] = 5.0,
        flip: Annotated[Literal["x", "y", "none"], Form()] = "x",
        thickness_mm: Annotated[float, Form(ge=0.4, le=3.2)] = 1.6,
        tabs: Annotated[bool, Form()] = True,
        frame_left_mm: Annotated[float | None, Form(ge=0, le=20)] = None,
        frame_bottom_mm: Annotated[float | None, Form(ge=0, le=20)] = None,
        mirror_x: Annotated[bool | None, Form()] = None,
        panel: Annotated[str | None, Form()] = None,
        marks: Annotated[bool, Form()] = True,
        mark_labels: Annotated[bool, Form()] = True,
        drill_map: Annotated[str | None, Form()] = None,
    ) -> JSONResponse:
        check_job_quota(user)
        if store.queued_count() >= settings.max_queued:
            raise Problem(503, "jobs.queue_full", "The queue is full. Try again later.", {"Retry-After": "300"})
        if not boards or len(boards) > settings.max_files:
            raise Problem(422, "jobs.invalid_upload", f"Send between 1 and {settings.max_files} Gerber ZIP files.")
        counts = counts or [1] * len(boards)
        if len(counts) != len(boards) or any(c < 1 for c in counts):
            raise Problem(422, "jobs.invalid_upload", "Give one count (at least 1) for every file.")
        if sum(counts) > settings.max_boards:
            raise Problem(422, "jobs.invalid_upload", f"At most {settings.max_boards} boards fit in one job.")
        if not exposure and not mill_gcode:
            raise Problem(422, "jobs.invalid_upload", "Select at least one output (exposure or mill_gcode).")
        chosen_panel = find_panel(panel)
        mapping = _parse_drill_map(drill_map)
        if marks and margin_mm < MIN_MARGIN_MM:
            raise Problem(
                422, "jobs.invalid_marks", f"Positioning marks need a margin of at least {MIN_MARGIN_MM:g} mm."
            )
        if marks and min(chosen_panel.width_mm, chosen_panel.height_mm) < MIN_PANEL_MM:
            raise Problem(422, "jobs.invalid_marks", f"Positioning marks need a panel of at least {MIN_PANEL_MM:g} mm.")

        # counted from here on: reading the files costs a call to ingest per file
        check_rate("jobs", user, settings.rate_limit_per_hour, "Too many jobs. Try again later.", "3600")
        uploads: list[bytes] = []
        for upload in boards:
            try:
                uploads.append(await common.read_limited(upload, settings.max_upload_bytes))
            except Problem as exc:
                raise Problem(413, "jobs.upload_too_large", exc.detail) from exc
        names = _unique_names([upload.filename or "" for upload in boards])

        request_id = secrets.token_hex(6)
        packages: list[bytes] = []
        for name, data in zip(names, uploads, strict=True):
            try:
                packages.append(await run_in_threadpool(services.ingest, data, name, f"{request_id}-ingest"))
            except UserError as exc:
                raise Problem(422, exc.code, exc.message) from exc
            except Unavailable as exc:
                raise _unavailable() from exc

        # again, without waiting in between: parallel uploads of one account must not pass the limit together
        check_job_quota(user)
        job_id = secrets.token_urlsafe(16)
        job_dir = store.job_dir(job_id)
        (job_dir / "input").mkdir(parents=True)
        entries = []
        for index, (name, package, count) in enumerate(zip(names, packages, counts, strict=True)):
            width, height = _board_size(package)
            filename = f"board{index}.zip"
            (job_dir / "input" / filename).write_bytes(package)
            entries.append({"file": filename, "name": name, "count": count, "width_mm": width, "height_mm": height})
        params = {
            "printer": printer,
            "mill": mill,
            "exposure": exposure,
            "mill_gcode": mill_gcode,
            "exposure_s": exposure_s,
            "holes": holes,
            "gap_mm": gap_mm,
            "margin_mm": margin_mm,
            "flip": flip,
            "thickness_mm": thickness_mm,
            "tabs": tabs,
            "frame_left_mm": frame_left_mm,
            "frame_bottom_mm": frame_bottom_mm,
            "mirror_x": mirror_x,
            "panel": {"id": chosen_panel.id, "width_mm": chosen_panel.width_mm, "height_mm": chosen_panel.height_mm},
            "marks": alignment_marks(chosen_panel.width_mm, chosen_panel.height_mm, flip, mark_labels)
            if marks
            else None,
            "drill_map": mapping,
            "boards": entries,
        }
        record = store.create(job_id, params, user.id)
        return JSONResponse({"id": record.id, "status": record.status}, status_code=201)

    def _find(job_id: str, user: User) -> JobRecord:
        # a job of another account looks the same as a job that does not exist
        record = store.get(job_id, user.id) if JOB_ID.match(job_id) else None
        if record is None:
            raise Problem(404, "jobs.not_found", "Job not found.")
        return record

    @app.post("/v1/jobs/{job_id}/printer")
    def job_to_printer(job_id: str, user: CurrentUser) -> dict[str, Any]:
        """Send the exposure file of the job to the USB stick of the printer."""
        record = _find(job_id, user)
        if record.status != DONE or not any(f["name"] == "exposure.pm3" for f in record.files):
            raise Problem(404, "jobs.not_found", "The job has no exposure file.")
        check_preview_rate(user)
        boards = "_".join(b["name"] for b in record.params.get("boards", []))[:60] or "pcbhomefab"
        name = f"{boards}-{job_id[:6]}.pm3"
        return to_printer(name, (store.job_dir(job_id) / "output" / "exposure.pm3").read_bytes())

    @app.get("/v1/me")
    async def me(user: CurrentUser) -> dict[str, str]:
        return {"id": user.id, "name": user.name}

    @app.get("/v1/jobs")
    async def list_jobs(
        user: CurrentUser,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, Any]:
        records, total = await run_in_threadpool(store.list_for, user.id, limit, offset)
        return {"jobs": [_summary(r) for r in records], "total": total, "limit": limit, "offset": offset}

    @app.get("/v1/jobs/{job_id}")
    async def get_job(job_id: str, user: CurrentUser) -> dict[str, Any]:
        return _job_json(_find(job_id, user))

    @app.delete("/v1/jobs/{job_id}", status_code=204)
    async def delete_job(job_id: str, user: CurrentUser) -> Response:
        outcome = store.delete(job_id, user.id) if JOB_ID.match(job_id) else "missing"
        if outcome == "missing":
            raise Problem(404, "jobs.not_found", "Job not found.")
        if outcome == "running":
            raise Problem(409, "jobs.running", "The job is running. Delete it when it is finished.")
        return Response(status_code=204)

    @app.get("/v1/jobs/{job_id}/files/{name:path}")
    async def get_file(job_id: str, name: str, user: CurrentUser) -> FileResponse:
        record = _find(job_id, user)
        info = next((f for f in record.files if f["name"] == name), None)
        if record.status != DONE or info is None:
            raise Problem(404, "jobs.not_found", "File not found.")
        path = store.job_dir(job_id) / "output" / info["name"]
        disposition = "inline" if info["content_type"] in INLINE_TYPES else "attachment"
        return FileResponse(
            path,
            media_type=info["content_type"],
            filename=Path(info["name"]).name,
            content_disposition_type=disposition,
            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'"},
        )

    @app.get("/v1/jobs/{job_id}/report.pdf")
    async def get_report(
        job_id: str, user: CurrentUser, lang: Annotated[str, Query(pattern="^(de|en)$")] = "en"
    ) -> Response:
        record = _find(job_id, user)
        if record.status != DONE:
            raise Problem(404, "jobs.not_found", "The job is not finished.")
        pdf = await run_in_threadpool(build_report, record, store.job_dir(job_id) / "output", lang)
        return Response(
            pdf,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="pcbhomefab-{job_id[:8]}.pdf"'},
        )

    @app.get("/v1/jobs/{job_id}/archive")
    async def get_archive(
        job_id: str, user: CurrentUser, lang: Annotated[str, Query(pattern="^(de|en)$")] = "en"
    ) -> Response:
        record = _find(job_id, user)
        if record.status != DONE:
            raise Problem(404, "jobs.not_found", "The job is not finished.")
        output = store.job_dir(job_id) / "output"
        names = {f["name"] for f in record.files}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for folder, files in ARCHIVE_FOLDERS.items():
                for name in sorted(n for n in names if n in files or (folder == "drill-mill" and n.endswith(".nc"))):
                    archive.write(output / name, f"{folder}/{Path(name).name}")
            pdf = await run_in_threadpool(build_report, record, output, lang)
            archive.writestr("auftragsbeschreibung.pdf" if lang == "de" else "job-description.pdf", pdf)
        return Response(
            buffer.getvalue(),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="pcbhomefab-{job_id[:8]}.zip"'},
        )

    return app
