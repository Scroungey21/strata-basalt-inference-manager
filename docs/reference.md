# Reference and release notes

The long-form notes for Local Inference Manager. The short version is in the [README](../README.md).

## v0.0.11 (called 5.8.0 under the old numbering)

- **Live monitor.** Monitor > Live follows the running engine second by second. See the changelog for the list.
- **Honest resource limits.** Presets now set the real RAM and VRAM reserves; the Limits rows say what is in force. A GPU power cap needs administrator rights and is reported as unavailable without them.

## v0.0.11 live monitor: what was measured

One machine: RTX 5060 Ti 16 GB, 32 GB RAM, Windows 11. Same Qwen4 35B-A3B model family on both engines, Balanced preset, 32,768-token context.

- Basalt 0.7.3 (NVFP4): loads on the first request, 42 to 47 s from request to ready. A 3,107-token prompt was read in about 5 s and the answer written at 45 to 50 tok/s (peaks near 70). About 13.5 GB of VRAM in use.
- Strata Q4-Lite 0.1.79: ready 42 s after launch with the tokenizer cache warm; log stages "Loading the model" then "Reading the model's weights". A 120-token answer was written at about 16 tok/s. About 14.7 GB of VRAM in use.
- These are single runs on one machine, not a benchmark. Use Monitor > Performance for repeatable comparisons.
- The speed gap between the engines on this card was not investigated further; the Balanced preset's 15% VRAM reserve affects both.
## Install and launch

1. Extract the complete package to a permanent, writable folder.
2. Install Python 3.10+ for Windows with Tcl/Tk enabled.
3. Run `Strata-Manager.bat`.
4. Add a local model root or import a `.strata` / `.basalt` model pack, then choose **Launch selected model**. Runtime resolution and the supported dependency preparation run automatically.

Keep `StrataManager.py`, `ApiRoutes.py`, `FileDialogs.py`, `RuntimeAdapters.py`, `RuntimeUpdater.py`, `ModelDownloads.py`, `BasaltSetup.py`, `StrataServer.py`, `DiagnosticsReport.py`, `PerformanceLab.py`, `EngineProbe.py`, `LiveMonitor.py`, `ResourceLimits.py`, `ApiRouter.py`, `Strata-Manager.bat` and `ui/` together. The manager does not start if one of them is missing.

Developers: start with `AGENTS.md` and `ARCHITECTURE.md`. Run `python tools/check_discipline.py` before committing.

## v5.7.0

- **New interface.** Seven destinations (Overview, Models, Downloads, Engines, Serve, Connect, Monitor) with tabs inside, a light and a dark theme (system by default, switch at the bottom), tables for lists, and no data refetch flicker. Old links such as `#downloads`, `#gallery`, `#updates`, `#runtimes`, `#inference`, `#router`, `#integrations`, `#performance`, `#diagnostics` still open the right place; tab names are `#models`, `#engines`, `#serve`, `#connect`, `#monitor` plus `data-tab` inside the page.
- **Safer local API.** Every request must come from this PC, carry the session token and address the server by its own name (blocks DNS rebinding). Bad bodies get 400 or 413; internal errors return a short message and are logged in full. The page URL's token is never written to the log.
- **Safer actions.** Open-folder only opens the manager's folders, model folders and download destinations (it used to run any path). Add-engine only accepts `strata-q4-lite` or `basalt` executables. Restoring a backup resolves its path first. Opening the app no longer rewrites your profile.
- **Fewer ways to lose data.** An unreadable `gui-state.json` is kept as `gui-state.corrupt-<time>.json` instead of being overwritten, state writes are flushed to disk, the Claude Code token is never stored in the manager's state, and a broken `settings.json` is reported instead of replaced.
- **Cleaner stop and launch.** Stop ends the engine's whole process tree; a failure after the engine starts stops it again instead of leaving it running; the GPU power limit is restored only when it was really changed.
- Downloads, installs, Basalt setup, the API router, benchmarks and diagnostic reports received their own audited fixes (see CHANGELOG).

## v5.6.0

