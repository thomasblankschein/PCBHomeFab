import io
import json
import time
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import CONTRACTS, contract_operations, normalize, validate
from fakes import Downstream, FakeVerifier, _form_field, make_zip, problem
from jobs.config import Settings
from jobs.main import create_app
from jobs.services import Services
from jobs.store import FAILED, JobRecord, JobStore
from jobs.worker import process_next

ZIP = make_zip({"board.gbr": "x"})


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        max_upload_bytes=1024 * 1024,
        max_files=3,
        max_boards=50,
        rate_limit_per_hour=5,
        workers=0,
    )


@pytest.fixture
def downstream() -> Downstream:
    return Downstream()


@pytest.fixture
def services(settings: Settings, downstream: Downstream) -> Services:
    return Services(settings, downstream.client())


def _app_client(settings: Settings, services: Services, user: str = "alice") -> TestClient:
    """A client logged in as ``user`` (the fake verifier takes ``token-<name>`` as the token of that account)."""
    return TestClient(create_app(settings, services, FakeVerifier()), headers={"Authorization": f"Bearer token-{user}"})


@pytest.fixture
def client(settings: Settings, services: Services) -> Iterator[TestClient]:
    with _app_client(settings, services) as test_client:
        yield test_client


def _post(client: TestClient, *uploads: tuple[str, bytes], counts: list[str] | None = None, **fields: str) -> Any:
    files = [("boards", (name, data, "application/zip")) for name, data in uploads]
    data: dict[str, Any] = {"panel": "160x100", "marks": "false", **fields}
    if counts is not None:
        data["counts"] = counts
    return client.post("/v1/jobs", files=files, data=data)


def _problem(response: Any, status: int, code: str) -> None:
    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/problem+json")
    validate("problem", response.json())
    assert response.json()["code"] == code


def test_routes_match_the_contract(client: TestClient) -> None:
    implemented = {
        (method, normalize(route.path))
        for route in client.app.routes  # type: ignore[attr-defined]
        for method in getattr(route, "methods", None) or ()
    }
    assert contract_operations() <= implemented


def test_job_from_upload_to_download(client: TestClient, services: Services, downstream: Downstream) -> None:
    response = _post(
        client, ("base.zip", ZIP), ("node.zip", ZIP), counts=["1", "3"], exposure_s="90", frame_left_mm="2.5"
    )
    assert response.status_code == 201
    job = response.json()
    assert job["status"] == "queued"

    first = client.get(f"/v1/jobs/{job['id']}").json()
    validate("job", first)
    assert first["status"] == "queued"
    assert [(b["name"], b["count"], b["width_mm"]) for b in first["params"]["boards"]] == [
        ("base", 1, 10.0),
        ("node", 3, 10.0),
    ]

    assert process_next(JobStore(services.settings), services)
    status = client.get(f"/v1/jobs/{job['id']}").json()
    validate("job", status)
    assert status["status"] == "done" and status["error"] is None
    names = {f["name"] for f in status["files"]}
    assert names == {
        "mask.png",
        "mask_preview.png",
        "exposure.pm3",
        "copper.png",
        "mill/1_drill_0.8mm.nc",
        "mill/2_mill_1.0mm.nc",
        "mill/all_programs.nc",
        "mill_gcode.zip",
        "mill_preview.svg",
        "programs.json",
    }

    pm3 = client.get(f"/v1/jobs/{job['id']}/files/exposure.pm3")
    assert pm3.content == b"ANYCUBIC90.0"
    bundle = zipfile.ZipFile(io.BytesIO(client.get(f"/v1/jobs/{job['id']}/files/mill_gcode.zip").content))
    assert sorted(bundle.namelist()) == ["1_drill_0.8mm.nc", "2_mill_1.0mm.nc", "all_programs.nc"]
    combined = client.get(f"/v1/jobs/{job['id']}/files/mill/all_programs.nc")
    assert combined.status_code == 200 and combined.content.count(b"M0") == 2
    archive = client.get(f"/v1/jobs/{job['id']}/archive")
    assert archive.headers["content-type"] == "application/zip"
    assert archive.headers["content-disposition"] == f'attachment; filename="pcbhomefab-{job["id"][:8]}.zip"'
    assert sorted(zipfile.ZipFile(io.BytesIO(archive.content)).namelist()) == [
        "drill-mill/1_drill_0.8mm.nc",
        "drill-mill/2_mill_1.0mm.nc",
        "drill-mill/all_programs.nc",
        "drill-mill/mill_preview.svg",
        "exposure/exposure.pm3",
        "exposure/mask.png",
        "exposure/mask_preview.png",
        "job-description.pdf",
    ]
    german = zipfile.ZipFile(io.BytesIO(client.get(f"/v1/jobs/{job['id']}/archive?lang=de").content))
    assert "auftragsbeschreibung.pdf" in german.namelist()
    assert german.read("auftragsbeschreibung.pdf").startswith(b"%PDF")
    preview = client.get(f"/v1/jobs/{job['id']}/files/mask_preview.png")
    assert preview.headers["content-type"] == "image/png" and preview.headers["content-disposition"].startswith(
        "inline"
    )
    assert pm3.headers["content-disposition"].startswith("attachment")

    # every downstream call carries a request id, the id of one job is shared by its steps
    ids = [rid for _, path, rid in downstream.calls if path in ("/v1/layouts", "/v1/masks", "/v1/programs")]
    assert all(rid for rid in ids) and len({rid.rsplit("-", 1)[0] for rid in ids if rid}) == 1


