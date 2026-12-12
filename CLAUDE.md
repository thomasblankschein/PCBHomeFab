# CLAUDE.md – PCBHomeFab project context

This file keeps the state and decisions of the project so a new session can continue without the original
chat history. **Language of the project: English** (code, comments, docs, commit messages, UI text).
Conversations with the maintainer are in German.

## Goal

A small web service (independent services behind one gateway) that turns the Gerber files of a **single-sided PCB** into
home-fabrication files:

1. UV exposure file `.pm3` for an Anycubic Photon M3 resin printer used as a UV mask for photoresist boards.
2. GRBL G-code for drilling and milling the outline on a hobby CNC (3018Pro, 20,000 rpm spindle).
3. Panelizing of several boards onto one 160 x 100 mm blank, shared by both outputs.

Origin: the scripts `kicad_zu_photon.py` and `kicad_zu_gcode.py` in
[fbh-monitor](https://github.com/thomasblankschein/fbh-monitor) (`tools/platinenbelichtung`, `tools/fraesen`).
They are the reference for behaviour until the port is finished.

## Decisions (made with the maintainer)

- Name **PCBHomeFab**, public repository, **MIT** license.
- Input: **Gerber ZIP** (B.Cu, Edge.Cuts, Excellon drill files) or a **KiCad `.kicad_pcb` file** read directly (since 0.15.0:
  `services/ingest/src/ingest/kicad.py` has its own S-expression reader, because gerbonara 1.6 cannot parse KiCad 10 files; it
  writes the B.Cu copper as a small Gerber file, so the rest of the pipeline is unchanged; zones must be filled in the file).
- Users: **accounts with Keycloak** (ADR-002, 2026-10-30, since 0.24.0): OpenID Connect, realm `pcbhomefab`, users created by the
  administrator (no self-registration, no SMTP). `jobs` checks the access tokens and owns the jobs per account (`owner` =
  `sub`); jobs are kept until the owner deletes them (limit `MAX_JOBS_PER_USER`). Anonymous use is gone; see "Accounts" below.
- Hosting: first on the maintainer's Proxmox homelab (Docker), later possibly a root server on the internet.
  Everything must therefore be stateless per request, limits on uploads/CPU time from day one.
- Stack: FastAPI, jobs queued in SQLite inside `jobs` (no broker, worker threads claim jobs atomically), every
  request to a processing service runs in its own process with a time limit, small SPA frontend later, Docker Compose.
- **Architecture (ADR-001, 2026-10-26, see `docs/architecture.md` and `docs/migration.md`):** independent services
  (`gateway`, `frontend`, `jobs`, `ingest`, `panel`, `exposure`, `mill`, since 0.29.0 `printer`) that talk only through REST, **no shared
  code** between services, contracts in `contracts/`, only `jobs` holds state, calls between services are
  synchronous. The CLI and the importable library `pcbhomefab` are gone. Migration done on 2026-10-26, tag
  `pre-services` is the last commit of the single-package code. Keep it that way: `scripts/check_boundaries.py`
  enforces it in CI.

## Domain knowledge to keep

- Terminology: the blank that carries the boards is called **Nutzen** in German and **panel** in English, in the texts and in the code
  (API field `panel`, `panels.toml`, G-code comments). The service that packs boards onto it is also called `panel`. Before 0.22.0 the
  code said `plate`; `scripts/make_golden.py` (old code, tag `pre-services`) and old changelog entries still do.
- Photon M3: display 4096 x 2560 px, 163.84 x 102.4 mm, **40 µm per pixel**. The panel (160 x 100 mm) sits in a
  frame 1.8 mm from the left and 0.8 mm from the bottom of the display. These offsets are assumptions taken from the
  maintainer's notes and must be **calibration values per profile**, not hard-coded.
- Mask polarity for positive photoresist: **white = exposed = copper is etched away**, black = copper stays.
  A copper pour in the Gerber must stay black. (An early version inverted this by mistake, keep a test for it.)
- Orientation (corrected 2026-10-27): the Gerber of B.Cu is a top view, text on it is mirrored. The panel lies on the LCD with the
  copper side down, so the mask on the LCD is that top view **as it is, not mirrored** (`PrinterProfile.mirror_x = False`;
  the setting stays as a calibration value). Seen from the copper side the etched copper is then the mirror image of the top
  view, text on B.Cu reads correctly. The mill works on the same side: `flip x` mirrors X, so G-code coordinates are the
  copper-side view.
- `.pm3` (Anycubic format, version 516): Photon Workshop rejects files whose machine table names an unknown printer
  ("Unknown"). The MACHINE table (156 bytes) of a file Photon Workshop wrote for the M3 is stored in the profile
  values (`PHOTON_M3`) and in `services/exposure/tests/data/photon_m3_machine_table.bin`; the name is `Anycubic Photon M3`. The writer is
  native (`services/exposure/src/exposure/pm3.py`). Layer images are run length encoded: black/white runs as two bytes (`nibble << 12 | length`,
  at most 4095). UVtools 7.1 cannot convert a single image and cannot edit a finished `.pm3`, which is why the
  first version of the writer used a long detour; it is no longer needed.
- GRBL: no canned drill cycles, write explicit moves. Every program starts at the tool change position (`MillProfile.tool_change_z_mm`,
  X0 Y0, spindle off) and pauses with `M0` so the tool can be inserted and Z0 set, then the user resumes in the sender; it parks at
  the same position at the end (spindle off). `$30` must match the `S` value (20,000 rpm needs `$30=20000`).
- Drill file (KiCad Excellon): Y is negative of the KiCad Y, absolute origin, metric.

## Conventions

- Python >= 3.12 (gerbonara 1.6 requires it), type hints everywhere, `ruff` for lint and format, `mypy --strict` on
  each service's `src`. One command per service: `scripts/check_service.sh <service>`.
- Tests with `pytest` inside each service (contract tests against `contracts/`); every output format has a reference
  test (pixel comparison, drill list, G-code bounds, `.pm3` round trip). Test data lives next to the service tests and
  must be small. `tests/e2e` compares a running stack with `tests/golden`.
- A change of an API or a JSON format starts in `contracts/` (see `contracts/README.md`). `services/*/src/*/common.py`
  are identical copies on purpose; change all six or none.
- Commits: author Thomas Blankschein using the GitHub noreply address (public repo), messages in English,
  imperative mood, short first line.
- Release: add the version to `CHANGELOG.md` and `services/frontend/site/version.json` (shown in the footer; a test keeps
  both equal), tag `vX.Y.Z`, create the GitHub release from the changelog entry.
- No secrets, no uploaded user data, no generated `.pm3`/`.nc` files in the repository.

## State (2026-11-04, release 0.27.0)

Milestones 1 to 5 and 8 are done, 6 nearly (monitoring open), 7 in part (exposure series and manual done, a test pattern for
the frame offsets and the zero point of the mill is open). The system runs as ten containers (`docker-compose.yaml`: gateway, printer,
frontend, jobs, ingest, panel, exposure, mill, keycloak, keycloak-db). Gerber ZIP or `.kicad_pcb` in; mask PNG, `.pm3` (native
writer), G-code per tool, mill preview, 3D simulation, PDF job description and ZIP archive out; the outputs equal the golden
outputs of the old single-package code (`tests/e2e`). 288 service tests are green (ingest 47, panel 14, exposure 65, mill 65,
jobs 97) plus 55 frontend tests (`node --test`).
The outline is milled along the real Edge.Cuts contour (ingest extracts it, mill offsets it); panelizing still uses each
board's box. The printer reads the native `.pm3` directly from the USB stick; the mask and the calibration are
confirmed by the maintainer. Open: manual positioning and rotation of boards, monitoring, a root server on the internet.

Running instances (both deployed by `git pull` and `docker compose up -d --build`):
- **VM 974** on proxmox2: Alpine 3.24 (2 cores, 2 GB RAM, 10 GB disk, about 7 GB of it for the root file system),
  `http://pcbhomefab.blankschein.intranet` (192.168.2.74), repository in `/home/localadmin/PCBHomeFab`. Described on the
  Confluence page "PCBHomeFab - Installation und Konfiguration als VM auf Proxmox (Alpine + Docker)" (space REC). Run commands
  there as `localadmin` with `umask 022` (`su localadmin -c "umask 022; ..."` through the guest agent); files written under
  umask 0077 broke the frontend before 0.25.2.
- **WSL** of the maintainer (Ubuntu-26.04): `~/pcbhomefab-new`, `http://localhost` (port 80). The old single-package instance in
  `~/PCBHomeFab` is no longer running.
The reference for the output is the old scripts; tests compare against their results
(`services/mill/tests/data/reference_*`, `services/exposure/tests/data/reference_mask_fbh.png`).

## Repository layout

```
contracts/        OpenAPI files, JSON schemas, error codes, examples: the only thing services share
services/
  gateway/        Caddy: TLS, routing (/ -> frontend, /api -> jobs, /auth -> keycloak)
  frontend/       static pages and ES modules (Caddy), tests with `node --test`; no inline styles (CSP default-src 'self')
  jobs/           uploads, job store (SQLite), workflow, worker threads, downloads
  ingest/         Gerber ZIP -> canonical board package (copper.gbr + board.json)
  panel/          packing of boards on the panel
  exposure/       raster, mask, .pm3 writer, printer profiles
  mill/           G-code, tool library (data/tools.toml), mill profiles
  printer/        sends .pm3 files to the USB stick simulator at the printer (optional, network lan)
  keycloak/       the login: Keycloak image and the realm pcbhomefab (ADR-002)
tests/            e2e (golden test against a running stack), golden (hashes), data (two real boards)
scripts/          check_service.sh, check_contracts.py, check_boundaries.py, smoke_test.sh, create_user.sh, make_golden.py
                  (old code, tag pre-services), make_package_fixtures.py
docs/             manual (for users), architecture (ADR-001, ADR-002), migration, deployment, roadmap
docker-compose.yaml
```

## Tools (mill)
- The tool library is data: `services/mill/src/mill/data/tools.toml`, parsed by `tools.py`. The owner has drills 0.6–1.5 mm in
  0.1 mm steps and end mills 1 mm, 2 mm and 3 mm; holes larger than 1.5 mm are milled. Cutting values in the file are
  starting values, to be tuned on the real mill.
- With two or more programs `mill` also writes `all_programs.nc` (`gcode.combine`, since 0.28.0): the programs joined as
  they are (each starts at the tool change position with `M0`), only the `M30` of all but the last left out;
  `programs.json` names it under `combined`. `jobs` stores it as `mill/all_programs.nc` (in `mill_gcode.zip` and the
  archive like the others); the job page lists it apart and the 3D simulation leaves it out.
- A hole size without a drill of its own (tolerance 0.02 mm) that is not larger than the largest drill is refused by `mill`
  (`mill.no_drill`) unless the job carries `drill_map` ({hole diameter: drill diameter}); the editor lists such sizes
  with a select box per size (default: the next larger drill), `jobs` stores the choice in `params.drill_map`.

## Accounts (ADR-002)
- Compose has `keycloak` (image from `services/keycloak/`, realm file imported at the first start, placeholder
  `${PCBHOMEFAB_PUBLIC_URL}` for the redirect addresses) and `keycloak-db` (PostgreSQL). The gateway routes `/auth/*` to Keycloak,
  but `/auth/admin` and `/auth/realms/master` only for the addresses in `KEYCLOAK_ADMIN_NETWORKS` (default: nobody, since 0.26.0).
  `scripts/create_user.sh <username>` runs `kcadm.sh` inside the keycloak container (password from `PCBHOMEFAB_NEW_PASSWORD` or a prompt).
  `PCBHOMEFAB_PUBLIC_URL` is part of the token issuer (`iss`): `jobs` gets `OIDC_ISSUER=<public url>/auth/realms/pcbhomefab` and
  fetches the keys from `http://keycloak:8080/...` (`OIDC_JWKS_URL`). `jobs` refuses to start without both.
- `services/jobs/src/jobs/auth.py` verifies RS256/ES256 tokens (PyJWT), checks `iss`, `exp` and `azp` (`pcbhomefab-web`,
  `pcbhomefab-cli`). Every endpoint except `/healthz` needs the token (`CurrentUser` dependency); a foreign job gives 404.
  Tests use `FakeVerifier` (`token-<name>` is account `<name>`); `tests/e2e` and `scripts/smoke_test.sh` need
  `PCBHOMEFAB_USER` / `PCBHOMEFAB_PASSWORD` of an account (`scripts/create_user.sh`).
- The old SQLite database gets an `owner` column on start (empty for old jobs; those expire). `expires = 0` means never.
- Frontend: `js/auth.js` (code flow with PKCE, tokens in localStorage, renewal with the refresh token), `js/account.js`
  (name and log-out in the header), `/jobs` (list, `jobs.html`), `/auth-callback`. Files are fetched with the token and shown
  or saved as blobs (CSP `img-src 'self' blob:`).

## Job description (PDF)
- `GET /v1/jobs/{id}/report.pdf?lang=de|en` (`services/jobs/src/jobs/report.py`, reportlab) builds the PDF when it is asked for, from the
  files of the job: header data (like the job page), `mask_preview.png`, `mill_preview.svg` (drawn as vector graphics by a small reader
  of the few SVG elements `mill` writes), the programs of `programs.json` (the workflow stores it since 0.23.0) and their run time.
  `mill` estimates the time of a program from its G-code (`gcode.estimate_seconds`: feed rates, rapid moves at 1500 mm/min, `G4`
  waits; not the pause at `M0`, not the exposure). Texts of the PDF are in `report.py` (German and English).

## Positioning marks
- The panel is not always at the same place on the mill and not exactly square. With `marks` (default on, margin of at least
  4.5 mm) the copper layer gets two marks diagonally opposite in the margin (`services/exposure/src/exposure/mask.py`:
  two quarter circles of copper facing each other diagonally inside a free disc; the centre is where their tips touch, so
  it stays put when too much is etched). `jobs` (`marks.py`) places them so that, after turning the panel over (`flip`), one
  is at the lower left and one at the upper right. The origin mark (lower left on the mill) is set as close to the boards as possible (outside the corner of the area of
  all placed boards, `NEAR_BOARDS_MM`; the workflow computes it after panelizing and stores the result in `params.marks`), the
  other one stays in the opposite corner of the panel. `mill` makes the lower left mark X0 Y0 of every program and names the
  other one in the header and in `programs.json`; `jobs` stores the same position as `params.marks.second_mm`.
  With `mark_labels` (default on) `exposure` also writes the G-code coordinates (`X0 Y0`, `X156 Y96`) next to each mark; the
  margin stays copper, so the letters are exposed (etched free), and they are mirrored like the panel is turned (`label_flip`)
  so they read correctly on the finished copper. The font is DejaVu Sans Mono Bold
  (`services/exposure/src/exposure/data/fonts/`, licence included).

## Exposure series (since 0.27.0)
- Page `/exposure-series` (`js/exposure-series.js`, the plan in `js/series.js`), `jobs` `POST /v1/exposure-series` (panel id,
  nothing stored) -> `exposure` `POST /v1/exposure-series` (`series.py`, ZIP with `series.pm3`, `series.json`, preview).
- Strips side by side, exposure k lights the strips 1 to k; times evenly from longest to shortest, whole seconds rounded half
  up with integers (frontend and service must give the same values; both test against `contracts/examples/exposure-series.json`).
- **The Photon M3 ignores the exposure time per layer** (LAYERDEF), also with the header switch "per layer settings" = 1:
  every layer gets the header time (tried by the maintainer on 2026-11-04 with two test files). It shows a different image per
  layer. So an exposure of d seconds is d / unit equal layers, unit = gcd of the exposures; at most 200 layers.
  `pm3.build_pm3_sequence` writes a copy of the image data for every layer (sharing data between layers is untested).
- The pattern is drawn as seen from the copper side and mirrored for the display (like a B.Cu mask); strip 1 is on the left
  seen from the copper side. Strips need 14 mm (`MIN_STRIP_MM`), so at most 10 on 160 mm.

## Sending to the printer (since 0.29.0)
- The maintainer's [USB stick simulator](https://github.com/thomasblankschein/usb-stick-simulator) (Raspberry Pi Zero 2 W as USB
  stick of the Photon M3, `http://usb-stick-photon-m3/`, no login) takes files with `PUT /api/files/{name}` (raw body) and puts
  them on the stick after `applyDelay` (10 s) and only when the printer has not read for `idleSeconds` (60 s); `GET /api/status`.
- Service `printer` (`services/printer/`, the sixth copy of `common.py`): `GET /v1/status`, `PUT /v1/files/{name}`; the address
  comes only from `PCBHOMEFAB_USBSTICK_URL` (no SSRF). It is the only service on the network `lan` (decided with the maintainer
  against a browser upload, which would need CORS in the simulator, and against giving `jobs` network access);
  `check_boundaries.py` enforces that. Errors `printer.not_configured` (503), `printer.unreachable` (502), `printer.refused`.
- `jobs`: `GET /v1/printer`, `POST /v1/jobs/{id}/printer` (name `<boards>-<id6>.pm3`), `POST /v1/exposure-series/printer`; the
  job page and the exposure series show "Send to the printer" only when `configured`.

## Exposure mask
- The mask has no frame around the display (an earlier version drew an exposed border of 1 mm so that Photon Workshop could
  slice the image; removed on 2026-10-27 at the maintainer's request). The `.pm3` file is not opened in Photon Workshop at
  all: the printer reads it directly (USB stick), so Photon Workshop is only a reference for the file format.
