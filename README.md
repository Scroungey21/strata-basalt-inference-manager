# Strata & Basalt Inference Manager

A Windows app that installs, runs, and monitors the [Strata Q4-Lite](https://github.com/Niko1221/Strata) and [Basalt](https://github.com/jesdga95/basalt) local inference engines. Use the running model from other apps or chat with it in the built-in coding agent.

[Download the Windows ZIP](https://github.com/Scroungey21/strata-basalt-inference-manager/releases/latest) · [Changelog](CHANGELOG.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/agent-workspace-dark.png">
  <img src="docs/media/agent-workspace-light.png" alt="Agent workspace with a completed image prompt, context meter, and saved conversations" width="800">
</picture>

## Install

Use Windows 10 or 11, Python 3.10 or newer with Tcl/Tk, and an engine build that supports your GPU. The manager itself uses the Python standard library.

1. [Download and extract the release ZIP](https://github.com/Scroungey21/strata-basalt-inference-manager/releases/latest).
2. Double-click `Strata-Manager.bat`. Keep the launcher beside the `app` folder.
3. In **Engines**, install the runtime you want or point the manager to an existing installation.
4. In **Models**, import a folder containing a `.strata` or `.basalt` model. Select a profile and press **Launch**.

## Coding with Agent

With a model running, open **Agent**, select **Install OMP**, and choose a project folder. The manager installs its own copy of [oh-my-pi](https://github.com/can1357/oh-my-pi). OMP asks before writing files or running commands. History reopens conversations from the selected workspace.

![Agent pauses a turn for approval, then writes the requested project note after Approve is clicked](docs/media/agent-approval.gif)

Choose **Add image** or paste a PNG or JPEG when the active model advertises image input. Attach up to four images and 512 KiB total to a message.

![Agent attaches a PNG to a question, sends it, and displays the reply](docs/media/agent-image.gif)

The Agent clips use the running manager and OMP with scripted replies from a local test endpoint. Agent currently uses local models. Hosted sign-in is still in development.

## Watch the engine

**Monitor → Live** shows model loading, request history, context use, prompt and answer speeds, and GPU and system usage. This clip was recorded with Basalt 0.7.3 running Qwen4 35B-A3B in NVFP4 on an RTX 5060 Ti 16 GB, played at about 1.8×.

![Basalt reads a 3,107-token prompt and writes the answer as token rates and memory usage update](docs/media/live-monitor.gif)

**Serve** shows the active endpoint and which resource limits have taken effect. **Connect** configures clients including OpenCode, Continue and Aider. **Models → Hugging Face** finds and downloads supported model files. LAN sharing is optional. On Basalt, peers on a shared endpoint can read request-monitor data, including prompts.

## Files on your PC

Profiles, logs, managed runtimes and Agent sessions live under `%LOCALAPPDATA%\Strata-Q4-Lite-Launcher`. Model files stay in the folders you choose. To remove the app, close the manager and delete its extracted folder. Delete the data folder separately if you also want to remove its saved settings, managed runtimes and Agent sessions.

## Run from source

```powershell
python app\StrataManager.py --no-browser --port 18777
```

The Python modules, `app/VERSION.txt`, and `app/ui/index.html` ship together. `AgentRuntime.py` owns the managed OMP process. `AgentBridge.py` and `AgentProtocol.py` handle RPC, and `AgentJournals.py` reads its session history.

This is an unofficial project independent of the Strata and Basalt authors. The manager code is [GPL-3.0](LICENSE). Engine and OMP downloads use their upstream licenses.
