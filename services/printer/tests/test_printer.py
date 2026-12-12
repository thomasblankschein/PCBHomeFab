import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import contract_operations, validate
from printer.main import Settings, create_app

URL = "http://usb-stick.test"
PM3 = b"ANYCUBIC" + bytes(200)


class FakeSimulator:
    """The USB stick simulator as its OpenAPI describes it. ``answer`` replaces the answer to the upload."""

    def __init__(self) -> None:
        self.uploads: list[tuple[str, bytes, str | None]] = []
        self.answer: httpx.Response | None = None
        self.down = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("no route to host", request=request)
        if request.method == "GET" and request.url.path == "/api/status":
            body = {"phase": "pending", "printerBusy": True, "applyIn": 7.5, "version": "1.0.0"}
            return httpx.Response(200, json=body)
        if request.method == "PUT" and request.url.path.startswith("/api/files/"):
            self.uploads.append((request.url.path, request.read(), request.headers.get("authorization")))
            if self.answer is not None:
                return self.answer
            name = request.url.path.removeprefix("/api/files/").replace("%20", " ")
            return httpx.Response(201, json={"name": name, "size": len(request.content), "mtime": 1.0})
        return httpx.Response(404, json={"error": "not found"})


@pytest.fixture
def simulator() -> FakeSimulator:
    return FakeSimulator()


def _client(simulator: FakeSimulator, **settings: Any) -> TestClient:
    http = httpx.Client(transport=httpx.MockTransport(simulator.handle))
    if settings.get("usbstick_user"):
        http.auth = (settings["usbstick_user"], settings.get("usbstick_password", ""))
    return TestClient(create_app(Settings(**{"usbstick_url": URL, **settings}), http))


def _problem(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    validate("problem", response.json())
    assert response.json()["code"] == code


def test_routes_match_the_contract(simulator: FakeSimulator) -> None:
    client = _client(simulator)
    implemented = {
        (method, route.path)
        for route in client.app.routes  # type: ignore[attr-defined]
        for method in getattr(route, "methods", None) or ()
    }
    assert contract_operations() <= implemented


def test_status_reports_the_simulator(simulator: FakeSimulator) -> None:
    status = _client(simulator).get("/v1/status").json()
    validate("printer-status", status)
    assert status == {
        "configured": True,
        "reachable": True,
        "printer_busy": True,
        "phase": "pending",
        "apply_in_s": 7.5,
    }


def test_status_without_simulator(simulator: FakeSimulator) -> None:
    status = _client(simulator, usbstick_url="").get("/v1/status").json()
    validate("printer-status", status)
    assert status["configured"] is False and status["reachable"] is False
    simulator.down = True
    status = _client(simulator).get("/v1/status").json()
    assert status["configured"] is True and status["reachable"] is False and status["printer_busy"] is None


def test_file_goes_to_the_simulator(simulator: FakeSimulator) -> None:
    response = _client(simulator).put("/v1/files/pcbhomefab abc.pm3", content=PM3)
    assert response.status_code == 201
    validate("printer-file", response.json())
    assert response.json() == {"name": "pcbhomefab abc.pm3", "size": len(PM3)}
    assert simulator.uploads == [("/api/files/pcbhomefab abc.pm3", PM3, None)]


def test_login_of_the_simulator_is_sent(simulator: FakeSimulator) -> None:
    _client(simulator, usbstick_user="pi", usbstick_password="secret").put("/v1/files/a.pm3", content=PM3)
    assert simulator.uploads[0][2] == "Basic cGk6c2VjcmV0"


@pytest.mark.parametrize("name", ["../etc/passwd.pm3", "a.txt", "a/b.pm3", " a.pm3", "x" * 120 + ".pm3"])
def test_names_are_checked(simulator: FakeSimulator, name: str) -> None:
    response = _client(simulator).put(f"/v1/files/{name}", content=PM3)
    assert response.status_code in (404, 422)
    assert simulator.uploads == []


def test_errors(simulator: FakeSimulator) -> None:
    _problem(_client(simulator, usbstick_url="").put("/v1/files/a.pm3", content=PM3), 503, "printer.not_configured")
    _problem(_client(simulator).put("/v1/files/a.pm3", content=b""), 422, "common.invalid_request")
    _problem(_client(simulator, max_file_bytes=100).put("/v1/files/a.pm3", content=PM3), 413, "common.too_large")
    simulator.answer = httpx.Response(413, json={"error": "Datei passt nicht mehr auf den Stick"})
    response = _client(simulator).put("/v1/files/a.pm3", content=PM3)
    _problem(response, 422, "printer.refused")
    assert "Datei passt nicht mehr auf den Stick" in response.json()["detail"]
    simulator.answer = httpx.Response(401, json={"error": "Anmeldung erforderlich"})
    _problem(_client(simulator).put("/v1/files/a.pm3", content=PM3), 502, "printer.refused")
    simulator.answer = httpx.Response(500, text="boom")
    _problem(_client(simulator).put("/v1/files/a.pm3", content=PM3), 502, "printer.unreachable")
    simulator.answer = None
    simulator.down = True
    _problem(_client(simulator).put("/v1/files/a.pm3", content=PM3), 502, "printer.unreachable")


def test_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("USBSTICK_URL", " http://usb-stick-photon-m3/ ")
    monkeypatch.setenv("MAX_FILE_MB", "2")
    settings = Settings.from_env()
    assert settings.usbstick_url == "http://usb-stick-photon-m3" and settings.max_file_bytes == 2 * 1024 * 1024
    assert json.dumps(settings.usbstick_user) == '""'
