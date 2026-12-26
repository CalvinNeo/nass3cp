import hashlib
import gzip
import http.client
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from nass3cp.config import S3Config, SearchConfig, ServerConfig
from nass3cp.browse import BrowserServer
from nass3cp import client, recursive
from nass3cp.client import ApiClient
from nass3cp.errors import AuthenticationError, ProtocolError
from nass3cp.s3 import PresignedRequest
from nass3cp.server import (
    ApiError,
    Nass3cpHTTPServer,
    RequestHandler,
    ServerApp,
    TransferStore,
    _birthtime_ns,
    check_s3,
)


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.max_objects = 0
        self.fail_deletes = False

    def put_chunk(self, transfer_id, index, data):
        self.objects[(transfer_id, index)] = data
        self.max_objects = max(self.max_objects, len(self.objects))

    def get_chunk(self, transfer_id, index):
        try:
            return io.BytesIO(self.objects[(transfer_id, index)])
        except KeyError as exc:
            raise OSError("missing fake object") from exc

    def delete_chunk(self, transfer_id, index, timeout=None):
        if self.fail_deletes:
            raise OSError("simulated delete failure")
        self.objects.pop((transfer_id, index), None)

    def presign_chunk(self, method, transfer_id, index, content_length=None):
        return PresignedRequest(
            url="https://s3.example.test/%s/%d" % (transfer_id, index),
            headers={},
        )

    def cleanup(self, transfer_id, chunks):
        for index in range(chunks):
            self.objects.pop((transfer_id, index), None)
        return []


class ServerTransferTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.root = self.base / "root"
        self.root.mkdir()
        s3 = S3Config(
            endpoint="https://s3.example.test",
            bucket="bucket",
            region="region",
            access_key_id="access",
            secret_access_key="secret",
            session_token=None,
            prefix="relay",
            addressing_style="virtual",
            url_ttl_seconds=900,
            put_headers={},
        )
        config = ServerConfig(
            listen="127.0.0.1",
            port=9443,
            tls_enabled=False,
            cert_file=self.base / "cert.pem",
            key_file=self.base / "key.pem",
            auth_password_sha256=hashlib.sha256(b"password").hexdigest(),
            allowed_roots=[self.root.resolve()],
            state_dir=self.base / "state",
            chunk_size=4,
            transfer_ttl_seconds=3600,
            max_file_size=1024,
            s3=s3,
        )
        self.app = ServerApp(config)
        self.fake = FakeS3()
        self.app.s3 = self.fake
        self.app.start_worker = lambda function, *args: None

    def tearDown(self):
        self.app.stop()
        self.temporary.cleanup()

    def wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("condition was not met before timeout")

    def test_upload_is_verified_and_atomically_installed(self):
        content = b"abcdefghij"
        state = self.app.create_upload(
            {"path": "dest.bin", "size": len(content), "mtime_ns": 123456789, "overwrite": False}
        )
        transfer_id = state["id"]
        for index in range(state["chunks"]):
            start = index * state["chunk_size"]
            self.fake.objects[(transfer_id, index)] = content[start : start + state["chunk_size"]]
        self.app.store.transition(
            transfer_id,
            ("awaiting_upload",),
            "receiving",
            sha256=hashlib.sha256(content).hexdigest(),
        )

        self.app._receive_upload(transfer_id)

        self.assertEqual((self.root / "dest.bin").read_bytes(), content)
        self.assertEqual(self.app.store.get(transfer_id)["status"], "complete")
        self.assertFalse(self.fake.objects)
        self.assertFalse(list(self.root.glob(".nass3cp-*.part")))

    def test_pipeline_upload_verifies_and_deletes_each_chunk(self):
        content = b"abcdefghijklmnopqrstuvwxyz"
        state = self.app.create_upload(
            {
                "path": "pipeline.bin",
                "size": len(content),
                "mtime_ns": 123456789,
                "overwrite": False,
                "inflight": 3,
            }
        )
        transfer_id = state["id"]
        worker = threading.Thread(
            target=self.app._receive_upload_pipeline,
            args=(transfer_id,),
            daemon=True,
        )
        worker.start()

        for index in range(state["chunks"]):
            while index - self.app.store.get(transfer_id)["chunks_consumed"] >= 3:
                time.sleep(0.01)
            start = index * state["chunk_size"]
            data = content[start : start + state["chunk_size"]]
            self.fake.put_chunk(transfer_id, index, data)
            self.app.announce_upload_chunk(
                transfer_id,
                index,
                {"sha256": hashlib.sha256(data).hexdigest()},
            )

        self.app.commit_upload(
            transfer_id,
            {"sha256": hashlib.sha256(content).hexdigest()},
        )
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual((self.root / "pipeline.bin").read_bytes(), content)
        finished = self.app.store.get(transfer_id)
        self.assertEqual(finished["status"], "complete")
        self.assertEqual(finished["chunks_consumed"], state["chunks"])
        self.assertLessEqual(self.fake.max_objects, 3)
        self.assertFalse(self.fake.objects)

    def test_compressed_pipeline_upload_is_decoded_and_verified(self):
        content = b"compressible recursive payload\n" * 20
        encoded = gzip.compress(content, compresslevel=6, mtime=0)
        state = self.app.create_upload(
            {
                "path": "compressed.txt",
                "size": len(encoded),
                "decoded_size": len(content),
                "compression": "gzip",
                "mtime_ns": 123456789,
                "overwrite": False,
                "inflight": 3,
            }
        )
        transfer_id = state["id"]
        worker = threading.Thread(
            target=self.app._receive_upload_pipeline,
            args=(transfer_id,),
            daemon=True,
        )
        worker.start()

        for index in range(state["chunks"]):
            while index - self.app.store.get(transfer_id)["chunks_consumed"] >= 3:
                time.sleep(0.01)
            start = index * state["chunk_size"]
            data = encoded[start : start + state["chunk_size"]]
            self.fake.put_chunk(transfer_id, index, data)
            self.app.announce_upload_chunk(
                transfer_id,
                index,
                {"sha256": hashlib.sha256(data).hexdigest()},
            )

        self.app.commit_upload(
            transfer_id,
            {
                "sha256": hashlib.sha256(encoded).hexdigest(),
                "decoded_sha256": hashlib.sha256(content).hexdigest(),
            },
        )
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual((self.root / "compressed.txt").read_bytes(), content)
        finished = self.app.store.get(transfer_id)
        self.assertEqual(finished["status"], "complete")
        self.assertEqual(finished["decoded_sha256"], hashlib.sha256(content).hexdigest())
        self.assertLessEqual(self.fake.max_objects, 3)
        self.assertFalse(self.fake.objects)

    def test_pipeline_upload_url_window_is_enforced(self):
        state = self.app.create_upload(
            {
                "path": "pipeline.bin",
                "size": 16,
                "overwrite": False,
                "inflight": 3,
            }
        )
        with self.assertRaises(ApiError) as caught:
            self.app.urls(state["id"], 0, 4)
        self.assertEqual(caught.exception.code, "inflight_limit")

    def test_pipeline_upload_rejects_a_bad_chunk_digest(self):
        state = self.app.create_upload(
            {
                "path": "bad-pipeline.bin",
                "size": 4,
                "overwrite": False,
                "inflight": 3,
            }
        )
        transfer_id = state["id"]
        worker = threading.Thread(
            target=self.app._receive_upload_pipeline,
            args=(transfer_id,),
            daemon=True,
        )
        with self.assertLogs("nass3cp.server", level="ERROR"):
            worker.start()
            self.fake.put_chunk(transfer_id, 0, b"data")
            self.app.announce_upload_chunk(
                transfer_id,
                0,
                {"sha256": hashlib.sha256(b"evil").hexdigest()},
            )
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(self.app.store.get(transfer_id)["status"], "error")
        self.assertFalse((self.root / "bad-pipeline.bin").exists())
        self.assertFalse(self.fake.objects)

    def test_pipeline_upload_does_not_release_slot_when_delete_fails(self):
        state = self.app.create_upload(
            {
                "path": "delete-failure.bin",
                "size": 4,
                "overwrite": False,
                "inflight": 3,
            }
        )
        transfer_id = state["id"]
        worker = threading.Thread(
            target=self.app._receive_upload_pipeline,
            args=(transfer_id,),
            daemon=True,
        )
        self.fake.put_chunk(transfer_id, 0, b"data")
        self.fake.fail_deletes = True
        with self.assertLogs("nass3cp.server", level="ERROR"), mock.patch(
            "nass3cp.server.time.sleep", return_value=None
        ):
            worker.start()
            self.app.announce_upload_chunk(
                transfer_id,
                0,
                {"sha256": hashlib.sha256(b"data").hexdigest()},
            )
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        failed = self.app.store.get(transfer_id)
        self.assertEqual(failed["status"], "error")
        self.assertEqual(failed["chunks_consumed"], 0)
        self.assertFalse(failed["objects_cleaned"])
        self.assertIn((transfer_id, 0), self.fake.objects)
        self.assertFalse((self.root / "delete-failure.bin").exists())

    def test_bad_upload_digest_does_not_replace_destination(self):
        destination = self.root / "dest.bin"
        destination.write_bytes(b"original")
        state = self.app.create_upload(
            {"path": "dest.bin", "size": 4, "overwrite": True}
        )
        transfer_id = state["id"]
        self.fake.objects[(transfer_id, 0)] = b"data"
        self.app.store.transition(
            transfer_id, ("awaiting_upload",), "receiving", sha256="0" * 64
        )

        with self.assertLogs("nass3cp.server", level="ERROR"):
            self.app._receive_upload(transfer_id)

        self.assertEqual(destination.read_bytes(), b"original")
        self.assertEqual(self.app.store.get(transfer_id)["status"], "error")

    def test_download_is_split_and_hashed(self):
        content = b"0123456789"
        source = self.root / "source.bin"
        source.write_bytes(content)
        state = self.app.create_download({"path": "source.bin"})

        self.app._prepare_download(state["id"])

        finished = self.app.store.get(state["id"])
        self.assertEqual(finished["status"], "ready")
        self.assertEqual(finished["sha256"], hashlib.sha256(content).hexdigest())
        self.assertEqual(
            b"".join(self.fake.objects[(state["id"], index)] for index in range(3)),
            content,
        )

    def test_pipeline_download_refills_only_after_verified_ack(self):
        content = b"abcdefghijklmnopqrstuvwxyz"
        source = self.root / "pipeline-source.bin"
        source.write_bytes(content)
        state = self.app.create_download({"path": source.name, "inflight": 3})
        transfer_id = state["id"]
        worker = threading.Thread(
            target=self.app._prepare_download,
            args=(transfer_id,),
            daemon=True,
        )
        worker.start()

        for index in range(state["chunks"]):
            self.wait_until(
                lambda current=index: self.app.store.get(transfer_id)["chunks_staged"]
                > current
                or self.app.store.get(transfer_id)["status"] == "error"
            )
            current = self.app.store.get(transfer_id)
            self.assertNotEqual(current["status"], "error")
            item = self.app.urls(transfer_id, index, 1)["items"][0]
            data = self.fake.objects[(transfer_id, index)]
            digest = hashlib.sha256(data).hexdigest()
            self.assertEqual(item["sha256"], digest)
            self.app.acknowledge_download_chunk(
                transfer_id,
                index,
                {"sha256": digest},
            )
            self.assertNotIn((transfer_id, index), self.fake.objects)

        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        prepared = self.app.store.get(transfer_id)
        self.assertEqual(prepared["status"], "ready")
        self.assertEqual(prepared["sha256"], hashlib.sha256(content).hexdigest())
        self.assertLessEqual(self.fake.max_objects, 3)
        finished = self.app.acknowledge_download(transfer_id)
        self.assertEqual(finished["status"], "complete")
        self.assertTrue(finished["objects_cleaned"])

    def test_paths_outside_roots_are_rejected(self):
        outside = self.base / "outside.bin"
        outside.write_bytes(b"secret")
        with self.assertRaises(ApiError) as caught:
            self.app.create_download({"path": str(outside)})
        self.assertEqual(caught.exception.code, "path_not_allowed")

    def test_list_directory_is_sorted_and_paginated(self):
        (self.root / "zeta.bin").write_bytes(b"1234")
        (self.root / "Alpha").mkdir()
        (self.root / "middle.txt").write_bytes(b"x")

        first = self.app.list_directory({"path": ".", "cursor": 0, "limit": 2})
        second = self.app.list_directory(
            {"path": ".", "cursor": first["next_cursor"], "limit": 2}
        )
        entries = first["entries"] + second["entries"]

        self.assertEqual([entry["name"] for entry in entries], ["Alpha", "middle.txt", "zeta.bin"])
        self.assertEqual(entries[0]["type"], "directory")
        self.assertIsNone(entries[0]["size"])
        self.assertEqual(entries[1]["type"], "file")
        self.assertEqual(entries[1]["size"], 1)
        self.assertEqual(first["next_cursor"], 2)
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(first["total"], 3)

    def test_list_directory_rejects_paths_outside_roots(self):
        with self.assertRaises(ApiError) as caught:
            self.app.list_directory({"path": str(self.base), "cursor": 0, "limit": 10})
        self.assertEqual(caught.exception.code, "path_not_allowed")

    def test_listing_creation_time_and_navigation_stay_within_allowed_roots(self):
        folder = self.root / "nested"
        folder.mkdir()
        item = folder / "file.txt"
        item.write_text("contents")
        listing = self.app.list_directory({"path": "nested"})
        self.assertEqual(listing["resolved_path"], folder.resolve().as_posix())
        self.assertEqual(listing["parent_path"], self.root.resolve().as_posix())
        self.assertEqual(listing["roots"], [self.root.resolve().as_posix()])
        self.assertEqual(listing["entries"][0]["birthtime_ns"], _birthtime_ns(item.stat()))
        self.assertEqual(listing["entries"][0]["mtime_ns"], item.stat().st_mtime_ns)
        self.assertIsNone(self.app.list_directory({"path": "."})["parent_path"])

    def test_creation_time_uses_birthtime_and_never_unix_ctime(self):
        with mock.patch("nass3cp.server.os.name", "posix"):
            self.assertIsNone(_birthtime_ns(SimpleNamespace(st_ctime_ns=999)))
            self.assertEqual(_birthtime_ns(SimpleNamespace(st_birthtime=1.5)), 1_500_000_000)
            self.assertEqual(_birthtime_ns(SimpleNamespace(st_birthtime_ns=123)), 123)
        with mock.patch("nass3cp.server.os.name", "nt"):
            self.assertEqual(_birthtime_ns(SimpleNamespace(st_ctime_ns=456)), 456)
            self.assertEqual(_birthtime_ns(SimpleNamespace(st_birthtime_ns=123, st_ctime_ns=456)), 123)

    def test_browser_reads_real_nas_api_and_respects_root_boundaries_without_s3(self):
        from http.cookies import SimpleCookie
        from urllib.parse import urlencode

        (self.root / "nested").mkdir()
        (self.root / "nested" / "photo.jpg").write_bytes(b"image")
        nas = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        nas_thread = threading.Thread(target=nas.serve_forever, daemon=True)
        nas_thread.start()
        api = ApiClient("http://127.0.0.1:%d" % nas.server_port, "password", timeout=5)
        browser = BrowserServer(api, ".", port=0)
        browser_thread = threading.Thread(target=browser.serve_forever, daemon=True)
        browser_thread.start()
        connection = http.client.HTTPConnection("127.0.0.1", browser.server_port, timeout=5)
        try:
            with mock.patch.object(self.app, "s3") as s3:
                connection.request("GET", "/?token=" + browser.launch_token)
                response = connection.getresponse()
                response.read()
                cookie = SimpleCookie(response.getheader("Set-Cookie"))
                headers = {"Cookie": "%s=%s" % (browser.cookie_name, cookie[browser.cookie_name].value)}
                connection.request("GET", "/?path=nested", headers=headers)
                response = connection.getresponse()
                body = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
                self.assertIn("photo.jpg", body)
                self.assertIn("5 B", body)
                connection.request("GET", "/?" + urlencode({"path": str(self.base)}), headers=headers)
                response = connection.getresponse()
                body = response.read().decode("utf-8")
                self.assertEqual(response.status, 502)
                self.assertIn("outside allowed roots", body)
                self.assertFalse(s3.mock_calls)
        finally:
            connection.close()
            browser.shutdown()
            browser.server_close()
            browser_thread.join(timeout=5)
            nas.shutdown()
            nas.server_close()
            nas_thread.join(timeout=5)

    def test_search_http_api_auth_progress_cancel_and_boundaries_without_s3(self):
        (self.root / "subfolder").mkdir()
        (self.root / "subfolder" / "中文报告.pdf").write_bytes(b"report")
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = "http://127.0.0.1:%d" % server.server_port
        api = ApiClient(base_url, "password", timeout=5)
        try:
            with mock.patch.object(self.app, "s3") as s3:
                with self.assertRaises(AuthenticationError):
                    ApiClient(base_url, "wrong").start_search(".", "报告")
                self.assertIsNone(self.app.searches._active)
                with self.assertRaises(ProtocolError):
                    api.start_search(str(self.base), "报告")
                search = api.start_search(".", r"报告\.pdf$", regex=True)
                api.check_authenticated()
                self.wait_until(lambda: api.search_state(search["id"])["status"] == "completed")
                result = api.search_state(search["id"])
                self.assertEqual(result["results"][0]["relative_path"], "subfolder/中文报告.pdf")
                self.assertEqual(result["estimated_percent"], 100)
                self.app.searches.settings = SearchConfig(entries_per_second=1)
                search = api.start_search(".", "报告")
                api.cancel_search(search["id"])
                self.wait_until(lambda: api.search_state(search["id"])["status"] == "cancelled")
                self.assertFalse(s3.mock_calls)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_path_info_and_recursive_directory_creation(self):
        self.assertEqual(self.app.path_info({"path": "missing"}), {"exists": False})

        created = self.app.ensure_directory({"path": "one/two"})
        self.assertTrue(created["created"])
        self.assertTrue((self.root / "one" / "two").is_dir())
        self.assertEqual(
            self.app.path_info({"path": "one/two"})["type"],
            "directory",
        )
        self.assertFalse(self.app.ensure_directory({"path": "one/two"})["created"])

        conflict = self.root / "conflict"
        conflict.write_bytes(b"file")
        with self.assertRaises(ApiError) as caught:
            self.app.ensure_directory({"path": "conflict"})
        self.assertEqual(caught.exception.code, "path_conflict")

    def test_recursive_metadata_and_transfers_do_not_follow_symbolic_links(self):
        target = self.root / "target.bin"
        target.write_bytes(b"target")
        link = self.root / "linked.bin"
        try:
            link.symlink_to(target)
        except (NotImplementedError, OSError) as exc:
            self.skipTest("symbolic links are unavailable: %s" % exc)

        self.assertEqual(self.app.path_info({"path": "linked.bin"})["type"], "other")
        with self.assertRaises(ApiError) as caught:
            self.app.create_download({"path": "linked.bin", "inflight": 3})
        self.assertEqual(caught.exception.code, "not_found")

    def test_transfer_store_retries_a_transient_windows_replace_failure(self):
        original_replace = os.replace
        attempts = []

        def flaky_replace(source, destination):
            attempts.append((source, destination))
            if len(attempts) == 1:
                raise PermissionError("temporarily locked")
            return original_replace(source, destination)

        with mock.patch("nass3cp.server.os.replace", side_effect=flaky_replace), mock.patch(
            "nass3cp.server.time.sleep"
        ):
            store = TransferStore(self.base / "retry-state")
            state = store.create({"status": "ready"})

        self.assertEqual(store.get(state["id"])["status"], "ready")
        self.assertEqual(len(attempts), 2)

    def test_expired_download_cleanup_retries_after_delete_failure_and_restart(self):
        source = self.root / "cleanup-retry.bin"
        source.write_bytes(b"abcdefgh")

        for pipeline in (True, False):
            with self.subTest(pipeline=pipeline):
                request = {"path": source.name}
                if pipeline:
                    request["inflight"] = 2
                state = self.app.create_download(request)
                transfer_id = state["id"]
                if pipeline:
                    self.app._prepare_download_pipeline(transfer_id)
                else:
                    self.app._prepare_download(transfer_id)
                expired_at = time.time() - self.app.config.transfer_ttl_seconds - 1
                with mock.patch("nass3cp.server.time.time", return_value=expired_at):
                    self.app.store.update(transfer_id, status="error")

                failure = (mock.patch.object(self.fake, "delete_chunk", side_effect=OSError("S3 unavailable"))
                           if pipeline else mock.patch.object(self.fake, "cleanup", return_value=["S3 unavailable"]))
                with failure, mock.patch("nass3cp.server.time.sleep"), self.assertLogs("nass3cp.server", level="WARNING"):
                    for _ in range(2):
                        with mock.patch.object(self.app._stop, "wait", side_effect=[False, True]):
                            self.app.janitor()
                        retained = self.app.store.get(transfer_id)
                        self.assertFalse(retained["objects_cleaned"])
                        self.assertEqual(retained["updated_at"], expired_at)
                        self.assertTrue(self.fake.objects)

                # Failed cleanup must also remain discoverable after a restart.
                restarted = ServerApp(self.app.config)
                restarted.s3 = self.fake
                try:
                    self.assertFalse(restarted.store.get(transfer_id)["objects_cleaned"])
                    with mock.patch.object(restarted._stop, "wait", side_effect=[False, True]):
                        restarted.janitor()
                    self.assertFalse(self.fake.objects)
                    self.assertNotIn(transfer_id, [item["id"] for item in restarted.store.all()])
                    self.assertFalse((restarted.store.directory / (transfer_id + ".json")).exists())
                finally:
                    restarted.stop()
                self.app.store.remove(transfer_id)

    def test_pipeline_download_abort_cleans_remaining_cloud_chunks(self):
        source = self.root / "cancel-download.bin"
        source.write_bytes(b"abcdefghijklmnop")
        state = self.app.create_download({"path": source.name, "inflight": 2})
        transfer_id = state["id"]
        worker = threading.Thread(target=self.app._prepare_download_pipeline, args=(transfer_id,), daemon=True)
        with self.assertLogs("nass3cp.server", level="ERROR"):
            worker.start()
            self.wait_until(lambda: self.app.store.get(transfer_id)["chunks_staged"] == 2)
            self.app.acknowledge_download_chunk(transfer_id, 0, {"sha256": hashlib.sha256(b"abcd").hexdigest()})
            self.assertNotIn((transfer_id, 0), self.fake.objects)
            self.wait_until(lambda: self.app.store.get(transfer_id)["chunks_staged"] == 3)
            self.app.abort(transfer_id)
            worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.fake.objects)
        self.assertTrue(self.app.store.get(transfer_id)["objects_cleaned"])
        self.assertEqual(source.read_bytes(), b"abcdefghijklmnop")

    def test_pipeline_download_ack_survives_a_failing_relay_delete(self):
        source = self.root / "slow-relay.bin"
        source.write_bytes(b"abcdefgh")
        state = self.app.create_download({"path": source.name, "inflight": 2})
        transfer_id = state["id"]
        self.app._prepare_download_pipeline(transfer_id)

        with mock.patch.object(
            self.fake, "delete_chunk", side_effect=OSError("relay unavailable")
        ), mock.patch("nass3cp.server.time.sleep"), self.assertLogs(
            "nass3cp.server", level="WARNING"
        ):
            acknowledged = self.app.acknowledge_download_chunk(
                transfer_id, 0, {"sha256": hashlib.sha256(b"abcd").hexdigest()}
            )

        self.assertEqual(acknowledged["status"], "ready")
        self.assertEqual(acknowledged["chunks_consumed"], 1)
        self.assertFalse(acknowledged["objects_cleaned"])
        self.assertIn((transfer_id, 0), self.fake.objects)
        self.assertEqual(self.app.store.get(transfer_id)["pending_deletes"], [0])

        # Transfer cleanup still removes the retained relay object.
        self.assertTrue(self.app._cleanup_state_objects(self.app.store.get(transfer_id)))
        self.assertFalse(self.fake.objects)
        self.assertEqual(self.app.store.get(transfer_id)["pending_deletes"], [])

    def test_abort_waits_for_an_acknowledgement_in_flight(self):
        source = self.root / "racing-ack.bin"
        source.write_bytes(b"abcdefgh")
        state = self.app.create_download({"path": source.name, "inflight": 2})
        transfer_id = state["id"]
        self.app._prepare_download_pipeline(transfer_id)

        entered = threading.Event()
        release = threading.Event()
        real_delete = self.fake.delete_chunk

        def blocking_delete(current_transfer, index, timeout=None):
            entered.set()
            release.wait(5)
            return real_delete(current_transfer, index)

        acknowledged = {}

        def acknowledge():
            acknowledged["state"] = self.app.acknowledge_download_chunk(
                transfer_id, 0, {"sha256": hashlib.sha256(b"abcd").hexdigest()}
            )

        with mock.patch.object(self.fake, "delete_chunk", side_effect=blocking_delete):
            ack_thread = threading.Thread(target=acknowledge, daemon=True)
            ack_thread.start()
            self.assertTrue(entered.wait(5))
            aborted = {}
            abort_thread = threading.Thread(
                target=lambda: aborted.update(state=self.app.abort(transfer_id)),
                daemon=True,
            )
            abort_thread.start()
            # The abort has to wait instead of racing the acknowledgement.
            abort_thread.join(timeout=0.5)
            self.assertTrue(abort_thread.is_alive())
            release.set()
            ack_thread.join(timeout=5)
            abort_thread.join(timeout=5)

        self.assertFalse(ack_thread.is_alive())
        self.assertFalse(abort_thread.is_alive())
        self.assertEqual(acknowledged["state"]["chunks_consumed"], 1)
        final = self.app.store.get(transfer_id)
        self.assertEqual(final["status"], "cleaning")
        self.assertEqual(final["chunks_consumed"], 1)
        self.assertNotIn((transfer_id, 0), self.fake.objects)

    def test_http_response_to_a_departed_client_is_not_reported_as_an_error(self):
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            with mock.patch.object(
                RequestHandler, "_send_json", side_effect=BrokenPipeError("client left")
            ), mock.patch("nass3cp.server.LOG.exception") as logged:
                connection.request(
                    "POST",
                    "/v1/list",
                    body=json.dumps({"path": "."}),
                    headers={
                        "Authorization": "Bearer password",
                        "Content-Type": "application/json",
                    },
                )
                with self.assertRaises(
                    (
                        http.client.RemoteDisconnected,
                        http.client.BadStatusLine,
                        ConnectionResetError,
                    )
                ):
                    connection.getresponse()
            self.assertFalse(logged.called)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_restart_marks_active_transfer_failed_and_removes_partial_file(self):
        state = self.app.create_upload({"path": "dest.bin", "size": 4, "overwrite": False})
        self.app.store.transition(state["id"], ("awaiting_upload",), "receiving", sha256="0" * 64)
        partial = self.app._upload_temporary_path(self.app.store.get(state["id"]))
        partial.write_bytes(b"part")

        restarted = ServerApp(self.app.config)
        restarted.s3 = self.fake
        self.assertEqual(restarted.store.get(state["id"])["status"], "error")
        restarted.cleanup_interrupted()

        self.assertFalse(partial.exists())
        self.assertTrue(restarted.store.get(state["id"])["objects_cleaned"])

    def test_resumable_upload_reuses_persisted_transfer_after_restart(self):
        request = {
            "path": "resume-upload.bin",
            "size": 12,
            "mtime_ns": 123456789,
            "overwrite": False,
            "resume": True,
        }
        created = self.app.create_upload(request)

        restarted = ServerApp(self.app.config)
        restarted.s3 = self.fake
        restarted.start_worker = lambda function, *args: None
        resumed = restarted.create_upload(
            dict(request, resume_id=created["id"])
        )

        self.assertEqual(resumed["id"], created["id"])
        self.assertTrue(resumed["resumable"])
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["status"], "awaiting_upload")

    def test_resumable_upload_rejects_a_changed_source_identity(self):
        request = {
            "path": "resume-upload.bin",
            "size": 12,
            "mtime_ns": 123456789,
            "overwrite": False,
            "resume": True,
        }
        created = self.app.create_upload(request)

        with self.assertRaises(ApiError) as caught:
            self.app.create_upload(
                dict(request, size=13, resume_id=created["id"])
            )

        self.assertEqual(caught.exception.code, "resume_mismatch")

    def test_resumable_download_reuses_ready_blocks_after_restart(self):
        source = self.root / "resume-download.bin"
        source.write_bytes(b"abcdefghijkl")
        request = {"path": source.name, "resume": True}
        created = self.app.create_download(request)
        self.app.store.update(
            created["id"],
            status="ready",
            sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            bytes_transferred=source.stat().st_size,
        )

        restarted = ServerApp(self.app.config)
        restarted.s3 = self.fake
        restarted.start_worker = lambda function, *args: None
        resumed = restarted.create_download(
            dict(request, resume_id=created["id"])
        )

        self.assertEqual(resumed["id"], created["id"])
        self.assertTrue(resumed["resumable"])
        self.assertTrue(resumed["resumed"])
        self.assertEqual(resumed["status"], "ready")

    def test_authentication_uses_password_digest(self):
        self.assertTrue(self.app.authenticated("Bearer password"))
        self.assertFalse(self.app.authenticated("Bearer wrong"))
        self.assertFalse(self.app.authenticated(None))

    def test_s3_check_round_trips_and_removes_test_object(self):
        with mock.patch("nass3cp.server.S3Relay", return_value=self.fake):
            check_s3(self.app.config)
        self.assertFalse(self.fake.objects)

    def test_http_api_requires_auth_and_creates_upload(self):
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request("GET", "/v1/health")
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 401)

            body = json.dumps({"path": "api.bin", "size": 10, "overwrite": False})
            connection.request(
                "POST",
                "/v1/transfers/upload",
                body=body,
                headers={
                    "Authorization": "Bearer password",
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            value = json.loads(response.read())
            self.assertEqual(response.status, 201)
            self.assertEqual(value["direction"], "upload")
            self.assertEqual(value["chunks"], 3)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_api_accepts_pipeline_chunk_ready(self):
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_port, timeout=5
            )
            body = json.dumps(
                {
                    "path": "api-pipeline.bin",
                    "size": 4,
                    "overwrite": False,
                    "inflight": 3,
                }
            )
            headers = {
                "Authorization": "Bearer password",
                "Content-Type": "application/json",
            }
            connection.request("POST", "/v1/transfers/upload", body=body, headers=headers)
            response = connection.getresponse()
            state = json.loads(response.read())
            self.assertEqual(response.status, 201)
            self.assertTrue(state["pipeline"])

            transfer_id = state["id"]
            self.fake.put_chunk(transfer_id, 0, b"data")
            ready_body = json.dumps({"sha256": hashlib.sha256(b"data").hexdigest()})
            connection.request(
                "POST",
                "/v1/transfers/%s/chunks/0/ready" % transfer_id,
                body=ready_body,
                headers=headers,
            )
            response = connection.getresponse()
            announced = json.loads(response.read())
            self.assertEqual(response.status, 202)
            self.assertEqual(announced["chunks_staged"], 1)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_api_client_authenticates_over_explicit_http(self):
        (self.root / "listed.bin").write_bytes(b"data")
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            api = ApiClient(
                "http://127.0.0.1:%d" % server.server_port,
                "password",
                timeout=5,
            )
            health = api.request("GET", "/v1/health")
            self.assertEqual(health["status"], "ok")
            api.check_authenticated()
            listing = api.list_directory(".", 0, 1)
            self.assertEqual(listing["entries"][0]["name"], "listed.bin")
            self.assertIsNone(listing["next_cursor"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_api_client_reports_a_rejected_password_distinctly(self):
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            api = ApiClient(
                "http://127.0.0.1:%d" % server.server_port,
                "wrong-password",
                timeout=5,
            )
            with self.assertRaises(AuthenticationError):
                api.check_authenticated()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_pipeline_round_trip_keeps_cloud_window_bounded(self):
        self.app.start_worker = lambda function, *args: threading.Thread(
            target=function,
            args=args,
            daemon=True,
        ).start()
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def data_request(method, item, data=None, expected=None, attempts=4, progress=None):
            transfer_id, raw_index = item["url"].rsplit("/", 2)[-2:]
            index = int(raw_index)
            if method == "PUT":
                self.fake.put_chunk(transfer_id, index, data)
                if progress is not None:
                    progress(len(data))
                return b""
            response = self.fake.get_chunk(transfer_id, index)
            try:
                value = response.read()
            finally:
                response.close()
            if expected is not None and len(value) != expected:
                raise AssertionError("wrong fake chunk size")
            if progress is not None:
                progress(len(value))
            return value

        try:
            api = ApiClient(
                "http://127.0.0.1:%d" % server.server_port,
                "password",
                timeout=5,
            )
            content = bytes(range(256)) * 4
            source = self.base / "client-source.bin"
            source.write_bytes(content)
            copied_back = self.base / "client-copy.bin"
            with mock.patch("nass3cp.client._data_request", side_effect=data_request):
                client.upload(
                    api,
                    str(source),
                    "round-trip.bin",
                    False,
                    8,
                    5,
                    True,
                    3,
                )
                client.download(
                    api,
                    "round-trip.bin",
                    str(copied_back),
                    False,
                    8,
                    5,
                    True,
                    3,
                )
            self.assertEqual(copied_back.read_bytes(), content)
            self.assertLessEqual(self.fake.max_objects, 3)
            self.assertFalse(self.fake.objects)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_browser_upload_streams_to_verified_nas_file_and_refuses_overwrite(self):
        self.app.start_worker = lambda function, *args: threading.Thread(target=function, args=args, daemon=True).start()
        nas = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        nas_thread = threading.Thread(target=nas.serve_forever, daemon=True)
        nas_thread.start()
        api = ApiClient("http://127.0.0.1:%d" % nas.server_port, "password", timeout=5)
        browser = BrowserServer(api, ".", port=0)
        browser_thread = threading.Thread(target=browser.serve_forever, daemon=True)
        browser_thread.start()
        cookie = ""

        def request(path, method="GET", body=None):
            headers = {"Cookie": cookie, "X-Nass3cp-Request": "upload"}
            if isinstance(body, dict):
                headers["Content-Type"] = "application/json"
                body = json.dumps(body)
            elif body is not None:
                headers["Content-Type"] = "application/octet-stream"
            connection = http.client.HTTPConnection("127.0.0.1", browser.server_port, timeout=5)
            try:
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                connection.close()

        def data_request(method, item, data=None, expected=None, attempts=4, progress=None, cancel_event=None):
            self.assertEqual(method, "PUT")
            client._check_upload_cancelled(cancel_event)
            transfer_id, raw_index = item["url"].rsplit("/", 2)[-2:]
            self.fake.put_chunk(transfer_id, int(raw_index), data)
            if progress:
                progress(len(data))
            return b""

        try:
            status, headers, _ = request("/?token=" + browser.launch_token)
            self.assertEqual(status, 303)
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            with mock.patch("nass3cp.client._data_request", side_effect=data_request):
                for name, content in (("报告 & #.txt", b"browser-to-NAS content"), ("empty.txt", b"")):
                    metadata = {"path": ".", "files": [{"name": name, "size": len(content), "mtime_ms": 1700000000123}]}
                    status, _, body = request("/api/uploads", "POST", metadata)
                    self.assertEqual(status, 202)
                    identifier = json.loads(body)["enqueued_ids"][0]
                    status, _, _ = request("/api/uploads/" + identifier + "/file", "PUT", content)
                    self.assertEqual(status, 202)
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        items = json.loads(request("/api/uploads")[2])["items"]
                        item = next(value for value in items if value["id"] == identifier)
                        if item["status"] in ("complete", "failed"):
                            break
                        time.sleep(0.02)
                    self.assertEqual(item["status"], "complete", item)
                    self.assertEqual((self.root / name).read_bytes(), content)
                    self.assertEqual((self.root / name).stat().st_mtime_ns, 1700000000123000000)
                    self.assertFalse(self.fake.objects)
                    status, _, body = request("/api/uploads", "POST", metadata)
                    duplicate = json.loads(body)["enqueued_ids"][0]
                    status, _, body = request("/api/uploads/" + duplicate + "/file", "PUT", content)
                    self.assertEqual(status, 409)
                    self.assertEqual((self.root / name).read_bytes(), content)
                outside = {"path": str(self.base), "files": [{"name": "escape", "size": 1}]}
                identifier = json.loads(request("/api/uploads", "POST", outside)[2])["enqueued_ids"][0]
                self.assertEqual(request("/api/uploads/" + identifier + "/file", "PUT", b"x")[0], 403)
                self.assertFalse((self.base / "escape").exists())
            # A resumable upload keeps every block in the relay until it commits.
            self.assertLessEqual(self.fake.max_objects, 6)
            self.assertFalse(list(self.root.glob(".nass3cp-*.part")))
        finally:
            browser.shutdown()
            browser.server_close()
            nas.shutdown()
            nas.server_close()
            browser_thread.join(timeout=5)
            nas_thread.join(timeout=5)

    def test_browser_download_reuses_http_pipeline_and_serves_verified_unicode_file(self):
        self.app.start_worker = lambda function, *args: threading.Thread(target=function, args=args, daemon=True).start()
        content = "Chinese filename, verified file contents.\n".encode("utf-8")
        filename = "报告 & #.txt"
        (self.root / filename).write_bytes(content)
        (self.root / "folder").mkdir()
        nas = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        nas_thread = threading.Thread(target=nas.serve_forever, daemon=True)
        nas_thread.start()
        api = ApiClient("http://127.0.0.1:%d" % nas.server_port, "password", timeout=5)
        browser = BrowserServer(api, ".", port=0)
        browser_thread = threading.Thread(target=browser.serve_forever, daemon=True)
        browser_thread.start()
        cookie = ""

        def request(path, body=None):
            connection = http.client.HTTPConnection("127.0.0.1", browser.server_port, timeout=5)
            headers = {"Cookie": cookie}
            if body is not None:
                headers.update({"Content-Type": "application/json", "X-Nass3cp-Request": "download"})
            try:
                connection.request("GET" if body is None else "POST", path,
                                   body=None if body is None else json.dumps(body), headers=headers)
                response = connection.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                connection.close()

        def data_request(method, item, data=None, expected=None, attempts=4, progress=None, cancel_event=None):
            client._check_download_cancelled(cancel_event)
            transfer_id, index = item["url"].rsplit("/", 2)[-2:]
            with self.fake.get_chunk(transfer_id, int(index)) as response:
                value = response.read()
            self.assertEqual(len(value), expected)
            if progress is not None:
                progress(len(value))
            return value

        try:
            status, headers, _ = request("/?token=" + browser.launch_token)
            self.assertEqual(status, 303)
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            with mock.patch("nass3cp.client._data_request", side_effect=data_request):
                status, _, body = request("/api/downloads", {"paths": ["folder", filename]})
                self.assertEqual(status, 202)
                identifier = json.loads(body)["items"][1]["id"]
                self.wait_until(lambda: browser.downloads.state()["items"][1]["status"] == "ready")
                self.assertEqual(browser.downloads.state()["items"][0]["status"], "failed")
                artifact = browser.downloads._items[identifier].artifact
                self.assertEqual(artifact.suffix, ".nass3cp-part")
                status, headers, body = request("/api/downloads/" + identifier + "/file")
                self.assertEqual(status, 200)
                self.assertEqual(body, content)
                self.assertEqual(headers["Content-Length"], str(len(content)))
                self.assertEqual(headers["Content-Type"], "application/octet-stream")
                self.assertIn("attachment;", headers["Content-Disposition"])
                self.assertIn("filename*=UTF-8''%E6%8A%A5%E5%91%8A%20%26%20%23.txt", headers["Content-Disposition"])
                self.wait_until(lambda: not artifact.parent.exists())
                state = json.loads(request("/api/downloads")[2])
                self.assertEqual(state["items"][1]["status"], "complete")
                self.assertEqual(state["items"][1]["sent"], len(content))
                self.assertEqual(request("/api/downloads/" + identifier + "/file")[0], 409)
            self.assertFalse(self.fake.objects)
            # A resumable download keeps every block in the relay until it acknowledges.
            self.assertLessEqual(self.fake.max_objects, (len(content) + 3) // 4)
        finally:
            browser.shutdown()
            browser.server_close()
            nas.shutdown()
            nas.server_close()
            browser_thread.join(timeout=5)
            nas_thread.join(timeout=5)

    def test_http_resumable_single_file_round_trip(self):
        self.app.start_worker = lambda function, *args: threading.Thread(
            target=function,
            args=args,
            daemon=True,
        ).start()
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def data_request(method, item, data=None, expected=None, attempts=4, progress=None):
            transfer_id, raw_index = item["url"].rsplit("/", 2)[-2:]
            index = int(raw_index)
            if method == "PUT":
                self.fake.put_chunk(transfer_id, index, data)
                return b""
            response = self.fake.get_chunk(transfer_id, index)
            try:
                value = response.read()
            finally:
                response.close()
            if expected is not None and len(value) != expected:
                raise AssertionError("wrong fake chunk size")
            return value

        try:
            api = ApiClient(
                "http://127.0.0.1:%d" % server.server_port,
                "password",
                timeout=5,
            )
            content = b"abcdefghijkl"
            source = self.base / "resumable-client-source.bin"
            source.write_bytes(content)
            copied_back = self.base / "resumable-client-copy.bin"
            with mock.patch("nass3cp.client._data_request", side_effect=data_request):
                client.upload(
                    api,
                    str(source),
                    "resumable-round-trip.bin",
                    False,
                    2,
                    5,
                    True,
                    resume=True,
                )
                client.download(
                    api,
                    "resumable-round-trip.bin",
                    str(copied_back),
                    False,
                    2,
                    5,
                    True,
                    resume=True,
                )

            self.assertEqual(copied_back.read_bytes(), content)
            self.assertFalse(client._resume_path(source, "upload").exists())
            self.assertFalse(client._resume_path(copied_back, "download").exists())
            self.wait_until(lambda: not self.fake.objects)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_compressed_pipeline_round_trip_is_transparent(self):
        self.app.start_worker = lambda function, *args: threading.Thread(
            target=function,
            args=args,
            daemon=True,
        ).start()
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def data_request(method, item, data=None, expected=None, attempts=4, progress=None):
            transfer_id, raw_index = item["url"].rsplit("/", 2)[-2:]
            index = int(raw_index)
            if method == "PUT":
                self.fake.put_chunk(transfer_id, index, data)
                if progress is not None:
                    progress(len(data))
                return b""
            response = self.fake.get_chunk(transfer_id, index)
            try:
                value = response.read()
            finally:
                response.close()
            if expected is not None and len(value) != expected:
                raise AssertionError("wrong fake chunk size")
            if progress is not None:
                progress(len(value))
            return value

        try:
            api = ApiClient(
                "http://127.0.0.1:%d" % server.server_port,
                "password",
                timeout=5,
            )
            content = b"recursive compression over the relay\n" * 20
            encoded = gzip.compress(content, compresslevel=6, mtime=0)
            encoded_source = self.base / "encoded.gz"
            encoded_source.write_bytes(encoded)
            copied_back = self.base / "decoded-copy.txt"
            with mock.patch("nass3cp.client._data_request", side_effect=data_request):
                client.upload(
                    api,
                    str(encoded_source),
                    "compressed-round-trip.txt",
                    False,
                    8,
                    5,
                    True,
                    3,
                    compression="gzip",
                    decoded_size=len(content),
                    decoded_digest=hashlib.sha256(content).hexdigest(),
                )
                self.assertEqual(
                    (self.root / "compressed-round-trip.txt").read_bytes(),
                    content,
                )
                client.download(
                    api,
                    "compressed-round-trip.txt",
                    str(copied_back),
                    False,
                    8,
                    5,
                    True,
                    3,
                    compression="gzip",
                )
            self.assertEqual(copied_back.read_bytes(), content)
            self.assertLessEqual(self.fake.max_objects, 3)
            self.assertFalse(self.fake.objects)
            self.assertFalse(list((self.base / "state" / "compressed").glob("*.gz")))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_http_recursive_copy_merges_skips_and_preserves_empty_directories(self):
        self.app.start_worker = lambda function, *args: threading.Thread(
            target=function,
            args=args,
            daemon=True,
        ).start()
        server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def data_request(method, item, data=None, expected=None, attempts=4, progress=None):
            transfer_id, raw_index = item["url"].rsplit("/", 2)[-2:]
            index = int(raw_index)
            if method == "PUT":
                self.fake.put_chunk(transfer_id, index, data)
                if progress is not None:
                    progress(len(data))
                return b""
            response = self.fake.get_chunk(transfer_id, index)
            try:
                value = response.read()
            finally:
                response.close()
            if expected is not None and len(value) != expected:
                raise AssertionError("wrong fake chunk size")
            if progress is not None:
                progress(len(value))
            return value

        try:
            api = ApiClient(
                "http://127.0.0.1:%d" % server.server_port,
                "password",
                timeout=5,
            )
            local_source = self.base / "recursive-source"
            (local_source / "nested").mkdir(parents=True)
            (local_source / "empty").mkdir()
            notes = b"recursive text payload\n" * 12
            binary = bytes(range(12))
            (local_source / "notes.txt").write_bytes(notes)
            (local_source / "empty.txt").write_bytes(b"")
            (local_source / "nested" / "clip.mp4").write_bytes(binary)
            (local_source / "existing.txt").write_bytes(b"source replacement")
            remote_target = self.root / "recursive-target"
            remote_target.mkdir()
            (remote_target / "existing.txt").write_bytes(b"keep on NAS")

            with mock.patch("nass3cp.client._data_request", side_effect=data_request):
                upload_plan = recursive.recursive_upload_directory(
                    api,
                    str(local_source),
                    "recursive-target",
                    "auto",
                    False,
                    4,
                    3,
                    5,
                    True,
                )

                local_target = self.base / "recursive-copy"
                local_target.mkdir()
                (local_target / "existing.txt").write_bytes(b"keep locally")
                download_plan = recursive.recursive_download_directory(
                    api,
                    "recursive-target",
                    str(local_target),
                    "auto",
                    False,
                    4,
                    3,
                    5,
                    True,
                )

            self.assertEqual(len(upload_plan.transfers), 3)
            self.assertEqual(len(upload_plan.skipped), 1)
            self.assertEqual((remote_target / "existing.txt").read_bytes(), b"keep on NAS")
            self.assertEqual((remote_target / "notes.txt").read_bytes(), notes)
            self.assertEqual((remote_target / "empty.txt").read_bytes(), b"")
            self.assertEqual(
                (remote_target / "notes.txt").stat().st_mtime_ns,
                (local_source / "notes.txt").stat().st_mtime_ns,
            )
            self.assertEqual((remote_target / "nested" / "clip.mp4").read_bytes(), binary)
            self.assertTrue((remote_target / "empty").is_dir())
            self.assertEqual(len(download_plan.transfers), 3)
            self.assertEqual(len(download_plan.skipped), 1)
            self.assertEqual((local_target / "existing.txt").read_bytes(), b"keep locally")
            self.assertEqual((local_target / "notes.txt").read_bytes(), notes)
            self.assertEqual((local_target / "empty.txt").read_bytes(), b"")
            self.assertEqual(
                (local_target / "notes.txt").stat().st_mtime_ns,
                (remote_target / "notes.txt").stat().st_mtime_ns,
            )
            self.assertEqual((local_target / "nested" / "clip.mp4").read_bytes(), binary)
            self.assertTrue((local_target / "empty").is_dir())
            self.assertLessEqual(self.fake.max_objects, 3)
            self.assertFalse(self.fake.objects)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
