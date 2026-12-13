# Decisions

One line per decision: what, why, how hard it is to undo.

| Date | Decision | Why | Undo cost |
|---|---|---|---|
| 2026-12-12 | Adopt the code-discipline contract in audit mode: describe what exists, retrofit one owner at a time with tests after each step. | The project had no contract; a mass rewrite of a 4,000-line file without git history risks breaking working behaviour. | Low |
| 2026-12-12 | Flat layout; roles are assigned per file in `architecture-rules.json` instead of by folder. | `Strata-Manager.bat`, the README and users' extracted folders expect the modules beside the launcher. Moving them breaks existing installs. | Medium |
| 2026-12-12 | Single-user desktop exception to the scale-ready rules: state in `gui-state.json`, job threads and `LAST_UI_HEARTBEAT` in memory. | The app binds to 127.0.0.1 for one Windows user; it is never deployed as several copies. | High, would need a new storage design |
| 2026-12-12 | Extracted Hugging Face downloads into `ModelDownloads.py`, replacing two separate workers (package and manual). | Both workers repeated the same transfer code; neither survived a restart. One engine now persists `_spec` and `_parts` and resumes with HTTP Range. | Low |
| 2026-12-12 | Extracted Basalt dependency preparation into `BasaltSetup.py`. | One owner for Python bootstrap, venv, requirements and CUDA; launch, start-up and registration all call the same `is_prepared`. | Low |
| 2026-12-12 | CUDA 13 DLLs come from NVIDIA's PyPI wheels (`nvidia-cuda-runtime`, `nvidia-cublas`, major 13) installed into the release `.venv`. | Gives `cudart64_13.dll` and `cublas64_13.dll` without installing or replacing a system CUDA Toolkit or driver. | Low |
| 2026-12-12 | Dependency preparation starts automatically (registration, start-up, launch); `LIM_AUTO_PREPARE=0` turns it off. | The user asked for no manual setup; tests need a way to avoid real pip installs. | Low |
| 2026-12-12 | Windows `SetErrorMode(FAILCRITICALERRORS \| NOGPFAULTERRORBOX)` in `RuntimeAdapters.py`. | Probing a Basalt exe before its CUDA DLLs exist raised a blocking "cublas64_13.dll was not found" dialog; probes now fail quietly and are reported. | Low |
| 2026-12-12 | "Up to date" accepts the release tag or the version in the asset name. | Strata tags its repo `v0.2.29` but ships engine `0.1.77`; comparing only the tag always showed an update. | Low |
| 2026-12-12 | Pre-existing `/bin/sh` fixture tests skip on Windows. | Windows cannot execute shell scripts; the tests are still run on POSIX. | Low |

## Retrofit backlog (measured by `tools/check_discipline.py`)

`StrataManager.py` (3,800+ lines) still owns several things. Next splits, one per change, tests after each:
1. Hugging Face hub client (`hf_search`, `hf_repo`, `hf_plan`, manifests) → `HuggingFaceHub.py`.
2. Coding-client integrations (OMP, OpenCode, Continue, Aider, Claude bridge) → `ClientIntegrations.py`.
3. Runtime updates (`github_updates`, `start_runtime_update`, worker) → `RuntimeReleases.py`.
4. Engine launch and server monitoring → `EngineProcess.py`.
5. ~~HTTP routes → a route table~~ done in v5.7.0 (`ApiRoutes.py`). Next in the same area: move `Handler` into its own entrance-adjacent file once `StrataManager.py` is under 1,500 lines.
Long functions elsewhere (`ApiRouter.start`, `PerformanceLab._worker`, `RuntimeAdapters.probe_runtime`) are listed by the checker as WARN.

## 2026-12-12, live testing round (real engines, models, GitHub and Hugging Face)

