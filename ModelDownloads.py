# FILE: ModelDownloads.py
# WHAT: Resumable, crash-safe Hugging Face file downloads with pause, resume, cancel and progress.
# ROLE: services
# TALKS TO: nothing (the manager passes in state access, logging, the token and a completion callback)
# EDIT HERE: tunables at the top of SETUP; the per-file transfer loop is ModelDownloads._fetch_file
# KEYS: gui-state.json -> hfDownloadJobs[jobId]; private fields start with "_" and never reach the UI
# WHY LONG: one owned thing (a download job) with its whole life cycle; splitting it scatters the state machine
"""How persistence works.

Every job stores its resolved file list in ``_spec`` inside gui-state.json, and
the bytes of the file being transferred live in ``<target>.part`` beside the
final file. A force exit, crash or power cut leaves both on disk. On the next
start ``recover()`` marks unfinished jobs as interrupted and restarts them; the
transfer continues from the last byte written with an HTTP Range request, so
nothing already received is downloaded again. A file is moved into place only
after its size (and SHA-256, when the Hub publishes one) matches.
"""
from __future__ import annotations

# ===== 1. SETUP: imports, settings, connections, tools =====
import hashlib
import http.client
import os
import pathlib
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

HUB_URL = "https://huggingface.co"
CHUNK_BYTES = 1024 * 1024
HASH_CHUNK_BYTES = 4 * 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 60
PERSIST_INTERVAL_SECONDS = 1.0
MAX_NETWORK_RETRIES = 8
MAX_RETRY_DELAY_SECONDS = 30
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
ACTIVE_STATUSES = {"queued", "downloading"}
REPO_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
ACTION_LABELS = {"pause", "cancel", "resume", "retry", "remove"}


class DownloadStopped(Exception):
    """Raised inside a worker when the user pauses or cancels its job."""

    def __init__(self, action: str):
        super().__init__(action)
        self.action = action


class DropTokenOnNewHost(urllib.request.HTTPRedirectHandler):
    """Hugging Face redirects file downloads to CDN hosts; the token must not follow them there."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            redirected.remove_header("Authorization")  # Range and the other headers stay so resuming still works
        return redirected


OPENER = urllib.request.build_opener(DropTokenOnNewHost)


# ===== 2. FUNCTIONS: reusable pieces, called by this file or others =====
def update_progress(job: dict[str, Any], downloaded_total: int, current_bytes: int, current_total: int | None) -> None:
    """Refresh byte counters, smoothed speed, percent and ETA on a job."""
    now = time.monotonic()
    elapsed = now - float(job.get("_rateAt", now))
    if elapsed >= 0.75:
        instant = max(0.0, (downloaded_total - int(job.get("_rateBytes", downloaded_total))) / max(0.001, elapsed))
        previous = float(job.get("speedBytesPerSecond", 0) or 0)
        job["speedBytesPerSecond"] = instant if not previous else previous * 0.65 + instant * 0.35
        job["_rateAt"], job["_rateBytes"] = now, downloaded_total
    job["bytes"] = max(0, int(downloaded_total))
    job["currentBytes"] = max(0, int(current_bytes))
    job["currentTotalBytes"] = max(0, int(current_total or 0))
    job["currentPercent"] = min(100.0, current_bytes * 100.0 / current_total) if current_total else None
    total_bytes = int(job.get("totalBytes", 0) or 0)
    if total_bytes:
        rate = float(job.get("speedBytesPerSecond", 0) or 0)
        job["percent"] = min(100.0, downloaded_total * 100.0 / total_bytes)
        job["etaSeconds"] = max(0, int((total_bytes - downloaded_total) / rate)) if rate > 0 else None
        return
    # Hub metadata without sizes: combine finished files with the current file's fraction.
    fraction = min(1.0, current_bytes / current_total) if current_total else 0.0
    job["percent"] = min(100.0, (int(job.get("completed", 0)) + fraction) * 100.0 / max(1, int(job.get("total", 0))))
    job["etaSeconds"] = None


def sha256_of(path: pathlib.Path, check_stop: Callable[[], None] = lambda: None) -> str:
    """Hash a file; check_stop runs between chunks so pausing a multi-GiB hash reacts at once."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK_BYTES), b""):
            check_stop()
            digest.update(chunk)
    return digest.hexdigest().lower()


