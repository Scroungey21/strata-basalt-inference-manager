# Changelog

## v0.0.30, model discovery and engine management

- Introduced a muted matte-glass interface with configurable grain and activity motion, Simple and Advanced navigation, and accessible reduced-motion behavior.
- Added a pinned, checksummed catalog of 16 suggested packs across Qwen4, Mistral 5 Nano, Qwen3.5 and Gemma 4. Available variants, engine selection, initial context and local test evidence accompany each pack.
- Added separate Strata NemoChonk support, Basalt 0.10 runtime preparation, and a manager-owned Magnitude CLI adapter for supported GGUF models. Magnitude readiness awaits actual model residency.
- Added persistent local text conversations and a managed stable API alias, `lim-active`.
- Added storage calibration, CPU budget comparisons, local profile qualification and a synthetic long-context task check with exact-answer scoring. Full-scale model throughput depends on available hardware and requires a completed live benchmark.

## v0.0.20, local coding agent

- The Agent page installs managed OMP 19.6.0 on request and connects it to the model running in Serve. It streams chat and tool output and asks for approval before writes and commands.
- Agent can reopen conversations from the current workspace, navigate the session tree, mention files, and show recorded plans and changes. Use the composer to steer, queue or stop a turn.
- Models that advertise image input accept pasted or selected PNG and JPEG images in Agent, up to four images and 512 KiB total per message.
- Models attaches companion files only to saved Strata profiles. Overview distinguishes configured addresses from active endpoints. Browser Back and Forward restore the page and tab, and status polling announces changes only when they occur.

## v0.0.11, live monitor and honest resource limits

Versions now read `<stable super major>.<major>.<minor><bugfix>`: 0.0.11 is minor update 1, bugfix 1. This release was called 5.8.0 under the old scheme; every earlier entry below keeps its old number.

**Monitor**
- New Live tab on the Monitor page: model loading stage and percent, prompt read (prefill) and answer write (decode) speed with a chart, the active request's progress (queue, prompt read N of M, time to first token, tokens written), what the model received (messages by role), what it is writing (answer and reasoning, streamed), GPU / CPU / RAM / process figures, context use, a request history table, an event log and short factual hints.
- New `EngineProbe.py` (reads Strata's and Basalt's live endpoints into one shape), `LiveMonitor.py` (1 s sampler, 15 minutes of history, events, totals; slows to 5 s when no page is watching) and routes `GET /api/monitor/snapshot`, `/api/monitor/history`, `/api/monitor/request`.

**Resource limits**
- `ResourceLimits.py`: presets now set the real engine reserves (RAM and VRAM) and the CPU and GPU shares, and the Limits rows report what is in force: applied, inactive, unavailable (GPU power cap needs administrator rights) or applies at next start.
- 95% or more means no limit. Below that the engine also runs at below-normal priority. The power cap is no longer attempted when it would be refused.

**Folder layout**
- The program now lives in `app/` (all Python files, `ui/` and `VERSION.txt`). The project root holds only `Strata-Manager.bat`, the README, the license, the changelog and `docs/`, so the file to run is obvious. If you extract a new release over an old install, delete the old loose `.py` files and `ui` folder first.

**What was measured** (one machine: RTX 5060 Ti 16 GB, 32 GB RAM, Windows 11; a Qwen4 35B-A3B model on each engine, Balanced preset, 32,768-token context; single runs, not a benchmark)
- Basalt 0.7.3 (NVFP4) loads on the first request, 42 to 47 s from request to ready. A 3,107-token prompt was read in about 5 s and the answer written at 45 to 50 tok/s (peaks near 70). About 13.5 GB of VRAM in use.
- Strata Q4-Lite 0.1.79 was ready 42 s after launch (tokenizer cache warm). A 120-token answer was written at about 16 tok/s. About 14.7 GB of VRAM in use.

## v5.7.0, audit, hardening and new interface

