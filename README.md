# Local Inference Manager

A Windows GUI for installing Strata and Basalt, choosing compatible models, launching local inference servers and monitoring their speed and memory use. It also supports Strata NemoChonk and a managed Magnitude CLI adapter.

[Download the latest Windows ZIP](https://github.com/Scroungey21/strata-basalt-inference-manager/releases/latest) · [What's new in v0.0.30](CHANGELOG.md)

<picture>
  <source media="(prefers-color-scheme: light)" srcset="docs/media/discover-light.png">
  <img src="docs/media/discover-matte.png" alt="Discover shows Mistral 5 Nano packs, compatible inference engines, quantization, download size and estimated VRAM, RAM and SSD placement" width="880">
</picture>

The manager brings engine installation, model downloads and repeatable launch profiles into one window. Choose a context size and resource budget, then use the same OpenAI-compatible API from your editor, coding agent or other client. Supported engines can distribute model weights across GPU memory, system RAM and storage so larger models can be considered on consumer PCs.

## Get a model running

Use Windows 10 or 11, Python 3.10 or newer with Tcl/Tk, and an engine build compatible with your GPU.

1. Extract the [Windows ZIP](https://github.com/Scroungey21/strata-basalt-inference-manager/releases/latest) and double-click `Strata-Manager.bat`.
2. Open **Discover** and choose a model, variant and engine. Review the download size and select a storage folder. The manager can install a matching engine and resume verified Hugging Face transfers.
3. Open **Library**, select the generated launch profile, or import model weights you already have. Press **Launch**.
4. Wait for the ready status and copy the local API address. Open **Monitor** in Advanced mode for loading and speed measurements.

## Choose models and engines

![Selecting Mistral 5 Nano engine packs, comparing downloads and reviewing the required files in the running manager](docs/media/model-discovery.gif)

| Model family | Suggested engines | Example packs |
| --- | --- | --- |
| Qwen4 35B A3B | Strata Q4-Lite, Basalt, Magnitude | Compact + Q4 PLE, NVFP4, Q4_K_M |
| Mistral 5 Nano 95B A7B | Strata NemoChonk, Basalt, Magnitude | Compact, Ultra, MXFP4, IQ3_XXS |
| Qwen3.5 9B | Magnitude | Q4_K_M |
| Gemma 4 E4B | Magnitude | Official QAT Q4_0, Heretic Q6_K |

Discover includes 16 pinned packs with normal, uncensored, abliterated, obliterated or Heretic variants where available. Each listing carries the publisher revision, file sizes and SHA-256 values, minimum engine version, initial context and evidence status.

Install engines from upstream releases or register existing Strata and Basalt installations. Basalt dependencies are prepared inside the runtime's own environment. Magnitude uses a private CLI instance and automatic placement. Existing `.strata`, `.basalt` and supported `.gguf` packs can be imported.

## Save launch settings and control resources

![Changing CPU and RAM resource presets and saving a different context window for an existing Qwen4 Basalt profile](docs/media/launch-profiles.gif)

A profile saves the model, chosen engine, context window, port and resource settings together. Serve shows which limits actually apply. Performance Lab records latency, token throughput, hardware use and an optional long-context task check. Optimization can compare Windows CPU caps and restore the original cap when finished.

## See what the engine is doing

The live monitor reports loading stages, queued requests, prompt processing, generated tokens, and GPU, VRAM, CPU and RAM usage as the engine exposes them.

![Basalt reads a prompt and streams the answer while the live monitor updates speed and VRAM](docs/media/live-monitor.gif)

This earlier real inference recording uses Basalt 0.7.3 and Qwen4 35B-A3B NVFP4 on an RTX 5060 Ti 16 GB. Playback is about 1.8×. The current interface uses matte surfaces and configurable activity animations. [Watch model loading](docs/media/model-loading.gif) · [See the activity indicators](docs/media/activity-motion.png).

## Connect to your tools

Copy the active OpenAI-compatible endpoint, or enable the stable `lim-active` alias to retain a consistent client configuration across model launches. Connect can configure supported clients including OpenCode, Continue and Aider. LAN sharing is optional for engines that support it. Basalt's shared request monitor can expose prompts to peers.

## Compatibility and release status

Strata NemoChonk 0.1.85 installation and tokenizer preparation and Basalt 0.10.0 runtime preparation were checked with their actual releases. The Magnitude 0.3.44 adapter installed and began model discovery, but its local GGUF smoke runs timed out before confirmed model residency. Full live inference and speed checks for the new Mistral packs remain pending. Publisher evidence and local qualification are displayed separately in Discover. The manager passed 182 automated tests, with 3 skipped.

## Files on your PC

Profiles, logs and managed runtimes live under `%LOCALAPPDATA%/Strata-Q4-Lite-Launcher`. Model files and conversation storage use the folders you choose. The ZIP contains the manager and launcher. Engines and weights are downloaded separately. To remove the manager, close it and delete the extracted folder; remove its data folder separately if desired.

## Run from source

```powershell
python app\StrataManager.py --no-browser --port 18777
```

Keep the Python modules, `app/VERSION.txt`, `app/curated-models.json`, and `app/ui/index.html` together in `app/`. The manager uses the Python standard library.

This is an unofficial project independent of the [Strata](https://github.com/Niko1221/Strata), [Basalt](https://github.com/jesdga95/basalt) and [Magnitude](https://magnitude.dev/) authors. The manager code is [GPL-3.0](LICENSE). Engines and model packs retain their upstream licenses.

## Optional chat and coding agent

Chat provides local text conversations and can store them in a folder you choose. **OMP agent** in Advanced mode installs managed [oh-my-pi](https://github.com/can1357/oh-my-pi) on request, connects it to a running model and asks before writes and commands. Hosted sign-in is in development.

[Agent tool approval demo](docs/media/agent-approval.gif) · [Image attachment demo](docs/media/agent-image.gif). These earlier recordings use scripted replies from a local test endpoint.
