"""Browser uploads with one staged file and the verified NAS upload pipeline."""

import json
import posixpath
import re
import secrets
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Mapping, Optional, Tuple

from .browserstate import RateTracker, remove_resume_directory, resume_directory, sweep_resume_root
from .client import ApiClient, download, list_remote_page, upload
from .direct import resume_key, with_link_snapshot
from .errors import Nass3cpError, ProtocolError, UploadCancelled
from .transferstats import TransferStats


MAX_FILES = 1000
TERMINAL = ("complete", "cancelled", "failed", "interrupted")
# A folder scan reads every page of one directory and a bounded number of state files.
SCAN_PAGE_SIZE = 500
SCAN_MAX_PAGES = 40
SCAN_MAX_FILES = 50
SCAN_MAX_STATE_BYTES = 64 * 1024
STATE_NAME = re.compile(r"^\.nass3cp-direct-([0-9a-f]{32})\.json$")


class UploadError(Nass3cpError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _Item:
    def __init__(self, folder: str, name: str, size: int, mtime_ms: int, transport: str = "s3"):
        self.id = secrets.token_hex(16)
        self.folder, self.name = folder, name
        self.path = posixpath.join(folder, name)
        self.size, self.mtime_ms = size, mtime_ms
        self.transport = transport
        self.status, self.phase = "waiting", "Waiting for local file"
        self.received = self.sent = 0
        self.error: Optional[str] = None
        self.created = time.monotonic()
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self.cancelled = threading.Event()
        self.transfer_id: Optional[str] = None
        self.abort_started = False
        self.directory: Any = None
        self.stored = 0
        self.state_key: Optional[str] = None
        self.discarding = False
        self.timings: Dict[str, int] = {}
        self.rate = RateTracker()
        self.performance = TransferStats(upload=True) if transport == "nathole" else None


class _TrackedApi:
    def __init__(self, api: ApiClient, item: _Item, lock: Any):
        self.api, self.item, self.lock = api, item, lock

    def __getattr__(self, name: str) -> Any:
        return getattr(self.api, name)

    def create_upload(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        if self.item.cancelled.is_set():
            raise UploadCancelled("Upload cancelled")
        value = self.api.create_upload(*args, **kwargs)
        with self.lock:
            self.item.transfer_id = value.get("id")
        if self.item.cancelled.is_set():
            self.api.abort(self.item.transfer_id)
            raise UploadCancelled("Upload cancelled")
        return value


class UploadManager:
    def __init__(self, api_factory: Callable[[], ApiClient], jobs: int = 2,
                 inflight: int = 3, transfer_timeout: int = 86400,
                 direct_transfers: Any = None, transports: Any = ("s3",)):
        self.api_factory = api_factory
        self.jobs, self.inflight, self.transfer_timeout = jobs, inflight, transfer_timeout
        self.direct_transfers, self.transports = direct_transfers, transports
        self._condition = threading.Condition(threading.RLock())
        self._items = OrderedDict()  # type: OrderedDict
        # One active file per transfer method, so an S3 upload never waits for a nathole upload.
        self._active = {transport: None for transport in transports}  # type: Dict[str, Optional[_Item]]
        self._worker_threads = {}  # type: Dict[str, threading.Thread]
        self._closed = False
        sweep_resume_root()

    def state(self, shared_link: bool = False) -> Dict[str, Any]:
        with self._condition:
            items = []
            for item in self._items.values():
                elapsed = (item.finished or time.monotonic()) - item.started if item.started else 0
                if item.transport == "nathole":
                    # nathole rows show the current rate, not a lifetime average.
                    speed = item.rate.speed(time.monotonic(), item.sent)
                else:
                    speed = int(item.sent / elapsed) if elapsed > 0 else 0
                value = {
                    "id": item.id, "path": item.path, "name": item.name, "size": item.size,
                    "mtime_ms": item.mtime_ms, "status": item.status, "phase": item.phase,
                    "received": item.received, "sent": item.sent, "error": item.error,
                    "transport": item.transport,
                    "bytes_per_second": speed,
                }
                if item.transport == "nathole":
                    value["stored"] = item.state_key is not None
                    if item.timings:
                        value["timings"] = dict(item.timings)
                    performance = item.performance.snapshot()
                    if performance is not None:
                        value["performance"] = performance
                items.append(value)
            busy = {transport: item is not None for transport, item in self._active.items()}
            state = {"items": items, "concurrency": 1, "busy": any(busy.values()),
                     "busy_transports": busy}
            return with_link_snapshot(state, self.direct_transfers, shared_link)

    def enqueue(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        transport = body.get("transport", self.transports[0])
        if transport not in self.transports or transport == "nathole" and self.direct_transfers is None:
            raise UploadError(400, "The selected transfer method is not available.")
        folder, files = body.get("path"), body.get("files")
        if (not isinstance(folder, str) or not folder or "\x00" in folder
                or len(folder.encode("utf-8", "surrogatepass")) > 8192):
            raise UploadError(400, "Invalid NAS folder path.")
        if body.get("overwrite", False) is not False:
            raise UploadError(400, "Browser uploads do not replace existing files.")
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_FILES:
            raise UploadError(400, "Select between 1 and %d files." % MAX_FILES)
        folder = posixpath.normpath(folder)
        candidates = []
        names = set()
        for record in files:
            if not isinstance(record, dict):
                raise UploadError(400, "Invalid file metadata.")
            name, size, mtime = record.get("name"), record.get("size"), record.get("mtime_ms", 0)
            if (not isinstance(name, str) or not name or name in (".", "..")
                    or re.search(r"[/\\\x00-\x1f\x7f\ud800-\udfff]", name)
                    or len(name.encode("utf-8")) > 255):
                raise UploadError(400, "Invalid filename. Select files, not folders or paths.")
            if (isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= 2**53 - 1
                    or isinstance(mtime, bool) or not isinstance(mtime, int)
                    or not 0 <= mtime <= 9_223_372_036_854):
                raise UploadError(400, "Invalid file size or modification time.")
            if name in names:
                raise UploadError(400, "Select only one file with each name.")
            names.add(name)
            candidates.append(_Item(folder, name, size, mtime, transport))
        with self._condition:
            if self._closed:
                raise UploadError(503, "The local browser service is closing.")
            active = {item.path: item for item in self._items.values() if item.status not in TERMINAL}
            selected = []
            for item in candidates:
                existing = active.get(item.path)
                if existing is not None:
                    if (existing.status != "waiting" or existing.size != item.size
                            or existing.mtime_ms != item.mtime_ms or existing.transport != item.transport):
                        raise UploadError(409, "An upload to this path is already pending: " + item.path)
                    item = existing
                selected.append(item)
            added = sum(item.id not in self._items for item in selected)
            for identifier, item in list(self._items.items()):
                if item.status in TERMINAL and len(self._items) + added > MAX_FILES:
                    del self._items[identifier]
            if len(self._items) + added > MAX_FILES:
                raise UploadError(409, "The upload queue is full. Finish or cancel pending files.")
            for item in selected:
                self._items[item.id] = item
            value = self.state()
            value["enqueued_ids"] = [item.id for item in selected]
            return value

    def _item(self, identifier: str) -> _Item:
        item = self._items.get(identifier)
        if item is None:
            raise UploadError(404, "Upload does not belong to this browser session.")
        return item

    @staticmethod
    def _check_cancelled(item: _Item) -> None:
        if item.cancelled.is_set():
            raise UploadCancelled("Upload cancelled")

    def _finish(self, item: _Item, status: str, phase: str, error: Optional[str] = None) -> None:
        with self._condition:
            item.status, item.phase, item.error = status, phase, error
            item.finished = time.monotonic()
            if status == "complete":
                item.state_key = None
            if self._active.get(item.transport) is item:
                self._active[item.transport] = None
            self._condition.notify_all()

    def receive(self, identifier: str, stream: BinaryIO, length: int) -> Dict[str, Any]:
        with self._condition:
            item = self._item(identifier)
            if self._closed:
                raise UploadError(503, "The local browser service is closing.")
            if item.status != "waiting":
                raise UploadError(409, "This upload is no longer waiting for a file.")
            if length != item.size:
                raise UploadError(400, "File length does not match the queued file.")
            if self._active.get(item.transport) is not None:
                raise UploadError(409, "Another file is being uploaded with this transfer method. "
                                      "Wait for it to finish.")
            self._active[item.transport] = item
            item.status, item.phase = "receiving", "Receiving local file"
            if item.transport == "nathole":
                item.timings["queue_ms"] = round((time.monotonic() - item.created) * 1000)
        directory = None
        handed_off = False
        failure = "Local file was not received. Select it again to retry."
        try:
            api = self.api_factory()
            started = time.monotonic()
            info = api.path_info(item.folder)
            if not info.get("exists") or info.get("type") != "directory":
                raise UploadError(400, "The upload destination must be an existing NAS folder.")
            if api.path_info(item.path).get("exists"):
                raise UploadError(409, "A file or folder with this name already exists on the NAS.")
            if item.transport == "nathole":
                with self._condition:
                    item.timings["path_check_ms"] = round((time.monotonic() - started) * 1000)
            self._check_cancelled(item)
            directory = tempfile.TemporaryDirectory(prefix="nass3cp-browser-upload-")
            if shutil.disk_usage(directory.name).free < item.size:
                raise UploadError(507, "Not enough local temporary disk space for this file.")
            # A NAS filename is never used as a local staging path.
            target = Path(directory.name) / "payload.nass3cp-part"
            read = getattr(stream, "read1", stream.read)
            started = time.monotonic()
            with target.open("wb") as handle:
                remaining = item.size
                while remaining:
                    self._check_cancelled(item)
                    block = read(min(1024 * 1024, remaining))
                    if not block:
                        raise UploadError(400, "Local file transfer was interrupted. Select the file again.")
                    handle.write(block)
                    remaining -= len(block)
                    with self._condition:
                        item.received = item.size - remaining
            with self._condition:
                self._check_cancelled(item)
                if item.transport == "nathole":
                    item.timings["stage_ms"] = round((time.monotonic() - started) * 1000)
                item.directory = directory
                item.status, item.phase = "queued", "Queued for NAS"
                if item.transport not in self._worker_threads:
                    self._worker_threads[item.transport] = threading.Thread(
                        target=self._worker, args=(item.transport,), daemon=True)
                    self._worker_threads[item.transport].start()
                handed_off = True
                self._condition.notify_all()
            return self.state()
        except Exception as exc:
            failure = str(exc)
            if item.cancelled.is_set():
                raise UploadError(409, "Upload cancelled.") from exc
            raise
        finally:
            if not handed_off:
                try:
                    if directory is not None:
                        directory.cleanup()
                finally:
                    if item.cancelled.is_set():
                        self._finish(item, "cancelled", "Cancelled")
                    else:
                        self._finish(item, "failed", "Failed", failure)

    def _worker(self, transport: str) -> None:
        while True:
            with self._condition:
                while True:
                    item = self._active.get(transport)
                    if self._closed:
                        return
                    if item is not None and item.directory is not None:
                        break
                    self._condition.wait()
            self._transfer(item)

    def _transfer(self, item: _Item) -> None:
        status, phase, error = "complete", "Uploaded to NAS", None
        api = None
        try:
            self._check_cancelled(item)
            api = _TrackedApi(self.api_factory(), item, self._condition)
            with self._condition:
                item.started = time.monotonic()

            def progress(label: str, completed: int, total: int) -> None:
                self._check_cancelled(item)
                with self._condition:
                    if item.status == "cancelling":
                        return
                    if label in ("upload to S3", "upload via nathole"):
                        item.status, item.phase = "uploading", "Uploading to NAS"
                        item.sent = max(0, min(completed, item.size))
                        item.rate.add(time.monotonic(), item.sent)
                    elif label == "waiting for nathole":
                        item.status, item.phase = "uploading", "Waiting for nathole"
                    else:
                        item.status, item.phase = "verifying", "Verifying and saving on NAS"

            source = str(Path(item.directory.name) / "payload.nass3cp-part")
            if item.transport == "nathole":
                def remember_key(key: str) -> None:
                    with self._condition:
                        for previous in self._items.values():
                            if previous.path == item.path and previous.state_key == key:
                                previous.state_key = None
                        item.state_key = key

                with item.performance.track(self.direct_transfers, progress) as measured:
                    timings = self.direct_transfers.upload(source, item.path, item.mtime_ms * 1_000_000,
                                                           measured, item.cancelled, on_resume_key=remember_key)
                if timings:
                    with self._condition:
                        item.timings.update(timings)
            else:
                self._upload_resumable(api, item, source, progress)
            item.sent = item.size
        except Exception as exc:
            if item.cancelled.is_set():
                status, phase = "cancelled", "Cancelled"
            else:
                status, phase, error = "failed", "Failed", str(exc)
        finally:
            if item.transport != "nathole":
                if status == "complete":
                    remove_resume_directory(item.id)
                elif status == "cancelled":
                    # Only an explicit cancellation discards the resume state;
                    # a failure keeps the checkpoint and the NAS transfer.
                    if api is not None and item.transfer_id:
                        self._abort(item.transfer_id)
                    remove_resume_directory(item.id)
            try:
                item.directory.cleanup()
            except OSError:
                error = "Could not remove the local temporary upload file."
            finally:
                item.directory = None
                self._finish(item, status, phase, error)

    def _upload_resumable(self, api: Any, item: _Item, source: str, progress: Any) -> None:
        """Upload through the resumable S3 path, falling back for an older NAS."""
        checkpoint = resume_directory(item.id) / "upload.json"
        try:
            upload(api, source, item.path, False, self.jobs, self.transfer_timeout, True, self.inflight,
                   destination_mtime_ns=item.mtime_ms * 1_000_000,
                   resume=True,
                   checkpoint_path=str(checkpoint),
                   resume_identity={"browser_item": item.id},
                   progress_callback=progress, cancel_event=item.cancelled)
        except ProtocolError as exc:
            if "does not support resumable" not in str(exc):
                raise
            # An older NAS only offers the pipeline, so upload the whole file again.
            upload(api, source, item.path, False, self.jobs, self.transfer_timeout, True, self.inflight,
                   destination_mtime_ns=item.mtime_ms * 1_000_000,
                   progress_callback=progress, cancel_event=item.cancelled)

    def _abort(self, identifier: str) -> None:
        try:
            self.api_factory().abort(identifier)
        except Exception:
            pass  # NAS expiry and bucket lifecycle rules also cover disconnection.

    def cancel(self, identifier: str) -> Dict[str, Any]:
        with self._condition:
            item = self._item(identifier)
            if item.status not in TERMINAL:
                item.cancelled.set()
                if item.status == "waiting":
                    item.status, item.phase = "cancelled", "Cancelled"
                    item.finished = time.monotonic()
                else:
                    item.status, item.phase = "cancelling", "Cancelling…"
                if item.transfer_id and not item.abort_started:
                    item.abort_started = True
                    threading.Thread(target=self._abort, args=(item.transfer_id,), daemon=True).start()
                self._condition.notify_all()
            return self.state()

    def resume(self, identifier: str) -> Dict[str, Any]:
        """Reopen a failed or cancelled entry so the same task can be retried."""
        with self._condition:
            item = self._item(identifier)
            if self._closed:
                raise UploadError(503, "The local browser service is closing.")
            if item.status == "complete":
                raise UploadError(409, "A completed upload cannot be resumed.")
            if item.status not in TERMINAL or item.discarding:
                raise UploadError(409, "This upload has not finished yet.")
            item.status, item.phase = "waiting", "Waiting for local file"
            item.error = None
            item.received = 0
            item.sent = item.stored
            item.created = time.monotonic()
            item.started = item.finished = None
            item.timings.clear()
            if item.transport == "nathole":
                item.performance = TransferStats(upload=True)
            item.cancelled = threading.Event()
            item.transfer_id = None
            item.abort_started = False
            item.directory = None
            item.rate = RateTracker()
            self._condition.notify_all()
            return self.state()

    def discard(self, identifier: str) -> Dict[str, Any]:
        """Cancel a finished entry and delete its stored partial and state file on the NAS."""
        with self._condition:
            item = self._item(identifier)
            if item.status == "complete":
                raise UploadError(409, "A completed upload cannot be discarded.")
            if item.status not in TERMINAL or item.discarding:
                raise UploadError(409, "This upload has not finished yet.")
            if item.transport != "nathole" or self.direct_transfers is None or item.state_key is None:
                raise UploadError(409, "This upload has no stored NAS state.")
            if any(other.path == item.path and other.status not in TERMINAL for other in self._items.values()):
                raise UploadError(409, "An upload to this path is still pending.")
            path, key = item.path, item.state_key
            item.discarding = True
        try:
            if not self.direct_transfers.discard(path, key):
                raise UploadError(502, "The stored upload could not be deleted on the NAS. Try again.")
            with self._condition:
                self._items.pop(item.id, None)
                self._condition.notify_all()
                return self.state()
        finally:
            with self._condition:
                item.discarding = False

    def rescan(self, folder: Any) -> Dict[str, Any]:
        """Rebuild interrupted nathole uploads from the state files in one NAS folder."""
        if (not isinstance(folder, str) or not folder or "\x00" in folder
                or len(folder.encode("utf-8", "surrogatepass")) > 8192):
            raise UploadError(400, "Invalid NAS folder path.")
        if "nathole" not in self.transports or self.direct_transfers is None:
            raise UploadError(409, "This connection cannot resume nathole uploads.")
        folder = posixpath.normpath(folder)
        with self._condition:
            if self._closed:
                raise UploadError(503, "The local browser service is closing.")
        api = self.api_factory()
        info = api.path_info(folder)
        if not info.get("exists") or info.get("type") != "directory":
            raise UploadError(400, "The folder to scan must be an existing NAS folder.")
        records, parts, truncated = self._scan_state_files(api, folder)
        restored, skipped, unreadable, problem = [], 0, 0, None
        for key in sorted(records)[:SCAN_MAX_FILES]:
            try:
                content = self._read_state_file(api, records[key])
            except (Nass3cpError, OSError) as exc:
                unreadable += 1
                problem = problem or str(exc)
                continue
            entry = self._restored_entry(folder, key, content, parts.get(key))
            if entry is None:
                skipped += 1
                continue
            restored.append((key,) + entry)
        added = listed = 0
        with self._condition:
            if self._closed:
                raise UploadError(503, "The local browser service is closing.")
            for key, name, size, mtime_ms, offset in restored:
                path = posixpath.join(folder, name)
                existing = next((item for item in self._items.values() if item.path == path), None)
                # An active entry, or one an earlier scan already rebuilt, stays as it is.
                if existing is not None and (existing.status not in TERMINAL
                                             or existing.status == "interrupted"):
                    listed += 1
                    continue
                if existing is not None:
                    del self._items[existing.id]
                if len(self._items) >= MAX_FILES:
                    raise UploadError(409, "The upload queue is full. Finish or cancel pending files.")
                item = _Item(folder, name, size, mtime_ms, "nathole")
                item.state_key = key
                item.status, item.phase = "interrupted", "Interrupted on NAS"
                item.error = "Interrupted upload found on the NAS. Choose the same local file again to resume."
                item.stored = item.sent = offset
                item.finished = time.monotonic()
                self._items[item.id] = item
                added += 1
            value = self.state()
        value["scan"] = {"found": len(records), "added": added, "listed": listed, "skipped": skipped,
                         "unreadable": unreadable, "truncated": truncated or len(records) > SCAN_MAX_FILES,
                         "problem": problem}
        return value

    @staticmethod
    def _scan_state_files(api: Any, folder: str) -> Tuple[Dict[str, str], Dict[str, int], bool]:
        """Collect state files and stored partial sizes across every page of one folder."""
        records: Dict[str, str] = {}
        parts: Dict[str, int] = {}
        cursor = 0
        for _ in range(SCAN_MAX_PAGES):
            page = list_remote_page(api, folder, cursor, SCAN_PAGE_SIZE)
            for entry in page["entries"]:
                if entry["type"] != "file":
                    continue
                name = entry["name"]
                match = STATE_NAME.fullmatch(name)
                if match is not None:
                    if entry["size"] <= SCAN_MAX_STATE_BYTES:
                        records[match.group(1)] = posixpath.join(folder, name)
                elif name.startswith(".nass3cp-direct-") and name.endswith(".part"):
                    key = name[len(".nass3cp-direct-"):-len(".part")]
                    if re.fullmatch(r"[0-9a-f]{32}", key):
                        parts[key] = entry["size"]
            next_cursor = page.get("next_cursor")
            if next_cursor is None:
                return records, parts, False
            cursor = next_cursor
        return records, parts, True

    def _read_state_file(self, api: Any, path: str) -> bytes:
        """Read one small NAS state file through an existing transfer channel."""
        with tempfile.TemporaryDirectory(prefix="nass3cp-browser-scan-") as directory:
            direct = Path(directory) / "state-direct.json"
            try:
                self.direct_transfers.download(path, str(direct), lambda *args: None, threading.Event())
                return direct.read_bytes()
            except Nass3cpError:
                pass  # A busy or unavailable tunnel falls back to the S3 pipeline.
            target = Path(directory) / "state-pipeline.json"
            download(api, path, str(target), False, self.jobs, self.transfer_timeout, True, self.inflight)
            return target.read_bytes()

    @staticmethod
    def _restored_entry(folder: str, key: str, content: bytes,
                         part_size: Any) -> Optional[Tuple[str, int, int, int]]:
        """Validate one stored state record and return the metadata of its queue entry."""
        if part_size is None or len(content) > SCAN_MAX_STATE_BYTES:
            return None
        try:
            record = json.loads(content.decode("utf-8"))
        except (ValueError, UnicodeError):
            return None
        if not isinstance(record, dict):
            return None
        path, size = record.get("path"), record.get("size")
        mtime_ns, digest = record.get("mtime_ns"), record.get("sha256")
        if not isinstance(path, str) or not path or "\x00" in path:
            return None
        name = posixpath.basename(path)
        if (not name or name in (".", "..") or posixpath.join(folder, name) != path
                or re.search(r"[/\\\x00-\x1f\x7f\ud800-\udfff]", name)
                or len(name.encode("utf-8")) > 255):
            return None
        if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= 2**53 - 1:
            return None
        if isinstance(mtime_ns, bool) or not isinstance(mtime_ns, int) or not 0 <= mtime_ns <= 2**63 - 1:
            return None
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        if mtime_ns % 1_000_000 or resume_key(path, size, mtime_ns, digest) != key or part_size > size:
            return None
        return name, size, mtime_ns // 1_000_000, part_size

    def stop(self) -> None:
        with self._condition:
            self._closed = True
            for identifier in self._items:
                self.cancel(identifier)
            self._condition.notify_all()
            while any(item is not None for item in self._active.values()):
                self._condition.wait(timeout=0.5)
        for thread in self._worker_threads.values():
            thread.join()