- **Basalt prepares itself.** When a Basalt release is found, installed or launched, the manager installs Python 3.12 if needed, creates the release's `.venv`, installs `requirements.txt` and downloads the CUDA 13 runtime libraries (`cudart64_13.dll`, `cublas64_13.dll`) from NVIDIA's official `nvidia-cuda-runtime` and `nvidia-cublas` wheels into that `.venv`. The system CUDA Toolkit and the NVIDIA driver are not touched. A second run skips anything already done.
- **No more "cublas64_13.dll was not found" dialog.** Probing an engine whose DLLs are missing now fails quietly and is reported. The Basalt version is read from the release folder name when the executable cannot start yet, so it no longer shows as "Unknown".
- **Downloads page.** One list of model downloads, engine installs and Basalt setup, with progress, speed, time left, pause, resume, cancel and retry.
- **Downloads survive a force exit.** Each Hugging Face job saves its file list, and received bytes stay in `<file>.part`. On the next start the manager resumes from the last byte with an HTTP Range request. Network drops retry with backoff. Files are moved into place only after their size and SHA-256 match.
- **Simpler Updates and Runtime Manager.** One "Install / update everything" action; no asset or file choices. "Up to date" now matches the engine version inside the release asset (Strata release v0.2.29 ships engine 0.1.77), so an installed engine is no longer shown as needing an update. Engines found on this PC are used where they are; new builds go only into the manager's own `managed-runtimes` folder.
- **Interface pass.** Type scale with nothing under 11 px, every colour from a token, status shown as a coloured tick beside a text readout, sentence-case labels, confirmation before deleting partial downloads, and `#page` links (for example `#downloads`).
- Set `LIM_AUTO_PREPARE=0` to turn off automatic Basalt preparation.

## v5.5.4 fixes and additions

- **Engine detection:** Python 3.12+ detection works on PATH-only machines (a syntax error had hidden every PATH interpreter). Each candidate is executed and its version confirmed; the py launcher, PATH and standard install folders are all searched.
- **Basalt setup** searches for Python again at setup time, so installing Python after registration no longer requires re-registering the runtime.
- **Update Centre:** GitHub failures show GitHub-specific messages, including rate-limit reset times. Release metadata is cached for 5 minutes; **Check for updates** forces a refresh. After an install finishes, the card shows the result.
- **Diagnostics:** **Export redacted report** downloads a JSON bundle. Tokens, API keys, bearer values, secret-labelled settings, session values and user-profile paths are removed before the file is written. Pattern-based redaction can't find a bare secret with no label or recognizable prefix, so review the file before sharing it.
- **GUI load fix:** the Hugging Face lightbox markup in v5.5.3 sat after the main script, which stopped the page from booting. It now loads before the script.
- **Archive handling:** zip entries stored without file-type bits are accepted; links and special files are still rejected.

Run the tests from the project folder with `python -m unittest discover -s tests`. The optional `tests/live_release_check.py` downloads the published Windows archives and runs the real installer.

## v5.5.3 fixes

### Launch and runtime discovery

- Default public OpenAI-compatible Strata endpoint is `http://127.0.0.1:8081/v1`.
- Legacy profiles using the former generated default port `8080` migrate to `8081`; other explicit ports are retained.
- Launch and Quick Start are enabled whenever a model profile exists. They no longer depend on a previous Runtime Manager registration state.
- Before launch, the manager resolves the runtime from the profile, re-checks saved physical executable paths, searches PATH and known installation locations, searches its own managed runtime directory, re-probes the selected engine and refreshes the saved registration. If no matching runtime exists, Launch automatically queues the official Windows build through the verified updater, installs it in the manager-owned runtime store, registers it and retries resolution; you do not need to visit Runtime Manager first.
- Strata Q4-Lite does **not** need to advertise `--port` in `--help`. If the selected build has no `--port`, the engine uses its native loopback port (normally `8080`) and the manager exposes the selected public port (`8081` by default) through a local TCP relay. If `--port` is supported, the selected port is passed directly.
- `--serve` and `--model` help parsing is advisory for Q4-Lite. The adapter tries the documented launch contract and checks the live `/v1/models` endpoint instead of permanently blocking Launch because a help parser did not recognise a flag.
- Runtime setup, engine stdout/stderr, launch preflight, readiness checks, updater progress and errors are written to Diagnostics logs. Engine stdout and stderr are also saved as separate timestamped files under the manager log directory.

### Basalt automatic preparation

- The manager recognises a complete Basalt Windows release tree even when Python dependencies have not yet been prepared.
- On first launch, it attempts to provision Python 3.12+ through the official Windows package/install-manager mechanisms, creates an isolated `.venv` beside the Basalt release and installs that release's `requirements.txt`.
- Setup is asynchronous and exposes progress/logs while running. It does not modify a system Python environment.
- CUDA 13 runtime libraries are downloaded automatically into the release's `.venv` (v5.6.0). GPU compatibility is checked. The NVIDIA display driver and any system CUDA Toolkit are never installed or replaced.

### Hugging Face gallery and downloads