def test_options_reach_the_services(client: TestClient, services: Services, downstream: Downstream) -> None:
    seen: dict[str, Any] = {}
    original = downstream.handle

    def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/masks":
            seen["exposure"] = request.content
        if request.url.path == "/v1/layouts":
            seen["panel"] = json.loads(request.content)
        return original(request)

    services.client = httpx.Client(transport=httpx.MockTransport(spy))
    job = _post(client, ("node.zip", ZIP), counts=["2"], gap_mm="5", margin_mm="4", holes="center").json()
    process_next(JobStore(services.settings), services)
    assert seen["panel"]["gap_mm"] == 5 and seen["panel"]["margin_mm"] == 4
    assert seen["panel"]["boards"] == [{"id": "node", "width_mm": 10.0, "height_mm": 26.0, "count": 2}]
    assert b'"holes": "center"' in seen["exposure"]
    assert client.get(f"/v1/jobs/{job['id']}").json()["status"] == "done"


def test_only_selected_outputs_are_run(client: TestClient, services: Services, downstream: Downstream) -> None:
    job = _post(client, ("node.zip", ZIP), mill_gcode="false").json()
    process_next(JobStore(services.settings), services)
    names = {f["name"] for f in client.get(f"/v1/jobs/{job['id']}").json()["files"]}
    assert names == {"mask.png", "mask_preview.png", "exposure.pm3", "copper.png"}
    assert not any(path == "/v1/programs" for _, path, _ in downstream.calls)


def test_mill_only_job_gets_the_copper_picture(client: TestClient, services: Services, downstream: Downstream) -> None:
    job = _post(client, ("node.zip", ZIP), exposure="false").json()
    process_next(JobStore(services.settings), services)
    status = client.get(f"/v1/jobs/{job['id']}").json()
    assert status["status"] == "done"
    names = {f["name"] for f in status["files"]}
    assert "copper.png" in names and "exposure.pm3" not in names and "mill_gcode.zip" in names


def test_mill_only_job_does_not_fail_without_the_copper_picture(
    client: TestClient, services: Services, downstream: Downstream
) -> None:
    downstream.override["exposure"] = lambda _r: problem(
        422, "exposure.panel_too_large", "The panel does not fit on the display."
    )
    job = _post(client, ("node.zip", ZIP), exposure="false").json()
    process_next(JobStore(services.settings), services)
    status = client.get(f"/v1/jobs/{job['id']}").json()
    assert status["status"] == "done"
    assert "copper.png" not in {f["name"] for f in status["files"]}


def test_duplicate_file_names_get_distinct_board_ids(client: TestClient) -> None:
    job = _post(client, ("node.zip", ZIP), ("node.zip", ZIP), ("n o de!.zip", ZIP)).json()
    boards = client.get(f"/v1/jobs/{job['id']}").json()["params"]["boards"]
    assert [b["name"] for b in boards] == ["node", "node-2", "n_o_de_"]


def test_upload_refused_when_ingest_refuses(client: TestClient) -> None:
    _problem(_post(client, ("a.zip", b"not a zip")), 422, "ingest.invalid_zip")


def test_upload_fails_when_ingest_is_unreachable(client: TestClient, downstream: Downstream) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    downstream.override["ingest"] = down
    _problem(_post(client, ("a.zip", ZIP)), 503, "jobs.upstream_unavailable")


def test_service_error_in_the_worker_fails_the_job_with_its_message(
    client: TestClient, services: Services, downstream: Downstream
) -> None:
    downstream.override["panel"] = lambda _r: problem(422, "panel.does_not_fit", "The boards do not fit on the panel.")
    job = _post(client, ("node.zip", ZIP)).json()
    assert process_next(JobStore(services.settings), services)
    status = client.get(f"/v1/jobs/{job['id']}").json()
    assert status["status"] == FAILED and status["error"] == "The boards do not fit on the panel."


@pytest.mark.parametrize(
    "response",
    [
        lambda _r: httpx.Response(500, text="boom"),
        lambda _r: problem(500, "common.internal", "Internal error while creating the files."),
        lambda _r: problem(422, "common.invalid_request", "Invalid request (settings.printer: nope)."),
        lambda _r: httpx.Response(200, content=b"not a zip", headers={"content-type": "application/zip"}),
        lambda _r: httpx.Response(
            200, content=make_zip({"../evil.txt": "x"}), headers={"content-type": "application/zip"}
        ),
    ],
)
def test_other_failures_give_a_generic_message(
    client: TestClient, services: Services, downstream: Downstream, response: Any
) -> None:
    downstream.override["exposure"] = response
    job = _post(client, ("node.zip", ZIP)).json()
    process_next(JobStore(services.settings), services)
    status = client.get(f"/v1/jobs/{job['id']}").json()
    assert status["status"] == FAILED and status["error"] == "Internal error while creating the files."


