# HANDOFF: Local Inference Manager, v5.7.0 audited and redesigned; next is a live launch re-run, then structure, then the integration roadmap

> Update 2026-12-13 (v5.7.0): full audit, security and reliability fixes, route table (`ApiRoutes.py`), new UI, 104 tests, checker 0 errors. The v5.6.1 activeRuntime/launchReady mismatch is fixed. NOT verified in v5.7.0: a real Strata and a real Basalt launch with chat and stop, integration applies, GPU power cap, and the new UI against a real running engine. Run those first (section 9). Open items are listed at the end of DECISIONS.md (2026-12-13).

Written 2026-12-12 by Kiro (agent session in this workspace) to let another conversation, account or teammate continue the work. Machine-readable twin: `handoff.json`. If the two disagree, check the disk and trust the disk.

## 0. Read this first (for the receiving AI or developer)

1. Verify before you trust: run the commands in section 9 and compare the output with section 8.
2. Sections 2 and 3 are settled. Do not re-ask them. Section 11 is open: ask those questions early.
3. Project documents: `AGENTS.md` (rules for agents), `ARCHITECTURE.md` (map, flows, where to change what), `DECISIONS.md` (why things are as they are, plus the retrofit backlog), `CHANGELOG.md`, `README.md`.
4. Skills to read before editing: `H:\Projects\LLM Skills\skills\code-discipline\SKILL.md` and `H:\Projects\LLM Skills\skills\good-design\SKILL.md` (section 5).
5. The user wants fixes applied end to end, verified on the real machine, and reported plainly with what was not verified. They do not want manual steps or long lists of options in the app.

## 1. What the work is

A Windows desktop manager for local LLM inference engines: **Strata Q4-Lite** (`.strata` models) and **Basalt** (`.basalt` packs). It is a Python standard-library backend (`StrataManager.py`) plus a single-file browser UI (`ui/index.html`), started by `Strata-Manager.bat`. It finds, installs and updates engines; prepares their dependencies; downloads models from Hugging Face; launches a model behind an OpenAI-compatible API; and connects coding tools (OMP, OpenCode, Continue, Aider, Claude Code).

Deliverable: a working app in `d:\Downloads\Local-Inference-Manager-v5.5.4` (the folder name is stale; the version is 5.6.0).

## 2. Standing rules (settled; from the user's requests)

- **Automatic everything.** "Automatically handle downloading the needed dependencies for basalt and everything else (cuda toolkit and dlls, requirements, etc...)". No manual selection of files or assets.
- **Updates page:** "automatically identify and download the needed files and link them to the system, not have me manually choose which files are relevant." One action installs or updates everything.
- **Never overwrite other installations:** "auto updated engines must be downloaded on our tool's folder not overwrite other installations." Engines found on the PC are used where they are.
- **Engines that exist on disk must show as available.**
- **Downloads:** a progress and management page; Hugging Face downloads "cached and persistent in case of a force exit".
- **Code style:** the `code-discipline` skill (contract, one owner per file, header + three banners, short functions, checker). Retrofit one owner at a time; no mass rewrite.
- **GUI:** the `good-design` skill. A "pseudo design" skill was requested but does not exist in the skills folder; only `good-design` was applied.
- **Testing:** "fully test and debug through trial and error until the app is perfected", on the real machine.
- Original long roadmap prompt (v5.5+ integration roadmap, safe config management, verification states, profiles, model sync, custom adapters). Treat it as the authoritative product roadmap. Status is in section 10.
- From the system rules: no destructive actions without asking; never store or log tokens; standard library only.

## 3. Style followed

- Reports: short, plain, concrete numbers, an explicit "not verified" list, no filler.
- Decide ordinary engineering questions yourself and log them in `DECISIONS.md`; ask only about destructive or product-direction questions.
- UI: dense dark tool (good-design deck direction **signal**). Tokens in `:root`, nothing under 11 px, a status tick (coloured bar) beside a text readout, sentence-case labels, confirmation before deleting data.

## 4. Environment and tools

