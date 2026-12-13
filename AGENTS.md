# AGENTS.md

Local Inference Manager: a Windows desktop tool (Python standard library backend, one HTML file UI) that installs, prepares and launches the Strata Q4-Lite and Basalt inference engines and downloads models from Hugging Face.

Start with `ARCHITECTURE.md` (map, flows, where to change what) and `DECISIONS.md` (why things are the way they are).

## Commands
- Run: `Strata-Manager.bat`, or `python StrataManager.py --no-browser --port 18777`
- Test: `python -m unittest discover -s tests`
- Check structure: `python tools/check_discipline.py` (0 errors required; `--map` lists every file)
- Tests must not install real packages: set `LIM_AUTO_PREPARE=0` in any test that registers a Basalt runtime.

## Rules
- Standard library only. No new dependency without a `DECISIONS.md` line.
- One owned thing per file. New capability = new service file registered in `architecture-rules.json`, wired through callbacks in `StrataManager.__init__`.
- Every file keeps its header and the three banners; update `TALKS TO` when imports change.
- Engines and their dependencies install only under the manager's data folder or the release's own `.venv`. Never modify an external engine install, the system Python, the system CUDA Toolkit or the NVIDIA driver.
- Downloads write to `<file>.part` and move into place only after the size and SHA-256 match. Never overwrite a user's file.
- Never log or store a token in `gui-state.json`; the Hugging Face token lives in its DPAPI file.
- Update `ARCHITECTURE.md` flows and the README "keep together" list in the same change as a new file or route.

## Do not
- Do not add a second place that downloads from Hugging Face or GitHub; use `ModelDownloads.py` or `RuntimeUpdater.py`.
- Do not trust file paths from the browser; rebuild plans server-side.
- Do not edit `architecture-rules.json` to make the checker pass; fix the code or log the exception.

## Before saying done
Tests pass, the checker reports 0 errors, and the backend was started and the changed route called.
