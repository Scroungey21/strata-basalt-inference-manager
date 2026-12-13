# Architecture

## 1. Contract

Ports and adapters in a flat folder. `architecture-rules.json` is the machine-readable copy; `python tools/check_discipline.py` enforces it.

| Role | Holds | May import |
|---|---|---|
| entrances | Process start, the HTTP API and the manager that owns gui-state.json (user data folder) | services, adapters |
| services | One owned capability per file | adapters |
| adapters | Probes engine executables, Python and CUDA on this machine; no manager state | nothing |
| screens | The browser UI; talks to the backend only through `/api/*` | nothing |
| tests, tools | unittest suites, the live check, developer scripts | anything (relaxed) |

File rules: one owned thing per file; a header (`FILE`, `WHAT`, `ROLE`, `TALKS TO`) in the first lines; three banners in order (`SETUP`, `FUNCTIONS`, `RUN`); functions about 30 lines, longer ones carry `WHY LONG:` above them; full-word names.

## 2. Folder map

- Root: `Strata-Manager.bat` (double-click launcher), `StrataManager.py`, `ApiRouter.py`, `ApiRoutes.py`, `BasaltSetup.py`, `DiagnosticsReport.py`, `EngineProbe.py`, `FileDialogs.py`, `LiveMonitor.py`, `ModelDownloads.py`, `PerformanceLab.py`, `ResourceLimits.py`, `RuntimeAdapters.py`, `RuntimeUpdater.py`, `StrataServer.py`, `architecture-rules.json`, `README.md`, `CHANGELOG.md`, `DECISIONS.md`, `AGENTS.md`
- `ui/`: `ui/index.html` (the whole UI: tokens, shell, pages, script)
- `tests/`: `tests/test_http_api.py`, `tests/test_api_router.py`, `tests/test_performance_lab.py`, `tests/test_engine_probe.py`, `tests/test_live_monitor.py`, `tests/test_basalt_setup.py`, `tests/test_model_downloads.py`, `tests/test_strata_server.py`, `tests/test_runtime_states.py`, `tests/test_runtime_updater.py`, `tests/test_python_detection.py`, `tests/test_diagnostics.py`, `tests/live_release_check.py`
- `tools/`: `tools/check_discipline.py`, `tools/live_session.py` (sandboxed real backend for manual end-to-end checks)
- User data (not in this folder): `%LOCALAPPDATA%\Strata-Q4-Lite-Launcher\` holds gui-state.json, `manager.log`, `logs\`, `backups\`, `runtime-configs\` and `managed-runtimes\<project>\<version>\`.

## 3. Where do I find...?

| I want to change | Go to |
|---|---|
| An API route | `ApiRoutes.py` → the `*_routes` function for its area (one line per route) |
| Token, Host check, body limit, error codes | `StrataManager.py` → `Handler` (`_trusted_origin`, `_read_body`, `_run_route`) |
| The native folder / file pickers | `FileDialogs.py` → `choose_path` |
| How a model download resumes, retries or verifies | `ModelDownloads.py` → `ModelDownloads._fetch_file`, `_stream`, `_download_one` |
| What Basalt installs before it can start | `BasaltSetup.py` → `CUDA_PACKAGES`, `BasaltSetup._worker` |
| When an engine counts as ready, or its version | `RuntimeAdapters.py` → `probe_runtime` |
| Where CUDA 13 DLLs are searched | `RuntimeAdapters.py` → `find_cuda13_libraries` |
| Which release asset is chosen, "up to date" logic | `StrataManager.py` → `_recommended_runtime_asset`, `github_updates` |
| How an archive is verified and extracted | `RuntimeUpdater.py` → `install_release` |
| The Downloads page rows and actions | `StrataManager.py` → `downloads_overview`, `downloads_action`; `ui/index.html` → `refreshDownloads` |
| Colours, fonts, spacing | `ui/index.html` → `:root` tokens |
| Launch command for an engine | `StrataManager.py` → `build_launch_command`; Strata: `StrataServer.py` → `build_command`, `engine_arguments` |
| How Strata is served (server.py, tokenizer, run config) | `StrataServer.py` |
| Redaction in diagnostic reports | `DiagnosticsReport.py` |
| What the Monitor page shows live (rates, requests, events, hints) | `LiveMonitor.py` → `LiveMonitor._record`, `snapshot`, `build_hints` |
| How Strata's and Basalt's live endpoints are read and normalised | `EngineProbe.py` → `poll`, `poll_strata`, `poll_basalt`, `request_detail` |
| What a resource preset really does (reserves, caps, the status rows) | `ResourceLimits.py` → `derive`, `caps_rows`; applied in `StrataManager.py` → `build_launch_command`, `_apply_gpu_limit` |

## 4. Flows

| Trigger | Path through the code | Reads | Writes |
|---|---|---|---|
| Manager starts | `StrataManager.__init__` → `_startup_recovery` (thread) → `ModelDownloads.recover`, `_auto_prepare_basalt` | gui-state.json (user data folder), `.part` files | job status, `.venv` |
| Hugging Face package download | `POST /api/hf/download-plan` → `hf_start_plan_download` → `hf_plan` → `ModelDownloads.start` → `_worker` → `_download_one` → `_fetch_file` → `_stream` → `_register_completed_download` | Hub API, lm-manager.json (in the model repository) | `<dest>\<file>.part`, then `<dest>\<file>`, a profile |
| Pause / resume / cancel | `POST /api/downloads/action` → `downloads_action` → `ModelDownloads.control` | job | stop request, or a new worker with `resume=True` |
| Force exit mid-download | (process dies) → next start → `ModelDownloads.recover` → `_worker(resume=True)` → Range request from the `.part` size | `_spec`, `_parts` in state | the same `.part` |
| Install / update engines | `POST /api/updates/install-all` → `update_all_runtimes` → `start_runtime_update` → `_runtime_update_worker` → `RuntimeUpdater.install_release` → `add_runtime` | GitHub releases API | `managed-runtimes\<project>\<version>\`, runtime record |
| Basalt dependency setup | `add_runtime` / start-up / launch → `_auto_prepare_basalt` → `BasaltSetup.start` → `_worker`: Python → `.venv` → `pip -r requirements.txt` → CUDA wheels → `pip check` | `requirements.txt` | `<release>\.venv\`, `.lim-requirements.sha256` |
| Watch the engine live | `ui/index.html` Monitor → Live polls `GET /api/monitor/snapshot` (1 s), `/api/monitor/history`, `/api/monitor/request?id=` → `LiveMonitor.snapshot` (sampler thread started in `_serve`: `server_status` → `EngineProbe.poll` → engine `/metrics`, `/slots`, `/api/requests` or `/api/monitor`; Strata start-up stage from the engine stdout log) → `StrataManager.monitor_request` → `EngineProbe.request_detail` | engine endpoints on 127.0.0.1, engine stdout log | nothing on disk (history lives in memory, 15 min) |
| Launch a model | `POST /api/launch` → `launch` → `build_launch_command` → (Basalt) `basalt_is_prepared` → `basalt_launch_environment` → `subprocess.Popen` | profile, runtime | engine logs, `runtime-configs\basalt-<id>.json` |

## 5. How do I add a new...?

- **API route**: add one line to the matching `*_routes` function in `ApiRoutes.py` (key `"GET /api/x"` or `"POST /api/x"`); keep the work in a `StrataManager` method or a service. A route raises `ValueError` for bad input (400) and `LookupError` for an unknown id (404); anything else becomes a logged 500.
- **Service** (a new owned capability): create `<Name>.py` with the header and banners, register it in `architecture-rules.json` under `files`, list it here and in the README's "keep together" line, and pass it callbacks from `StrataManager.__init__` instead of importing the manager.
- **Engine adapter**: add a `kind` branch in `RuntimeAdapters.probe_runtime`, a launch branch in `build_launch_command`, and an asset rule in `_recommended_runtime_asset`.
- **UI destination or tab**: add a `data-page` nav link and a `<section class="destination" data-page=...>`, or a `data-tab` button with its `data-tab-panel` inside a destination; register the hash in `ROUTES` and render it from `setPage(page, tab)`. Old hashes (`#gallery`, `#updates`, `#runtimes`, `#inference`, `#router`, `#integrations`, `#diagnostics`, `#performance`) stay mapped in `ROUTES`. A tab that polls on its own (Monitor > Live) runs its loops through `liveLoop(name, delay, run)` and starts or stops them in `liveSync()`, which `setPage` and `visibilitychange` call, so nothing polls while the tab is hidden.

Run: `Strata-Manager.bat`. Test: `python -m unittest discover -s tests`. Check: `python tools/check_discipline.py` (add `--map` for a one-line-per-file map).

## 6. Scaling notes and known limits

This is a single-user desktop tool bound to `127.0.0.1`. State is one JSON file and in-memory job threads; it is not meant to run as several copies (see `DECISIONS.md`). `StrataManager.py` still owns several things and is over the size cap; its split is the retrofit backlog in `DECISIONS.md`.
