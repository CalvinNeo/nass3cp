"""Whole-file NAS HTTP transfers, serialized over an authenticated nathole tunnel."""

from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request

from .errors import DownloadCancelled, Nass3cpError, UploadCancelled


LOG = logging.getLogger("nass3cp.direct")
BLOCK = 64 * 1024


def _elapsed_ms(start):
    return round((time.monotonic() - start) * 1000)


def _remote_path(handler):
    from .server import ApiError
    try:
        query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True, errors="surrogatepass",
                         max_num_fields=4)
    except ValueError as exc:
        raise ApiError(400, "invalid_path", "invalid file query") from exc
    paths = query.get("path", [])
    if len(paths) != 1 or not paths[0] or len(paths[0]) > 8192:
        raise ApiError(400, "invalid_path", "one file path is required")
    return paths[0]


@contextmanager
def _direct_slot(app):
    from .server import ApiError
    if not app.direct_lock.acquire(blocking=False):
        raise ApiError(409, "direct_busy", "another direct file transfer is in progress")
    try:
        yield
    finally:
        app.direct_lock.release()


def serve_download(handler):
    from .server import ApiError
    app = handler.app
    with _direct_slot(app):
        path = app.resolve_remote(_remote_path(handler), write=False)
        with path.open("rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > app.config.max_file_size:
                raise ApiError(400, "invalid_file", "source is not an allowed regular file")
            started = time.monotonic()
            digest = hashlib.sha256()
            while True:
                if app._stop.is_set():
                    raise ApiError(503, "closing", "NAS service is closing")
                data = source.read(BLOCK)
                if not data:
                    break
                digest.update(data)
            after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ApiError(409, "source_changed", "source changed while preparing the download")
            source.seek(0)
            hash_ms = _elapsed_ms(started)
            handler.send_response(200)
            handler.send_header("Content-Type", "application/octet-stream")
            handler.send_header("Content-Length", str(before.st_size))
            handler.send_header("X-Nass3cp-SHA256", digest.hexdigest())
            handler.send_header("X-Nass3cp-Hash-Ms", str(hash_ms))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.end_headers()
            remaining = before.st_size
            try:
                while remaining and not app._stop.is_set():
                    data = source.read(min(BLOCK, remaining))
                    if not data:
                        break
                    handler.wfile.write(data)
                    remaining -= len(data)
            except (OSError, TimeoutError):
                pass  # The downloader rejects truncated or corrupt content.
            handler.close_connection = True


RESUME_KEY = re.compile(r"^[0-9a-f]{32}$")
RESUME_TTL_SECONDS = 24 * 3600
# Failures that leave a resumable partial file in place for a later attempt.
RESUMABLE_ERRORS = ("incomplete_upload", "closing", "no_space")


def resume_key(path, size, mtime_ns, digest):
    """Derive the stable resume identifier for one file and destination."""
    material = "nass3cp-direct-resume\0%s\0%d\0%d\0%s" % (path, size, mtime_ns, digest)
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _resume_paths(destination, key):
    stem = destination.parent / (".nass3cp-direct-" + key)
    return Path(str(stem) + ".part"), Path(str(stem) + ".json")


def _read_resume_record(record_path):
    try:
        with record_path.open(encoding="utf-8") as handle:
            value = json.loads(handle.read(65536))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_resume_record(record_path, record):
    temporary = record_path.with_name(record_path.name + "." + secrets.token_hex(8))
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(record_path))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _discard_resume(destination, key):
    from .server import ApiError
    part, record_path = _resume_paths(destination, key)
    record = _read_resume_record(record_path)
    if record is None:
        if not part.exists() and not record_path.exists():
            return
        raise ApiError(409, "resume_mismatch", "cannot verify the stored partial upload")
    if record.get("path") != destination.as_posix():
        raise ApiError(409, "resume_mismatch", "the stored partial upload belongs to a different path")
    for path in (part, record_path):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _sweep_stale(directory, ttl):
    """Remove resumable partials that no upload has touched within the TTL."""
    cutoff = time.time() - ttl
    try:
        entries = list(os.scandir(str(directory)))
    except OSError:
        return
    for entry in entries:
        name = entry.name
        if not name.startswith(".nass3cp-direct-") or not name.endswith(".json"):
            continue
        key = name[len(".nass3cp-direct-"):-len(".json")]
        if not RESUME_KEY.fullmatch(key):
            continue
        record_path, part = Path(entry.path), Path(entry.path[:-len(".json")] + ".part")
        try:
            if record_path.stat().st_mtime >= cutoff:
                continue
            if part.exists() and part.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        for path in (part, record_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass


def _resume_query(handler):
    from .server import ApiError
    try:
        query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True, errors="surrogatepass",
                         max_num_fields=4)
    except ValueError as exc:
        raise ApiError(400, "invalid_path", "invalid resume query") from exc
    paths, keys = query.get("path", []), query.get("key", [])
    if len(paths) != 1 or not paths[0] or len(paths[0]) > 8192:
        raise ApiError(400, "invalid_path", "one file path is required")
    if len(keys) != 1 or not RESUME_KEY.fullmatch(keys[0]):
        raise ApiError(400, "invalid_resume", "one resume key is required")
    return paths[0], keys[0]


