# FILE: FileDialogs.py
# WHAT: Opens the native Windows folder and file pickers, one at a time, and returns the chosen path.
# ROLE: adapters
# TALKS TO: nothing
# EDIT HERE: DIALOG_TITLES and the extension pattern at the top
"""Native pick dialogs for the browser UI.

The UI cannot read a real path from an <input type=file>, so the backend opens the
picker. Two requests must never open two Tk roots at once, and a failure must reach the
user instead of looking like "cancelled".
"""
# ===== 1. SETUP: imports, settings, connections, tools =====
from __future__ import annotations

import re
import threading

DIALOG_TITLES = {"folder": "Select a folder", "file": "Select a model component"}
EXTENSION_PATTERN = re.compile(r"\.[A-Za-z0-9]{1,8}")
_dialog_lock = threading.Lock()


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====

def choose_path(kind: str, extensions: list[str] | None = None, *, initial_dir: str | None = None) -> str:
    """Return the picked path, or "" when the user cancels. Raises RuntimeError when no dialog can open."""
    if kind not in DIALOG_TITLES:
        raise ValueError("Dialog kind must be 'folder' or 'file'")
    if not _dialog_lock.acquire(blocking=False):
        raise RuntimeError("A file dialog is already open. Finish or close it first.")
    try:
        try:
            import tkinter as tk
            from tkinter import filedialog
        except ImportError as exc:
            raise RuntimeError("The file picker needs Python's tkinter, which is not installed") from exc
        root = tk.Tk()
        try:
            root.withdraw()
            root.attributes("-topmost", True)
            if kind == "folder":
                return filedialog.askdirectory(title=DIALOG_TITLES[kind], mustexist=True) or ""
            patterns = " ".join("*" + x for x in (extensions or []) if isinstance(x, str) and EXTENSION_PATTERN.fullmatch(x))
            filetypes = [("Model files", patterns), ("All files", "*.*")] if patterns else [("All files", "*.*")]
            title = "Select a workspace file" if initial_dir else DIALOG_TITLES[kind]
            return filedialog.askopenfilename(title=title, initialdir=initial_dir, filetypes=filetypes) or ""
        finally:
            root.destroy()
    finally:
        _dialog_lock.release()


# ===== 3. RUN: what executes when this file is used =====
# Library file: nothing runs on import.