**Interface**
- `ui/index.html` rewritten (about 4,200 lines, one file, no dependencies): 7 destinations with tabs, paperlab direction (tables, mono numbers, 4-6 px radius, 120 ms transform/opacity motion), light and dark themes, in-page confirm dialog, accessible tabs and dialogs, offline and expired-link screens. The page no longer saves the profile when it renders the launch preview, and polling no longer redraws everything every 2.2 s.

**Backend structure**
- New `ApiRoutes.py` (route table, one line per route) and `FileDialogs.py` (native pickers, one at a time). `Handler` only authenticates, parses and maps errors. Retired routes with no consumer: `/api/engine/rescan`, `/api/engine/select`, `/api/updates/stage`, `/api/app/open-url`, GET `/api/runtimes`, GET `/api/library`, GET `/api/integrations/test`.
- The manager is built in `main()` after the "already running" check, so a second launch no longer runs recovery or touches GPU limits. `launch` is split into helpers. Dead port-proxy code and `launch_args` removed.

**Security**
- Token compared in constant time; Host header must be this server's own; `Referrer-Policy: no-referrer`; request timeout 60 s; body limit 2 MB; token redacted from the log; `allow_reuse_address` off (Windows port sharing).
- `open-folder` refuses files and unknown folders; `runtimes/add` requires an engine-named executable; `restore_backup` resolves paths; `cmd.exe` metacharacters are refused for `.cmd` client shims.
- Claude Code bridge: token stored only in Claude's own settings (the manager keeps a SHA-256), empty model refused, unparsable `settings.json` reported. Continue's legacy `config.json` is no longer patched as YAML.

**Reliability**
- State: corrupt file quarantined, retries on a locked file, fsync before rename, port migration runs once, version backup on any version change, no more legacy side files.
- Process: monitor bound to its own launch (a relaunch is not torn down by the old monitor); Stop kills the process tree; orphan engine after a failed setup is stopped; GPU restore record only after a real change; `hardware(force=True)` before reading the original limit.
- Windows Job Object is CPU-cap only (documented RAM-cap removal).
- Logs: `manager.log` rotates at 5 MB, live log reads only the last 256 KiB, backup listing stats each file once.
- Loopback requests bypass system proxies. Integration writes are serialised with unique temp names; `.cmd` shims run with `/s` quoting and are killed as a tree on timeout.
- Router: a route can no longer point at the router itself; failed route tests keep their real error.
- `launch-preview` has no side effects (it used to start pip installs and write configs).

**Helper modules** (audited fixes with new tests): ModelDownloads (token dropped on cross-host redirects, atomic never-overwrite claim, Content-Range check, retry of read errors, stoppable hashing), RuntimeUpdater (reserved Windows names, stale staging cleanup, redirect allow-list before connecting, true runtime root), BasaltSetup (no stuck running flag, timeouts, process-tree kill), StrataServer (tolerant `active.json`, atomic tokenizer cache, unique per-profile file names), RuntimeAdapters (`stdin=DEVNULL`, one run helper), ApiRouter (SSE streaming with `read1`, Host/Origin/Content-Type checks, 411/413, path allow-list), PerformanceLab (cancel works on a stalled stream, history save failure does not fail a run), DiagnosticsReport (stronger redaction).

Tests: 104 (was 42). New: `tests/test_http_api.py` (real handler), `test_api_router.py`, `test_performance_lab.py`, `test_basalt_setup.py`.
## v5.6.0, live testing fixes (real Strata, Basalt, GitHub and Hugging Face on an RTX 5060 Ti)

