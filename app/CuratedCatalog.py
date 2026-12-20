# FILE: CuratedCatalog.py
# WHAT: Resolves curated, version-pinned model packs into verified download plans and launch profiles.
# ROLE: services
# TALKS TO: nothing
# EDIT HERE: curated-models.json (publisher evidence, file hashes and recommended settings)
# ===== 1. SETUP =====
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import shutil
import time
from typing import Any, Callable

CATALOG_PATH = pathlib.Path(__file__).with_name("curated-models.json")


# ===== 2. FUNCTIONS =====
def profile_fingerprint(profile: dict[str, Any]) -> str:
    """Tie local evidence to the actual saved launch configuration and file identity."""
    configuration = {key: value for key, value in profile.items() if key not in {"Name", "LastQualification", "DetectedFiles", "ContextSource"}}
    for field in ("Model", "Ple", "Mtp", "Vision", "Loop"):
        if not profile.get(field):
            continue
        try:
            stat = pathlib.Path(str(profile[field])).stat()
            configuration[field + "Identity"] = [stat.st_size, stat.st_mtime_ns]
        except OSError:
            pass
    return hashlib.sha256(json.dumps(configuration, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class CuratedCatalog:
    def __init__(self, start_download: Callable[..., dict[str, Any]], profiles: Callable[[], list[dict[str, Any]]],
                 runtime: Callable[[str], dict[str, Any] | None] | None = None):
        payload = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        self.entries = {entry["id"]: entry for entry in payload["entries"]}
        self.start_download = start_download
        self.profiles = profiles
        self.runtime = runtime

    def entry(self, entry_id: str) -> dict[str, Any]:
        if entry_id not in self.entries:
            raise LookupError("Unknown curated model pack")
        return self.entries[entry_id]

    def list(self) -> dict[str, Any]:
        profiles = self.profiles()
        entries = []
        for entry in self.entries.values():
            local = next((p for p in profiles if p.get("CuratedId") == entry["id"] and pathlib.Path(str(p.get("Model", ""))).is_file()), None)
            evidence = local.get("LastQualification") if local else None
            if evidence and evidence.get("fingerprint") != profile_fingerprint(local):
                evidence = None
            if evidence and self.runtime is not None:
                current = self.runtime(str(evidence.get("runtimeId") or ""))
                if not current or current.get("version") != evidence.get("runtimeVersion"):
                    evidence = None
            entries.append({**entry, "totalBytes": sum(f["size"] for f in entry["files"]),
                            "profileId": local.get("Id") if local else None,
                            "localEvidence": evidence})
        return {"entries": entries, "schemaVersion": 1}

    def plan(self, entry_id: str) -> dict[str, Any]:
        entry = self.entry(entry_id)
        tasks = []
        for index, item in enumerate(entry["files"]):
            name = pathlib.PurePosixPath(item["name"])
            if name.is_absolute() or ".." in name.parts or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"]) or item["size"] <= 0:
                raise ValueError("Invalid pinned file in curated catalog")
            tasks.append({"id": f"file-{index}", "role": item["role"], "repo": entry["repo"], "revision": entry["revision"],
                          "prefix": "", "required": True, "files": [{k: item[k] for k in ("name", "size", "sha256")} ]})
        return {"entry": entry, "tasks": tasks, "totalBytes": sum(f["size"] for f in entry["files"])}

    def download(self, entry_id: str, folder: str) -> dict[str, Any]:
        plan = self.plan(entry_id)
        entry = plan["entry"]
        root = pathlib.Path(folder).expanduser().resolve()
        if not root.is_dir():
            raise ValueError("Choose an existing model storage folder")
        destination = (root / entry_id / entry["revision"][:12]).resolve()
        if not destination.is_relative_to(root):
            raise ValueError("Curated model destination escaped the selected folder")
        if shutil.disk_usage(root).free < int(plan["totalBytes"] * 1.05):
            raise ValueError("The selected folder has insufficient free space for the complete pack and headroom")
        destination.mkdir(parents=True, exist_ok=True)
        summary = {"repo": entry["repo"], "revision": entry["revision"], "variant": entry["label"], "catalogId": entry_id,
                   "createdAt": time.strftime("%Y-%m-%d %H:%M:%S")}
        return self.start_download(plan["tasks"], destination, summary)

    def completed_profile(self, job: dict[str, Any], base: pathlib.Path) -> dict[str, Any] | None:
        if not job.get("catalogId"):
            return None
        entry = self.entry(job["catalogId"])
        records = {record["name"]: record for record in job.get("files", [])}
        paths = {}
        for item in entry["files"]:
            record = records.get(item["name"], {})
            path = pathlib.Path(record.get("path") or "").resolve()
            if not path.is_relative_to(base.resolve()) or not path.is_file() or path.stat().st_size != item["size"]:
                raise ValueError("A verified curated pack file is missing: " + item["name"])
            if item["role"] == "tokenizer" and path != (base / item["name"]).resolve():
                raise ValueError("A conflicting tokenizer file exists. Choose a new model folder and retry the pack.")
            if item["role"] != "tokenizer":
                paths[item["role"]] = str(path)
        profile_id = "curated-" + hashlib.sha256((entry["id"] + "\0" + paths["main"]).encode()).hexdigest()[:24]
        existing = next((p for p in self.profiles() if p.get("Id") == profile_id), None)
        if existing:
            return dict(existing)
        return {**entry["profile"], "Id": profile_id, "Name": f"{entry['family']} · {entry['label']}",
                "Folder": str(base), "Model": paths["main"], "Ple": paths.get("ple"), "Mtp": paths.get("draft"),
                "Vision": paths.get("vision"), "CuratedId": entry["id"], "CuratedRevision": entry["revision"],
                "CuratedSource": entry["repo"], "MinRuntimeVersion": entry["minVersion"]}


# ===== 3. RUN =====
# Imported by StrataManager; no network or file writes during import.
