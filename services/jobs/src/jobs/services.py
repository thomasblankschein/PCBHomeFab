"""Calls to the other services (ingest, panel, exposure, mill) over REST."""

from __future__ import annotations

import io
import json
import logging
import re
import time
import zipfile
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from .config import Settings

log = logging.getLogger("jobs.services")
INTERNAL_ERROR = "Internal error while creating the files."
MAX_ATTEMPTS = 3
MAX_ZIP_ENTRIES = 64
MAX_ZIP_BYTES = 200 * 1024 * 1024


class UserError(Exception):
    """A service refused the data with a 4xx problem. ``code`` and ``message`` are safe to show to users."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message)
        self.code = code
        self.message = message


class PrinterError(Exception):
    """The printer service could not hand the file on (``printer.*``); ``status``, ``code`` and ``message`` are safe to
    show to users."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(status, code, message)
        self.status = status
        self.code = code
        self.message = message


#: The USB stick simulator is on WLAN: a large slice file takes a while to get there.
PRINTER_TIMEOUT_S = 330.0


class Unavailable(Exception):
    """A service cannot be reached or failed (5xx, timeout, bad answer). Details are only logged."""


class Services:
    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        self.settings = settings
        self.client = client or httpx.Client(timeout=settings.call_timeout_s)

    # --- generic call -----------------------------------------------------------------------------------------

    def _call(
        self, method: str, url: str, request_id: str, deadline: float | None = None, **kwargs: Any
    ) -> httpx.Response:
        """One call. ``deadline`` (``time.monotonic()``) is when the job runs out of time; no call waits longer."""
        response: httpx.Response | None = None
        for attempt in range(MAX_ATTEMPTS):
            timeout = self.settings.call_timeout_s
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    log.error("[%s] %s %s skipped: no time left for the job", request_id, method, url)
                    raise Unavailable(url)
            try:
                response = self.client.request(
                    method, url, headers={"X-Request-Id": request_id}, timeout=timeout, **kwargs
                )
            except httpx.HTTPError as exc:
                log.error("[%s] %s %s failed: %r", request_id, method, url, exc)
                raise Unavailable(url) from exc
            # Only a busy service is asked again. A request that ran into the time limit of the service would only
            # run into it again and keep the service busy for everybody (``common.timeout`` is not repeated).
            busy = response.status_code == 503 and (_problem(response) or ("",))[0] == "common.busy"
            if busy and attempt < MAX_ATTEMPTS - 1:  # wait as asked and try again
                time.sleep(min(float(response.headers.get("retry-after", "2") or 2), 5.0))
                continue
            break
        assert response is not None
        if response.status_code < 400:
            return response
        problem = _problem(response)
        if problem is not None and 400 <= response.status_code < 500 and not problem[0].startswith("common."):
            raise UserError(*problem)
        log.error("[%s] %s %s answered %s: %s", request_id, method, url, response.status_code, response.text[:300])
        raise Unavailable(url)

    # --- the services -----------------------------------------------------------------------------------------

    def ingest(self, data: bytes, board_id: str, request_id: str) -> bytes:
        response = self._call(
            "POST",
            f"{self.settings.ingest_url}/v1/packages",
            request_id,
            files={"file": (f"{board_id}.zip", data, "application/zip")},
            data={"name": board_id},
        )
        return response.content

    def panel(self, request: dict[str, Any], request_id: str, deadline: float | None = None) -> dict[str, Any]:
        response = self._call("POST", f"{self.settings.panel_url}/v1/layouts", request_id, deadline, json=request)
        layout: dict[str, Any] = response.json()
        return layout

    def exposure(
        self,
        packages: dict[str, bytes],
        layout: dict[str, Any],
        settings: dict[str, Any],
        request_id: str,
        deadline: float | None = None,
    ) -> dict[str, bytes]:
        response = self._call(
            "POST",
            f"{self.settings.exposure_url}/v1/masks",
            request_id,
            deadline,
            files=_package_parts(packages),
            data={"layout": json.dumps(layout), "settings": json.dumps(settings)},
        )
        allowed = re.compile(r"^(mask\.png|mask_preview\.png|exposure\.pm3|copper\.png)$")
        return read_zip(response.content, lambda name: bool(allowed.match(name)))

    def exposure_series(self, request: dict[str, Any], request_id: str) -> bytes:
        """The slice file of a test exposure (``series.pm3`` of the answer of exposure)."""
        response = self._call("POST", f"{self.settings.exposure_url}/v1/exposure-series", request_id, json=request)
        files = read_zip(response.content, lambda name: name in ("series.pm3", "series.json", "series_preview.png"))
        if "series.pm3" not in files:
            raise Unavailable("series.pm3 missing in the answer")
        return files["series.pm3"]

    def mill(
        self,
        packages: dict[str, bytes],
        layout: dict[str, Any],
        settings: dict[str, Any],
        request_id: str,
        deadline: float | None = None,
    ) -> dict[str, bytes]:
        response = self._call(
            "POST",
            f"{self.settings.mill_url}/v1/programs",
            request_id,
            deadline,
            files=_package_parts(packages),
            data={"layout": json.dumps(layout), "settings": json.dumps(settings)},
        )
        allowed = re.compile(r"^(\d{1,3}_(drill|mill)_[0-9.]{1,8}mm\.nc|all_programs\.nc|preview\.svg|programs\.json)$")
        return read_zip(response.content, lambda name: bool(allowed.match(name)))

    def printer_status(self, request_id: str) -> dict[str, Any]:
        """Whether .pm3 files can be sent to the printer. A missing printer service counts as "not configured"."""
        try:
            return self.get_json(f"{self.settings.printer_url}/v1/status", request_id)
        except (Unavailable, ValueError):
            return {"configured": False, "reachable": False, "printer_busy": None, "phase": None, "apply_in_s": None}

    def send_to_printer(self, name: str, data: bytes, request_id: str) -> dict[str, Any]:
        """Hand a .pm3 file to the printer service, which puts it on the USB stick simulator at the printer."""
        url = f"{self.settings.printer_url}/v1/files/{quote(name)}"
        try:
            response = self.client.put(
                url,
                content=data,
                headers={"X-Request-Id": request_id, "Content-Type": "application/octet-stream"},
                timeout=PRINTER_TIMEOUT_S,
            )
        except httpx.HTTPError as exc:
            log.error("[%s] PUT %s failed: %r", request_id, url, exc)
            raise Unavailable(url) from exc
        if response.status_code == 201:
            result: dict[str, Any] = response.json()
            return result
        problem = _problem(response)
        if problem is not None and problem[0].startswith("printer."):
            raise PrinterError(response.status_code, *problem)
        log.error("[%s] PUT %s answered %s: %s", request_id, url, response.status_code, response.text[:300])
        raise Unavailable(url)

    def get_json(self, url: str, request_id: str) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", url, request_id).json()
        return result


# --- helpers -----------------------------------------------------------------------------------------------


def _package_parts(packages: dict[str, bytes]) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [("packages", (f"{board_id}.zip", data, "application/zip")) for board_id, data in packages.items()]


def _problem(response: httpx.Response) -> tuple[str, str] | None:
    if not response.headers.get("content-type", "").startswith("application/problem+json"):
        return None
    try:
        body = response.json()
        return str(body["code"]), str(body["detail"])
    except (ValueError, KeyError, TypeError):
        return None


def read_zip(data: bytes, allowed: Callable[[str], bool]) -> dict[str, bytes]:
    """Files of a ZIP from another service. Only file names the contract allows are accepted."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES or sum(e.file_size for e in entries) > MAX_ZIP_BYTES:
                raise Unavailable("answer too large")
            if any(not allowed(e.filename) for e in entries):
                raise Unavailable("unexpected file in answer")
            return {e.filename: archive.read(e) for e in entries}
    except zipfile.BadZipFile as exc:
        raise Unavailable("answer is not a ZIP") from exc