def free_target(target: pathlib.Path) -> pathlib.Path:
    """Never overwrite a user's file: pick 'name (download N).ext' instead."""
    candidate, number = target, 2
    while candidate.exists():
        candidate = target.with_name(f"{target.stem} (download {number}){target.suffix}")
        number += 1
    return candidate


def move_into_place(part: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
    """Claim the final name atomically, then put the file there; a file that appeared meanwhile is never replaced."""
    while True:
        try:
            with target.open("xb"):  # fails if the name is taken, with no gap between check and claim
                pass
        except FileExistsError:
            target = free_target(target)
            continue
        try:
            os.replace(part, target)  # replaces only the empty file claimed above
        except OSError:
            target.unlink(missing_ok=True)
            raise
        return target


def on_disk(action: Callable[..., Any], *args: Any) -> Any:
    """Run one disk operation. A disk failure (full, read-only) is final, unlike a network drop, so it is not retried."""
    try:
        return action(*args)
    except OSError as exc:
        raise ValueError(f"Could not write the download to disk: {exc}") from exc


class ModelDownloads:
    """Owns every Hugging Face download job: start, worker, control, recovery, public view."""

    def __init__(self, jobs: Callable[[], dict[str, Any]], save_state: Callable[[], None],
                 log: Callable[..., None], token: Callable[[], str],
                 on_complete: Callable[[dict[str, Any], pathlib.Path], None], user_agent: str):
        self._jobs, self._save_state, self._log = jobs, save_state, log
        self._token, self._on_complete, self._user_agent = token, on_complete, user_agent
        self._lock = threading.RLock()
        self._threads: dict[str, threading.Thread] = {}
        self._stop_requests: dict[str, str] = {}

    # ---- life cycle -------------------------------------------------------
    def start(self, tasks: list[dict[str, Any]], destination: pathlib.Path, summary: dict[str, Any]) -> dict[str, Any]:
        """Create a job from already-validated tasks and begin downloading."""
        job_id = str(uuid.uuid4())
        job = {"id": job_id, "status": "queued", "message": "Queued", "completed": 0,
               "total": sum(len(t.get("files", [])) for t in tasks), "bytes": 0,
               "totalBytes": sum(int(f.get("size") or 0) for t in tasks for f in t.get("files", [])),
               "destination": str(destination), **summary,
               "_spec": {"tasks": tasks, "destination": str(destination)}, "_parts": []}
        self._jobs()[job_id] = job
        self._save_state()
        self._launch(job_id, resume=False)
        return self.public_job(job)

    # WHY LONG: one branch per user action keeps the state rules side by side
    def control(self, job_id: str, action: str) -> dict[str, Any]:
        """Apply pause, cancel, resume, retry or remove to one job."""
        jobs = self._jobs()
        job = jobs.get(job_id)
        if not job:
            raise ValueError("Download not found")
        if action not in ACTION_LABELS:
            raise ValueError("Unknown download action")
        running = self.is_running(job_id)
        if action in {"pause", "cancel"} and job.get("status") in {"complete", "cancelled"}:
            return self.public_job(job)  # nothing left to stop; pausing would turn a finished job into 'paused'
        if action in {"pause", "cancel"} and running:
            self._stop_requests[job_id] = action
        elif action in {"pause", "cancel"}:
            if action == "cancel":
                self._remove_parts(job)
            job.update({"status": "paused" if action == "pause" else "cancelled",
                        "message": "Paused. Partial data is kept." if action == "pause" else "Cancelled; partial files removed."})
            self._persist(job, force=True)
        elif action in {"resume", "retry"}:
            if running:
                return self.public_job(job)
            if not job.get("_spec"):
                raise ValueError("This download has no saved file list. Start it again from the Hugging Face page.")
            job.update({"status": "queued", "message": "Resuming"})
            self._persist(job, force=True)
            self._launch(job_id, resume=True)
        else:
            if running:
                raise ValueError("Pause or cancel the download before removing it")
            self._remove_parts(job)
            jobs.pop(job_id, None)
            self._save_state()
            return {"id": job_id, "removed": True}
        return self.public_job(job)

    def recover(self) -> int:
        """Restart jobs a crash or force exit interrupted. Returns how many were resumed."""
        resumed = 0
        for job in list(self._jobs().values()):
            if job.get("status") not in ACTIVE_STATUSES and job.get("status") != "interrupted":
                continue
            if self.is_running(str(job.get("id"))):
                continue
            job.update({"status": "interrupted", "speedBytesPerSecond": 0.0,
                        "message": "The manager closed during this download. Resuming from saved partial data."})
            if job.get("_spec"):
                self._log(f"Resuming interrupted Hugging Face download {str(job['id'])[:8]}")
                self._launch(str(job["id"]), resume=True)
                resumed += 1
        self._save_state()
        return resumed

    def clear_finished(self) -> None:
        jobs = self._jobs()
        for key in [k for k, v in jobs.items() if v.get("status") in {"complete", "cancelled"}]:
            jobs.pop(key, None)
        self._save_state()

    # ---- views ------------------------------------------------------------
    def is_running(self, job_id: str) -> bool:
        thread = self._threads.get(job_id)
        return bool(thread and thread.is_alive())

    def any_running(self) -> bool:
        return any(self.is_running(job_id) for job_id in list(self._threads))

    def partial_bytes(self, job: dict[str, Any] | None = None) -> int:
        """Bytes already on disk in .part files, for one job or all of them."""
        sources = [job] if job else list(self._jobs().values())
        total = 0
        for source in sources:
            for name in source.get("_parts", []) or []:
                try:
                    total += pathlib.Path(name).stat().st_size
                except OSError:
                    pass
        return total

    def public_job(self, source: dict[str, Any]) -> dict[str, Any]:
        item = {k: v for k, v in source.items() if not str(k).startswith("_")}
        running = self.is_running(str(source.get("id", "")))
        item["running"] = running
        item["resumable"] = bool(source.get("_spec")) and not running and source.get("status") in {"paused", "error", "interrupted", "cancelled"}
        item["partialBytes"] = self.partial_bytes(source)
        return item

    def public_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        return [self.public_job(job) for job in list(self._jobs().values())[-limit:]]

    # ---- internals --------------------------------------------------------
    def _launch(self, job_id: str, resume: bool) -> None:
        with self._lock:
            if self.is_running(job_id):
                return
            self._stop_requests.pop(job_id, None)
            thread = threading.Thread(target=self._worker, args=(job_id, resume), daemon=True, name=f"hf-download-{job_id[:8]}")
            self._threads[job_id] = thread
            thread.start()

    def _persist(self, job: dict[str, Any], force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - float(job.get("_savedAt", 0) or 0) < PERSIST_INTERVAL_SECONDS:
            return
        job["_savedAt"] = now
        try:
            self._jobs()[job["id"]] = job
            self._save_state()
        except Exception as exc:
            self._log(f"ModelDownloads._persist: could not save download state: {exc}", "WARN")

    def _check_stop(self, job_id: str) -> None:
        action = self._stop_requests.get(job_id)
        if action:
            raise DownloadStopped(action)

    @staticmethod
    def _remove_parts(job: dict[str, Any]) -> None:
        for name in list(job.get("_parts", []) or []):
            try:
                pathlib.Path(name).unlink(missing_ok=True)
            except OSError:
                pass
        job["_parts"], job["_targets"] = [], {}

    # WHY LONG: one job's life cycle: start, files, finish, stop and failure paths read top to bottom
    def _worker(self, job_id: str, resume: bool) -> None:
        job = self._jobs().get(job_id)
        if not job or not job.get("_spec"):
            return
        base = pathlib.Path(job["_spec"]["destination"]).resolve()
        self._reset_counters(job, resume)
        try:
            self._log(f"Hugging Face download {'resumed' if resume else 'started'}: id={job_id[:8]} files={job['total']} destination={base}")
            for task, file_info in self._pending_files(job):
                self._check_stop(job_id)
                self._download_one(job, task, file_info, base)
            job.update({"status": "complete", "message": f"Installed to {base}", "currentFile": "",
                        "percent": 100.0, "etaSeconds": 0})
            job.pop("_spec", None)
            job.pop("_targets", None)
            job["_parts"] = []
            self._persist(job, force=True)
            try:
                self._on_complete(job, base)
            except Exception as exc:
                job["registrationWarning"] = str(exc)
                self._log(f"ModelDownloads._worker: post-download registration failed: {exc}", "WARN")
        except DownloadStopped as stop:
            if stop.action == "cancel":
                self._remove_parts(job)
                job.update({"status": "cancelled", "message": "Cancelled; partial files removed.", "currentFile": ""})
            else:
                job.update({"status": "paused", "message": "Paused. Resume continues from the last byte received.", "currentFile": ""})
        except Exception as exc:
            job.update({"status": "error", "message": str(exc), "currentFile": ""})
            self._log(f"ModelDownloads._worker: download {job_id[:8]} failed: {exc}", "ERROR")
        finally:
            self._stop_requests.pop(job_id, None)
            job["speedBytesPerSecond"] = 0.0
            self._persist(job, force=True)
        self._log(f"Hugging Face download {job_id[:8]}: {job.get('status')} - {job.get('message')}")

    def _reset_counters(self, job: dict[str, Any], resume: bool) -> None:
        """Keep finished files when resuming; rebuild every byte counter from disk."""
        kept = [r for r in job.get("files", []) if resume and pathlib.Path(str(r.get("path", ""))).is_file()]
        kept_keys = {(str(r.get("repo")), str(r.get("name"))) for r in kept}
        done_bytes = sum(int(r.get("size") or 0) for r in kept)
        job["files"] = kept
        job["fileProgress"] = [r for r in job.get("fileProgress", []) if (str(r.get("repo")), str(r.get("name"))) in kept_keys]
        job["_doneKeys"] = sorted(kept_keys)
        job.update({"status": "downloading", "message": "Resuming download" if kept else "Downloading",
                    "completed": len(kept), "completedBytes": done_bytes, "bytes": done_bytes,
                    "currentFile": "", "currentBytes": 0, "currentTotalBytes": 0, "speedBytesPerSecond": 0.0,
                    "etaSeconds": None, "_rateAt": time.monotonic(), "_rateBytes": done_bytes})
        job.setdefault("startedEpoch", time.time())
        job.setdefault("_parts", [])
        if resume:
            job["resumeCount"] = int(job.get("resumeCount", 0)) + 1
        self._persist(job, force=True)

    def _pending_files(self, job: dict[str, Any]):
        """Yield (task, file) pairs not yet finished, skipping duplicates across components."""
        done = {tuple(x) for x in job.get("_doneKeys", [])}
        seen: set[tuple[str, str, str]] = set()
        for task in job["_spec"]["tasks"]:
            repo = str(task.get("repo", ""))
            if not REPO_PATTERN.fullmatch(repo):
                raise ValueError("Saved download has an invalid repository ID")
            for file_info in task.get("files", []):
                marker = (repo, str(task.get("revision") or "main"), str(file_info.get("name", "")))
                if marker in seen:
                    job["completed"] = int(job.get("completed", 0)) + 1
                    continue
                seen.add(marker)
                if (repo, marker[2]) not in done:
                    yield task, file_info

    def _resolve_target(self, task: dict[str, Any], name: str, base: pathlib.Path) -> pathlib.Path:
        relative = pathlib.PurePosixPath(task.get("prefix") or "") / pathlib.PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or "\\" in name or ":" in name:
            raise ValueError(f"Unsafe repository path in download: {name}")
        target = (base / pathlib.Path(*relative.parts)).resolve()
        if base not in target.parents:
            raise ValueError("Download path escapes the selected destination")
        return target

    # WHY LONG: reuse check, part-file pick, fetch, verify, move: one file from start to finish
    def _download_one(self, job: dict[str, Any], task: dict[str, Any], file_info: dict[str, Any], base: pathlib.Path) -> None:
        repo, revision, name = str(task["repo"]), str(task.get("revision") or "main"), str(file_info.get("name", ""))
        expected_size, expected_hash = file_info.get("size"), file_info.get("sha256")
        planned = self._resolve_target(task, name, base)
        planned.parent.mkdir(parents=True, exist_ok=True)
        row = {"name": name, "repo": repo, "role": task.get("role"), "size": int(expected_size or 0), "status": "downloading", "percent": 0}
        job["fileProgress"].append(row)
        check_stop = lambda: self._check_stop(job["id"])
        reusable = planned.is_file() and expected_hash and expected_size is not None and planned.stat().st_size == int(expected_size)
        if reusable and sha256_of(planned, check_stop) == str(expected_hash).lower():
            row.update({"status": "reused", "percent": 100})
            self._finish_file(job, row, planned, task, reused=True)
            return
        # A "(download N)" name chosen on an earlier run is remembered, so resuming finds the same .part.
        chosen = job.setdefault("_targets", {}).get(str(planned))
        target = pathlib.Path(chosen) if chosen else free_target(planned)
        part = target.with_name(target.name + ".part")
        job["_targets"][str(planned)] = str(target)
        if str(part) not in job["_parts"]:
            job["_parts"].append(str(part))
        url = f"{HUB_URL}/{urllib.parse.quote(repo, safe='/')}/resolve/{urllib.parse.quote(revision, safe='')}/{urllib.parse.quote(name, safe='/')}"
        job["currentFile"] = f"{repo}/{name}"
        self._fetch_file(job, url, part, expected_size, row)
        if expected_hash:
            job["message"] = f"Verifying {name}"
            if sha256_of(part, check_stop) != str(expected_hash).lower():
                part.unlink(missing_ok=True)
                raise ValueError(f"SHA-256 verification failed for {repo}/{name}; the corrupt partial file was removed. Retry to download it again.")
        target = move_into_place(part, target)
        job["_parts"] = [p for p in job["_parts"] if p != str(part)]
        job["_targets"].pop(str(planned), None)
        row.update({"status": "complete", "percent": 100})
        self._finish_file(job, row, target, task, reused=False)

    def _finish_file(self, job: dict[str, Any], row: dict[str, Any], target: pathlib.Path, task: dict[str, Any], reused: bool) -> None:
        size = target.stat().st_size
        row["size"] = size
        job["completed"] = int(job.get("completed", 0)) + 1
        job["completedBytes"] = int(job.get("completedBytes", 0)) + size
        job["files"].append({"name": row["name"], "repo": row["repo"], "path": str(target), "size": size, "role": task.get("role"), **({"reused": True} if reused else {})})
        job["_doneKeys"] = job.get("_doneKeys", []) + [[row["repo"], row["name"]]]
        job.update({"currentFile": "", "message": f"Downloaded {job['completed']}/{job['total']} files"})
        update_progress(job, job["completedBytes"], size, size)
        self._log(f"Hugging Face file {'reused' if reused else 'verified'}: {row['repo']}/{row['name']} ({size} bytes)")
        self._persist(job, force=True)

    def _fetch_file(self, job: dict[str, Any], url: str, part: pathlib.Path, expected_size: Any, row: dict[str, Any]) -> None:
        """Fill <part> from the network, resuming after drops, with bounded backoff retries."""
        expected = int(expected_size) if expected_size is not None else None
        base_bytes = int(job.get("completedBytes", 0))
        attempts = 0
        while True:
            existing = part.stat().st_size if part.exists() else 0
            if expected is not None and existing > expected:
                part.unlink(missing_ok=True)
                existing = 0
            if expected is not None and existing == expected:
                return
            try:
                self._stream(job, url, part, existing, expected, row, base_bytes)
                return
            except DownloadStopped:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code in {401, 403}:
                    raise ValueError(f"Hugging Face denied access (HTTP {exc.code}). Accept the model's terms on huggingface.co and add a token on the Hugging Face page.") from exc
                if exc.code not in RETRYABLE_HTTP_CODES:
                    raise ValueError(f"Hugging Face returned HTTP {exc.code} for {row['name']}") from exc
                error: Exception = exc
            except (OSError, http.client.HTTPException) as exc:  # resets, TLS and timeouts; disk errors arrive as ValueError
                error = exc
            attempts += 1
            if attempts > MAX_NETWORK_RETRIES:
                raise ValueError(f"The connection kept failing ({error}). Progress is saved; press Resume to continue.")
            self._wait_before_retry(job, error, min(2 ** attempts, MAX_RETRY_DELAY_SECONDS))

    # WHY LONG: request, range handling and the write loop must stay together to resume correctly
    def _stream(self, job: dict[str, Any], url: str, part: pathlib.Path, existing: int,
                expected: int | None, row: dict[str, Any], base_bytes: int) -> None:
        headers = {"User-Agent": self._user_agent}
        token = self._token()
        if token:
            headers["Authorization"] = "Bearer " + token
        if existing:
            headers["Range"] = f"bytes={existing}-"
        try:
            response = OPENER.open(urllib.request.Request(url, headers=headers), timeout=REQUEST_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as exc:
            if exc.code != 416 or not existing:
                raise
            part.unlink(missing_ok=True)  # Server rejected the range: the partial file is stale.
            raise ConnectionError("Stale partial file discarded; restarting this file") from exc
        with response:
            appending = bool(existing) and response.status == 206
            range_start = re.match(r"bytes (\d+)-", response.headers.get("Content-Range", ""))
            if appending and not (range_start and int(range_start.group(1)) == existing):
                part.unlink(missing_ok=True)  # appending at another offset would corrupt the file
                raise ConnectionError("The server resumed at the wrong byte; restarting this file")
            downloaded = existing if appending else 0
            match = re.search(r"/([0-9]+)$", response.headers.get("Content-Range", ""))
            length = int(response.headers.get("Content-Length") or 0)
            total = expected or (int(match.group(1)) if match else (downloaded + length if length else None))
            with on_disk(part.open, "ab" if appending else "wb") as output:
                while True:
                    if self._stop_requests.get(job["id"]):
                        on_disk(output.flush)
                        raise DownloadStopped(self._stop_requests[job["id"]])
                    chunk = response.read1(CHUNK_BYTES)  # returns what has arrived, so pause reacts at once
                    if not chunk:
                        break
                    on_disk(output.write, chunk)
                    downloaded += len(chunk)
                    update_progress(job, base_bytes + downloaded, downloaded, total)
                    row["percent"] = job.get("currentPercent") or 0
                    job["message"] = f"Downloading {row['name']}"
                    self._persist(job)
                on_disk(output.flush)
                on_disk(os.fsync, output.fileno())
        size = part.stat().st_size
        if total and size < total:
            raise ConnectionError("Connection closed before the file finished")
        if expected is not None and size != expected:
            part.unlink(missing_ok=True)
            raise ValueError(f"Size mismatch for {row['name']}: expected {expected}, received {size}. The partial file was removed; retry to download it again.")

    def _wait_before_retry(self, job: dict[str, Any], error: Exception, delay: int) -> None:
        job["message"] = f"Connection interrupted ({error}); retrying in {delay}s"
        self._log(f"ModelDownloads._fetch_file: {job['message']}", "WARN")
        self._persist(job, force=True)
        for _ in range(delay * 2):
            self._check_stop(job["id"])
            time.sleep(0.5)


# ===== 3. RUN: what executes when this file is used =====
# (none: this module is imported by StrataManager.py and starts nothing on its own)