| Thing | Where / how |
|---|---|
| OS / shell | Windows, PowerShell (`cmd` for redirects) |
| GPU | NVIDIA GeForce RTX 5060 Ti, 16 GB, compute 12.0 (Blackwell), driver 617.42 |
| RAM | 31.4 GB (about 20 GB free when idle) |
| Python for the app | `C:\ProgramData\miniconda3\python.exe` (3.13) on PATH; also `C:\Python313\python.exe`, `py` launcher |
| Node | `C:\Program Files\nodejs\node.exe` v26 (used only for UI test scripts) |
| Edge (headless UI tests) | `C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe` |
| User's Strata install | `%LOCALAPPDATA%\Strata\` (engine `components\shapes\q4_lite\engine\0.1.77-windows-x86_64-cuda-cuda13\`, server component `components\control\0.1.78\`) |
| User's Basalt | `S:\basalt-v0.7.3-windows-x64\` (its `.venv` was prepared by the manager in testing) |
| User's models | `S:\LLM Models\` (Strata: `Qwen4Unbound\nokeepai\`, Basalt: `Basalt-Qwen4\Qwen4-35B-A3B-abliterated-NVFP4.basalt`) |
| Manager data (real) | `%LOCALAPPDATA%\Strata-Q4-Lite-Launcher\` (`gui-state.json`, `managed-runtimes\`, logs). The real app has not been started on 5.6.0 yet. |
| Environment quirk | `STRATA_API_KEY`, `STRATA_TELEMETRY_KEY`, `STRATA_URL` are set in the user's environment; the manager strips them for its child processes. |

## 5. Skills used and for what

| Skill | Used for | Location |
|---|---|---|
| code-discipline | Contract, headers and banners, `tools/check_discipline.py`, ARCHITECTURE/AGENTS/DECISIONS, retrofit order | `H:\Projects\LLM Skills\skills\code-discipline\SKILL.md` |
| good-design | Direction deal (`signal`), tokens, floor rules, lint (`scripts/lint.py`), screenshots (`scripts/shoot.py`) | `H:\Projects\LLM Skills\skills\good-design\` |
| context-handoff | This document's format | `H:\Projects\LLM Skills\skills\context-handoff\` |

A new account will not have these installed. Read them from `H:\` with the shell; the agent file tools are restricted to the workspace.

## 6. Directory map

```
d:\Downloads\Local-Inference-Manager-v5.5.4\
  Strata-Manager.bat        double-click launcher (prefers pythonw)
  StrataManager.py          entrance: HTTP API + manager state (4,011 lines, over cap; split backlog in DECISIONS.md)
  StrataServer.py           adapter: starts Strata's own serve/server.py with a run config (new this session)
  RuntimeAdapters.py        adapter: probes engines, Python 3.12+, CUDA 13 DLLs; suppresses Windows DLL error dialogs
  BasaltSetup.py            service: Python bootstrap, .venv, requirements, CUDA 13 wheels for Basalt
  ModelDownloads.py         service: resumable, crash-safe Hugging Face downloads
  RuntimeUpdater.py         service: verified GitHub installs (strata, basalt, strata-control)
  ApiRouter.py              service: loopback model-alias router
  PerformanceLab.py         service: benchmarks
  DiagnosticsReport.py      service: redacted diagnostic export
  ui/index.html             the whole UI
  tests/                    unittest suites (42 tests, 3 POSIX-only skips) + live_release_check.py
  tools/check_discipline.py structure checker (0 errors required)
  tools/live_session.py     sandboxed real backend for end-to-end checks
  architecture-rules.json   machine-readable contract
  ARCHITECTURE.md AGENTS.md DECISIONS.md CHANGELOG.md README.md VERSION.txt
  HANDOFF.md handoff.json   this handoff
  _strata-test-quarantine/  files a test run of `strata launch` created in the user's Strata folders (moved here, not deleted)
  _restore-point-before-retrofit.zip  copy of the code before the code-discipline retrofit (no git here)
