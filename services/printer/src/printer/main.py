"""The printer service: hands slice files to the resin printer through a USB stick simulator. No state.

The simulator (https://github.com/thomasblankschein/usb-stick-simulator) is a Raspberry Pi at the USB port of the
printer that acts as its USB stick. It takes a file with ``PUT /api/files/{name}`` and puts it on the stick a few
seconds later, when the printer is not reading from it. Its address comes from the administrator (``USBSTICK_URL``),
never from a request, so this service cannot be used to reach other hosts. It is the only service that reaches the home
network.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Path, Request
from fastapi.responses import JSONResponse

from . import common
from .common import Problem

log = logging.getLogger("printer.main")
NAME = r"^[A-Za-z0-9._()+-][A-Za-z0-9 ._()+-]{0,95}\.pm3$"


@dataclass(frozen=True)
class Settings:
    #: Address of the USB stick simulator, e.g. http://usb-stick-photon-m3; empty: no printer to send to.
    usbstick_url: str = ""
    #: HTTP Basic login of the simulator, if it has one.
    usbstick_user: str = ""
    usbstick_password: str = ""
    max_file_bytes: int = 128 * 1024 * 1024
    #: The simulator is on WLAN: a large file takes a while.
    timeout_s: float = 300.0

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            usbstick_url=os.environ.get("USBSTICK_URL", "").strip().rstrip("/"),
            usbstick_user=os.environ.get("USBSTICK_USER", ""),
            usbstick_password=os.environ.get("USBSTICK_PASSWORD", ""),
            max_file_bytes=common.env_int("MAX_FILE_MB", 128) * 1024 * 1024,
            timeout_s=common.env_float("USBSTICK_TIMEOUT_S", 300),
        )


def _simulator_error(response: httpx.Response) -> str:
    """The message of an error answer of the simulator (``{"error": "..."}``), or its status."""
    try:
        message = response.json().get("error")
    except ValueError:
        message = None
    return str(message) if message else f"HTTP {response.status_code}"


def create_app(settings: Settings | None = None, client: httpx.Client | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    auth = (settings.usbstick_user, settings.usbstick_password) if settings.usbstick_user else None
    client = client or httpx.Client(timeout=settings.timeout_s, auth=auth)
    app = FastAPI(title="PCBHomeFab printer", version="1.0.0")
    common.install(app, "printer")

    def not_configured() -> Problem:
        return Problem(503, "printer.not_configured", "No printer is set up (PCBHOMEFAB_USBSTICK_URL is empty).")

    def unreachable(exc: Exception) -> Problem:
        log.error("USB stick simulator at %s: %r", settings.usbstick_url, exc)
        return Problem(
            502, "printer.unreachable", f"The USB stick of the printer ({settings.usbstick_url}) does not answer."
        )

    @app.get("/v1/status")
    def status() -> dict[str, Any]:
        result: dict[str, Any] = {
            "configured": bool(settings.usbstick_url),
            "reachable": False,
            "printer_busy": None,
            "phase": None,
            "apply_in_s": None,
        }
        if not settings.usbstick_url:
            return result
        try:
            response = client.get(f"{settings.usbstick_url}/api/status", timeout=5)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("USB stick simulator at %s: %r", settings.usbstick_url, exc)
            return result
        result.update(
            reachable=True,
            printer_busy=body.get("printerBusy"),
            phase=body.get("phase"),
            apply_in_s=body.get("applyIn"),
        )
        return result

    @app.put("/v1/files/{name}", status_code=201)
    async def send_file(request: Request, name: Annotated[str, Path(pattern=NAME)]) -> JSONResponse:
        if not settings.usbstick_url:
            raise not_configured()
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > settings.max_file_bytes:
                raise Problem(
                    413, "common.too_large", f"The file is larger than {settings.max_file_bytes // (1024 * 1024)} MB."
                )
        if not data:
            raise Problem(422, "common.invalid_request", "The file is empty.")
        url = f"{settings.usbstick_url}/api/files/{quote(name)}"
        try:
            response = client.put(url, content=bytes(data), headers={"Content-Type": "application/octet-stream"})
        except httpx.HTTPError as exc:
            raise unreachable(exc) from exc
        if response.status_code == 201:
            body = response.json()
            return JSONResponse({"name": str(body.get("name", name)), "size": int(body.get("size", len(data)))}, 201)
        if response.status_code == 401:
            raise Problem(
                502, "printer.refused", "The USB stick of the printer refused the login (USBSTICK_USER/PASSWORD)."
            )
        if response.status_code in (400, 411, 413, 507):
            raise Problem(
                422, "printer.refused", f"The USB stick of the printer refused the file: {_simulator_error(response)}."
            )
        raise unreachable(RuntimeError(f"answer {response.status_code}: {response.text[:200]}"))

    return app