| Date | Decision | Why | Undo cost |
|---|---|---|---|
| 2026-12-12 | Strata is served by Strata's own control component (`serve/server.py`) with a run config the manager writes in its own folder (`StrataServer.py`). | `strata-q4-lite.exe` is a stdin/stdout engine: it prints `READY` and stops when stdin closes. It never served HTTP, so the old `--serve` + 8080 relay could not work. | Medium |
| 2026-12-12 | `strata launch` is not used. | A test run of it registered a custom build, wrote a profile and moved Strata's `data_dir` from `S:\LLM Models` to its own folder. Those files were moved to `_strata-test-quarantine/` and `app-settings.json` restored. | Low |
| 2026-12-12 | Strata's child process gets no `STRATA_API_KEY`, `STRATA_TELEMETRY_KEY`, `STRATA_URL`, and `PYTHONDONTWRITEBYTECODE=1`. | Inherited keys made the server refuse to start (equal telemetry and API keys) or would require the user's key; bytecode writes changed Strata's install. | Low |
| 2026-12-12 | Tokenizers are converted once with Strata's `tools/strata_tokenizer.py` (`extract_hf`, pre `qwen35`) into `strata-tokenizers/`. Non-Qwen models need Strata's own prepared pack. | Same call Strata's setup makes; output matched Strata's own byte for byte except one informational field. | Low |
| 2026-12-12 | MTP goes to the server as `qwen4_mtp` + `qwen4_mtp_mode: auto`, not `--mtp` on the engine. | Forcing `--mtp` made the engine pin RAM it did not have and exit; in auto the server leaves MTP off when this engine build lacks it. | Low |
| 2026-12-12 | No Job Object memory cap for Strata and Basalt; the preset's RAM share becomes `STRATA_RAM_KEEP_GIB` (Basalt keeps `ram-reserve-mib`). CPU cap stays. | Locked/pinned memory counts against the job limit, so the cap broke Strata's RAM tier and PLE table at any context. | Low |
| 2026-12-12 | Readiness waits for `/health` `loaded: true`; HTTP 503 from `/health` means still loading. | Basalt answers `/v1/models` at once and loads for about 40 s behind it; the manager reported ready 56 s early. | Low |
| 2026-12-12 | Stop sends Ctrl+Break to the server's hidden console from a helper process, waits 20 s, then terminates. | Both servers stop cleanly on Ctrl+Break (Strata sends QUIT to its engine and removes its process record); a hard kill left a stale `procs/*.json`. Verified under `pythonw.exe`. | Low |
| 2026-12-12 | Strata install = engine archive + `strata-control-<v>-windows-x86_64.zip` into `<engine folder>/control`. An engine without it is not launch-ready or up to date. | The GitHub engine archive has no server; installs from the updater could never serve. | Low |
| 2026-12-12 | State saves are serialised with a lock, use a unique temp file and retry the rename. | Two threads saving at once failed with WinError 32 and aborted start-up recovery. | Low |
| 2026-12-12 | Manual Hugging Face downloads take size and SHA-256 from the Hub listing and refuse names the repository does not have. | The manual path previously verified nothing on resume. | Low |

## 2026-12-13, v5.7.0 audit round

| Date | Decision | Why | Undo cost |
|---|---|---|---|
| 2026-12-13 | Routes live in `ApiRoutes.py` as a `"METHOD /path" -> function` table; the handler only authenticates, parses and maps errors (ValueError 400, LookupError 404, other 500 with a logged traceback). | The 158-line `do_POST` if-chain hid the auth and error rules and could not be tested alone. | Low |
| 2026-12-13 | Retired seven routes with no consumer in the UI, tests or docs (engine rescan/select, update stage, open-url, GET runtimes/library/integrations test). | Dead surface area; `open-url` also had a bypassable prefix check. | Low |
| 2026-12-13 | The manager object is created in `main()` after the "already running" check, and the server owns the token, route table and Host allow-list. | Importing the module used to start recovery, the router and GPU restore, even for a second launch. | Low |
| 2026-12-13 | Host header must equal `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`; the router also refuses any request with an `Origin` header. | DNS rebinding could reach a loopback server with a browser. | Low |
| 2026-12-13 | CSP keeps `'unsafe-inline'` for script and style. | The UI is one file with inline script and handlers; a nonce needs the UI split. Revisit with the UI split. | Medium |
| 2026-12-13 | WindowsJob is CPU-cap only. | RAM caps broke pinned memory (see 2026-12-12); the class no longer carries dead RAM code. | Low |
| 2026-12-13 | A state file that cannot be parsed is copied to `gui-state.corrupt-<time>.json` and a permission error aborts the load instead of starting empty. | Starting empty and saving would overwrite the user's profiles. | Low |
| 2026-12-13 | The 8080 to 8081 port migration runs once (`portMigrationDone`). | It re-ran on every start and undid a user who chose 8080. | Low |
| 2026-12-13 | The Claude Code token is never kept in `gui-state.json`; a SHA-256 tells the manager's token from the user's. | AGENTS.md: no tokens in state. | Low |
| 2026-12-13 | `.cmd` shims run as `cmd /d /s /c "<line>"` and arguments with `& | < > ^ % " !` are refused. | Model ids come from the engine and reached cmd.exe unescaped. | Low |
| 2026-12-13 | Loopback calls use an opener with no proxy. | A system proxy without a loopback bypass made readiness probes fail forever. | Low |
| 2026-12-13 | OpenCode config keys stay `providers` / `package` / `settings` (the v2 schema). | The older docs use `provider` / `npm` / `options`. Both exist; the manager targets the current one. Revisit if users report OpenCode rejecting the file. | Low |