```

## 7. How to run it

1. App: double-click `Strata-Manager.bat`, or `python StrataManager.py --no-browser --port 18777`, then open the URL printed in `%LOCALAPPDATA%\Strata-Q4-Lite-Launcher\gui-session.json`.
2. Tests: `python -m unittest discover -s tests` (expect `OK (skipped=3)`).
3. Structure: `python tools/check_discipline.py` (expect `0 error(s)`; add `--map` for a file list).
4. UI lint: `python "H:\Projects\LLM Skills\skills\good-design\scripts\lint.py" ui/index.html` (expect `0 fail`; the one WARN is a linter false positive).
5. Sandboxed end-to-end check (never touches real manager data):
   ```python
   import sys; sys.path.insert(0, "tools")
   from live_session import LiveSession
   with LiveSession(port=18790) as live:
       print(live.call("/api/state")[0])
   ```
   Seed it with a copy of the real state through `LiveSession(..., state=json.load(...))`. Use `auto_prepare=True` only when you want real pip installs.
6. Turn off automatic Basalt preparation: set `LIM_AUTO_PREPARE=0`.

## 8. Progress

### Earlier phases
- v5.5.4 (inherited): engine detection, Update Centre, diagnostics export, 22 tests.
- v5.6.0 build: automatic Basalt dependencies, Downloads page, persistent downloads, simpler Updates/Runtime pages, code-discipline retrofit (step 1), UI pass. ✓
- v5.6.0 live testing: real launches, real installs, real downloads, UI audit in Edge, 11 defects fixed (CHANGELOG top entry). ✓

### Current status (verified this session on the real machine)

| Area | Unit tests | Live on this PC | State |
|---|---|---|---|
| Basalt auto-setup (Python, .venv, requirements, CUDA 13 wheels) | ✓ | ✓ `S:\basalt-v0.7.3-windows-x64`; basalt.exe starts | done |
| Basalt launch + chat + stop | n/a | ✓ ready after real load (about 42 s), chat OK | done |
| Strata launch via `serve/server.py` + chat + clean stop | ✓ adapter | ✓ 32k (44 s) and 524k (56–76 s) contexts | done |
| Strata install incl. server component (`strata-control`) | ✓ | ✓ repaired a managed v0.2.29 engine from GitHub | done |
| Up-to-date detection (tag vs engine version) | ✓ | ✓ both "up to date" after migration | done |
| Migration of real v5.5.4 state | n/a | ✓ in sandbox copy; 0 errors | done (real app not yet run) |
| HF download, force kill, resume, SHA-256 | ✓ | ✓ 548 MB file killed at 31%, resumed, hash OK | done |
| Concurrent state saves | ✓ regression test | ✓ (was WinError 32) | done |
| UI: 11 pages × 4 widths, script errors, overflow, text size | n/a | ✓ 50 checks, 0 issues | done |
| Final combined re-run of both launches after the last fixes | n/a | *not verified*: the host cut the run off | open |
| Integrations (OMP, OpenCode, Continue, Aider, Claude) with the new Strata server | old tests only | *not verified* | open |
| API Router, LAN relay, Performance Lab, GPU power cap with the new Strata server | none | *not verified* | open |
| Fresh machine (no Python; winget Python bootstrap; CUDA 12 driver path) | partial | *not verified*: this PC already has Python 3.12+ | open |

### Known wrong or worth watching
- (Fixed in 5.7.0) `app_state()` now reads `launchReady` from `runtime_summaries()`.
- This Strata engine build (0.1.77) has no MTP and no picture reading. They stay off and the server says so; no manager change is needed.
- Tokenizer preparation is automatic for Qwen-family `.strata` models only; others must be started once in the Strata app.
- The checker lists 49 WARN (long functions), mostly pre-existing code in `StrataManager.py`, `ApiRouter.py`, `PerformanceLab.py` and `RuntimeAdapters.py`.

## 9. Running jobs and how to check state

Nothing was running at writing time: no `basalt`/`strata-q4-lite` processes, and no sandbox backends.

```powershell
cd d:\Downloads\Local-Inference-Manager-v5.5.4
python -m unittest discover -s tests            # OK (skipped=3), 104 tests
python tools/check_discipline.py                # 0 error(s)
Get-Process basalt,strata-q4-lite -ErrorAction SilentlyContinue
Get-Content "$env:LOCALAPPDATA\Strata\app-settings.json"   # data_dir must be S:\LLM Models
Test-Path _strata-test-quarantine; Test-Path _restore-point-before-retrofit.zip
Select-String -Path StrataManager.py -Pattern '^APP_VERSION'   # 5.7.0
```

## 10. Next steps and roadmap

### What the user needs to do (owner tasks)
1. **Start the real app once** (`Strata-Manager.bat`) and check: both engines show **Ready**, Updates shows **Up to date** or offers one install, and the Downloads page is empty or shows Basalt setup finishing. Expected: the managed Strata v0.2.29 copy is not ready until **Install / update everything** adds its server component (about 60 MB).
2. **Launch each profile** from the app and send a chat message. The Strata profile at 524k context needs about 20 GB of free RAM.
3. **Open the Strata app** and confirm it still lists your models (a test briefly changed its data folder; it was restored). Then delete `_strata-test-quarantine\`.
4. When satisfied, delete `_restore-point-before-retrofit.zip` and optionally rename the folder to `Local-Inference-Manager-v5.6.0`.
5. Answer the questions in section 11.

### Developer roadmap (in order; each milestone ends with tests + checker + a live check through `tools/live_session.py`)

**v5.6.1: stabilise (first; small)**
1. Fix the `activeRuntime.launchReady` mismatch (section 8). Runnable now: `StrataManager.app_state`.
2. Re-run both real launches back to back with the final code (as a background process with short polls; see trap 1).
3. Run integrations against the new Strata endpoint: Test on OMP, OpenCode, Continue and Aider; confirm the model ID the server reports (`/v1/models`) is what gets registered.
4. Smoke-test API Router, Performance Lab and LAN relay with Strata running.
5. Add a unit test for the Strata RAM-keep calculation, and one for `_engine_failure_summary`.

**v5.7: finish the structure retrofit (code-discipline backlog in `DECISIONS.md`)**
One owner per change, tests after each: `HuggingFaceHub.py` → `ClientIntegrations.py` → `RuntimeReleases.py` → `EngineProcess.py` → route table replacing the 158-line `do_POST`. Target: `StrataManager.py` under 1,500 lines and WARN count halved.

**v5.8: integration roadmap, core (from the user's original roadmap prompt)**

| Item | Exists today | Still needed |
|---|---|---|
| Application discovery (OMP, OpenCode, Claude Code CLI/TUI, Continue, Aider) | `detect_integrations` (paths; partial versions) | Version detection per app, config-schema version checks, one adapter file per app |
| Strata provider registration | `apply_omp` (strata-unbound), `apply_opencode`, `apply_continue`, `apply_aider` | Map context limit, tool calling and streaming from `/v1/models` and `/health`; register Basalt models too |
| Claude Code | Bridge settings only (`apply_claude_bridge`) | **Strata's server and Basalt both expose Anthropic `/v1/messages`.** Point Claude Code at it directly, after verifying with a real Claude Code session. |
| Safe config management | Backups, `_transactional_write`, restore with pre-restore copy, refusal to overwrite user-owned names | Drift detection, duplicate detection across files, removal of manager-owned entries only, backup history per app |
| Verification states | `test_client_connection` (API + chat) | Separate detected / configured / connected / verified states; streaming test; tool-calling test; "last verified" time |
| Integration UI | Integrations page with Test / Add buttons | States above, bulk "connect all", remove, restore per app, last verified |

**v5.9: integration roadmap, extended**
- Integration profiles: several client configurations; save, switch, import, export.
- Model sync: when the active model changes, update registered clients; handle rename, replace and remove safely.
- Runtime monitoring: detect a dead endpoint or engine and show an actionable message, with no extra background polling beyond the existing 2.2 s UI poll.

**v6.0: extensibility**
- Custom client adapters as separate files with a documented interface (detect, read config, plan change, apply, verify, remove) and validation, added without editing the core manager (`ARCHITECTURE.md` "How do I add" recipe).
- Diagnostics: include integration states and failures in the redacted report.

## 11. Open questions for the user

1. **Claude Code direct connection:** both engines now expose an Anthropic-compatible endpoint. Should v5.8 connect Claude Code directly (replacing the "bridge required" message) once it is verified with a real session?
2. **Which Strata engine to prefer:** the Strata app's own install, or the manager's managed copy? Today the profile's pinned engine is used, falling back to any engine that has a server component.
3. **RAM cap:** the hard memory cap is now off for both engines, because it broke their pinned RAM tiers; the preset sets the engine's own budget instead. Is a soft cap acceptable as the permanent behaviour?
4. **Non-Qwen Strata models:** should the manager learn other tokenizer families, or keep requiring one first start in the Strata app?
5. **Roadmap order:** stabilise → retrofit → integrations (as above), or integrations before the retrofit?

## 12. Changes made to tools, skills or shared code this session

- New files: `StrataServer.py`, `BasaltSetup.py`, `ModelDownloads.py`, `tools/check_discipline.py`, `tools/live_session.py`, `tests/test_model_downloads.py`, `tests/test_strata_server.py`, `architecture-rules.json`, `ARCHITECTURE.md`, `AGENTS.md`, `DECISIONS.md`, `HANDOFF.md`, `handoff.json`.
- No skills were modified. `good-design` wrote its log to `.design/log.json`, with screenshots in `.design/shots/` (inside the project).
- Outside the project: `S:\basalt-v0.7.3-windows-x64\.venv` received `nvidia-cuda-runtime`, `nvidia-cublas`, `nvidia-cuda-nvrtc` (CUDA 13) and a `.lim-requirements.sha256` marker. `%LOCALAPPDATA%\Strata\app-settings.json` was restored to its original content after the `strata launch` test.

## 13. Where the full history is

- This conversation in the Kiro chat (not exported).
- `CHANGELOG.md` (top two entries) and `DECISIONS.md` (all 2026-12-12 rows) record every change and its reason.
- Sandbox logs of the live runs: `%TEMP%\lm-live-*`, `%TEMP%\lm-hf-*`, `%TEMP%\lm-repair-*` (each holds `Strata-Q4-Lite-Launcher\manager.log` and engine logs). Safe to delete.

## 14. Traps and lessons

1. **The host cuts off commands longer than about a minute** (the output shows `^C`). Start long runs with the background-process tool, have them write to a file, and poll with short commands.
2. **PowerShell sometimes swallows a Python script's stdout.** Run `cmd /c "python x.py > out.txt 2>&1"` and read the file. Never inline multi-line Python inside a PowerShell string; write a script file.
3. **Never run `strata launch`.** It registers a custom build, writes profiles and changes Strata's `data_dir`. Use `StrataServer.py`'s path (`serve/server.py` with our own run config).
4. `strata-q4-lite.exe` is a stdin/stdout engine, not a server: it prints `READY <ctx>` and exits when stdin closes. The HTTP API is the control component's `serve/server.py`.
5. Inherited `STRATA_API_KEY`/`STRATA_TELEMETRY_KEY` make Strata's server exit ("telemetry_read_key must differ…"). Strip them for the child.
6. A Windows Job Object memory cap breaks pinned memory (Strata RAM tier, PLE table). Do not re-add it for these engines.
7. Basalt answers `/v1/models` immediately and `/health` 503 at first. Ready means `/health` reports `loaded: true`.
8. Tests that register Basalt must set `LIM_AUTO_PREPARE=0`, or they pip-install real packages.
9. `os.replace` on `gui-state.json` fails with WinError 32 when two threads save at once. Saves go through `_state_save_lock`; keep them there.
10. The agent's file tools can only write inside the workspace; read `H:\` skills through the shell.
11. There is no git repository. Before a risky refactor, zip the source files first (as `_restore-point-before-retrofit.zip` was made).


## v0.0.11 update (2026-12-13, was 5.8.0; new numbering is super.major.minor+bugfix)

- Added Monitor > Live (`EngineProbe.py`, `LiveMonitor.py`, routes `/api/monitor/*`) and `ResourceLimits.py` (presets now drive real RAM/VRAM reserves; honest limit rows). Both engines were checked on real runs; Basalt loads on first request, Strata's port opens only after load.
- Still true: never run `strata launch`; no Job Object memory cap; do not force `--mtp`; Basalt ready = `/health` `loaded: true`; engines install only under `managed-runtimes`; state saves use `_state_save_lock`.
- Open: GPU power cap needs an elevated manager; the Strata/Basalt speed gap on a 16 GB card is not explained; `StrataManager.py` is still over the size cap.