def resume_state(handler):
    """Report how many bytes of one resumable upload the NAS already holds."""
    from .server import ApiError
    app = handler.app
    requested, key = _resume_query(handler)
    value = {"offset": 0}
    try:
        destination = app.resolve_remote(requested, write=True, overwrite=False)
    except ApiError:
        handler._send_json(200, value)
        return
    part, record_path = _resume_paths(destination, key)
    record = _read_resume_record(record_path)
    if record is not None and record.get("path") == destination.as_posix():
        try:
            stored = part.stat().st_size
        except OSError:
            stored = 0
        size = record.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and 0 < stored <= size:
            value = {"offset": stored, "size": size, "mtime_ns": record.get("mtime_ns"),
                     "sha256": record.get("sha256")}
    handler._send_json(200, value)


def discard_resume(handler):
    """Drop a stored partial upload that will not be resumed."""
    app = handler.app
    requested, key = _resume_query(handler)
    with _direct_slot(app):
        destination = app.resolve_remote(requested, write=True, overwrite=True)
        _discard_resume(destination, key)
    handler._send_json(200, {"status": "discarded"})


def receive_upload(handler):
    with _direct_slot(handler.app):
        result = _store_upload(handler)
    handler._send_json(201, result)


def _store_upload(handler):
    from .server import ApiError
    app = handler.app
    lengths = handler.headers.get_all("Content-Length", [])
    if (handler.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,20}", lengths[0])):
        raise ApiError(400, "invalid_length", "one Content-Length is required")
    length = int(lengths[0])
    digest_header = handler.headers.get_all("X-Nass3cp-SHA256", [])
    if len(digest_header) != 1 or not re.fullmatch(r"[0-9a-f]{64}", digest_header[0]):
        raise ApiError(400, "invalid_digest", "a SHA-256 digest is required")
    raw_mtime = handler.headers.get("X-Nass3cp-Mtime-Ns", "0")
    if not re.fullmatch(r"[0-9]{1,19}", raw_mtime) or int(raw_mtime) > 2**63 - 1:
        raise ApiError(400, "invalid_mtime", "invalid modification time")
    # A resume key opts this upload into keeping its partial file between attempts.
    raw_key = handler.headers.get("X-Nass3cp-Resume-Key")
    offset = 0
    if raw_key is not None:
        raw_offset = handler.headers.get("X-Nass3cp-Resume-Offset", "0")
        if not RESUME_KEY.fullmatch(raw_key) or not re.fullmatch(r"[0-9]{1,20}", raw_offset):
            raise ApiError(400, "invalid_resume", "invalid resume key or offset")
        offset = int(raw_offset)
    total = offset + length
    if total > app.config.max_file_size:
        raise ApiError(413, "file_too_large", "file exceeds max_file_size")
    requested = _remote_path(handler)
    temporary = None
    record_path = None
    keep = False
    timings = {}
    try:
        prepare_started = time.monotonic()
        destination = app.resolve_remote(requested, write=True, overwrite=False)
        digest = hashlib.sha256()
        if raw_key is not None:
            part, record_path = _resume_paths(destination, raw_key)
            _sweep_stale(destination.parent, RESUME_TTL_SECONDS)
            if shutil.disk_usage(str(destination.parent)).free < length:
                raise ApiError(507, "no_space", "not enough free space on the NAS")
            if offset:
                record = _read_resume_record(record_path)
                if (record is None or record.get("path") != destination.as_posix()
                        or record.get("size") != total or record.get("mtime_ns") != int(raw_mtime)
                        or record.get("sha256") != digest_header[0]):
                    _discard_resume(destination, raw_key)
                    raise ApiError(409, "resume_mismatch", "the stored partial upload does not match this file")
                try:
                    if part.stat().st_size != offset:
                        raise OSError("unexpected stored partial size")
                    started = time.monotonic()
                    with part.open("rb") as stored:
                        while True:
                            data = stored.read(BLOCK)
                            if not data:
                                break
                            digest.update(data)
                    timings["nas_rehash_ms"] = _elapsed_ms(started)
                except OSError as exc:
                    _discard_resume(destination, raw_key)
                    raise ApiError(409, "resume_mismatch", "the stored partial upload is unusable") from exc
                handle = part.open("ab")
            else:
                _discard_resume(destination, raw_key)
                handle = part.open("xb")
            temporary = part
        else:
            if shutil.disk_usage(str(destination.parent)).free < length:
                raise ApiError(507, "no_space", "not enough free space on the NAS")
            descriptor, name = tempfile.mkstemp(prefix=".nass3cp-direct-", suffix=".part",
                                                dir=str(destination.parent))
            temporary = Path(name)
            handle = os.fdopen(descriptor, "wb")
        remaining = length
        write_seconds = 0.0
        with handle as output:
            if raw_key is not None:
                _write_resume_record(record_path, {"path": destination.as_posix(), "size": total,
                                                   "mtime_ns": int(raw_mtime), "sha256": digest_header[0],
                                                   "updated_at": time.time()})
            timings["nas_prepare_ms"] = _elapsed_ms(prepare_started)
            while remaining:
                if app._stop.is_set():
                    raise ApiError(503, "closing", "NAS service is closing")
                data = handler.rfile.read(min(BLOCK, remaining))
                if not data:
                    raise ApiError(400, "incomplete_upload", "upload was interrupted")
                started = time.monotonic()
                output.write(data)
                digest.update(data)
                write_seconds += time.monotonic() - started
                remaining -= len(data)
            timings["nas_write_hash_ms"] = round(write_seconds * 1000)
            started = time.monotonic()
            output.flush()
            os.fsync(output.fileno())
            timings["nas_sync_ms"] = _elapsed_ms(started)
        if digest.hexdigest() != digest_header[0]:
            raise ApiError(400, "digest_mismatch", "upload SHA-256 does not match")
        if app.resolve_remote(requested, write=True, overwrite=False) != destination:
            raise ApiError(409, "destination_changed", "destination changed during upload")
        if int(raw_mtime):
            os.utime(str(temporary), ns=(int(raw_mtime), int(raw_mtime)))
        try:
            # Atomically publish without replacing a destination created by another request.
            os.link(str(temporary), str(destination))
        except FileExistsError as exc:
            raise ApiError(409, "destination_exists", "destination already exists") from exc
        return {"status": "complete", "size": total, "sha256": digest.hexdigest(), "timings": timings}
    except ApiError as exc:
        keep = raw_key is not None and exc.code in RESUMABLE_ERRORS
        raise
    except (OSError, ValueError):
        keep = record_path is not None and record_path.exists()
        raise
    finally:
        if temporary is not None:
            if keep and record_path is not None:
                # An interrupted resumable upload stays available for a later attempt.
                record = _read_resume_record(record_path)
                if record is not None:
                    record["updated_at"] = time.time()
                    try:
                        _write_resume_record(record_path, record)
                    except OSError:
                        LOG.warning("Could not refresh direct upload resume metadata")
            else:
                for path in (temporary, record_path):
                    if path is None:
                        continue
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    except OSError:
                        LOG.warning("Could not remove a direct upload temporary file (%s)", path.suffix)


