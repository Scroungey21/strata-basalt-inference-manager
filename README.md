# Strata & Basalt Inference Manager

Install [Strata Q4-Lite](https://github.com/Niko1221/Strata) and [Basalt](https://github.com/jesdga95/basalt) on Windows, launch a model, and get a local OpenAI-compatible URL you can use from another app. The manager handles engine setup and shows when the model is ready, how fast it responds, and how much GPU memory it uses.

[Download the Windows ZIP](https://github.com/Scroungey21/strata-basalt-inference-manager/releases/latest) · [Changelog](CHANGELOG.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/overview-dark.png">
  <img src="docs/media/overview-light.png" alt="Overview shows a running Basalt model, the copyable local API address, GPU memory use, and saved profiles" width="800">
</picture>

## What the manager handles

- **Engine setup.** Install or update Strata and Basalt from upstream releases with checksum verification, or point the manager at an installation you already have. The manager prepares Basalt's Python dependencies in the runtime's own environment.
- **Models and repeatable launches.** Import local `.strata` and `.basalt` files or browse and resume supported downloads from Hugging Face. A launch profile saves the model, context size, port, and resource settings you use together.
- **Client connection.** Copy the active API address once the model is ready. The Connect page can also configure supported clients such as OpenCode, Continue, and Aider.
- **Resource controls.** Set CPU limits and memory reserves to leave room for the rest of your desktop. Serve shows which settings are active, unavailable, or due to apply on the next launch.

## Get a model running

Use Windows 10 or 11, Python 3.10 or newer with Tcl/Tk, and an engine build that supports your GPU.

1. Extract the [latest Windows ZIP](https://github.com/Scroungey21/strata-basalt-inference-manager/releases/latest) and double-click `Strata-Manager.bat`. Keep the launcher beside the `app` folder.
2. Open **Engines** and install Strata or Basalt, or select an existing installation.
3. In **Models**, import a model folder or download a supported model from Hugging Face. Select its profile and press **Launch**.
4. Watch **Monitor → Live** until the model is ready. Copy the API address from **Overview** or the bottom bar and paste it into your client.

## See what the engine is doing

The Live monitor shows whether the model is still loading, a request is queued, the engine is reading the prompt, or it is writing the answer. The same page shows context use, request history, tokens per second, and GPU, VRAM, CPU, and RAM usage.

![Basalt reports startup stages and loading progress in the Live monitor](docs/media/model-loading.gif)

![Basalt reads a 3,107-token prompt and writes the answer as token rates and memory usage update](docs/media/live-monitor.gif)

The live inference demo uses Basalt 0.7.3 and Qwen4 35B-A3B in NVFP4 on an RTX 5060 Ti 16 GB. Playback is about 1.8×. LAN sharing is optional. On Basalt, peers on a shared endpoint can read request-monitor data, including prompts.

## Files on your PC

Profiles, logs, managed runtimes and Agent sessions live under `%LOCALAPPDATA%\Strata-Q4-Lite-Launcher`. Model files stay in the folders you choose. To remove the app, close the manager and delete its extracted folder. Delete the data folder separately if you also want to remove its saved settings, managed runtimes and Agent sessions.

## Run from source

```powershell
python app\StrataManager.py --no-browser --port 18777
```

Keep the Python modules, `app/VERSION.txt`, and `app/ui/index.html` together in `app/`. The manager uses the Python standard library.

This is an unofficial project independent of the Strata and Basalt authors. The manager code is [GPL-3.0](LICENSE). Engine and OMP downloads use their upstream licenses.

## Optional coding agent

Once a local model is running, **Agent** can install managed [oh-my-pi](https://github.com/can1357/oh-my-pi) and work in a project folder you choose. It reopens saved workspace sessions and asks before writes and commands. Models that advertise image input can accept PNG and JPEG attachments. Hosted sign-in is still in development.

The clips below show the running manager and OMP with scripted replies from a local test endpoint.

[Watch an Agent tool approval](docs/media/agent-approval.gif) · [Watch an image attachment](docs/media/agent-image.gif) · [See the Agent workspace](docs/media/agent-workspace-dark.png)
