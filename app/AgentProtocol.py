# FILE: AgentProtocol.py
# WHAT: Defines and validates the OMP commands the manager can send.
# ROLE: adapters
# TALKS TO: nothing
# EDIT HERE: COMMANDS and REQUIRED for outbound fields; build_frame for validation
"""Build whitelisted OMP RPC frames from browser requests."""
# ===== 1. SETUP: imports, settings, connections, tools =====
import base64
from typing import Any

MAX_TEXT_CHARS = 400_000
MAX_IMAGE_BYTES = 512 * 1024
MAX_IMAGES = 4
IMAGE_SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
THINKING = ("inherit", "off", "minimal", "low", "medium", "high", "xhigh", "max", "persistent", "auto")
# command type -> {field: python type, or the tuple of allowed strings}. A field that is not listed is refused.
COMMANDS: dict[str, dict[str, Any]] = {
    "get_state": {}, "get_available_commands": {}, "get_available_models": {}, "get_tree": {}, "get_session_stats": {},
    "get_model_picker": {"query": str, "limit": int},
    "get_available_thinking_levels": {},
    "get_entries": {"since": str}, "get_messages": {},
    "prompt": {"message": str, "streamingBehavior": ("steer", "followUp"), "images": list},
    "steer": {"message": str}, "follow_up": {"message": str}, "abort": {},
    "abort_and_prompt": {"message": str},
    "new_session": {}, "clear_context": {},
    "switch_session": {"sessionPath": str, "provider": str, "modelId": str},
    "navigate_tree": {"entryId": str},
    "get_subagents": {},
    "set_model": {"provider": str, "modelId": str, "thinkingLevel": THINKING},
    "set_thinking_level": {"level": THINKING},
    "compact": {"customInstructions": str}, "set_auto_compaction": {"enabled": bool},
}
REQUIRED = {"prompt": ("message",), "steer": ("message",), "follow_up": ("message",), "abort_and_prompt": ("message",),
            "set_model": ("provider", "modelId"), "set_thinking_level": ("level",), "set_auto_compaction": ("enabled",),
            "switch_session": ("sessionPath", "provider", "modelId"), "navigate_tree": ("entryId",)}


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def _image_blocks(values: list[Any]) -> list[dict[str, str]]:
    if not 1 <= len(values) <= MAX_IMAGES:
        raise ValueError(f"Attach between 1 and {MAX_IMAGES} images")
    output = []
    remaining = MAX_IMAGE_BYTES
    for image in values:
        if not isinstance(image, dict) or set(image) != {"type", "mimeType", "data"} or image["type"] != "image":
            raise ValueError("Send images as PNG or JPEG bytes")
        mime, data = image["mimeType"], image["data"]
        signature = IMAGE_SIGNATURES.get(mime) if isinstance(mime, str) else None
        if not signature or not isinstance(data, str):
            raise ValueError("Attach a PNG or JPEG image")
        if len(data) > (remaining + 2) // 3 * 4:
            raise ValueError("Images exceed the 512 KiB attachment limit")
        try:
            decoded = base64.b64decode(data, validate=True)
        except ValueError as exc:
            raise ValueError("The image data could not be decoded") from exc
        if not decoded.startswith(signature):
            raise ValueError("The image bytes do not match its file type")
        remaining -= len(decoded)
        if remaining < 0:
            raise ValueError("Images exceed the 512 KiB attachment limit")
        output.append({"type": "image", "mimeType": mime, "data": data})
    return output


def _checked(command: str, key: str, kind: Any, value: Any) -> Any:
    if isinstance(kind, tuple):
        if value not in kind:
            raise ValueError(f"{command}: {key} must be one of {', '.join(kind)}")
        return value
    if type(value) is not kind:  # exact type: a bool is not a number here
        raise ValueError(f"{command}: {key} must be {kind.__name__}")
    if kind is str and len(value) > MAX_TEXT_CHARS:
        raise ValueError(f"{command}: {key} is too long")
    if key == "images":
        return _image_blocks(value)
    return value


def build_frame(command_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Rebuild one command from the whitelist; refuse unknown commands, unknown fields and wrong types."""
    spec = COMMANDS.get(command_type)
    if spec is None:
        raise ValueError(f"Unknown agent command: {command_type!r}")
    frame: dict[str, Any] = {"type": command_type}
    for key, value in payload.items():
        if key not in spec:
            raise ValueError(f"{command_type} does not take {key!r}")
        frame[key] = _checked(command_type, key, spec[key], value)
    for key in REQUIRED.get(command_type, ()):
        if key not in frame:
            raise ValueError(f"{command_type} needs {key!r}")
    return frame


def strip_image_bytes(value: Any) -> Any:
    """Keep image markers in browser responses without redistributing the source bytes."""
    if isinstance(value, dict):
        if value.get("type") in ("image", "image_url", "input_image"):
            return {"type": "image"}
        return {key: strip_image_bytes(item) for key, item in value.items()}
    if isinstance(value, list):
        return [strip_image_bytes(item) for item in value]
    return value


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