- **Strata now actually serves.** The manager starts Strata's own server component (`serve/server.py`) with a run config in its own folder; previously it ran the stdin engine directly, which exits right after `READY`. New `StrataServer.py`. Verified: your 21 GB Qwen4-35B-A3B Unbound profile at 32k and at 524k context loads in 44–76 s, answers chat, and stops cleanly; nothing in Strata's folders changes.
- **Strata install includes its server.** "Install / update everything" also installs `strata-control-<v>-windows-x86_64.zip` (checksum-verified) into the engine's folder, and repairs a managed engine that lacks it. Verified against the live v0.2.29 release.
- **RAM cap removed for Strata and Basalt.** The Job Object memory limit broke Strata's pinned RAM tier; the preset now sets Strata's own RAM budget. CPU caps remain.
- **Ready means loaded.** Basalt was reported ready about 40 s before its model finished loading; the manager now shows `Loading model N%` until `/health` says loaded.
- **Clean stop** with Ctrl+Break before any forced terminate; works when the manager runs under `pythonw.exe`.
- **Failures explain themselves.** When an engine exits before it is ready, the status shows its own error lines (and a RAM hint for pinning failures) at once.
- **Crash-safe state saves.** Concurrent saves no longer fail with WinError 32 or skip start-up recovery steps.
- **UI:** fixed broken markup on the Integrations page that hid Integrations, Performance and Diagnostics content and leaked a panel onto every page; remaining 10 px text moved to the type scale.
- Manual Hugging Face downloads are now verified by size and SHA-256 from the Hub listing.
- Tests: 42 (was 31): Strata adapter, server-component install, concurrent state saves.

Verified live on this PC: Basalt automatic setup on `S:\basalt-v0.7.3-windows-x64` (CUDA 13.5 runtime and cuBLAS wheels into its `.venv`; `basalt.exe` starts); Basalt and Strata model launches with chat; migration of your real v5.5.4 state; a 548 MB Hugging Face download killed at 31% and resumed with hash verification; every page at 1440/1024/820/390 px in Edge with no script errors or overflow.

## v5.6.0 — automatic dependencies, persistent downloads, Downloads page

- Basalt dependency preparation is automatic: Python 3.12, `.venv`, `requirements.txt`, and the CUDA 13 runtime DLLs from NVIDIA's `nvidia-cuda-runtime` / `nvidia-cublas` wheels (major 13), all inside the release folder. Starts on registration, at manager start and before launch. `LIM_AUTO_PREPARE=0` disables it.
- CUDA 13 lookup searches the release `.venv` first, and the engine probe runs with those DLLs on PATH.
- Windows critical-error dialogs are suppressed for engine probes; a missing DLL is reported instead of a blocking "System Error" box.
- Basalt version falls back to the official release folder name when the executable cannot start.
- New `ModelDownloads.py` replaces both Hugging Face workers. Jobs persist their file list and `.part` files, resume after a crash or force exit via HTTP Range, retry network failures with backoff, and support pause, resume, cancel and remove.
- New `BasaltSetup.py` owns Python bootstrap, venv, requirements and CUDA preparation; launch, start-up and registration share one readiness check.
- New Downloads page (`/api/downloads`, `/api/downloads/action`) and "Install / update everything" (`/api/updates/install-all`).
- "Up to date" compares the installed engine with both the release tag and the version in the asset name.
- Updates and Runtime Manager simplified: one automatic action; manual registration moved behind "Add an engine from another folder".
- UI: type-scale tokens (minimum 11 px), all colours through tokens, tick status marks, sentence-case labels, no width animation, confirmation before deleting partial data, `#page` deep links.
- Code structure: `ARCHITECTURE.md`, `AGENTS.md`, `DECISIONS.md`, `architecture-rules.json` and `tools/check_discipline.py`; every module has a header and SETUP / FUNCTIONS / RUN banners. `StrataManager.py` reduced from 4,048 to about 3,850 lines; the remaining split is listed in `DECISIONS.md`.
- Tests: 31 (was 22), including resumable-download tests against a local range-capable server. The `/bin/sh` fixture tests are skipped on Windows.

Not verified here: a real Basalt setup on a Blackwell GPU (pip install of the CUDA wheels and `basalt serve` starting), a real multi-gigabyte Hugging Face download interrupted by a force exit, and the screenshots were captured but not visually inspected.