def test_busy_service_is_retried(
    client: TestClient, services: Services, downstream: Downstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    original = downstream.handle
    state = {"busy": 2}

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/layouts" and state["busy"]:
            state["busy"] -= 1
            return problem(503, "common.busy", "busy", {"Retry-After": "1"})
        return original(request)

    services.client = httpx.Client(transport=httpx.MockTransport(flaky))
    job = _post(client, ("node.zip", ZIP)).json()
    process_next(JobStore(services.settings), services)
    assert client.get(f"/v1/jobs/{job['id']}").json()["status"] == "done"


def test_job_timeout_between_steps(client: TestClient, settings: Settings, downstream: Downstream) -> None:
    slow = replace(settings, job_timeout_s=-1)
    job = _post(client, ("node.zip", ZIP)).json()
    assert process_next(JobStore(slow), Services(slow, downstream.client()))
    status = client.get(f"/v1/jobs/{job['id']}").json()
    assert status["status"] == FAILED and "longer" in status["error"]


def test_timeout_of_a_service_is_not_repeated(
    client: TestClient, services: Services, downstream: Downstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request that ran into the time limit of a service would only run into it again (and block the service)."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    original = downstream.handle
    calls = {"layouts": 0}

    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/layouts":
            calls["layouts"] += 1
            return problem(503, "common.timeout", "The request took longer than 30 seconds.")
        return original(request)

    services.client = httpx.Client(transport=httpx.MockTransport(slow))
    job = _post(client, ("node.zip", ZIP)).json()
    process_next(JobStore(services.settings), services)
    assert client.get(f"/v1/jobs/{job['id']}").json()["status"] == FAILED
    assert calls["layouts"] == 1


def test_job_timeout_during_a_call(client: TestClient, settings: Settings, downstream: Downstream) -> None:
    """No call lasts beyond the time limit of the job: the call gets only the time that is left."""
    short = replace(settings, job_timeout_s=0.5)
    original = downstream.handle
    timeouts: list[float] = []

    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/layouts":
            timeouts.append(request.extensions["timeout"]["read"])
            time.sleep(0.6)
            raise httpx.ReadTimeout("slow", request=request)
        return original(request)

    job = _post(client, ("node.zip", ZIP)).json()
    assert process_next(JobStore(short), Services(short, httpx.Client(transport=httpx.MockTransport(slow))))
    status = client.get(f"/v1/jobs/{job['id']}").json()
    assert status["status"] == FAILED and "longer" in status["error"]
    assert len(timeouts) == 1 and timeouts[0] <= 0.5


def test_interrupted_jobs_are_queued_again_at_start(settings: Settings, services: Services) -> None:
    """A job that was running when the service stopped (an update) must not stay "running" for ever."""
    store = JobStore(settings)
    store.create("d" * 22, {}, "alice")
    assert store.claim_next() is not None
    with _app_client(settings, services) as client:
        assert client.get(f"/v1/jobs/{'d' * 22}").json()["status"] == "queued"


def test_upload_validation(client: TestClient) -> None:
    _problem(_post(client, ("a.zip", b"x" * (2 * 1024 * 1024))), 413, "jobs.upload_too_large")
    _problem(_post(client, ("a.zip", ZIP), counts=["1", "2"]), 422, "jobs.invalid_upload")
    _problem(_post(client, ("a.zip", ZIP), counts=["0"]), 422, "jobs.invalid_upload")
    _problem(_post(client, ("a.zip", ZIP), counts=["51"]), 422, "jobs.invalid_upload")
    _problem(_post(client, *[(f"{i}.zip", ZIP) for i in range(4)]), 422, "jobs.invalid_upload")
    _problem(_post(client, ("a.zip", ZIP), exposure="false", mill_gcode="false"), 422, "jobs.invalid_upload")
    _problem(_post(client, ("a.zip", ZIP), exposure_s="0"), 422, "common.invalid_request")
    _problem(_post(client, ("a.zip", ZIP), holes="bogus"), 422, "common.invalid_request")
    _problem(_post(client, ("a.zip", ZIP), printer="../x"), 422, "common.invalid_request")
    _problem(client.post("/v1/jobs"), 422, "common.invalid_request")


def test_unknown_jobs_and_files(client: TestClient) -> None:
    _problem(client.get("/v1/jobs/doesnotexist"), 404, "jobs.not_found")
    _problem(client.get("/v1/jobs/" + "a" * 22), 404, "jobs.not_found")
    job = _post(client, ("node.zip", ZIP)).json()
    _problem(client.get(f"/v1/jobs/{job['id']}/files/exposure.pm3"), 404, "jobs.not_found")  # not done yet
    _problem(client.get(f"/v1/jobs/{job['id']}/archive"), 404, "jobs.not_found")


def test_path_traversal_in_file_name_is_refused(client: TestClient, services: Services, settings: Settings) -> None:
    job = _post(client, ("node.zip", ZIP)).json()
    process_next(JobStore(settings), services)
    (settings.data_dir / "secret.txt").write_text("secret")
    for name in ("..%2F..%2Fsecret.txt", "../../secret.txt", "mill/../../../secret.txt"):
        assert client.get(f"/v1/jobs/{job['id']}/files/{name}").status_code == 404


def test_rate_limit(client: TestClient) -> None:
    codes = [_post(client, ("n.zip", ZIP)).status_code for _ in range(6)]
    assert codes == [201] * 5 + [429]
    response = _post(client, ("n.zip", ZIP))
    _problem(response, 429, "jobs.rate_limited")
    assert response.headers["retry-after"] == "3600"


def test_rate_limit_counts_deleted_jobs(client: TestClient) -> None:
    for _ in range(5):
        job = _post(client, ("n.zip", ZIP)).json()
        assert client.delete(f"/v1/jobs/{job['id']}").status_code == 204
    _problem(_post(client, ("n.zip", ZIP)), 429, "jobs.rate_limited")


def test_api_documentation_only_when_asked_for(settings: Settings, services: Services) -> None:
    with _app_client(settings, services) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404
    with _app_client(replace(settings, api_docs=True), services) as client:
        assert client.get("/openapi.json").status_code == 200


def test_queue_limit(settings: Settings, services: Services) -> None:
    small = replace(settings, max_queued=1, rate_limit_per_hour=50)
    with _app_client(small, services) as client:
        assert _post(client, ("n.zip", ZIP)).status_code == 201
        _problem(_post(client, ("n.zip", ZIP)), 503, "jobs.queue_full")


def test_profiles_and_tools_come_from_the_services(client: TestClient, downstream: Downstream) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/profiles" and request.url.host == "exposure":
            return httpx.Response(200, json={"printers": {"photon-m3": {"resolution": [4096, 2560]}}})
        if request.url.path == "/v1/profiles":
            return httpx.Response(200, json={"mills": {"3018pro": {"max_spindle_rpm": 20000}}})
        return httpx.Response(200, json={"source": "built-in", "tools": []})

    downstream.override["exposure"] = answer
    downstream.override["mill"] = answer
    data = client.get("/v1/profiles").json()
    assert data["printers"]["photon-m3"]["resolution"] == [4096, 2560]
    assert data["mills"]["3018pro"]["max_spindle_rpm"] == 20000
    assert data["limits"]["max_files"] == 3
    assert client.get("/v1/tools").json()["source"] == "built-in"
    assert client.get("/healthz").json() == {"status": "ok"}


def test_profiles_when_a_service_is_down(client: TestClient, downstream: Downstream) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    downstream.override["exposure"] = down
    _problem(client.get("/v1/profiles"), 503, "jobs.upstream_unavailable")


def test_store_claims_oldest_first_and_requeues(settings: Settings) -> None:
    store = JobStore(settings)
    store.create("a" * 22, {"k": 1}, "alice")
    time.sleep(0.01)
    store.create("b" * 22, {"k": 2}, "alice")
    first = store.claim_next()
    assert first is not None and first.id == "a" * 22
    assert store.requeue_running() == 1
    again = store.claim_next()
    assert again is not None and again.id == "a" * 22


def test_expired_jobs_are_deleted(settings: Settings) -> None:
    """Only jobs of the anonymous time expire (they have an expiry time and no owner); jobs of accounts stay."""
    store = JobStore(settings)
    store.create("c" * 22, {}, "alice")
    folder = store.job_dir("c" * 22)
    folder.mkdir(parents=True)
    (folder / "x.txt").write_text("x")
    assert store.delete_expired() == 0
    assert store.get("c" * 22, "alice") is not None
    with store._connect() as db:
        db.execute("UPDATE jobs SET expires = 1, owner = ''")
    assert store.get("c" * 22, "alice") is None
    assert store.delete_expired() == 1
    assert not folder.exists()


def test_a_database_of_the_anonymous_time_is_migrated(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True)
    import sqlite3

    with sqlite3.connect(settings.db_path) as db:
        db.execute(
            "CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT NOT NULL, created REAL NOT NULL,"
            " updated REAL NOT NULL, expires REAL NOT NULL, params TEXT NOT NULL, error TEXT,"
            " files TEXT NOT NULL DEFAULT '[]',"
            " client TEXT NOT NULL DEFAULT '')"
        )
        db.execute("INSERT INTO jobs VALUES ('old', 'done', 1, 1, 9999999999, '{}', NULL, '[]', 'hash')")
    store = JobStore(settings)
    assert store.get("old", "alice") is None  # nobody owns it
    assert store.list_for("alice", 10, 0) == ([], 0)


def test_worker_threads_end_to_end(settings: Settings, services: Services) -> None:
    live = replace(settings, workers=1)
    with _app_client(live, services) as client:
        job = _post(client, ("node.zip", ZIP), counts=["2"]).json()
        deadline = time.time() + 30
        status = "queued"
        while time.time() < deadline and status not in ("done", "failed"):
            time.sleep(0.2)
            status = client.get(f"/v1/jobs/{job['id']}").json()["status"]
        assert status == "done"


def test_contract_examples_are_valid() -> None:
    validate("layout", json.loads((CONTRACTS / "examples" / "layout.json").read_text()))


def test_board_info_returns_board_json(client: TestClient) -> None:
    response = client.post("/v1/boards", files={"file": ("my board.zip", ZIP, "application/zip")})
    assert response.status_code == 200
    board = response.json()
    validate("board", board)
    assert board["name"] == "my_board" and (board["width_mm"], board["height_mm"]) == (10.0, 26.0)


def test_board_info_errors(client: TestClient, downstream: Downstream) -> None:
    _problem(client.post("/v1/boards", files={"file": ("a.zip", b"not a zip")}), 422, "ingest.invalid_zip")
    _problem(
        client.post("/v1/boards", files={"file": ("a.zip", b"x" * (2 * 1024 * 1024))}), 413, "jobs.upload_too_large"
    )
    _problem(client.post("/v1/boards"), 422, "common.invalid_request")

    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    downstream.override["ingest"] = down
    _problem(client.post("/v1/boards", files={"file": ("a.zip", ZIP)}), 503, "jobs.upstream_unavailable")


def test_layout_preview_asks_the_panel_service(client: TestClient) -> None:
    request = json.loads((CONTRACTS / "examples" / "preview-layout-request.json").read_text())
    validate("preview-layout-request", request)
    response = client.post("/v1/layouts", json=request)
    assert response.status_code == 200
    layout = response.json()
    validate("layout", layout)
    assert layout["panel"] == {"width_mm": 160.0, "height_mm": 100.0}
    assert len(layout["placements"]) == 16


def test_layout_preview_errors(client: TestClient, downstream: Downstream) -> None:
    board = {"id": "a", "width_mm": 10, "height_mm": 10, "count": 1}
    _problem(client.post("/v1/layouts", json={"panel": "160x100", "boards": []}), 422, "common.invalid_request")
    _problem(
        client.post("/v1/layouts", json={"panel": "160x100", "boards": [board], "gap_mm": 0}),
        422,
        "common.invalid_request",
    )
    _problem(
        client.post("/v1/layouts", json={"panel": "160x100", "boards": [{**board, "count": 60}] * 2}),
        422,
        "jobs.invalid_upload",
    )
    downstream.override["panel"] = lambda _r: problem(422, "panel.does_not_fit", "The boards do not fit on the panel.")
    response = client.post("/v1/layouts", json={"panel": "160x100", "boards": [board]})
    _problem(response, 422, "panel.does_not_fit")


def test_previews_have_their_own_rate_limit(settings: Settings, services: Services) -> None:
    limited = replace(settings, preview_limit_per_hour=3)
    with _app_client(limited, services) as client:
        body = {"panel": "160x100", "boards": [{"id": "a", "width_mm": 10, "height_mm": 10, "count": 1}]}
        codes = [client.post("/v1/layouts", json=body).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        assert _post(client, ("n.zip", ZIP)).status_code == 201  # jobs are not affected


def test_panel_sizes_are_listed(client: TestClient) -> None:
    data = client.get("/v1/panels").json()
    assert data["source"] == "built-in"
    assert [(p["id"], p["width_mm"], p["height_mm"]) for p in data["panels"]] == [
        ("160x100", 160.0, 100.0),
        ("75x100", 75.0, 100.0),
        ("100x75", 100.0, 75.0),
    ]


def test_the_chosen_panel_is_used_and_kept_with_the_job(
    client: TestClient, services: Services, downstream: Downstream
) -> None:
    seen: list[dict[str, Any]] = []
    original = downstream.handle

    def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/layouts":
            seen.append(json.loads(request.content))
        return original(request)

    services.client = httpx.Client(transport=httpx.MockTransport(spy))
    job = _post(client, ("a.zip", ZIP), panel="75x100").json()
    process_next(JobStore(services.settings), services)
    assert seen[-1]["panel"] == {"width_mm": 75.0, "height_mm": 100.0}
    params = client.get(f"/v1/jobs/{job['id']}").json()["params"]
    assert params["panel"] == {"id": "75x100", "width_mm": 75.0, "height_mm": 100.0}


def test_a_panel_must_be_chosen_from_the_list(client: TestClient) -> None:
    _problem(_post(client, ("a.zip", ZIP), panel=""), 422, "jobs.invalid_panel")
    _problem(_post(client, ("a.zip", ZIP), panel="200x200"), 422, "jobs.invalid_panel")
    board = {"id": "a", "width_mm": 10, "height_mm": 10, "count": 1}
    _problem(client.post("/v1/layouts", json={"panel": "nope", "boards": [board]}), 422, "jobs.invalid_panel")
    _problem(client.post("/v1/layouts", json={"boards": [board]}), 422, "common.invalid_request")


def test_the_layout_preview_uses_the_panel(client: TestClient) -> None:
    board = {"id": "a", "width_mm": 10, "height_mm": 10, "count": 1}
    layout = client.post("/v1/layouts", json={"panel": "100x75", "boards": [board]}).json()
    assert layout["panel"] == {"width_mm": 100.0, "height_mm": 75.0}


def _spy_settings(services: Services, downstream: Downstream) -> dict[str, dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    original = downstream.handle

    def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/v1/masks", "/v1/programs"):
            seen[request.url.host or ""] = _form_field(request, "settings")
        return original(request)

    services.client = httpx.Client(transport=httpx.MockTransport(spy))
    return seen


def test_positioning_marks_reach_exposure_and_mill(
    client: TestClient, services: Services, downstream: Downstream
) -> None:
    seen = _spy_settings(services, downstream)
    job = _post(client, ("a.zip", ZIP), marks="true", mark_labels="false", margin_mm="5", flip="x").json()
    process_next(JobStore(services.settings), services)
    params = client.get(f"/v1/jobs/{job['id']}").json()["params"]
    # the board (10 x 10 mm at 3, 3) ends at x = 13: the origin mark stands 2 mm right of it (the panel is turned in X)
    expected = [{"x_mm": 2.0, "y_mm": 98.0, "voids": "tr-bl"}, {"x_mm": 15.0, "y_mm": 2.0, "voids": "tr-bl"}]
    assert params["marks"]["points"] == expected
    assert params["marks"]["second_mm"] == {"x_mm": 13.0, "y_mm": 96.0}
    assert params["marks"]["panel_origin_mm"] == {"x_mm": -145.0, "y_mm": -2.0}
    assert seen["exposure"]["marks"] == expected and seen["mill"]["marks"] == expected


def test_mark_labels_name_the_gcode_coordinates(client: TestClient) -> None:
    for flip, origin in (("x", 1), ("y", 0), ("none", 0)):
        job = _post(client, ("a.zip", ZIP), marks="true", margin_mm="5", flip=flip).json()
        points = client.get(f"/v1/jobs/{job['id']}").json()["params"]["marks"]["points"]
        assert [p["label"] for p in points] == ["X0 Y0" if i == origin else "X156 Y96" for i in (0, 1)]
        assert {p["label_flip"] for p in points} == {flip}
        assert [p["label_side"] for p in points] == ["right", "left"]
    job = _post(client, ("a.zip", ZIP), marks="true", mark_labels="false", margin_mm="5").json()
    points = client.get(f"/v1/jobs/{job['id']}").json()["params"]["marks"]["points"]
    assert all("label" not in p for p in points)


def test_marks_depend_on_how_the_panel_is_turned(client: TestClient) -> None:
    job = _post(client, ("a.zip", ZIP), marks="true", margin_mm="5", flip="none").json()
    points = client.get(f"/v1/jobs/{job['id']}").json()["params"]["marks"]["points"]
    assert [(p["x_mm"], p["y_mm"], p["voids"]) for p in points] == [(2.0, 2.0, "tl-br"), (158.0, 98.0, "tl-br")]


def test_no_marks_no_settings(client: TestClient, services: Services, downstream: Downstream) -> None:
    seen = _spy_settings(services, downstream)
    job = _post(client, ("a.zip", ZIP)).json()
    process_next(JobStore(services.settings), services)
    assert "marks" not in seen["exposure"] and "marks" not in seen["mill"]
    assert client.get(f"/v1/jobs/{job['id']}").json()["params"]["marks"] is None


def test_marks_need_room(client: TestClient) -> None:
    _problem(_post(client, ("a.zip", ZIP), marks="true", margin_mm="3"), 422, "jobs.invalid_marks")


def test_the_default_margin_has_room_for_the_marks(client: TestClient) -> None:
    """A job with the defaults of the API (marks on, no margin given) is accepted, like the example in the README."""
    files = [("boards", ("a.zip", ZIP, "application/zip"))]
    response = client.post("/v1/jobs", files=files, data={"panel": "160x100"})
    assert response.status_code == 201
    job = client.get(f"/v1/jobs/{response.json()['id']}").json()
    assert job["params"]["margin_mm"] == 5.0 and job["params"]["marks"]


def test_drill_map_is_stored_and_sent_to_the_mill(
    client: TestClient, services: Services, downstream: Downstream
) -> None:
    seen = _spy_settings(services, downstream)
    job = _post(client, ("a.zip", ZIP), drill_map='{"0.95": 1.0, "1.05": 1.1}').json()
    process_next(JobStore(services.settings), services)
    params = client.get(f"/v1/jobs/{job['id']}").json()["params"]
    assert params["drill_map"] == {"0.95": 1.0, "1.05": 1.1}
    assert seen["mill"]["drill_map"] == {"0.95": 1.0, "1.05": 1.1}
    job = _post(client, ("a.zip", ZIP)).json()
    process_next(JobStore(services.settings), services)
    assert client.get(f"/v1/jobs/{job['id']}").json()["params"]["drill_map"] == {}
    assert "drill_map" not in seen["mill"]


@pytest.mark.parametrize("bad", ["not json", "[1]", '{"a": 1}', '{"1.0": "x"}', '{"1.0": 0}', '{"1.0": 99}'])
def test_invalid_drill_map_is_refused(client: TestClient, bad: str) -> None:
    _problem(_post(client, ("a.zip", ZIP), drill_map=bad), 422, "jobs.invalid_drill_map")


def test_report_pdf_describes_the_job(client: TestClient, services: Services) -> None:
    job = _post(client, ("node.zip", ZIP)).json()
    process_next(JobStore(services.settings), services)
    pdfs = {}
    for lang in ("de", "en"):
        response = client.get(f"/v1/jobs/{job['id']}/report.pdf", params={"lang": lang})
        assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
        assert response.content.startswith(b"%PDF-")
        pdfs[lang] = response.content
    assert pdfs["de"] != pdfs["en"]
    assert client.get(f"/v1/jobs/{job['id']}/report.pdf", params={"lang": "fr"}).status_code == 422
    assert client.get("/v1/jobs/" + "x" * 22 + "/report.pdf").status_code == 404


def test_report_text_has_header_tools_and_times() -> None:
    from jobs.report import _facts, _Texts, _tool_rows, clock

    assert clock(59) == "0:59" and clock(3600) == "1:00:00" and clock(3725) == "1:02:05"
    record = JobRecord(
        "a" * 22,
        "done",
        0.0,
        0.0,
        1.0,
        {
            "boards": [{"name": "node", "count": 2, "width_mm": 10.0, "height_mm": 26.0}],
            "exposure": True,
            "exposure_s": 60.0,
            "mill_gcode": True,
            "marks": None,
            "panel": {"width_mm": 160, "height_mm": 100},
            "gap_mm": 3.0,
            "margin_mm": 5.0,
            "thickness_mm": 1.6,
            "drill_map": {"1.05": 1.1},
        },
    )
    facts = dict(_facts(_Texts("de"), record))
    assert facts["Platinen"] == "2 × node (10 mm × 26 mm)"
    assert facts["Bohrer-Zuordnung"] == "1,05 → 1,1 mm" and facts["Positionsmarken"] == "keine"
    assert "1,6 mm dick" in facts["Nutzen"]
    from reportlab.lib.styles import getSampleStyleSheet

    from fakes import PROGRAMS

    rows, drilling, milling, timed = _tool_rows(_Texts("en"), getSampleStyleSheet()["BodyText"], PROGRAMS["programs"])
    assert timed and drilling == 75.4 and milling == 3725 and len(rows) == 3


# --- accounts ----------------------------------------------------------------------------------------------


def test_every_endpoint_needs_a_login(settings: Settings, services: Services) -> None:
    with TestClient(create_app(settings, services, FakeVerifier())) as anonymous:
        calls = [
            anonymous.get("/v1/me"),
            anonymous.get("/v1/jobs"),
            anonymous.get("/v1/panels"),
            anonymous.get("/v1/profiles"),
            anonymous.get("/v1/tools"),
            anonymous.get(f"/v1/jobs/{'a' * 22}"),
            anonymous.get(f"/v1/jobs/{'a' * 22}/archive"),
            anonymous.get(f"/v1/jobs/{'a' * 22}/report.pdf"),
            anonymous.delete(f"/v1/jobs/{'a' * 22}"),
            anonymous.post("/v1/jobs"),
            anonymous.post("/v1/boards"),
            anonymous.post("/v1/layouts", json={}),
        ]
        for response in calls:
            _problem(response, 401, "jobs.unauthorized")
            assert response.headers["www-authenticate"] == "Bearer"
        assert anonymous.get("/healthz").status_code == 200
        bad = anonymous.get("/v1/me", headers={"Authorization": "Bearer nonsense"})
        _problem(bad, 401, "jobs.unauthorized")
        _problem(anonymous.get("/v1/me", headers={"Authorization": "Basic abc"}), 401, "jobs.unauthorized")


def test_the_login_service_being_down_is_a_503(settings: Settings, services: Services) -> None:
    with TestClient(create_app(settings, services, FakeVerifier())) as client:
        response = client.get("/v1/me", headers={"Authorization": "Bearer broken"})
        _problem(response, 503, "jobs.auth_unavailable")


def test_the_service_does_not_start_without_a_login_provider(settings: Settings, services: Services) -> None:
    with pytest.raises(RuntimeError, match="OIDC_ISSUER"):
        create_app(settings, services)


def test_me_names_the_account(client: TestClient) -> None:
    assert client.get("/v1/me").json() == {"id": "alice", "name": "alice"}


def test_jobs_belong_to_their_owner(settings: Settings, services: Services) -> None:
    with _app_client(settings, services, "alice") as alice, _app_client(settings, services, "bob") as bob:
        job = _post(alice, ("n.zip", ZIP)).json()
        process_next(JobStore(settings), services)
        for path in ("", "/files/exposure.pm3", "/archive", "/report.pdf"):
            assert alice.get(f"/v1/jobs/{job['id']}{path}").status_code == 200
            _problem(bob.get(f"/v1/jobs/{job['id']}{path}"), 404, "jobs.not_found")
        _problem(bob.delete(f"/v1/jobs/{job['id']}"), 404, "jobs.not_found")
        assert bob.get("/v1/jobs").json()["jobs"] == []
        assert alice.get(f"/v1/jobs/{job['id']}").status_code == 200


def test_the_job_list_shows_the_newest_first_in_pages(client: TestClient) -> None:
    ids = []
    for name in ("a", "b", "c"):
        ids.append(_post(client, (f"{name}.zip", ZIP), counts=["2"]).json()["id"])
        time.sleep(0.01)
    listing = client.get("/v1/jobs?limit=2").json()
    validate("job-list", listing)
    assert listing["total"] == 3
    assert [j["id"] for j in listing["jobs"]] == [ids[2], ids[1]]
    first = listing["jobs"][0]
    assert first["status"] == "queued"
    assert first["boards"] == [{"name": "c", "count": 2}]
    assert first["panel"]["id"] == "160x100"
    rest = client.get("/v1/jobs?limit=2&offset=2").json()
    assert [j["id"] for j in rest["jobs"]] == [ids[0]]
    assert client.get("/v1/jobs?limit=0").status_code == 422


def test_a_job_has_no_expiry(client: TestClient) -> None:
    job = _post(client, ("n.zip", ZIP)).json()
    body = client.get(f"/v1/jobs/{job['id']}").json()
    assert body["expires"] is None
    validate("job", body)


def test_delete_removes_the_job_and_its_files(client: TestClient, services: Services, settings: Settings) -> None:
    job = _post(client, ("n.zip", ZIP)).json()
    process_next(JobStore(settings), services)
    folder = JobStore(settings).job_dir(job["id"])
    assert folder.exists()
    assert client.delete(f"/v1/jobs/{job['id']}").status_code == 204
    assert not folder.exists()
    _problem(client.get(f"/v1/jobs/{job['id']}"), 404, "jobs.not_found")
    _problem(client.delete(f"/v1/jobs/{job['id']}"), 404, "jobs.not_found")


def test_a_running_job_cannot_be_deleted(client: TestClient, settings: Settings) -> None:
    job = _post(client, ("n.zip", ZIP)).json()
    assert JobStore(settings).claim_next() is not None
    _problem(client.delete(f"/v1/jobs/{job['id']}"), 409, "jobs.running")


def test_the_quota_counts_jobs_not_time(settings: Settings, services: Services) -> None:
    small = replace(settings, max_jobs_per_user=2, rate_limit_per_hour=50)
    with _app_client(small, services, "alice") as alice, _app_client(small, services, "bob") as bob:
        first = _post(alice, ("n.zip", ZIP)).json()
        assert _post(alice, ("n.zip", ZIP)).status_code == 201
        _problem(_post(alice, ("n.zip", ZIP)), 403, "jobs.quota_exceeded")
        assert _post(bob, ("n.zip", ZIP)).status_code == 201  # the quota is per account
        assert alice.delete(f"/v1/jobs/{first['id']}").status_code == 204
        assert _post(alice, ("n.zip", ZIP)).status_code == 201


def test_limits_are_per_account(settings: Settings, services: Services) -> None:
    with _app_client(settings, services, "alice") as alice, _app_client(settings, services, "bob") as bob:
        assert [_post(alice, ("n.zip", ZIP)).status_code for _ in range(6)] == [201] * 5 + [429]
        assert _post(bob, ("n.zip", ZIP)).status_code == 201


def test_exposure_series_gives_the_slice_file(client: TestClient, downstream: Downstream) -> None:
    request = json.loads((CONTRACTS / "examples" / "series-request.json").read_text())
    validate("series-request", request)
    response = client.post("/v1/exposure-series", json={**request, "frame_left_mm": 2.0})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == 'attachment; filename="exposure-series-60-180s-5.pm3"'
    # the panel id becomes its size; calibration values only when they are given
    sent = json.loads(response.content.removeprefix(b"ANYCUBIC"))
    validate("exposure-series-request", sent)
    assert sent == {
        "printer": "photon-m3",
        "panel": {"width_mm": 160.0, "height_mm": 100.0},
        "shortest_s": 60,
        "longest_s": 180,
        "steps": 5,
        "frame_left_mm": 2.0,
    }
    assert downstream.calls[-1][1] == "/v1/exposure-series"


def test_exposure_series_errors(client: TestClient, downstream: Downstream) -> None:
    body = {"panel": "160x100", "shortest_s": 60, "longest_s": 180, "steps": 5}
    _problem(client.post("/v1/exposure-series", json={**body, "panel": "nope"}), 422, "jobs.invalid_panel")
    _problem(client.post("/v1/exposure-series", json={**body, "steps": 1}), 422, "common.invalid_request")
    _problem(client.post("/v1/exposure-series", json={**body, "longest_s": 60}), 422, "exposure.invalid_series")
    downstream.override["exposure"] = lambda _r: httpx.Response(500, text="boom")
    _problem(client.post("/v1/exposure-series", json=body), 503, "jobs.upstream_unavailable")
    downstream.override["exposure"] = lambda _r: httpx.Response(
        200, content=make_zip({"other.txt": "x"}), headers={"content-type": "application/zip"}
    )
    _problem(client.post("/v1/exposure-series", json=body), 503, "jobs.upstream_unavailable")


def test_printer_status_and_a_missing_printer_service(client: TestClient, downstream: Downstream) -> None:
    status = client.get("/v1/printer").json()
    validate("printer-status", status)
    assert status["configured"] and status["reachable"]
    downstream.override["printer"] = lambda _r: httpx.Response(500, text="down")
    assert client.get("/v1/printer").json()["configured"] is False


def test_job_goes_to_the_printer(client: TestClient, services: Services, downstream: Downstream) -> None:
    job = _post(client, ("base.zip", ZIP), ("node.zip", ZIP), counts=["1", "2"]).json()
    _problem(client.post(f"/v1/jobs/{job['id']}/printer"), 404, "jobs.not_found")  # not done yet
    process_next(JobStore(services.settings), services)
    response = client.post(f"/v1/jobs/{job['id']}/printer")
    assert response.status_code == 200
    validate("printer-file", response.json())
    name = f"base_node-{job['id'][:6]}.pm3"
    assert response.json()["name"] == name
    pm3 = client.get(f"/v1/jobs/{job['id']}/files/exposure.pm3").content
    assert downstream.printed == [(name, pm3)]
    _problem(client.post("/v1/jobs/unknownunknownunknown12/printer"), 404, "jobs.not_found")


def test_job_without_exposure_cannot_go_to_the_printer(client: TestClient, services: Services) -> None:
    job = _post(client, ("a.zip", ZIP), exposure="false").json()
    process_next(JobStore(services.settings), services)
    _problem(client.post(f"/v1/jobs/{job['id']}/printer"), 404, "jobs.not_found")


def test_exposure_series_goes_to_the_printer(client: TestClient, downstream: Downstream) -> None:
    body = {"panel": "160x100", "shortest_s": 60, "longest_s": 180, "steps": 5}
    response = client.post("/v1/exposure-series/printer", json=body)
    assert response.status_code == 200
    assert response.json()["name"] == "exposure-series-60-180s-5.pm3"
    assert downstream.printed[0][1].startswith(b"ANYCUBIC")
    _problem(client.post("/v1/exposure-series/printer", json={**body, "longest_s": 60}), 422, "exposure.invalid_series")


def test_printer_errors_are_passed_on(client: TestClient, downstream: Downstream) -> None:
    body = {"panel": "160x100", "shortest_s": 60, "longest_s": 180, "steps": 5}
    for status, code in ((503, "printer.not_configured"), (502, "printer.unreachable"), (422, "printer.refused")):
        downstream.override["printer"] = lambda _r, s=status, c=code: problem(s, c, "message for the user")
        response = client.post("/v1/exposure-series/printer", json=body)
        _problem(response, status, code)
        assert response.json()["detail"] == "message for the user"
    downstream.override["printer"] = lambda _r: httpx.Response(500, text="boom")
    _problem(client.post("/v1/exposure-series/printer", json=body), 503, "jobs.upstream_unavailable")
