# FILE: AgentJournals.py
# WHAT: Reads bounded history and change records from the managed OMP runtime.
# ROLE: adapters
# TALKS TO: nothing
# EDIT HERE: session_header for saved sessions; recorded_changes for the activity view
"""Project OMP journal records into workspace-scoped history and change summaries."""
# ===== 1. SETUP: imports, settings, connections, tools =====
import json
import os
import pathlib
import re
from typing import Any

SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def session_header(path: pathlib.Path, workspace: pathlib.Path) -> dict[str, str] | None:
    """Read only title/header records from one managed OMP 19.6 session journal."""
    try:
        with path.open(encoding="utf-8") as journal:
            first = json.loads(journal.readline(8192))
            header = json.loads(journal.readline(8192)) if first.get("type") == "title" else first
            sid = header.get("id", "")
            if header.get("type") == "session" and SESSION_ID.fullmatch(sid) and path.stem.endswith("_" + sid):
                if pathlib.Path(header.get("cwd", "")).resolve() == workspace:
                    title = first.get("title") or first_prompt_title(journal)
                    return {"id": sid, "title": str(title)[:160],
                            "updatedAt": str(first.get("updatedAt") or header.get("timestamp") or "")}
    except (OSError, ValueError, AttributeError, TypeError, RuntimeError):
        pass
    return None


def first_prompt_title(journal) -> str:
    for _ in range(16):
        line = journal.readline(8192)
        if not line or not line.endswith("\n"):
            break
        try:
            message = json.loads(line).get("message") or {}
            if message.get("role") != "user":
                continue
            content = message.get("content")
            text = content if isinstance(content, str) else " ".join(block.get("text", "") for block in content or [] if block.get("type") == "text")
            return " ".join(text.split())
        except (ValueError, TypeError, AttributeError):
            break
    return ""


def history_messages(data: Any) -> list[dict[str, Any]]:
    """Publish a bounded transcript with image labels in place of image bytes."""
    messages = data.get("messages", []) if isinstance(data, dict) else []
    output = []
    remaining = 320_000
    for message in reversed(messages[-400:]):
        role, content = message.get("role"), message.get("content")
        if role not in {"user", "assistant"}:
            continue
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        blocks = []
        for block in content if isinstance(content, list) else []:
            kind = block.get("type")
            if kind in {"text", "thinking"}:
                text = str(block.get(kind, ""))[:min(20_000, remaining)]
                blocks.append({"type": kind, kind: text})
                remaining -= len(text)
                if not remaining:
                    break
            elif kind == "image":
                blocks.append({"type": "image"})
        if blocks:
            output.append({"role": role, "content": blocks})
        if not remaining:
            break
    return list(reversed(output))


def recent_journal_records(journal: pathlib.Path):
    try:
        with journal.open("rb") as stream:
            end = stream.seek(0, os.SEEK_END)
            start = max(0, end - 512 * 1024)
            stream.seek(start)
            if start:
                stream.readline(512 * 1024)
            lines = stream.read(end - stream.tell()).split(b"\n")[:-1]
    except OSError:
        return
    for line in reversed(lines):
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                yield item
        except ValueError:
            continue


def recorded_changes(journal: pathlib.Path, workspace: pathlib.Path, tool_results: bool = False) -> list[dict[str, Any]]:
    """Return local paths from OMP records without opening any changed file."""
    changes = []
    for item in recent_journal_records(journal):
        try:
            if tool_results:
                message = item.get("message") or {}
                tool = message.get("toolName")
                if message.get("role") != "toolResult" or message.get("isError") is not False or tool not in {"edit", "write"}:
                    continue
                raw, at = (message.get("details") or {}).get("resolvedPath"), message.get("timestamp")
            elif item.get("type") == "change":
                raw, tool, at = item.get("path"), item.get("tool"), item.get("at")
            else:
                continue
            if not raw:
                continue
            path = (workspace / raw).resolve()
            if path.is_relative_to(workspace):
                changes.append({"path": path.relative_to(workspace).as_posix(), "tool": tool, "at": at})
            if len(changes) == 100:
                break
        except (KeyError, OSError, ValueError, TypeError, AttributeError, RuntimeError):
            continue
    return changes


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