## v5.5.4 — reliability fixes from review

- Fixed Python 3.12+ detection: a missing parenthesis in the PATH fallback hid every PATH interpreter. Candidates are now executed and version-checked (py launcher 3.13/3.12/3, PATH, standard install folders).
- Basalt dependency setup re-detects Python when the runtime was registered before Python was installed.
- Fixed GUI boot: the Hugging Face lightbox markup added in 5.5.3 sat after the main script, so the script aborted on load and no state was fetched.
- GitHub update checks report GitHub-specific failures (rate limits with reset time, not-found, unreachable) instead of Hugging Face wording; release metadata is cached for 5 minutes; Check forces a refresh.
- Update Centre install waits for the job and refreshes the card to Up to date or the real error. Duplicate progress log lines removed.
- Zip extraction no longer rejects entries stored without file-type bits; links and special files are still rejected.
- Closed a subprocess pipe leaked by the Basalt setup worker.
- Added DiagnosticsReport.py and an Export redacted report action in Diagnostics. Redacts tokens, API keys, bearer values, secret-labelled settings, session values and user-profile paths.
- Added tests/ (22 unit and integration tests) and tests/live_release_check.py (optional, downloads the published archives).

Verified: the suite passes on v5.5.4 and six of its tests fail on v5.5.3. The Update Centre was driven in Chromium against the live backend: one action per engine, a real 81 MB Basalt download with checksum verification, card refresh, and no page errors. The diagnostic export was downloaded and checked for leaked secrets and paths.

Not verified here: Windows runtime, real engine execution, GPU and CUDA behaviour, and dependency setup completing on Windows (the sandbox is Linux, where the venv layout differs).
Known limits: a bare secret with no label or recognizable prefix in free text is not detected by redaction. Integration roadmap items (automatic Claude Code and OpenCode discovery, integration profiles, drift detection, model sync, adapter interface) are not implemented in this build.

## v5.5.3 — launch and runtime reliability

- Set the default Strata public API port to `8081`; migrate legacy generated `8080` profile defaults while preserving explicit non-default ports.
- Removed the launch-button gate that required a runtime to be pre-marked as ready. Launch and Quick Start now trigger profile-specific runtime resolution and re-probing. If no matching runtime is found, Launch automatically stages the verified official Windows build in the manager-owned store, registers it and retries resolution.
- Made Q4-Lite help parsing advisory: `--port` is optional, `--serve`/`--model` are attempted by the adapter, and live API readiness is the final check.
- Added the native-port-to-public-port loopback relay when the Q4-Lite build has no `--port` option.
- Re-check registered runtime paths and discover saved custom, conventional, PATH and manager-managed executables before showing them as missing.
- Treat a complete Basalt release tree as installed even before Python dependencies exist; first launch bootstraps Python 3.12+ where possible, creates an isolated `.venv`, installs release requirements, and logs setup progress.
- Added automatic discovery of CUDA 13 runtime DLLs from the Basalt environment without altering system CUDA paths.
- Expanded manager, engine, setup, launch, server-readiness, Hugging Face download and updater logging.
- Enhanced the Hugging Face model viewer with repository raster images, publisher information, metadata and image lightbox support; retained aggregate/per-file progress display.
- Simplified the Update Centre to automatically choose the appropriate Windows asset and expose a single install action per engine; installed engines are re-probed before status is displayed.
- Confirmed updater installs remain inside the manager-owned `managed-runtimes` folder, side-by-side by project/version. External installations are not overwritten.

## Carried forward

- Multi-runtime Strata Q4-Lite/Basalt architecture and global model library.
- Hugging Face repository search, weight variants, explicit `lm-manager.json` dependency manifests, resumable downloads and package registration.
- Verified automatic GitHub release asset staging and side-by-side updater.
- OpenAI-compatible API router, coding-client integrations and transactional backups.
- Performance Laboratory and hardware telemetry.