### v0.0.11 (was 5.8.0): live monitor and resource limits

| Date | Decision | Why | Undo cost |
|---|---|---|---|
| 2026-12-13 | The Monitor reads the engines' own endpoints (`/metrics`, `/slots`, Strata `/api/requests`, Basalt `/api/monitor`). No proxy in front of the engine. | A proxy would sit in the path of every client and could break streaming; the engines already count tokens, queue and prompt progress themselves. | Low |
| 2026-12-13 | Strata's `api_monitor` is switched on only when the LAN relay is off. Basalt's request monitor cannot be switched off, so the Monitor page says that LAN peers can read prompts when sharing is on. | The LAN relay is a raw TCP relay: anything reachable on the engine port is reachable by peers. Prompts must not leak by default. | Low |
| 2026-12-13 | Strata's loading stage comes from its stdout log, not an endpoint. | Its HTTP port opens only after the model is loaded. | Low |
| 2026-12-13 | Resource presets now drive real engine settings: Strata `STRATA_RAM_KEEP_GIB` and `--vram-reserve-mib`, Basalt `ram-reserve-mib` and `vram-reserve-mib`. A reserve the user typed in the profile beats the preset. | `vramReserve` was never used and the Basalt RAM share was ignored, so the presets did not do what their labels said. Balanced now keeps 15% of VRAM free (was an unused 20%), which costs some expert cache and speed in exchange for a usable desktop; Performance keeps the display floor only (Strata 1536 MiB, Basalt 700 MiB). | Low |
| 2026-12-13 | A CPU or GPU share of 95% or more means "no limit": no Job Object cap, no `nvidia-smi -pl`. Below that the engine also runs at below-normal priority. | An 80% hard cap on all cores rarely binds a GPU-bound engine, while priority helps the desktop stay responsive. | Low |
| 2026-12-13 | The GPU power cap is tried only when the manager is elevated; otherwise the Limits row says Windows needs an administrator. | `nvidia-smi -pl` is refused to a normal user ("Insufficient Permissions" on every launch in the real log). The manager is not run as administrator and will not ask for it. | Low |
| 2026-12-13 | RAM and VRAM reserves apply at the next engine start; the Limits rows say "restart". | Neither engine can change them while running. | Low |
### Not done in v5.7.0 (still open)

- `ClientIntegrations.py`, `RuntimeReleases.py`, `HuggingFaceHub.py` and `EngineProcess.py` extractions (`StrataManager.py` is still about 3,900 lines; 40 long-function warnings remain).
- `launch()` still holds the manager lock during the Basalt re-probe and `nvidia-smi` calls, so status polls wait a few seconds during a launch.
- `hf_request` response caps, redirect token handling and token format check; bounded fan-out in `_hf_manifest_tasks`; `hf_set_token` reconciliation.
- `PerformanceLab` polls full `hardware()` every 1.5 s; a GPU-only query would be lighter.
- Real launches, installs and integration applies were not run in this round (no engine downloads). Only the sandboxed backend and mocked UI were exercised.