def _error_detail(error):
    """Read the code and message of a NAS error response, then close it."""
    try:
        value = json.loads(error.read(65536).decode("utf-8"))["error"]
        return value.get("code"), value.get("message")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None, None
    finally:
        error.close()


class DirectTransfers:
    def __init__(self, tunnel):
        self.tunnel = tunnel
        self.lock = threading.Lock()
        self._resume_keys = {}

    def link_status(self):
        """Return the tunnel description when the tunnel provides one."""
        getter = getattr(self.tunnel, "link_status", None)
        return getter() if callable(getter) else None

    def watch_transfer(self, observer):
        watch = getattr(self.tunnel, "watch_transfer", None)
        return watch(observer) if callable(watch) else None

    @contextmanager
    def _connection(self, cancel, cancelled, progress):
        progress("waiting for nathole", 0, 0)
        started = time.monotonic()
        while not self.lock.acquire(timeout=0.1):
            if cancel.is_set():
                raise cancelled("Transfer cancelled")
        try:
            if cancel.is_set():
                raise cancelled("Transfer cancelled")
            slot_ms = _elapsed_ms(started)
            started = time.monotonic()
            api = self.tunnel.endpoint(cancel)
            yield api, {"slot_ms": slot_ms, "endpoint_ms": _elapsed_ms(started)}
        except HTTPError as exc:
            if cancel.is_set():
                raise cancelled("Transfer cancelled") from exc
            try:
                message = json.loads(exc.read(65536).decode("utf-8"))["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = "HTTP %d" % exc.code
            finally:
                exc.close()
            raise Nass3cpError("NAS refused the file transfer: %s" % message) from exc
        except (OSError, URLError) as exc:
            if cancel.is_set():
                raise cancelled("Transfer cancelled") from exc
            raise Nass3cpError("nathole file transfer failed; retry the file or select S3") from exc
        finally:
            self.lock.release()

    def download(self, path, destination, progress, cancel):
        with self._connection(cancel, DownloadCancelled, progress) as (api, timings):
            request = Request(api.base_url + "/v1/files?" + urlencode({"path": path}, errors="surrogatepass"),
                              headers={"Authorization": "Bearer " + api.password})
            started = time.monotonic()
            with api.opener.open(request, timeout=60) as response:
                timings["headers_ms"] = _elapsed_ms(started)
                hash_ms = response.headers.get("X-Nass3cp-Hash-Ms", "")
                if re.fullmatch(r"[0-9]{1,12}", hash_ms):
                    timings["nas_hash_ms"] = int(hash_ms)
                raw_size = response.headers.get("Content-Length", "")
                expected = response.headers.get("X-Nass3cp-SHA256", "")
                if not re.fullmatch(r"[0-9]{1,20}", raw_size) or not re.fullmatch(r"[0-9a-f]{64}", expected):
                    raise Nass3cpError("NAS returned invalid direct-download metadata")
                size = int(raw_size)
                target = Path(destination)
                if shutil.disk_usage(str(target.parent)).free < size:
                    raise Nass3cpError("not enough local space for this download")
                digest, received = hashlib.sha256(), 0
                created = False
                progress("nathole payload", 0, size)
                body_started = time.monotonic()
                write_seconds = 0.0
                try:
                    with target.open("xb") as output:
                        created = True
                        while received < size:
                            if cancel.is_set():
                                raise DownloadCancelled("Download cancelled")
                            data = response.read(min(BLOCK, size - received))
                            if not data:
                                raise Nass3cpError("NAS download was interrupted")
                            started = time.monotonic()
                            output.write(data)
                            digest.update(data)
                            write_seconds += time.monotonic() - started
                            received += len(data)
                            progress("download via nathole", received, size)
                    progress("verify download", received, size)
                    if cancel.is_set():
                        raise DownloadCancelled("Download cancelled")
                    if digest.hexdigest() != expected:
                        raise Nass3cpError("NAS download SHA-256 does not match")
                    timings["body_ms"] = _elapsed_ms(body_started)
                    timings["cache_write_hash_ms"] = round(write_seconds * 1000)
                    return timings
                except Exception:
                    if created:
                        try:
                            target.unlink()
                        except FileNotFoundError:
                            pass
                    raise

    def _probe_resume(self, api, path, key):
        """Return the stored partial-upload record, or None when the NAS cannot resume."""
        url = api.base_url + "/v1/files/resume?" + urlencode({"path": path, "key": key}, errors="surrogatepass")
        request = Request(url, headers={"Authorization": "Bearer " + api.password})
        try:
            with api.opener.open(request, timeout=30) as response:
                value = json.loads(response.read(65537).decode("utf-8"))
        except HTTPError as exc:
            exc.close()
            if exc.code == 404:
                # An older NAS has no resume endpoint; upload the whole file instead.
                return None
            raise
        return value if isinstance(value, dict) else None

    def has_resume_state(self, path):
        """Report whether this session knows a stored partial for one destination."""
        return path in self._resume_keys

    def discard(self, path, key=None):
        """Delete the stored partial upload and its state file for one destination.

        Returns True only when the NAS confirms the removal. A key from a folder
        scan takes precedence over the key this session recorded while uploading.
        """
        if not self.lock.acquire(blocking=False):
            return False
        try:
            key = key or self._resume_keys.get(path)
            if key is None or not self._delete_resume(path, key):
                return False
            if self._resume_keys.get(path) == key:
                del self._resume_keys[path]
            return True
        finally:
            self.lock.release()

    def _delete_resume(self, path, key):
        # Opening the tunnel can wait for hole punching; keep a UI action bounded.
        cancel = threading.Event()
        timer = threading.Timer(10.0, cancel.set)
        timer.start()
        try:
            api = self.tunnel.endpoint(cancel)
        except Exception:
            return False
        finally:
            timer.cancel()
        try:
            url = api.base_url + "/v1/files/resume?" + urlencode({"path": path, "key": key}, errors="surrogatepass")
            request = Request(url, method="DELETE", headers={"Authorization": "Bearer " + api.password})
            with api.opener.open(request, timeout=30) as response:
                value = json.loads(response.read(65537).decode("utf-8"))
            return isinstance(value, dict) and value.get("status") == "discarded"
        except HTTPError as exc:
            exc.close()
            return False
        except Exception:
            return False

    def upload(self, source, path, mtime_ns, progress, cancel, on_resume_key=None):
        with self._connection(cancel, UploadCancelled, progress) as (api, timings):
            source = Path(source)
            size = source.stat().st_size
            started = time.monotonic()
            digest = hashlib.sha256()
            with source.open("rb") as handle:
                while True:
                    if cancel.is_set():
                        raise UploadCancelled("Upload cancelled")
                    data = handle.read(BLOCK)
                    if not data:
                        break
                    digest.update(data)
                expected = digest.hexdigest()
                timings["client_hash_ms"] = _elapsed_ms(started)
                key = resume_key(path, size, mtime_ns, expected)
                started = time.monotonic()
                record = self._probe_resume(api, path, key)
                timings["probe_ms"] = _elapsed_ms(started)
                if record is not None:
                    if on_resume_key is not None:
                        on_resume_key(key)
                    else:
                        self._resume_keys[path] = key
                offset = 0
                if record is not None and (record.get("size") == size and record.get("mtime_ns") == mtime_ns
                                           and record.get("sha256") == expected):
                    stored = record.get("offset")
                    if isinstance(stored, int) and not isinstance(stored, bool) and 0 <= stored <= size:
                        offset = stored
                started = time.monotonic()
                for attempt in range(2):
                    handle.seek(offset)
                    progress("nathole payload", offset, size)

                    class Reader:
                        def __init__(self, start):
                            self.sent = start

                        def read(self, amount=BLOCK):
                            if cancel.is_set():
                                raise UploadCancelled("Upload cancelled")
                            value = handle.read(min(amount, BLOCK))
                            self.sent += len(value)
                            progress("upload via nathole", self.sent, size)
                            return value

                    headers = {
                        "Authorization": "Bearer " + api.password,
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size - offset),
                        "X-Nass3cp-SHA256": expected,
                        "X-Nass3cp-Mtime-Ns": str(mtime_ns),
                    }
                    if record is not None:
                        headers["X-Nass3cp-Resume-Key"] = key
                        headers["X-Nass3cp-Resume-Offset"] = str(offset)
                    request = Request(api.base_url + "/v1/files?" + urlencode({"path": path}, errors="surrogatepass"),
                                      method="PUT", data=Reader(offset), headers=headers)
                    try:
                        with api.opener.open(request, timeout=60) as response:
                            value = json.loads(response.read(65537).decode("utf-8"))
                    except HTTPError as exc:
                        code, message = _error_detail(exc)
                        if record is not None and offset and code == "resume_mismatch" and attempt == 0:
                            # The NAS discarded an unusable partial file; start over once.
                            offset = 0
                            continue
                        if cancel.is_set():
                            raise UploadCancelled("Transfer cancelled") from exc
                        raise Nass3cpError("NAS refused the file transfer: %s"
                                           % (message or "HTTP %d" % exc.code)) from exc
                    break
                if (value.get("status") != "complete" or value.get("size") != size
                        or value.get("sha256") != expected):
                    raise Nass3cpError("NAS did not confirm the complete upload")
                timings["put_ms"] = _elapsed_ms(started)
                remote = value.get("timings")
                if isinstance(remote, dict):
                    for name in ("nas_prepare_ms", "nas_rehash_ms", "nas_write_hash_ms", "nas_sync_ms"):
                        duration = remote.get(name)
                        if type(duration) is int and 0 <= duration < 10**12:
                            timings[name] = duration
                if self._resume_keys.get(path) == key:
                    del self._resume_keys[path]
                progress("upload verified", size, size)
                return timings

    def close(self):
        self.tunnel.close()


def link_snapshot(direct_transfers):
    """Return the tunnel description for queue items, or None when unavailable."""
    if direct_transfers is None:
        return None
    try:
        link = direct_transfers.link_status()
    except Exception:
        return None
    return link if isinstance(link, dict) else None


def with_link_snapshot(state, direct_transfers, shared_link):
    """Read the common tunnel once, keeping per-item links for older clients."""
    if direct_transfers is None:
        return state
    entries = [item for item in state["items"] if item["transport"] == "nathole"]
    link = link_snapshot(direct_transfers) if entries else None
    if link is not None:
        if shared_link:
            state["link"] = link
        else:
            for item in entries:
                item["link"] = link
    return state