- Repository view shows publisher/avatar details, task/library/license/tags, downloads/likes/files/context metadata, supported repository images, model card preview and a full-size image viewer.
- Variant selection and explicit dependency manifests can resolve compatible MTP, PLE, Vision, loop and other companion files across repositories.
- The download queue reports aggregate and per-file progress, bytes, speed, ETA, current file, destination, verification and profile registration status.
- Dependencies are downloaded only when declared by a valid `lm-manager.json` manifest; the manager does not guess companion models from filenames.
- Downloaded files are staged as `.part` files, checked against published size/hash metadata when available, and moved into place only after successful completion. Existing user files are not overwritten.
- Hugging Face images are loaded only from Hugging Face-controlled HTTPS origins. A token is stored using Windows DPAPI when available; otherwise it is session-only.

### Automatic runtime updates

- The Update Centre chooses the appropriate Windows x64/CUDA archive automatically. No manual asset or companion-file selection is required. Launch can invoke the same updater itself when a matching runtime is missing.
- Official archives are checksum-verified before extraction. If the publisher does not supply a verifiable SHA-256, automatic installation is blocked rather than weakening integrity checks.
- New builds are installed side-by-side under `%LOCALAPPDATA%\Strata-Q4-Lite-Launcher\managed-runtimes\<project>\<version>` (the manager's state root). This is the tool-owned runtime store; external Strata/Basalt installations and older versions are never overwritten.
- The manager discovers and re-probes physical runtimes before reporting installed versions, including saved custom paths and manager-managed paths. A registered executable is not marked missing solely because its help output omits an optional flag.
- Successfully installed builds are registered with the manager automatically. Basalt's Python environment preparation starts automatically after its files are registered. Quick Start recovers the first valid saved model profile if an older state file has no valid selected/last-used profile ID.

## Core capabilities

- Strata Q4-Lite and Basalt runtime adapters; multiple versions and custom executable paths can coexist.
- Model-specific context metadata and profile-specific inference settings.
- Global model library scans `.strata`, `.basalt`, GGUF and safetensors. Formats without a compatible launch adapter remain indexed but are not incorrectly labelled launchable.
- Resource presets, process CPU/RAM limits, optional NVIDIA power limits, runtime pause/stop/restart and live server monitoring.
- Local OpenAI-compatible API, optional LAN relay, loopback-only model alias router and integrations for OMP, OpenCode, Continue and Aider. Claude Code requires a separate Anthropic Messages bridge; the manager does not pretend its OpenAI endpoint is Anthropic-compatible.
- Performance Laboratory for repeatable benchmark runs, context/throughput measurements and hardware telemetry. Benchmarks use the connected engine/API and should be compared only with the same model, prompt, runtime and hardware settings.
- Timestamped configuration backups, updater rollback by retaining prior engine versions, manager logs and separate engine stdout/stderr logs.

## Ports and networking

- Default Strata public API: `127.0.0.1:8081` (`/v1`).
- If the Strata executable has no `--port` switch, its native listener is expected at `127.0.0.1:8080` and the manager relays `8081` to it.
- Basalt uses the selected port directly through its generated server config.
- The API router is a separate loopback service (default `8090`). It is not a LAN gateway.
- Optional LAN relay is disabled by default. Enable it only on a trusted private network; it does not add authentication.

## Diagnostics and recovery

- Manager state, profiles, runtime registrations, tokens and backups live under `%LOCALAPPDATA%\Strata-Q4-Lite-Launcher`.
- Open **Diagnostics → Logs** for preflight, runtime discovery, automatic dependency provisioning, update stages and API readiness.
- Open **Runtime Manager** to inspect detected executable paths and re-run discovery.
- For a custom engine in an arbitrary directory that has never been registered, use **Add custom engine** once. The resolved path is then persisted and rechecked on subsequent launches.
- If an engine starts but does not expose `/v1/models` on its documented native port, startup fails with the engine stdout/stderr paths in Diagnostics rather than reporting a false success.

## Important limitations

- This is a Windows-first tool. The package can be syntax- and fixture-tested outside Windows, but GPU power controls, Windows Job Objects, DPAPI and Python installation must be validated on the target PC.
- Automatic Python provisioning requires Windows Package Manager / Python Install Manager access and Internet connectivity. If enterprise policy blocks package installation, install Python 3.12+ manually and retry Basalt setup.
- Basalt requires a Blackwell GPU and a current NVIDIA driver; the driver is the one prerequisite the manager will not install. CUDA 13 runtime libraries are downloaded into Basalt's own `.venv`. Downloading them needs internet access to PyPI.
- Native engine CLI flags vary by build. Q4-Lite launch uses an adapter and live API validation; optional flags are included only when supported.
- Real model inference, actual Hugging Face downloads, live GitHub updates and native coding-client integration tests must be performed on your Windows machine. Local fixture tests do not claim to verify those external systems.
