import hashlib
import io
import json
import posixpath
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from nass3cp import client
from nass3cp.direct import resume_key
from nass3cp.errors import Nass3cpError, ProtocolError, UploadCancelled
from nass3cp.uploads import UploadError, UploadManager
from test_client import PipelineUploadApi, fake_data_request


class BrowserUploadApi(PipelineUploadApi):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.path = None
        self.mtime_ns = None

    def path_info(self, path):
        if path == "/share":
            return {"exists": True, "type": "directory"}
        return {"exists": path in self.owner.saved, "type": "file"}

    def create_upload(self, path, size, mtime_ns, overwrite, inflight=None, resume=False, resume_id=None):
        if path in self.owner.saved:
            raise ProtocolError("destination exists")
        if overwrite:
            raise AssertionError("browser uploads must preserve existing files")
        self.path, self.mtime_ns = path, mtime_ns
        value = super().create_upload(path, size, mtime_ns, overwrite, inflight,
                                      resume=resume, resume_id=resume_id)
        if self.owner.on_create:
            self.owner.on_create()
        return value

    def urls(self, *args):
        items = super().urls(*args)
        for item in items:
            item["fake_api"] = self
        return items

    def commit(self, *args):
        if self.owner.fail_commit:
            raise ProtocolError("SHA-256 mismatch on NAS")
        value = super().commit(*args)
        self.owner.saved[self.path] = b"".join(self.received[index] for index in sorted(self.received))
        return value

    def abort(self, identifier):
        super().abort(identifier)
        self.objects.clear()


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.saved, self.apis, self.managers = {}, [], []
        self.before_chunk = self.on_create = None
        self.fail_commit = False
        self.staging = tempfile.TemporaryDirectory()
        self.addCleanup(self.staging.cleanup)
        temporary_directory = tempfile.TemporaryDirectory
        self.temp_patch = patch("nass3cp.uploads.tempfile.TemporaryDirectory",
                                side_effect=lambda **kwargs: temporary_directory(dir=self.staging.name, **kwargs))

        def data_request(method, item, data=None, expected=None, attempts=4, progress=None, cancel_event=None):
            if progress:
                progress(1)
            if self.before_chunk:
                self.before_chunk(cancel_event)
            client._check_upload_cancelled(cancel_event)
            return fake_data_request(item["fake_api"])(method, item, data, expected, attempts, progress)

        self.data_patch = patch("nass3cp.client._data_request", side_effect=data_request)
        self.temp_patch.start()
        self.data_patch.start()

    def tearDown(self):
        for manager in self.managers:
            manager.stop()
        self.data_patch.stop()
        self.temp_patch.stop()
        self.assertFalse(list(Path(self.staging.name).iterdir()), "upload staging was not cleaned")

    def factory(self):
        api = BrowserUploadApi(self)
        self.apis.append(api)
        return api

    def manager(self):
        manager = UploadManager(self.factory, jobs=1, inflight=2, transfer_timeout=5)
        self.managers.append(manager)
        return manager

    def enqueue(self, manager, name="报告 & #.txt", size=12):
        return manager.enqueue({"path": "/share", "files": [
            {"name": name, "size": size, "mtime_ms": 1_700_000_000_123},
        ]})["enqueued_ids"][0]

    def wait_for(self, manager, identifier, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            item = next(item for item in manager.state()["items"] if item["id"] == identifier)
            if item["status"] == status:
                return item
            time.sleep(0.01)
        self.fail("upload did not reach %s: %r" % (status, manager.state()))

    def test_multiple_files_use_one_staging_slot_with_progress_and_verified_pipeline(self):
        entered, release = threading.Event(), threading.Event()

        def blocked(cancel_event):
            entered.set()
            self.assertTrue(release.wait(4))

        self.before_chunk = blocked
        manager = self.manager()
        first = self.enqueue(manager)
        empty = self.enqueue(manager, "empty.bin", 0)
        manager.receive(first, io.BytesIO(b"abcdefghijkl"), 12)
        try:
            self.assertTrue(entered.wait(3))
            snapshot = manager.state()
            self.assertTrue(snapshot["busy"])
            self.assertEqual(snapshot["items"][0]["status"], "uploading")
            self.assertEqual(snapshot["items"][0]["sent"], 1)
            self.assertEqual(snapshot["items"][1]["status"], "waiting")
            with self.assertRaises(UploadError) as caught:
                manager.receive(empty, io.BytesIO(b""), 0)
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(len(list(Path(self.staging.name).iterdir())), 1)
        finally:
            release.set()
        self.wait_for(manager, first, "complete")
        self.before_chunk = None
        manager.receive(empty, io.BytesIO(b""), 0)
        self.wait_for(manager, empty, "complete")
        self.assertEqual(self.saved, {"/share/报告 & #.txt": b"abcdefghijkl", "/share/empty.bin": b""})
        transfers = [api for api in self.apis if api.path]
        self.assertEqual(len(transfers), 2)
        self.assertTrue(all(api.mtime_ns == 1_700_000_000_123_000_000 for api in transfers))
        self.assertTrue(all(api.max_objects <= 2 and not api.objects for api in transfers))

    def test_invalid_metadata_cannot_escape_a_folder_or_add_partial_batches(self):
        manager = self.manager()
        invalid = [
            {"name": name, "size": 1} for name in ("../x", "..", "/tmp/file", "a/b", "a\\b", "", "x\x00", "x\n", "\udcff")
        ] + [{"name": "x", "size": value} for value in (-1, True, "1", 2**53)]
        invalid += [{"name": "x", "size": 1, "mtime_ms": value} for value in (-1, True, 2**53)]
        for record in invalid:
            with self.subTest(record=record), self.assertRaises(UploadError):
                manager.enqueue({"path": "/share", "files": [{"name": "valid", "size": 1}, record]})
        for body in ({"path": "", "files": []}, {"path": "/share", "files": "x"},
                     {"path": "/share", "files": [{"name": "x", "size": 1}], "overwrite": True}):
            with self.assertRaises(UploadError):
                manager.enqueue(body)
        self.assertEqual(manager.state()["items"], [])
        self.assertEqual(self.apis, [])

    def test_reselection_reuses_waiting_metadata_and_queue_capacity_is_bounded(self):
        manager = self.manager()
        with patch("nass3cp.uploads.MAX_FILES", 2):
            first = self.enqueue(manager)
            self.assertEqual(self.enqueue(manager), first)
            self.enqueue(manager, "second", 1)
            with self.assertRaises(UploadError):
                self.enqueue(manager, "third", 1)
            manager.cancel(first)
            self.enqueue(manager, "third", 1)
            self.assertEqual(len(manager.state()["items"]), 2)
        with self.assertRaises(UploadError) as caught:
            manager.cancel("f" * 32)
        self.assertEqual(caught.exception.status, 404)

    def test_wrong_length_and_interrupted_body_never_start_a_nas_transfer(self):
        manager = self.manager()
        identifier = self.enqueue(manager)
        with self.assertRaises(UploadError):
            manager.receive(identifier, io.BytesIO(b"short"), 5)
        self.assertEqual(manager.state()["items"][0]["status"], "waiting")
        with self.assertRaises(UploadError):
            manager.receive(identifier, io.BytesIO(b"short"), 12)
        item = self.wait_for(manager, identifier, "failed")
        self.assertIn("interrupted", item["error"])
        self.assertFalse(any(api.path for api in self.apis))
        self.assertFalse(manager.state()["busy"])

    def test_existing_destination_and_missing_folder_fail_before_reading_local_bytes(self):
        manager = self.manager()
        self.saved["/share/exists"] = b"original"
        identifier = self.enqueue(manager, "exists", 1)
        stream = io.BytesIO(b"x")
        with self.assertRaises(UploadError) as caught:
            manager.receive(identifier, stream, 1)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(stream.tell(), 0)
        self.assertEqual(self.saved["/share/exists"], b"original")
        missing = manager.enqueue({"path": "/missing", "files": [{"name": "x", "size": 1}]})["enqueued_ids"][0]
        with self.assertRaises(UploadError):
            manager.receive(missing, stream, 1)
        self.assertFalse(any(api.path for api in self.apis))

    def test_insufficient_temporary_space_fails_without_copying(self):
        manager = self.manager()
        identifier = self.enqueue(manager)
        with patch("nass3cp.uploads.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            with self.assertRaises(UploadError) as caught:
                manager.receive(identifier, io.BytesIO(b"abcdefghijkl"), 12)
        self.assertEqual(caught.exception.status, 507)
        self.assertIn("disk space", self.wait_for(manager, identifier, "failed")["error"])

    def test_cancellation_during_local_copy_cleans_staging_and_releases_slot(self):
        manager = self.manager()
        identifier = self.enqueue(manager)

        class CancellingStream(io.BytesIO):
            def read1(self, size):
                manager.cancel(identifier)
                return super().read1(size)

        with self.assertRaises(UploadError):
            manager.receive(identifier, CancellingStream(b"abcdefghijkl"), 12)
        self.wait_for(manager, identifier, "cancelled")
        self.assertFalse(manager.state()["busy"])
        self.assertFalse(any(api.path for api in self.apis))

    def test_active_cancellation_and_shutdown_abort_nas_and_clean_local_files(self):
        for shutdown in (False, True):
            entered = threading.Event()

            def blocked(event):
                entered.set()
                self.assertTrue(event.wait(4))

            self.before_chunk = blocked
            manager = self.manager()
            identifier = self.enqueue(manager)
            waiting = self.enqueue(manager, "waiting", 1)
            manager.receive(identifier, io.BytesIO(b"abcdefghijkl"), 12)
            self.assertTrue(entered.wait(3))
            if shutdown:
                manager.stop()
            else:
                manager.cancel(waiting)
                manager.cancel(identifier)
            self.wait_for(manager, identifier, "cancelled")
            self.wait_for(manager, waiting, "cancelled")
            self.assertFalse(self.saved)
            self.assertTrue(any(api.aborted for api in self.apis))

    def test_cancel_racing_with_transfer_creation_still_aborts_created_transfer(self):
        manager = self.manager()
        identifier = self.enqueue(manager)
        self.on_create = lambda: manager.cancel(identifier)
        manager.receive(identifier, io.BytesIO(b"abcdefghijkl"), 12)
        self.wait_for(manager, identifier, "cancelled")
        self.assertTrue(any(api.path and api.aborted for api in self.apis))
        self.assertFalse(self.saved)

    def test_nas_checksum_failure_is_not_completion_and_next_file_can_proceed(self):
        manager = self.manager()
        first = self.enqueue(manager)
        self.fail_commit = True
        manager.receive(first, io.BytesIO(b"abcdefghijkl"), 12)
        failed = self.wait_for(manager, first, "failed")
        self.assertIn("SHA-256", failed["error"])
        self.assertFalse(self.saved)
        self.fail_commit = False
        second = self.enqueue(manager, "second", 1)
        manager.receive(second, io.BytesIO(b"x"), 1)
        self.wait_for(manager, second, "complete")
        self.assertEqual(self.saved["/share/second"], b"x")

    def test_nathole_upload_exposes_link_status_and_s3_does_not(self):
        link = {"state": "ready", "coordinator": "127.0.0.1:40000", "endpoint": "127.0.0.1:5000"}

        class FakeDirect:
            def upload(self, source, path, mtime_ns, progress, cancel, on_resume_key=None):
                size = Path(source).stat().st_size
                progress("waiting for nathole", 0, 0)
                progress("nathole payload", 0, size)
                progress("upload via nathole", size, size)

            def link_status(self):
                return link

        class BrokenDirect(FakeDirect):
            def link_status(self):
                raise RuntimeError("unavailable")

        manager = UploadManager(self.factory, direct_transfers=FakeDirect(), transports=("s3", "nathole"))
        self.managers.append(manager)
        identifier = manager.enqueue({"path": "/share", "transport": "nathole", "files": [
            {"name": "direct.bin", "size": 8, "mtime_ms": 1}]})["enqueued_ids"][0]
        manager.receive(identifier, io.BytesIO(b"nathole!"), 8)
        item = self.wait_for(manager, identifier, "complete")
        self.assertEqual(item["transport"], "nathole")
        self.assertEqual(item["link"], link)
        self.assertEqual(item["performance"]["bytes"], 8)
        self.assertTrue(item["performance"]["finished"])
        s3 = self.enqueue(manager, "s3.bin", 1)
        manager.receive(s3, io.BytesIO(b"x"), 1)
        s3_item = self.wait_for(manager, s3, "complete")
        self.assertNotIn("link", s3_item)
        self.assertNotIn("timings", s3_item)
        self.assertNotIn("performance", s3_item)
        broken = UploadManager(self.factory, direct_transfers=BrokenDirect(), transports=("s3", "nathole"))
        self.managers.append(broken)
        identifier = broken.enqueue({"path": "/share", "transport": "nathole", "files": [
            {"name": "broken.bin", "size": 1, "mtime_ms": 1}]})["enqueued_ids"][0]
        broken.receive(identifier, io.BytesIO(b"x"), 1)
        self.assertNotIn("link", self.wait_for(broken, identifier, "complete"))

    def test_nathole_upload_timings_reset_when_a_staged_upload_is_retried(self):
        class TimedDirect:
            def upload(self, source, path, mtime_ns, progress, cancel, on_resume_key=None):
                progress("nathole payload", 1, 4)
                progress("upload via nathole", 3, 4)
                raise Nass3cpError("interrupted")

        direct = TimedDirect()
        manager = UploadManager(self.factory, direct_transfers=direct, transports=("nathole",))
        self.managers.append(manager)
        identifier = self.enqueue(manager, "retry.bin", 4)
        manager.receive(identifier, io.BytesIO(b"data"), 4)
        failed = self.wait_for(manager, identifier, "failed")
        self.assertEqual(set(failed["timings"]), {"queue_ms", "path_check_ms", "stage_ms"})
        self.assertEqual(failed["performance"]["bytes"], 2)
        resumed = manager.resume(identifier)["items"][0]
        self.assertNotIn("timings", resumed)
        self.assertNotIn("performance", resumed)
        with patch.object(direct, "upload", return_value={"put_ms": 10, "nas_sync_ms": 0}):
            manager.receive(identifier, io.BytesIO(b"data"), 4)
            complete = self.wait_for(manager, identifier, "complete")
        self.assertEqual(complete["timings"]["nas_sync_ms"], 0)
        self.assertNotIn("put_ms", failed["timings"])

    def test_s3_and_nathole_uploads_use_independent_slots(self):
        entered, release = threading.Event(), threading.Event()
        finished = []

        class BlockingDirect:
            def upload(self, source, path, mtime_ns, progress, cancel, on_resume_key=None):
                size = Path(source).stat().st_size
                progress("waiting for nathole", 0, 0)
                entered.set()
                if not release.wait(4):
                    raise AssertionError("the blocked nathole upload was never released")
                progress("upload via nathole", size, size)
                finished.append(path)

            def link_status(self):
                return {"state": "ready"}

        manager = UploadManager(self.factory, direct_transfers=BlockingDirect(),
                                transports=("s3", "nathole"))
        self.managers.append(manager)
        direct = manager.enqueue({"path": "/share", "transport": "nathole", "files": [
            {"name": "direct.bin", "size": 8, "mtime_ms": 1}]})["enqueued_ids"][0]
        manager.receive(direct, io.BytesIO(b"nathole!"), 8)
        self.assertTrue(entered.wait(3))
        snapshot = manager.state()
        self.assertTrue(snapshot["busy"])
        self.assertEqual(snapshot["busy_transports"], {"s3": False, "nathole": True})
        # A second file using the same method still waits for that method's slot.
        second = manager.enqueue({"path": "/share", "transport": "nathole", "files": [
            {"name": "direct2.bin", "size": 1, "mtime_ms": 1}]})["enqueued_ids"][0]
        with self.assertRaises(UploadError) as caught:
            manager.receive(second, io.BytesIO(b"x"), 1)
        self.assertEqual(caught.exception.status, 409)
        # An S3 file uses its own slot and completes while nathole is still busy.
        s3 = manager.enqueue({"path": "/share", "transport": "s3", "files": [
            {"name": "s3.bin", "size": 1, "mtime_ms": 1}]})["enqueued_ids"][0]
        manager.receive(s3, io.BytesIO(b"x"), 1)
        self.wait_for(manager, s3, "complete")
        self.assertEqual(self.saved["/share/s3.bin"], b"x")
        self.assertEqual(len(list(Path(self.staging.name).iterdir())), 1)
        release.set()
        self.wait_for(manager, direct, "complete")
        self.assertEqual(finished, ["/share/direct.bin"])

    def test_resume_reopens_the_same_entry_instead_of_creating_a_task(self):
        manager = self.manager()
        identifier = self.enqueue(manager)
        self.fail_commit = True
        manager.receive(identifier, io.BytesIO(b"abcdefghijkl"), 12)
        self.wait_for(manager, identifier, "failed")
        self.fail_commit = False
        state = manager.resume(identifier)
        self.assertEqual(len(state["items"]), 1)
        item = state["items"][0]
        self.assertEqual((item["id"], item["status"], item["phase"], item["error"]),
                         (identifier, "waiting", "Waiting for local file", None))
        manager.receive(identifier, io.BytesIO(b"abcdefghijkl"), 12)
        self.wait_for(manager, identifier, "complete")
        self.assertEqual(len(manager.state()["items"]), 1)
        self.assertEqual(self.saved["/share/报告 & #.txt"], b"abcdefghijkl")

    def test_resume_after_cancellation_uploads_again(self):
        manager = self.manager()
        identifier = self.enqueue(manager)
        manager.cancel(identifier)
        self.wait_for(manager, identifier, "cancelled")
        manager.resume(identifier)
        manager.receive(identifier, io.BytesIO(b"abcdefghijkl"), 12)
        self.wait_for(manager, identifier, "complete")
        self.assertEqual(self.saved["/share/报告 & #.txt"], b"abcdefghijkl")

    def test_resume_rejects_active_completed_and_unknown_entries(self):
        manager = self.manager()
        identifier = self.enqueue(manager)
        with self.assertRaises(UploadError) as caught:
            manager.resume(identifier)
        self.assertEqual(caught.exception.status, 409)
        manager.receive(identifier, io.BytesIO(b"abcdefghijkl"), 12)
        self.wait_for(manager, identifier, "complete")
        with self.assertRaises(UploadError) as caught:
            manager.resume(identifier)
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(UploadError) as caught:
            manager.resume("f" * 32)
        self.assertEqual(caught.exception.status, 404)

    def test_progress_callback_cancellation_before_commit_cannot_save_on_nas(self):
        api = self.factory()
        event = threading.Event()

        def progress(label, completed, total):
            if label == "verify upload":
                event.set()

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.write_bytes(b"data")
            with self.assertRaises(UploadCancelled):
                client.upload(api, str(source), "/share/file", False, 1, 5, True,
                              progress_callback=progress, cancel_event=event)
        self.assertTrue(api.aborted)
        self.assertFalse(self.saved)


class ScanApi:
    """A NAS API stub that lists one folder and reports it as a directory."""

    def __init__(self, folder, entries):
        self.folder, self.entries = folder, entries

    def path_info(self, path):
        if path == self.folder:
            return {"exists": True, "type": "directory"}
        return {"exists": False}

    def list_directory(self, path, cursor=0, limit=500):
        return {"entries": self.entries[cursor:cursor + limit], "next_cursor": None}


class ScanDirect:
    """A nathole stub that serves stored state files and records resumed uploads."""

    def __init__(self, records, failure=None):
        self.records, self.failure, self.uploads = records, failure, []
        self.discards, self.discard_result = [], True

    def download(self, path, destination, progress, cancel):
        if self.failure is not None:
            raise self.failure
        Path(destination).write_bytes(self.records[path])

    def upload(self, source, path, mtime_ns, progress, cancel, on_resume_key=None):
        size = Path(source).stat().st_size
        progress("waiting for nathole", 0, 0)
        progress("upload via nathole", size, size)
        self.uploads.append((path, mtime_ns))

    def link_status(self):
        return {"state": "ready"}

    def discard(self, path, key=None):
        self.discards.append((path, key))
        return self.discard_result


def state_file(name, size):
    return {"name": name, "type": "file", "size": size, "mtime_ns": 1_700_000_000_000_000_000}


class RescanTests(unittest.TestCase):
    FOLDER = "/share"
    NAME = "movie.mkv"
    SIZE = 8
    MTIME_NS = 1_700_000_000_123_000_000
    DIGEST = hashlib.sha256(b"nathole!").hexdigest()

    def setUp(self):
        self.path = posixpath.join(self.FOLDER, self.NAME)
        self.key = resume_key(self.path, self.SIZE, self.MTIME_NS, self.DIGEST)
        self.record = json.dumps({"path": self.path, "size": self.SIZE, "mtime_ns": self.MTIME_NS,
                                  "sha256": self.DIGEST, "updated_at": 1.0}).encode("ascii")
        self.records = {self.state_path(self.key): self.record}
        self.entries = [state_file(self.state_name(self.key), len(self.record)),
                        state_file(self.part_name(self.key), 4),
                        state_file(self.NAME, 0)]

    @staticmethod
    def state_name(key):
        return ".nass3cp-direct-%s.json" % key

    @staticmethod
    def part_name(key):
        return ".nass3cp-direct-%s.part" % key

    def state_path(self, key):
        return posixpath.join(self.FOLDER, self.state_name(key))

    def manager(self, entries=None, failure=None):
        entries = self.entries if entries is None else entries
        self.direct = ScanDirect(self.records, failure)
        manager = UploadManager(lambda: ScanApi(self.FOLDER, entries), direct_transfers=self.direct,
                                transports=("s3", "nathole"))
        self.addCleanup(manager.stop)
        return manager

    def wait_for(self, manager, identifier, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            item = next(item for item in manager.state()["items"] if item["id"] == identifier)
            if item["status"] == status:
                return item
            time.sleep(0.01)
        self.fail("upload did not reach %s: %r" % (status, manager.state()))

    def test_rescan_rebuilds_an_interrupted_upload_and_resumes_the_same_entry(self):
        manager = self.manager()
        value = manager.rescan(self.FOLDER)
        self.assertEqual(value["scan"], {"found": 1, "added": 1, "listed": 0, "skipped": 0,
                                         "unreadable": 0, "truncated": False, "problem": None})
        item = value["items"][0]
        identifier = item["id"]
        self.assertEqual((item["path"], item["name"], item["size"], item["mtime_ms"], item["transport"],
                          item["status"], item["sent"]),
                         (self.path, self.NAME, self.SIZE, self.MTIME_NS // 1_000_000, "nathole",
                          "interrupted", 4))
        self.assertIn("Interrupted", item["error"])
        again = manager.rescan(self.FOLDER)
        self.assertEqual((again["scan"]["added"], again["scan"]["listed"]), (0, 1))
        self.assertEqual([entry["id"] for entry in again["items"]], [identifier])
        state = manager.resume(identifier)
        self.assertEqual((state["items"][0]["status"], state["items"][0]["sent"]), ("waiting", 4))
        manager.receive(identifier, io.BytesIO(b"nathole!"), self.SIZE)
        self.assertFalse(self.wait_for(manager, identifier, "complete")["stored"])
        self.assertEqual(self.direct.uploads, [(self.path, self.MTIME_NS)])

    def test_discard_only_uses_the_key_for_that_queue_item(self):
        manager = self.manager()
        older = manager.rescan(self.FOLDER)["items"][0]["id"]
        newer = manager.enqueue({"path": self.FOLDER, "transport": "nathole", "files": [
            {"name": self.NAME, "size": self.SIZE, "mtime_ms": 10}]})["enqueued_ids"][0]
        with self.assertRaises(UploadError) as caught:
            manager.discard(older)
        self.assertEqual(caught.exception.status, 409)
        self.assertFalse(self.direct.discards)

        def interrupt(source, path, mtime_ns, progress, cancel, on_resume_key):
            on_resume_key("b" * 32)
            raise Nass3cpError("interrupted")

        self.direct.upload = interrupt
        manager.receive(newer, io.BytesIO(b"updated!"), self.SIZE)
        self.assertTrue(self.wait_for(manager, newer, "failed")["stored"])
        manager.discard(older)
        manager.discard(newer)
        self.assertEqual(self.direct.discards, [(self.path, self.key), (self.path, "b" * 32)])

    def test_discard_deletes_the_stored_state_and_removes_the_entry(self):
        manager = self.manager()
        item = manager.rescan(self.FOLDER)["items"][0]
        self.assertIs(item["stored"], True)
        state = manager.discard(item["id"])
        self.assertEqual(state["items"], [])
        self.assertEqual(self.direct.discards, [(self.path, self.key)])

    def test_discard_keeps_the_entry_when_the_nas_cannot_delete_it(self):
        manager = self.manager()
        self.direct.discard_result = False
        identifier = manager.rescan(self.FOLDER)["items"][0]["id"]
        with self.assertRaises(Exception) as error:
            manager.discard(identifier)
        self.assertEqual(getattr(error.exception, "status", None), 502)
        self.assertEqual(manager.state()["items"][0]["status"], "interrupted")

    def test_discard_rejects_active_completed_and_non_nathole_entries(self):
        manager = self.manager()
        identifier = manager.rescan(self.FOLDER)["items"][0]["id"]
        manager.resume(identifier)
        with self.assertRaises(Exception) as error:
            manager.discard(identifier)
        self.assertEqual(getattr(error.exception, "status", None), 409)
        self.assertEqual(self.direct.discards, [])

    def test_rescan_skips_state_files_that_cannot_resume(self):
        wrong_key, broken_key = "b" * 32, "c" * 32
        outside = "/elsewhere/movie.mkv"
        outside_key = resume_key(outside, self.SIZE, self.MTIME_NS, self.DIGEST)
        self.records = dict(self.records)
        self.records[self.state_path(wrong_key)] = self.record
        self.records[self.state_path(outside_key)] = json.dumps(
            {"path": outside, "size": self.SIZE, "mtime_ns": self.MTIME_NS,
             "sha256": self.DIGEST}).encode("ascii")
        self.records[self.state_path(broken_key)] = b"{not json"
        entries = [state_file(self.state_name(wrong_key), len(self.record)),
                   state_file(self.part_name(wrong_key), 4),
                   state_file(self.state_name(outside_key), 200),
                   state_file(self.part_name(outside_key), 4),
                   state_file(self.state_name(broken_key), 9),
                   state_file(self.part_name(broken_key), 4),
                   state_file(self.state_name(self.key), len(self.record))]
        manager = self.manager(entries)
        value = manager.rescan(self.FOLDER)
        self.assertEqual(value["items"], [])
        self.assertEqual((value["scan"]["found"], value["scan"]["added"], value["scan"]["skipped"]),
                         (4, 0, 4))

    def test_rescan_needs_nathole_and_reports_state_files_it_cannot_read(self):
        s3_only = UploadManager(lambda: ScanApi(self.FOLDER, self.entries))
        self.addCleanup(s3_only.stop)
        with self.assertRaises(UploadError) as caught:
            s3_only.rescan("")
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(UploadError) as caught:
            s3_only.rescan(self.FOLDER)
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(UploadError) as caught:
            self.manager().rescan("/missing")
        self.assertEqual(caught.exception.status, 400)

        # A busy tunnel falls back to the S3 pipeline for the small state file.
        manager = self.manager(failure=Nass3cpError("another direct file transfer is in progress"))
        with patch("nass3cp.uploads.download") as pipeline:
            pipeline.side_effect = lambda api, source, destination, *args, **kwargs: Path(
                destination).write_bytes(self.record)
            value = manager.rescan(self.FOLDER)
        self.assertEqual(value["scan"]["added"], 1)
        self.assertEqual(pipeline.call_count, 1)

        # A state file that no channel can read is reported without failing the scan.
        unreadable = self.manager(failure=Nass3cpError("another direct file transfer is in progress"))
        with patch("nass3cp.uploads.download", side_effect=Nass3cpError("NAS refused the file transfer")):
            value = unreadable.rescan(self.FOLDER)
        self.assertEqual((value["items"], value["scan"]["added"], value["scan"]["unreadable"]), ([], 0, 1))
        self.assertIn("NAS refused", value["scan"]["problem"])


if __name__ == "__main__":
    unittest.main()
