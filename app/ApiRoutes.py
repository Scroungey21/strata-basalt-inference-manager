# FILE: ApiRoutes.py
# WHAT: The table of every /api/* route: which manager method each one calls and how its arguments are read.
# ROLE: services
# TALKS TO: AgentProtocol.py (the manager and dialog adapter are injected)
# EDIT HERE: the *_routes functions; one line per route
"""Route table for the local HTTP API.

Each entry maps "METHOD /path" to a function taking one dict: the parsed query for GET,
the JSON body for POST. The function returns the JSON payload, or a (text, content type)
pair for non-JSON replies. Keys ending in "/" are prefixes; the rest of the path arrives
as args["tail"]. Authentication, the Host check, body limits and error mapping stay in
the HTTP handler, so a route here never touches the socket.

Errors: a route raises ValueError for a bad request (HTTP 400) and LookupError for an
unknown id (HTTP 404).
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

from typing import Any, Callable

from AgentProtocol import strip_image_bytes

Route = Callable[[dict[str, Any]], Any]
DIALOG_EXTENSIONS = [".strata", ".basalt", ".gguf", ".exe"]


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def _bounded(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _text(data: dict[str, Any], key: str, default: str = "") -> str:
    value = data.get(key)
    return default if value is None else str(value)


def _setup_status(m: Any, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return m.runtime_setup_status(args.get("tail", ""))
    except ValueError as exc:
        raise LookupError(str(exc)) from exc


def _add_runtime(m: Any, data: dict[str, Any]) -> dict[str, Any]:
    runtime = m.add_runtime(_text(data, "path"), _text(data, "kind", "strata-q4-lite"))
    if data.get("select", True):
        m.select_runtime(runtime["id"])
    return {"runtime": runtime, "state": m.app_state()}


def _save_profile(m: Any, data: dict[str, Any]) -> dict[str, Any]:
    profile = m.save_profile(data.get("profile") or {})
    return {"profile": profile, "state": m.app_state()}


def _select_runtime(m: Any, data: dict[str, Any]) -> dict[str, Any]:
    runtime = m.select_runtime(_text(data, "id"))
    return {"runtime": runtime, "state": m.app_state()}


def _add_route(m: Any, data: dict[str, Any]) -> dict[str, Any]:
    if data.get("activeProfile"):
        route = m.router_add_active_model(_text(data, "alias"))
    else:
        route = m.router_add_route(_text(data, "alias"), _text(data, "name"), _text(data, "baseUrl"), _text(data, "targetModel"), _text(data, "apiKey"), _text(data, "profileId"))
    return {"route": route, "router": m.router_status()}


def _state_routes(m: Any) -> dict[str, Route]:
    return {
        "GET /api/hardware/calibration": lambda a: m.calibration.read(),
        "GET /api/optimization/status": lambda a: m.optimization.status(),
        "POST /api/optimization/start": lambda d: m.optimization.start(),
        "POST /api/optimization/cancel": lambda d: m.optimization.cancel(),
        "GET /api/state": lambda a: m.app_state(),
        "GET /api/logs": lambda a: m.live_logs(),
        "GET /api/diagnostics/report": lambda a: m.diagnostic_report(),
        "GET /api/launch-preview": lambda a: m.launch_preview(),
        "GET /api/performance/status": lambda a: m.performance_lab.status(),
        "GET /api/performance/history": lambda a: m.performance_lab.list_history(),
        "GET /api/performance/export.csv": lambda a: (m.performance_lab.export_csv(), "text/csv; charset=utf-8"),
        "POST /api/performance/start": lambda d: m.start_performance_benchmark(d),
        "POST /api/performance/cancel": lambda d: m.performance_lab.cancel(),
        "POST /api/app/open-folder": lambda d: m.open_folder(_text(d, "path")),
        "POST /api/backups/restore": lambda d: m.restore_backup(_text(d, "path")),
    }


def _hub_routes(m: Any) -> dict[str, Route]:
    return {
        "GET /api/catalog": lambda a: m.catalog.list(),
        "GET /api/catalog/plan": lambda a: m.catalog.plan(a.get("id", "")),
        "GET /api/hf/search": lambda a: {"models": m.hf_search(a.get("q", ""), a.get("task", ""), a.get("library", ""), a.get("sort") or "downloads", _bounded(a.get("limit"), 30, 1, 100), a.get("gated", ""))},
        "GET /api/hf/repo": lambda a: m.hf_repo(a.get("id", ""), a.get("revision") or "main"),
        "GET /api/hf/plan": lambda a: m.hf_plan(a.get("repo", ""), a.get("revision") or "main", a.get("variant", ""), a.get("destination", "")),
        "GET /api/hf/jobs": lambda a: {"jobs": m.downloads.public_jobs(20)},
        "GET /api/downloads": lambda a: m.downloads_overview(),
        "POST /api/hf/token": lambda d: m.hf_set_token(_text(d, "token")),
        "POST /api/hf/download": lambda d: {"job": m.hf_start_download(_text(d, "repo"), _text(d, "revision", "main"), d.get("files") if isinstance(d.get("files"), list) else [], _text(d, "destination"))},
        "POST /api/hf/download-plan": lambda d: {"job": m.hf_start_plan_download(_text(d, "repo"), _text(d, "revision", "main"), _text(d, "variant"), _text(d, "destination"), d.get("tasks") if isinstance(d.get("tasks"), list) else None)},
        "POST /api/downloads/action": lambda d: m.downloads_action(_text(d, "kind"), _text(d, "id"), _text(d, "action")),
    }


def _library_routes(m: Any, dialogs: Any) -> dict[str, Route]:
    return {
        "POST /api/hardware/calibrate": lambda d: _hardware_calibrate(m, dialogs),
        "GET /api/chat/list": lambda a: m.conversations.list(),
        "GET /api/chat/conversation": lambda a: m.conversations.get(a.get("id", "")),
        "POST /api/chat/storage": lambda d: _chat_storage(m, dialogs),
        "POST /api/chat/new": lambda d: m.conversations.create(),
        "POST /api/chat/send": lambda d: m.conversations.send(_text(d, "id"), _text(d, "text")),
        "POST /api/chat/regenerate": lambda d: m.conversations.send(_text(d, "id"), "", retry=True),
        "POST /api/chat/stop": lambda d: m.conversations.cancel(_text(d, "id")),
        "POST /api/catalog/download": lambda d: _catalog_download(m, d, dialogs),
        "POST /api/library/root/add": lambda d: {"roots": m.add_model_root(_text(d, "path"))},
        "POST /api/library/root/remove": lambda d: {"roots": m.remove_model_root(_text(d, "path"))},
        "POST /api/library/scan": lambda d: m.scan_global_library(),
        "POST /api/library/import": lambda d: m.import_library_model(_text(d, "id")),
        "POST /api/dialog/folder": lambda d: {"path": dialogs.choose_path("folder")},
        "POST /api/dialog/file": lambda d: {"path": dialogs.choose_path("file", d.get("extensions") if isinstance(d.get("extensions"), list) else DIALOG_EXTENSIONS)},
        "POST /api/models/scan": lambda d: m.scan_model_folder(_text(d, "folder"), d.get("profile")),
        "POST /api/profiles/save": lambda d: _save_profile(m, d),
        "POST /api/profiles/attach-companion": lambda d: {"profile": m.attach_companion(_text(d, "id"), _text(d, "role"), dialogs.choose_path)},
        "POST /api/profiles/select": lambda d: m.select_profile(_text(d, "id")),
        "POST /api/profiles/delete": lambda d: m.delete_profile(_text(d, "id")),
        "POST /api/profiles/quickstart": lambda d: m.quickstart_profile(),
    }


def _catalog_download(m: Any, data: dict[str, Any], dialogs: Any) -> dict[str, Any]:
    entry_id = _text(data, "id")
    m.catalog.entry(entry_id)
    folder = dialogs.choose_path("folder")
    return {"job": m.catalog.download(entry_id, folder)} if folder else {"cancelled": True}


def _chat_storage(m: Any, dialogs: Any) -> dict[str, Any]:
    folder = dialogs.choose_path("folder")
    return m.conversations.choose_root(folder) if folder else m.conversations.list()


def _hardware_calibrate(m: Any, dialogs: Any) -> dict[str, Any]:
    folder = dialogs.choose_path("folder")
    return m.calibration.measure(folder) if folder else {"cancelled": True}


def _runtime_routes(m: Any) -> dict[str, Route]:
    return {
        "GET /api/updates": lambda a: m.github_updates(force=a.get("refresh") == "1"),
        "GET /api/updates/jobs": lambda a: {"jobs": m.public_runtime_update_jobs(20)},
        "GET /api/runtimes/setup/": lambda a: _setup_status(m, a),
        "POST /api/updates/install-all": lambda d: m.update_all_runtimes(),
        "POST /api/updates/install": lambda d: {"job": m.start_runtime_update(_text(d, "project"))},
        "POST /api/runtimes/resolve": lambda d: m.resolve_runtime_for_profile(_text(d, "profileId")),
        "POST /api/runtimes/rescan": lambda d: m.rescan_runtimes(),
        "POST /api/runtimes/add": lambda d: _add_runtime(m, d),
        "POST /api/runtimes/select": lambda d: _select_runtime(m, d),
        "POST /api/runtimes/setup": lambda d: {"setup": m.start_runtime_setup(_text(d, "id")), "state": m.app_state()},
        "POST /api/runtimes/remove": lambda d: m.remove_runtime(_text(d, "id")),
    }


def _server_routes(m: Any) -> dict[str, Route]:
    return {
        "POST /api/launch": lambda d: {"server": m.launch()},
        "POST /api/server/stop": lambda d: {"server": m.stop()},
        "POST /api/server/pause": lambda d: {"server": m.pause_resume()},
        "POST /api/server/resource": lambda d: m.update_resource(_text(d, "mode", "balanced"), d.get("custom")),
        "POST /api/server/test": lambda d: m.test_running_api(),
        "POST /api/catalog/qualify": lambda d: m.qualify_profile(),
    }


def _integration_routes(m: Any) -> dict[str, Route]:
    return {
        "GET /api/router": lambda a: m.router_status(),
        "POST /api/integrations/rescan": lambda d: m.detect_integrations(),
        "POST /api/integrations/test-client": lambda d: m.test_client_connection(_text(d, "client")),
        "POST /api/integrations/apply": lambda d: m.apply_integration(_text(d, "client"), d),
        "POST /api/router/start": lambda d: m.router_start(d.get("port")),
        "POST /api/router/stable": lambda d: m.enable_stable_endpoint(),
        "POST /api/router/stop": lambda d: m.router_stop(),
        "POST /api/router/route/add": lambda d: _add_route(m, d),
        "POST /api/router/route/remove": lambda d: m.router_remove_route(_text(d, "id")),
        "POST /api/router/route/test": lambda d: m.router_test_route(_text(d, "id"), True),
        "POST /api/router/route/test-draft": lambda d: m.router_test_draft(_text(d, "baseUrl"), _text(d, "targetModel")),
    }


def _since(args: dict[str, Any]) -> float:
    try:
        return max(0.0, float(args.get("since") or 0))
    except (TypeError, ValueError):
        return 0.0


def _monitor_routes(m: Any) -> dict[str, Route]:
    return {
        "GET /api/monitor/snapshot": lambda a: m.monitor.snapshot(),
        "GET /api/monitor/history": lambda a: m.monitor.history(_since(a)),
        "GET /api/monitor/request": lambda a: m.monitor_request(a.get("id", "")),
    }


def _agent_request(m: Any, data: dict[str, Any]) -> dict[str, Any]:
    payload = data.get("payload")
    return strip_image_bytes(m.agent.request(_text(data, "type"), payload if isinstance(payload, dict) else {}))


def _agent_answer(m: Any, data: dict[str, Any]) -> dict[str, Any]:
    answer = data.get("answer")
    m.agent.bridge.answer_dialog(_text(data, "id"), answer if isinstance(answer, dict) else {})
    return {"ok": True}


def _agent_routes(m: Any, dialogs: Any) -> dict[str, Route]:
    return {
        "GET /api/agent/status": lambda a: m.agent.status(),
        "GET /api/agent/sessions": lambda a: m.agent.sessions(),
        "GET /api/agent/changes": lambda a: m.agent.changes(),
        "GET /api/agent/events": lambda a: m.agent.bridge.events(_bounded(a.get("since"), 0, 0, 2 ** 53)),
        "POST /api/agent/install": lambda d: m.agent.start_install(),
        "POST /api/agent/start": lambda d: m.agent.start(d.get("workspace")),
        "POST /api/agent/stop": lambda d: m.agent.stop(),
        "POST /api/agent/request": lambda d: _agent_request(m, d),
        "POST /api/agent/ui-response": lambda d: _agent_answer(m, d),
        "POST /api/agent/mention-file": lambda d: m.agent.mention_file(dialogs.choose_path),
    }


def build_routes(manager: Any, dialogs: Any) -> dict[str, Route]:
    """Return the whole route table for one manager."""
    table: dict[str, Route] = {}
    for area in (_state_routes(manager), _hub_routes(manager), _library_routes(manager, dialogs),
                 _runtime_routes(manager), _server_routes(manager), _integration_routes(manager), _monitor_routes(manager),
                 _agent_routes(manager, dialogs)):
        table.update(area)
    return table


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
