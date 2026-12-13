# Strata & Basalt Inference Manager

A Windows GUI that installs, launches and watches the [Strata](https://github.com/Niko1221/Strata) Q4-Lite and [Basalt](https://github.com/jesdga95/basalt) inference engines on your own GPU.

This is an unofficial, third-party tool. It is not made by or affiliated with the Strata or Basalt authors; it only runs their published releases.

![Monitor, Live tab: a 3,107-token prompt is read, then the answer is written at about 45 tokens per second, with the input and output text beside the speed chart.](docs/media/live-monitor.gif)

*Recorded from a real Basalt 0.7.3 run (Qwen4 35B-A3B, NVFP4) on an RTX 5060 Ti 16 GB, played at about 1.8x.*

## Install

You need Windows 10 or 11 and Python 3.10 or newer with Tcl/Tk. There is nothing to `pip install` and no Node.js step.

1. Download `Strata-Basalt-Inference-Manager-0.0.11.zip` from the [latest release](https://github.com/Scroungey21/strata-basalt-inference-manager/releases/latest) and extract it to a place that stays put, for example `C:\Tools\Strata-Basalt-Inference-Manager`.
2. Double-click `Strata-Manager.bat`. It starts the manager and opens its page in your browser.
3. Open **Engines**, then choose **Install or update everything**. Or point it at an engine you already have.
4. Open **Models**, add the folder that holds your `.strata` or `.basalt` files, and press **Launch**.

The folder holds `Strata-Manager.bat` (the one file you run) and `app`, where the program lives. Keep them together and do not move anything out of `app`.

## Watch the engine live

**Monitor > Live** follows the running engine once a second. It shows:

- the model loading, with the stage and percent when the engine reports them
- prompt read speed and answer write speed, as numbers and as a chart
- the request in progress: queued, reading the prompt (tokens read of tokens sent), time to first token, tokens written, context used
- the messages the model received, by role, and the answer and reasoning it is writing, as they arrive
- GPU, VRAM, power, temperature, CPU and RAM, for the machine and for the engine process
- a table of finished requests, an event log, and plain hints such as "VRAM is 98% full"

![The model loading in the Live tab: the stage, the percent, the gigabytes read and the VRAM climbing, played at about 5x.](docs/media/model-loading.gif)

The monitor reads the engines' own endpoints (`/metrics`, `/slots`, and each engine's request monitor). It puts nothing between your client and the engine. Request text is kept in the engine's memory only; the manager stores none of it.

Two things to know. Basalt loads the model on the first request, so the first answer after launch waits for the load. Strata's HTTP port opens only after the model is loaded, so its loading stage comes from the engine's log and has no percent.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/live-idle-dark.png">
  <img src="docs/media/live-idle-light.png" alt="The Live tab after a request: finished-request figures, the input messages and the answer, in the light and dark themes." width="760">
</picture>

## Limits that say what is in force

The **Serve** page lists each resource limit with its state next to it.

![The Serve page: resource presets and, below them, the list of limits in force: CPU applied, GPU power unavailable without administrator rights, RAM and VRAM reserves applied.](docs/media/serve-light.png)

| Limit | What it does | When it is not applied |
|---|---|---|
| CPU | A Windows Job Object cap and below-normal priority for the engine | A share of 95% or more means no limit |
| GPU power | `nvidia-smi -pl` on the card | Windows refuses it unless the manager runs as administrator, so it shows "unavailable" |
| RAM reserve | Memory the engine leaves free (`STRATA_RAM_KEEP_GIB`, Basalt `ram-reserve-mib`) | Read at engine start, so a change shows "applies at next start" |
| VRAM reserve | Video memory the engine leaves free (`--vram-reserve-mib`, Basalt `vram-reserve-mib`) | Same; it never goes below the display floor (1,536 MiB for Strata, 700 MiB for Basalt) |

The presets set these. Balanced keeps 15% of VRAM free, Responsive 10%, Performance only the floor. A reserve you type into a profile wins over the preset. Less reserve means more room for model data and usually more speed, so Performance is the fast one.

## Everything else it does

- **Models.** Scans local folders for `.strata`, `.basalt`, GGUF and safetensors files, and downloads from Hugging Face with resume. A download is written to a `.part` file and moved into place only after its size and SHA-256 match. It never overwrites a file of yours.
- **Engines.** Finds engines already on the PC, installs new releases from GitHub into the manager's own folder after a checksum check, and prepares Basalt's Python environment and CUDA 13 libraries without touching the system Python, the system CUDA Toolkit or the NVIDIA driver.
- **Connect.** Adds the running model to OMP, OpenCode, Continue and Aider, backing up each config first. Claude Code needs an Anthropic-compatible bridge and the page says so.
- **Performance, Logs, Diagnostics.** A repeatable benchmark, the manager and engine logs, and a diagnostic report with paths and tokens removed.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/overview-dark.png">
  <img src="docs/media/overview-light.png" alt="The Overview page: the selected model, its endpoint, this machine's CPU, RAM and GPU, saved profiles and detected coding clients." width="760">
</picture>

## What does not work

- Windows only. Job Objects, DPAPI and the GPU power call are Windows features.
- Basalt needs an NVIDIA Blackwell GPU and a current driver. The manager does not install drivers.
- The live monitor was checked on real runs of both engines (Strata 0.1.79 and Basalt 0.7.3, one machine, one 35B model each): loading, prompt reading, answer writing, and the input and output text. Other models, GPUs and engine versions have not been tried. The recorded clips are Basalt.
- Basalt's request monitor cannot be switched off. If you turn on the LAN relay, anyone on that network can read your prompts through it. Strata's monitor is left off while the LAN relay is on.
- Resource caps apply to the engine process. They do not reserve anything from other programs.

## For developers

The backend is the Python standard library only (no packages to install). All of it is in `app/`; the page is one file, `app/ui/index.html`. Each Python file owns one thing: `StrataManager.py` is the app, `EngineProbe.py` and `LiveMonitor.py` feed the Live monitor, `ResourceLimits.py` sets the caps, `ModelDownloads.py` and `RuntimeUpdater.py` are the only places that download.

```powershell
python app\StrataManager.py --no-browser --port 18777
```

Release notes are in [CHANGELOG.md](CHANGELOG.md).

## Version numbers

`<stable super major>.<major>.<minor><bugfix>`, for example 0.0.11 is stable super major 0, major 0, minor update 1, bugfix 1. The super major number goes to 1 when the owner calls the tool stable. Releases before 0.0.11 used 5.x numbers and keep them in the changelog.

## License

GPL-3.0. See [LICENSE](LICENSE).
