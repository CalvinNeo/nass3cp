import asyncio
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit

from nass3cp.browse import BrowserServer
from nass3cp.client import ApiClient
from nass3cp.config import NatholeConfig, S3Config, ServerConfig, load_server_config
from nass3cp.direct import DirectTransfers, resume_key
from nass3cp.downloads import DownloadError, DownloadManager
from nass3cp.errors import ConfigError, DownloadCancelled, Nass3cpError, ProtocolError
from nass3cp.nathole import ClientTunnel, HostSampler, ServerTunnels, ServiceProcess
from nass3cp.server import Nass3cpHTTPServer, RequestHandler, ServerApp, run
from nass3cp.uploads import UploadError, UploadManager


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "third_party" / "nathole" / "nat4_tunnel.py"


def config_for(base, nathole=None):
    root = base / "share"
    root.mkdir(exist_ok=True)
    return ServerConfig("127.0.0.1", 9443, False, None, None,
                        hashlib.sha256(b"test-password").hexdigest(), [root], base / "state",
                        5 * 1024 * 1024, 3600, 20 * 1024 * 1024,
                        S3Config("https://unused.invalid", "bucket", "auto", "access", "secret",
                                 None, "relay", "path", 900, {}), nathole=nathole)


class DisabledNatholeTests(unittest.TestCase):
    def test_absent_disabled_and_omitted_enabled_do_not_expand_nathole_or_spawn(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = config_for(base)
            raw = {"tls": {"enabled": False}, "auth": {"password": "test-password"},
                   "allowed_roots": [str(config.allowed_roots[0])], "state_dir": str(config.state_dir),
                   "s3": {"endpoint": "https://unused.invalid", "bucket": "bucket", "region": "auto",
                          "access_key_id": "access", "secret_access_key": "secret"}}
            for block in (None, {}, {"enabled": False, "program": "${NASS3CP_TEST_UNSET_PROGRAM}",
                                     "keys_dir": "${NASS3CP_TEST_UNSET_KEYS}"}):
                candidate = dict(raw)
                if block is not None:
                    candidate["nathole"] = block
                filename = base / "config.json"
                filename.write_text(json.dumps(candidate), encoding="utf-8")
                loaded = load_server_config(str(filename))
                self.assertIsNone(loaded.nathole)
                with patch("subprocess.Popen", side_effect=AssertionError("unexpected child process")), patch.object(
                        Nass3cpHTTPServer, "serve_forever", side_effect=KeyboardInterrupt), patch.object(
                        ServerApp, "start_worker"), self.assertRaises(KeyboardInterrupt):
                    run(replace(loaded, port=0))
                self.assertFalse((config.state_dir / "nathole").exists())

    def test_enabled_nathole_can_omit_s3_but_bad_feature_flags_fail(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            raw = {"tls": {"enabled": False}, "auth": {"password": "password"},
                   "allowed_roots": [str(base / "share")],
                   "nathole": {"enabled": True, "coordinator": {"host": "127.0.0.1", "port": 40000}}}
            filename = base / "config.json"
            filename.write_text(json.dumps(raw), encoding="utf-8")
            loaded = load_server_config(str(filename))
            self.assertIsNone(loaded.s3)
            self.assertEqual(loaded.nathole.server, "127.0.0.1:40000")
            for flag in (1, "true", None):
                raw["nathole"]["enabled"] = flag
                filename.write_text(json.dumps(raw), encoding="utf-8")
                with self.subTest(flag=flag), self.assertRaises(ConfigError):
                    load_server_config(str(filename))

    def test_queue_rejects_unavailable_transport_before_any_remote_work(self):
        api = Mock()
        with self.assertRaises(DownloadError):
            DownloadManager(api).enqueue({"paths": ["hello.txt"], "transport": "nathole"})
        with self.assertRaises(UploadError):
            UploadManager(api).enqueue({"path": ".", "files": [], "transport": "nathole"})
        api.assert_not_called()

    def test_nas_preferences_reach_imported_and_registered_peers_without_changing_defaults(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            filename = base / "config.json"
            settings = {"enabled": True, "coordinator": {"host": "127.0.0.1"}, "keys_dir": "keys"}
            raw = {"tls": {"enabled": False}, "auth": {"password": "test-password"},
                   "allowed_roots": [str(base / "share")], "nathole": settings}

            def load():
                filename.write_text(json.dumps(raw), encoding="utf-8")
                return load_server_config(str(filename)).nathole

            server = ServerTunnels(load(), base / "state", "127.0.0.1:9443")
            (server.peer_directory / ("a" * 32)).mkdir()
            preferences = {"chunk": 1370, "window": 4096, "queue": 8, "credit": 32 << 20, "buffer_budget_mib": 256}
            for peer in server._configuration()["peers"]:
                self.assertTrue(preferences.keys().isdisjoint(peer))
            settings.update(preferences)
            server.config = load()
            peers = server._configuration()["peers"]
            self.assertEqual({peer["name"] for peer in peers}, {"imported", "a" * 32})
            for peer in peers:
                self.assertEqual({name: peer[name] for name in preferences}, preferences)
                self.assertEqual(peer["rate_kib"], 0)
            settings["credit"] = 0
            server.config = load()
            self.assertTrue(all("credit" not in peer for peer in server._configuration()["peers"]))
            for name, invalid in (("chunk", 0), ("window", True), ("queue", 1.5), ("credit", -1), ("credit", False),
                                  ("buffer_budget_mib", 0), ("buffer_budget_mib", True), ("buffer_budget_mib", 1.5)):
                with self.subTest(name=name, invalid=invalid), patch.dict(settings, {name: invalid}), self.assertRaises(ConfigError):
                    load()

    def test_untrusted_registration_is_rejected_before_creating_keys(self):
        api = ApiClient("http://nas.example:9443", "password")
        tunnel = ClientTunnel(api, {"server_id": "a" * 32, "coordinator": "127.0.0.1:40000"})
        with patch.dict(os.environ, {"NASS3CP_NATHOLE_KEYS": ""}), patch("subprocess.Popen") as spawn:
            with self.assertRaisesRegex(Nass3cpError, "verified HTTPS"):
                tunnel.endpoint(threading.Event())
            spawn.assert_not_called()


class LinkStatusTests(unittest.TestCase):
    STATS = ("[transport] stats cwnd=64.0 inflight=12 window=256 chunk=1200 srtt_ms=None "
             "rttvar_ms=0.0 rto_ms=300.0 retransmissions=0 data_packets=0 sent_bytes=0 "
             "received_bytes=0 tx_queue=0 rx_queue=0 reorder=0 rejected=0")
    LINES = (
        "[client] waiting for the second peer in room nass3cp-aaaa-bbbb",
        "[client] round=1 samples=[203.0.113.5:41000, 203.0.113.5:41001, 203.0.113.5:41002] "
        "sequential-hypothesis strategy=predict advertised=203.0.113.5:41003 sockets=1",
        "[client] VERIFIED round=1 local=0.0.0.0:53000 remote=198.51.100.7:52000 payload=hello-from-client round_trips=3",
        "[client] DIRECT_OK pongs=3 remote=198.51.100.7:52000 mean_rtt_ms=12.345",
        "[tunnel] TUNNEL_READY listen=127.0.0.1:5000 mutual_TLS=true",
        "[tunnel] closed sent_bytes=1024 received_bytes=2048 retransmissions=7",
        "[client] NAT mapping=stable filtering=port-restricted type=NAT3 "
        "samples=[203.0.113.5:41000,203.0.113.5:41000,203.0.113.5:41000]",
    )

    def test_worker_log_lines_become_a_structured_link_snapshot(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        for line in self.LINES:
            service._observe(line)
        service._observe("2026-01-01 unrelated daemon line with a path /home/user/keys")
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "starting")
        self.assertEqual(snapshot["room"], "nass3cp-aaaa-bbbb")
        self.assertEqual(snapshot["samples"], ["203.0.113.5:41000", "203.0.113.5:41001", "203.0.113.5:41002"])
        self.assertEqual((snapshot["round"], snapshot["strategy"], snapshot["label"]),
                         (1, "predict", "sequential-hypothesis"))
        self.assertEqual((snapshot["advertised"], snapshot["sockets"]), ("203.0.113.5:41003", 1))
        self.assertEqual((snapshot["local"], snapshot["remote"], snapshot["round_trips"]),
                         ("0.0.0.0:53000", "198.51.100.7:52000", 3))
        self.assertIs(snapshot["direct"], True)
        self.assertEqual((snapshot["pongs"], snapshot["mean_rtt_ms"]), (3, 12.345))
        self.assertIs(snapshot["mutual_tls"], True)
        self.assertEqual((snapshot["tunnel_sent"], snapshot["tunnel_received"], snapshot["retransmissions"]),
                         (1024, 2048, 7))
        self.assertEqual((snapshot["endpoint"], snapshot["retries"]), (None, 0))
        self.assertEqual((snapshot["nat_mapping"], snapshot["nat_filtering"], snapshot["nat_type"]),
                         ("stable", "port-restricted", "NAT3"))
        self.assertNotIn("unrelated", json.dumps(snapshot))
        with service.condition:
            service.process = object()
            service.started = True
            service.peers["nas"] = "127.0.0.1:5000"
        self.assertEqual(service.snapshot()["state"], "ready")
        self.assertEqual(service.snapshot()["endpoint"], "127.0.0.1:5000")

    def test_failed_attempt_and_new_round_reset_only_in_progress_fields(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        for line in self.LINES:
            service._observe(line)
        service._observe("[client] NO_DIRECT_PATH pongs=0 remote=none mean_rtt_ms=0.000")
        service._observe("[client] waiting for the second peer in room nass3cp-aaaa-bbbb")
        service._observe("[client] round=2 samples=[203.0.113.5:42000, 203.0.113.5:42001, 203.0.113.5:42002] "
                         "irregular-next-port-guess strategy=predict advertised=203.0.113.5:42003 sockets=1")
        snapshot = service.snapshot()
        self.assertIs(snapshot["direct"], False)
        self.assertIsNone(snapshot["remote"])
        self.assertEqual(snapshot["round"], 2)
        self.assertNotIn("round_trips", snapshot)
        self.assertNotIn("local", snapshot)
        self.assertEqual(snapshot["tunnel_sent"], 1024)
        self.assertEqual(snapshot["nat_type"], "NAT3")

    def test_client_tunnel_reports_idle_before_any_connection(self):
        tunnel = ClientTunnel(Mock(), {"server_id": "a" * 32, "coordinator": "127.0.0.1:40000"})
        self.assertEqual(tunnel.link_status(), {"coordinator": "127.0.0.1:40000", "nas_id": "a" * 32,
                                                "room": None, "state": "idle"})
        self.assertIsNone(DirectTransfers(SimpleNamespace(endpoint=lambda _: None)).link_status())

    @patch("nass3cp.nathole.time.monotonic", side_effect=[10.0, 12.0, 14.0])
    def test_transport_stats_lines_become_rates_and_loss_estimates(self, _clock):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        service._observe(self.STATS)
        transport = service.snapshot()["transport"]
        self.assertEqual((transport["cwnd"], transport["inflight"], transport["window"]), (64.0, 12, 256))
        self.assertIsNone(transport["srtt_ms"])
        self.assertNotIn("sent_bps", transport)  # The first sample has nothing to compare with.
        service._observe("[transport] stats cwnd=128.0 inflight=64 window=256 chunk=1200 srtt_ms=5.7 "
                         "rttvar_ms=1.2 rto_ms=100.0 retransmissions=6 data_packets=1200 sent_bytes=1440000 "
                         "received_bytes=720000 tx_queue=3 rx_queue=1 reorder=2 rejected=4")
        transport = service.snapshot()["transport"]
        self.assertEqual((transport["srtt_ms"], transport["rto_ms"]), (5.7, 100.0))
        self.assertEqual(transport["loss_total"], 0.005)
        self.assertEqual(transport["loss"], 0.005)
        self.assertNotIn("hmac_failures", transport)
        self.assertNotIn("hmac_failure_rate", transport)
        self.assertGreaterEqual(transport["sent_bps"], 0)
        service._observe("[transport] stats cwnd=2.0 inflight=1 window=256 chunk=1200 srtt_ms=5.7 "
                         "rttvar_ms=1.2 rto_ms=100.0 retransmissions=9 data_packets=1500 sent_bytes=1800000 "
                         "received_bytes=900000 tx_queue=0 rx_queue=0 reorder=0 rejected=4 ignored=value "
                         "cwnd_bytes=2400 inflight_bytes=1200 max_inflight_bytes=307200 sack_span=64 queue=512 "
                         "rate=0 keepalive=5.0 idle_timeout=30.0 credit_limit=1048576 block=16384 "
                         "max_streams=16 stats_interval=2.0")
        transport = service.snapshot()["transport"]
        self.assertEqual(transport["data_packets"], 1500)
        self.assertEqual((transport["cwnd_bytes"], transport["inflight_bytes"]), (2400, 1200))
        self.assertEqual((transport["max_inflight_bytes"], transport["sack_span"], transport["queue"]),
                         (307200, 64, 512))
        self.assertEqual((transport["rate"], transport["credit_limit"], transport["max_streams"]),
                         (0, 1048576, 16))
        # A line without every core field is ignored instead of half-updating the panel.
        service._observe("[transport] stats cwnd=8.0 inflight=2 window=256 chunk=1200")
        self.assertEqual(service.snapshot()["transport"]["data_packets"], 1500)
        # A new tunnel starts with fresh counters, so stale rates never leak into it.
        service._observe("[tunnel] TUNNEL_READY listen=127.0.0.1:5000 mutual_TLS=true")
        self.assertNotIn("transport", service.snapshot())

    def test_send_samples_are_optional_numeric_and_scoped_to_one_interval(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        fields = {"worker_cpu_percent": 97.5, "tx_pps": 13400, "rx_pps": 12900, "send_samples": 40,
                  "send_empty_pct": 0, "send_cwnd_pct": 12.5, "send_window_pct": 75,
                  "send_rate_pct": 5, "send_ready_pct": 5, "send_paused_pct": 2.5,
                  "stream_credit_pct": 90, "peer_paused": 1}
        service._observe(self.STATS + " " + " ".join("%s=%s" % pair for pair in fields.items()))
        transport = service.snapshot()["transport"]
        self.assertEqual({name: transport[name] for name in fields}, fields)
        service._observe(self.STATS + " worker_cpu_percent=nan tx_pps=-1 rx_pps=inf send_samples=1.5 "
                         "send_paused_pct=150 peer_paused=2 stream_credit_pct=None extra_sample=2")
        transport = service.snapshot()["transport"]
        self.assertTrue(fields.keys().isdisjoint(transport))
        self.assertNotIn("extra_sample", transport)
        self.assertEqual(transport["cwnd"], 64)
        json.dumps(transport, allow_nan=False)

    def test_interval_counters_and_implied_in_flight_use_the_previous_sample(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        first = ("[transport] stats cwnd=4.0 inflight=0 window=256 chunk=1200 srtt_ms=40.0 "
                 "rttvar_ms=5.0 rto_ms=100.0 retransmissions=0 data_packets=0 sent_bytes=0 "
                 "received_bytes=0 tx_queue=0 rx_queue=0 reorder=0 rejected=0")
        busy = ("[transport] stats cwnd=2.0 inflight=2 window=256 chunk=1200 srtt_ms=40.0 "
                "rttvar_ms=5.0 rto_ms=100.0 retransmissions=3 data_packets=100 sent_bytes=240000 "
                "received_bytes=120000 tx_queue=0 rx_queue=0 reorder=1 rejected=0")
        idle = ("[transport] stats cwnd=2.0 inflight=0 window=256 chunk=1200 srtt_ms=40.0 "
                "rttvar_ms=5.0 rto_ms=100.0 retransmissions=3 data_packets=100 sent_bytes=240000 "
                "received_bytes=120000 tx_queue=0 rx_queue=0 reorder=0 rejected=0")
        with patch("nass3cp.nathole.time.monotonic", side_effect=[10.0, 12.0, 14.0]):
            service._observe(first)
            service._observe(busy)
            transferring = service.snapshot()["transport"]
            service._observe(idle)
        transport = service.snapshot()["transport"]
        self.assertEqual((transferring["sent_bps"], transferring["received_bps"]), (120000, 60000))
        self.assertEqual(transferring["retransmissions_recent"], 3)
        self.assertEqual(transferring["loss"], 0.03)
        # 120000 B/s over 40 ms with 1200 B packets is four packets per round trip.
        self.assertEqual(transferring["implied_inflight_send"], 4.0)
        self.assertEqual(transferring["implied_inflight_receive"], 2.0)
        self.assertEqual((transport["sent_bps"], transport["received_bps"]), (0, 0))
        self.assertEqual(transport["retransmissions_recent"], 0)
        self.assertNotIn("loss", transport)
        self.assertNotIn("implied_inflight_send", transport)
        self.assertNotIn("implied_inflight_receive", transport)
        json.dumps(transport, allow_nan=False)

    def test_nas_link_poll_status_classifies_failures_without_forwarding_text(self):
        tunnel = ClientTunnel(Mock(), {"server_id": "a" * 32, "coordinator": "127.0.0.1:40000"})
        tunnel.service = Mock()
        tunnel.service.snapshot.return_value = {"endpoint": "127.0.0.1:5000"}
        tunnel.peer_name = "imported"

        class Once:
            def __init__(self):
                self.calls = 0

            def wait(self, timeout=None):
                self.calls += 1
                return self.calls > 1

        tunnel.closed = Once()
        failure = HTTPError("http://127.0.0.1:5000/v1/nathole/link", 404, "Not Found", {}, None)
        with patch.object(ClientTunnel, "_tunnel_api", side_effect=failure):
            tunnel._poll_nas()
        with patch.object(ClientTunnel, "_start_poller"):
            status = tunnel.link_status()
        self.assertEqual((status["nas_poll"]["state"], status["nas_poll"]["detail"]), ("error", "http_404"))
        self.assertEqual(status["nas_poll"]["attempts"], 1)
        self.assertNotIn("age_seconds", status["nas_poll"])
        self.assertNotIn("nas", status)
        self.assertNotIn("127.0.0.1", json.dumps(status["nas_poll"]))

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, limit):
                return json.dumps({"state": "ready", "host": {"cpu_percent": 1.0}}).encode("utf-8")

        api = SimpleNamespace(base_url="http://127.0.0.1:5000", password="test-password",
                              opener=SimpleNamespace(open=lambda request, timeout: Response()))
        tunnel.closed = Once()
        with patch.object(ClientTunnel, "_tunnel_api", return_value=api):
            tunnel._poll_nas()
        with patch.object(ClientTunnel, "_start_poller"):
            status = tunnel.link_status()
        self.assertEqual(status["nas_poll"]["state"], "ok")
        self.assertEqual(status["nas_poll"]["attempts"], 2)
        self.assertIn("age_seconds", status["nas_poll"])
        self.assertEqual(status["nas"]["host"]["cpu_percent"], 1.0)
        self.assertNotIn("test-password", json.dumps(status))

    def test_adaptive_window_metrics_are_optional_and_bounded(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        fields = {"active_window": 96, "ssthresh": 32.5, "base_rtt_ms": 17.2,
                  "delivery_bps": 3250000, "send_bdp_pct": 21.5}
        service._observe(self.STATS + " " + " ".join("%s=%s" % pair for pair in fields.items()))
        transport = service.snapshot()["transport"]
        self.assertEqual({key: transport[key] for key in fields}, fields)
        service._observe(self.STATS + " active_window=257 ssthresh=0 base_rtt_ms=nan "
                         "delivery_bps=-1 send_bdp_pct=110")
        self.assertTrue(fields.keys().isdisjoint(service.snapshot()["transport"]))
        service._observe(self.STATS)
        self.assertTrue(fields.keys().isdisjoint(service.snapshot()["transport"]))

    def test_recovery_reports_are_optional_numeric_and_do_not_forward_arbitrary_log_fields(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        fields = {"sample_epoch": 17, "sample_no": 3, "sample_ms": 2010, "udp_rcvbuf": 4096,
                  "cwnd_mean": 44.5, "cwnd_min": 4, "tail_timeouts": 2, "sack_timeouts": 1,
                  "timeout_bursts": 2, "burst_packets": 5, "rx_settled": 200, "rx_missing": 3,
                  "rx_reordered": 4, "duplicate_data": 7, "rx_open_gaps": 1, "loop_stalls": 2,
                  "loop_lag_peak_ms": 26.5, "ack_wait_peak_ms": 125, "ack_send_peak_ms": 0.3,
                  "slow_acks": 5, "backoffs": 2, "tx_data_pps": 400, "tx_data_mean_bytes": 1000,
                  "rx_chunk": 1370, "rx_data_mean_bytes": 1300, "rx_payload_bps": 200000, "buffer_budget_mib": 256}
        service._observe(self.STATS + " " + " ".join("%s=%s" % pair for pair in fields.items()) + " password=private")
        report = service.snapshot()["transport"]
        self.assertEqual({name: report[name] for name in fields}, fields)
        self.assertNotIn("private", json.dumps(report, allow_nan=False))
        service._observe(self.STATS + " sample_no=0 sample_epoch=17 sample_ms=70000 cwnd_min=500 cwnd_mean=nan "
                         "tail_timeouts=0.5 ack_wait_peak_ms=inf udp_rcvbuf=0 rx_missing=2 rx_settled=1 "
                         "tx_data_mean_bytes=1201 rx_data_mean_bytes=10 slow_acks=-2 buffer_budget_mib=0")
        self.assertTrue((fields.keys() - {"rx_settled"}).isdisjoint(service.snapshot()["transport"]))
        service._observe(self.STATS)
        self.assertTrue(fields.keys().isdisjoint(service.snapshot()["transport"]))

    def test_only_current_worker_and_new_reports_reach_the_active_observer(self):
        tunnel = ClientTunnel(Mock(), {})
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        service.pids["nas"] = 101
        service.peers["nas"] = "127.0.0.1:5000"
        service.on_transport = tunnel._observe_transfer
        broken = Mock(side_effect=ValueError("invalid report"))
        first = tunnel.watch_transfer(broken)
        line = self.STATS + " worker_pid=101 sample_epoch=7 sample_ms=2000 sample_no="
        service._observe(line + "1")
        broken.assert_called_once()
        observer = Mock()
        unsubscribe = tunnel.watch_transfer(observer)
        first()
        service._observe(line + "1")
        service._observe(line.replace("worker_pid=101", "worker_pid=99") + "2")
        observer.assert_not_called()
        with patch("nass3cp.nathole.time.monotonic", side_effect=[100.0, 100.125]):
            service._observe(line + "2")
            report = service.snapshot("nas")["transport"]
        self.assertEqual(report["sample_age_ms"], 125)
        observer.assert_called_once()
        side, sample = observer.call_args.args
        self.assertEqual((side, sample["sample_no"]), ("client", 2))
        self.assertNotIn("sample_age_ms", sample)
        self.assertNotIn("worker_pid", sample)
        unsubscribe()
        service._observe(line.replace("sample_epoch=7", "sample_epoch=9") + "1")
        self.assertNotIn("sent_bps", service.snapshot()["transport"])
        observer.assert_called_once()

    def test_nas_poll_accounts_for_latency_and_discards_replies_from_previous_workers(self):
        tunnel = ClientTunnel(Mock(), {})
        tunnel.service = Mock()
        tunnel.service.snapshot.return_value = {"endpoint": "127.0.0.1:5000"}
        tunnel.service.worker_pids.return_value = {"nas": 11}
        observer = Mock()
        tunnel.watch_transfer(observer)
        api = Mock(base_url="http://127.0.0.1:5000", password="test-password")
        response = io.BytesIO(json.dumps({"transport": {"sample_age_ms": 100, "sample_no": 1}}).encode("utf-8"))
        api.opener.open.return_value = response
        tunnel.closed = Mock()
        tunnel.closed.wait.side_effect = [False, True]
        with patch.object(tunnel, "_tunnel_api", return_value=api), patch("nass3cp.nathole.time.monotonic",
                                                                        side_effect=[5, 5.25, 5.25]):
            tunnel._poll_nas()
        observer.assert_called_once_with("nas", {"sample_age_ms": 350, "sample_no": 1})
        tunnel.closed.wait.side_effect = [False, True]
        tunnel.service.worker_pids.side_effect = [{"nas": 11}, {"nas": 12}, {"nas": 12}]
        api.opener.open.return_value = io.BytesIO(b'{"transport":{"sample_age_ms":0,"sample_no":2}}')
        with patch.object(tunnel, "_tunnel_api", return_value=api), patch.object(tunnel, "_start_poller"):
            tunnel._poll_nas()
            self.assertNotIn("nas", tunnel.link_status())
        observer.assert_called_once()

    def test_fast_retries_and_stream_target_require_valid_totals_and_limits(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        stats = self.STATS.replace("retransmissions=0 data_packets=0", "retransmissions=4 data_packets=50")
        service._observe(stats + " fast_retransmissions=3 credit=2457600 active_credit=1228800")
        transport = service.snapshot()["transport"]
        self.assertEqual((transport["fast_retransmissions"], transport["active_credit"]), (3, 1228800))
        for fields in ("", " fast_retransmissions=5 credit=100 active_credit=101",
                       " fast_retransmissions=-1 active_credit=1024",
                       " fast_retransmissions=2.5 credit=100 active_credit=0"):
            service._observe(stats + fields)
            transport = service.snapshot()["transport"]
            self.assertNotIn("fast_retransmissions", transport)
            self.assertNotIn("active_credit", transport)
            self.assertEqual(transport["retransmissions"], 4)

    def test_upload_queue_reads_one_link_per_poll_and_excludes_s3(self):
        direct = Mock()
        direct.link_status.return_value = {"state": "ready", "transport": {"tx_pps": 1234}}
        manager = UploadManager(Mock(), direct_transfers=direct, transports=("nathole", "s3"))
        self.addCleanup(manager.stop)
        manager.enqueue({"path": ".", "files": [{"name": "relay", "size": 0}], "transport": "s3"})
        direct.link_status.assert_not_called()
        manager.enqueue({"path": ".", "files": [{"name": "a", "size": 0}, {"name": "b", "size": 0}]})
        direct.link_status.reset_mock()
        compact = manager.state(shared_link=True)
        direct.link_status.assert_called_once_with()
        self.assertEqual(compact["link"], direct.link_status.return_value)
        self.assertTrue(all("link" not in item for item in compact["items"]))
        legacy = manager.state()
        self.assertNotIn("link", legacy)
        self.assertNotIn("link", legacy["items"][0])
        for item in legacy["items"][1:]:
            self.assertEqual(item["link"], compact["link"])

    def test_hmac_rate_uses_all_inbound_checks_not_rejections_or_sent_data(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        service._observe(self.STATS.replace("rejected=0", "rejected=7") + " hmac_checks=40 hmac_failures=2")
        transport = service.snapshot()["transport"]
        self.assertEqual((transport["hmac_failures"], transport["hmac_checks"]), (2, 40))
        self.assertEqual(transport["hmac_failure_rate"], 0.05)
        service._observe(self.STATS + " hmac_checks=1000000 hmac_failures=3")
        self.assertEqual(service.snapshot()["transport"]["hmac_failure_rate"], 0.000003)
        for fields in ("hmac_checks=1", "hmac_checks=1 hmac_failures=2", "hmac_checks=None hmac_failures=1"):
            service._observe(self.STATS + " " + fields)
            self.assertNotIn("hmac_failure_rate", service.snapshot()["transport"])
            self.assertNotIn("hmac_failures", service.snapshot()["transport"])

    def test_nas_hmac_stats_stay_with_the_reporting_tunnel(self):
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        device = "a" * 32
        service.pids = {"imported": 101, device: 102}
        service._observe(self.STATS + " worker_pid=101 hmac_checks=100 hmac_failures=0")
        service._observe(self.STATS + " worker_pid=102 hmac_checks=10 hmac_failures=2")
        self.assertEqual(service.snapshot("imported")["transport"]["hmac_failure_rate"], 0)
        remote = service.snapshot(device)["transport"]
        self.assertEqual(remote["hmac_failure_rate"], 0.2)
        self.assertNotIn("worker_pid", remote)
        self.assertNotIn("sent_bps", remote)
        self.assertNotIn("transport", service.snapshot("missing"))


class HostSamplerTests(unittest.TestCase):
    def test_sampler_reports_cpu_and_load_only_where_proc_exists(self):
        sampler = HostSampler()
        first = sampler.sample([os.getpid()])
        self.assertIsInstance(first, dict)
        time.sleep(0.05)
        second = sampler.sample([os.getpid()])
        if os.path.exists("/proc/stat"):
            self.assertIn("cpu_percent", second)
            self.assertIn(str(os.getpid()), second.get("worker_cpu_percent", {}))
            self.assertEqual(len(second["load"]), 3)
        else:
            self.assertEqual((first, second), ({}, {}))


class DirectFileTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="nass3cp-direct-test-")
        self.base = Path(self.temporary.name)
        self.config = config_for(self.base, NatholeConfig("127.0.0.1:40000", PROGRAM))
        self.app = ServerApp(self.config)
        self.app.nathole = Mock()
        self.app.nathole.info.return_value = {"server_id": "a" * 32, "coordinator": "127.0.0.1:40000"}
        self.server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.api = ApiClient("http://127.0.0.1:%d" % self.server.server_port, "test-password", trusted_tunnel=True)
        self.direct = DirectTransfers(SimpleNamespace(endpoint=lambda _: self.api))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)
        self.app.stop()
        self.temporary.cleanup()

    def request(self, method, path, payload=None, digest=None, password="test-password"):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"Authorization": "Bearer " + password}
        if payload is not None:
            headers["X-Nass3cp-SHA256"] = digest or hashlib.sha256(payload).hexdigest()
        try:
            connection.request(method, "/v1/files?" + urlencode({"path": path}), body=payload, headers=headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_whole_file_round_trip_unicode_zero_bytes_and_no_overwrite(self):
        for index, payload in enumerate((b"", bytes(range(256)) * 4096)):
            source = self.base / ("local-%d" % index)
            source.write_bytes(payload)
            name = "文件-%d.dat" % index
            upload = self.direct.upload(str(source), name, 123456789000, lambda *args: None, threading.Event())
            self.assertEqual(set(upload), {"slot_ms", "endpoint_ms", "client_hash_ms", "probe_ms", "put_ms",
                                           "nas_prepare_ms", "nas_write_hash_ms", "nas_sync_ms"})
            self.assertEqual((self.config.allowed_roots[0] / name).read_bytes(), payload)
            target = self.base / ("download-%d" % index)
            download = self.direct.download(name, str(target), lambda *args: None, threading.Event())
            self.assertEqual(set(download), {"slot_ms", "endpoint_ms", "headers_ms", "nas_hash_ms", "body_ms",
                                             "cache_write_hash_ms"})
            for duration in (*upload.values(), *download.values()):
                self.assertIs(type(duration), int)
                self.assertGreaterEqual(duration, 0)
            if not payload:
                self.assertEqual((upload["nas_write_hash_ms"], download["cache_write_hash_ms"]), (0, 0))
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(self.request("PUT", name, b"replacement")[0], 409)
            self.assertEqual((self.config.allowed_roots[0] / name).read_bytes(), payload)
            self.assertFalse(list(self.config.allowed_roots[0].glob(".nass3cp-direct-*.part")))

    def test_legacy_or_invalid_remote_timings_do_not_affect_verified_transfers(self):
        source = self.base / "local.bin"
        source.write_bytes(b"data")
        digest = hashlib.sha256(b"data").hexdigest()
        for index, remote in enumerate((None, {"nas_prepare_ms": "90", "nas_rehash_ms": True, "nas_write_hash_ms": -1,
                                              "nas_sync_ms": 10**12, "put_ms": -1, "unknown": 9})):
            result = {"status": "complete", "size": 4, "sha256": digest}
            response = io.BytesIO(b"data")
            response.headers = {"Content-Length": "4", "X-Nass3cp-SHA256": digest}
            if remote is not None:
                result["timings"] = remote
                response.headers["X-Nass3cp-Hash-Ms"] = "-13"
            target = self.base / ("target-%d.bin" % index)
            replies = [io.BytesIO(json.dumps(result).encode()), response]
            with patch.object(self.direct, "_probe_resume", return_value=None), patch.object(
                    self.api.opener, "open", side_effect=replies):
                upload = self.direct.upload(str(source), "remote.bin", 0, lambda *args: None, threading.Event())
                download = self.direct.download("remote.bin", str(target), lambda *args: None, threading.Event())
            self.assertEqual(set(upload), {"slot_ms", "endpoint_ms", "client_hash_ms", "probe_ms", "put_ms"})
            self.assertGreaterEqual(upload["put_ms"], 0)
            self.assertNotIn("nas_hash_ms", download)
            self.assertEqual(target.read_bytes(), b"data")

    def test_upload_releases_the_slot_before_reporting_success(self):
        send_json = RequestHandler._send_json
        responses = []

        def observe(handler, status, value):
            responses.append((status, handler.app.direct_lock.locked()))
            send_json(handler, status, value)

        with patch.object(RequestHandler, "_send_json", observe):
            self.assertEqual(self.request("PUT", "saved.bin", b"file")[0], 201)
        self.assertEqual(responses, [(201, False)])

    def test_cleanup_error_after_publication_does_not_leak_the_slot(self):
        target = self.config.allowed_roots[0] / "saved.bin"
        unlink = Path.unlink

        def fail_cleanup(path, *args, **kwargs):
            if path.parent == target.parent and path.suffix == ".part" and target.exists():
                raise PermissionError("simulated cleanup failure")
            return unlink(path, *args, **kwargs)

        with self.assertLogs("nass3cp.direct", level="WARNING"), patch.object(Path, "unlink", fail_cleanup):
            self.assertEqual(self.request("PUT", target.name, b"file")[0], 201)
        self.assertFalse(self.app.direct_lock.locked())
        self.assertEqual(self.request("GET", target.name)[::2], (200, b"file"))

    def test_checksum_failure_boundaries_auth_and_disabled_routes(self):
        self.assertEqual(self.request("PUT", "bad.txt", b"bad", "0" * 64)[0], 400)
        self.assertFalse((self.config.allowed_roots[0] / "bad.txt").exists())
        self.assertEqual(self.request("PUT", "../escape.txt", b"escape")[0], 403)
        self.assertEqual(self.request("GET", "hello", password="wrong")[0], 401)
        self.app.nathole = None
        self.assertEqual(self.request("PUT", "disabled.txt", b"disabled")[0], 404)
        self.assertEqual(self.request("GET", "hello")[0], 404)
        self.assertFalse(list(self.config.allowed_roots[0].glob(".nass3cp-direct-*.part")))

    def test_incomplete_upload_is_cleaned_and_never_published(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.connect()
        connection.putrequest("PUT", "/v1/files?path=incomplete.txt")
        connection.putheader("Authorization", "Bearer test-password")
        connection.putheader("Content-Length", "100")
        connection.putheader("X-Nass3cp-SHA256", "0" * 64)
        connection.endheaders()
        connection.send(b"short")
        connection.sock.shutdown(1)
        response = connection.getresponse()
        self.assertEqual(response.status, 400)
        response.read()
        connection.close()
        self.assertFalse((self.config.allowed_roots[0] / "incomplete.txt").exists())
        self.assertFalse(list(self.config.allowed_roots[0].glob(".nass3cp-direct-*.part")))

    def resume_request(self, method, path, key):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.request(method, "/v1/files/resume?" + urlencode({"path": path, "key": key}),
                               headers={"Authorization": "Bearer test-password"})
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            connection.close()

    def resume_put(self, path, key, offset, declared, sent, digest, mtime_ns=0):
        """Send a resumable upload that declares `declared` bytes but only sends `sent`."""
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            connection.putrequest("PUT", "/v1/files?" + urlencode({"path": path}))
            connection.putheader("Authorization", "Bearer test-password")
            connection.putheader("Content-Length", str(declared))
            connection.putheader("X-Nass3cp-SHA256", digest)
            connection.putheader("X-Nass3cp-Mtime-Ns", str(mtime_ns))
            connection.putheader("X-Nass3cp-Resume-Key", key)
            connection.putheader("X-Nass3cp-Resume-Offset", str(offset))
            connection.endheaders()
            connection.send(sent)
            connection.sock.shutdown(1)
            response = connection.getresponse()
            status = response.status
            response.read()
            return status
        finally:
            connection.close()

    def test_interrupted_resumable_upload_keeps_the_part_and_resumes(self):
        payload = bytes(range(256)) * 4096
        source = self.base / "resume-source.bin"
        source.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        name = "resume.bin"
        key = resume_key(name, len(payload), 123456789000, digest)
        half = len(payload) // 2
        self.assertEqual(self.resume_put(name, key, 0, len(payload), payload[:half], digest, 123456789000), 400)
        self.assertFalse((self.config.allowed_roots[0] / name).exists())
        status, record = self.resume_request("GET", name, key)
        self.assertEqual(status, 200)
        self.assertEqual(record["offset"], half)
        seen = []
        timings = self.direct.upload(str(source), name, 123456789000,
                                     lambda label, done, total: seen.append((label, done)), threading.Event())
        self.assertGreaterEqual(timings["nas_rehash_ms"], 0)
        self.assertGreaterEqual(timings["nas_prepare_ms"], timings["nas_rehash_ms"])
        self.assertEqual((self.config.allowed_roots[0] / name).read_bytes(), payload)
        uploads = [done for label, done in seen if label == "upload via nathole"]
        self.assertTrue(uploads and uploads[0] > half)
        self.assertFalse(self.direct.has_resume_state(name))
        self.assertEqual(self.resume_request("GET", name, key)[1], {"offset": 0})
        self.assertFalse(list(self.config.allowed_roots[0].glob(".nass3cp-direct-*")))

    def test_resume_metadata_mismatch_discards_the_stored_part(self):
        payload = b"x" * 4096
        digest = hashlib.sha256(payload).hexdigest()
        key = "b" * 32
        self.assertEqual(self.resume_put("mismatch.bin", key, 0, len(payload), payload[:2048], digest, 5), 400)
        self.assertEqual(self.resume_request("GET", "mismatch.bin", key)[1]["offset"], 2048)
        self.assertEqual(self.resume_put("mismatch.bin", key, 2048, len(payload) - 2048, payload[2048:],
                                         hashlib.sha256(b"other").hexdigest(), 5), 409)
        self.assertEqual(self.resume_request("GET", "mismatch.bin", key)[1], {"offset": 0})
        self.assertFalse(list(self.config.allowed_roots[0].glob(".nass3cp-direct-*")))

    def test_resume_state_is_zero_without_a_part_and_discard_removes_it(self):
        self.assertEqual(self.resume_request("GET", "nothing.bin", "c" * 32), (200, {"offset": 0}))
        payload = b"y" * 1024
        digest = hashlib.sha256(payload).hexdigest()
        key = "d" * 32
        self.assertEqual(self.resume_put("discard.bin", key, 0, len(payload), payload[:512], digest, 1), 400)
        self.assertEqual(self.resume_request("GET", "discard.bin", key)[1]["offset"], 512)
        self.assertEqual(self.resume_request("DELETE", "discard.bin", key)[0], 200)
        self.assertEqual(self.resume_request("GET", "discard.bin", key)[1], {"offset": 0})
        self.assertFalse(list(self.config.allowed_roots[0].glob(".nass3cp-direct-*")))

    def test_discard_cannot_remove_a_busy_or_different_destinations_partial(self):
        name, key = "first.bin", "e" * 32
        digest = hashlib.sha256(b"data").hexdigest()
        self.assertEqual(self.resume_put(name, key, 0, 4, b"da", digest), 400)
        with self.app.direct_lock:
            status, value = self.resume_request("DELETE", name, key)
        self.assertEqual((status, value["error"]["code"]), (409, "direct_busy"))
        status, value = self.resume_request("DELETE", "other.bin", key)
        self.assertEqual((status, value["error"]["code"]), (409, "resume_mismatch"))
        self.assertEqual(self.resume_put("other.bin", key, 0, 4, b"data", digest), 409)
        self.assertEqual(self.resume_request("GET", name, key)[1]["offset"], 2)
        self.assertEqual(self.resume_put(name, key, 2, 2, b"ta", digest), 201)
        self.assertEqual((self.config.allowed_roots[0] / name).read_bytes(), b"data")

    def test_failed_discard_can_be_retried_with_the_same_key(self):
        name, key = "retry.bin", "f" * 32
        digest = hashlib.sha256(b"data").hexdigest()
        self.assertEqual(self.resume_put(name, key, 0, 4, b"da", digest), 400)
        self.direct._resume_keys[name] = key
        with patch.object(self.direct.tunnel, "endpoint", side_effect=TimeoutError("offline")):
            self.assertFalse(self.direct.discard(name))
        self.assertTrue(self.direct.has_resume_state(name))
        self.assertTrue(self.direct.discard(name))
        self.assertFalse(self.direct.has_resume_state(name))
        self.assertEqual(self.resume_request("GET", name, key)[1], {"offset": 0})

    def test_client_uploads_the_whole_file_when_the_nas_cannot_resume(self):
        payload = b"z" * 2048
        source = self.base / "legacy.bin"
        source.write_bytes(payload)
        with patch.object(DirectTransfers, "_probe_resume", return_value=None):
            self.direct.upload(str(source), "legacy.bin", 1, lambda *args: None, threading.Event())
        self.assertEqual((self.config.allowed_roots[0] / "legacy.bin").read_bytes(), payload)

    def test_cancelled_download_removes_partial_but_existing_destination_is_kept(self):
        payload = b"a" * (256 * 1024)
        (self.config.allowed_roots[0] / "file.bin").write_bytes(payload)
        target = self.base / "destination.bin"
        cancelled = threading.Event()
        def progress(label, received, total):
            if received:
                cancelled.set()
        with self.assertRaises(DownloadCancelled):
            self.direct.download("file.bin", str(target), progress, cancelled)
        self.assertFalse(target.exists())
        target.write_bytes(b"keep")
        with self.assertRaises(Nass3cpError):
            self.direct.download("file.bin", str(target), lambda *args: None, threading.Event())
        self.assertEqual(target.read_bytes(), b"keep")

    def test_direct_transfer_slot_is_shared_between_upload_and_download(self):
        entered = threading.Event()
        self.direct.lock.acquire()
        cancelled = threading.Event()
        errors = []
        def wait():
            try:
                with self.direct._connection(cancelled, DownloadCancelled, lambda *args: entered.set()):
                    self.fail("the occupied slot was entered")
            except DownloadCancelled:
                errors.append("cancelled")
        thread = threading.Thread(target=wait)
        thread.start()
        self.assertTrue(entered.wait(2))
        cancelled.set()
        thread.join(2)
        self.direct.lock.release()
        self.assertEqual(errors, ["cancelled"])
        self.app.direct_lock.acquire()
        try:
            self.assertEqual(self.request("PUT", "busy.txt", b"data")[0], 409)
        finally:
            self.app.direct_lock.release()

    def test_link_endpoint_returns_the_nas_side_snapshot(self):
        self.app.nathole.link.return_value = {"state": "ready", "host": {"cpu_percent": 12.5},
                                             "transport": {"cwnd": 64.0, "inflight": 8}}
        value = self.api.request("GET", "/v1/nathole/link")
        self.assertEqual(value["host"]["cpu_percent"], 12.5)
        self.assertEqual(value["transport"]["inflight"], 8)
        self.app.nathole.link.assert_called_once_with()
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("GET", "/v1/nathole/link", headers={"Authorization": "Bearer test-password",
                                                                   "X-Nass3cp-Peer": "imported"})
            self.assertEqual(connection.getresponse().status, 200)
            self.app.nathole.link.assert_called_with("imported")
        finally:
            connection.close()

    def test_remote_plain_http_cannot_register_new_credentials(self):
        with patch("nass3cp.server.ipaddress.ip_address", return_value=SimpleNamespace(is_loopback=False)):
            with self.assertRaises(ProtocolError) as error:
                self.api.request("POST", "/v1/nathole/peers", {})
        self.assertEqual(error.exception.__cause__.code, 403)
        self.app.nathole.register.assert_not_called()


@unittest.skipUnless(PROGRAM.is_file(), "optional nathole submodule is not initialized")
class NatholeIntegrationTests(unittest.TestCase):
    def test_shutdown_during_process_creation_reaps_the_late_child(self):
        with tempfile.TemporaryDirectory(prefix="nass3cp-nathole-stop-") as temporary:
            configuration = Path(temporary) / "service.json"
            configuration.write_text('{"version": 1, "peers": []}', encoding="utf-8")
            service = ServiceProcess(PROGRAM, configuration)
            created, release = threading.Event(), threading.Event()
            children = []
            original_spawn = subprocess.Popen

            def delayed_spawn(*args, **kwargs):
                process = original_spawn(*args, **kwargs)
                children.append(process)
                created.set()
                if not release.wait(5):
                    process.kill()
                    raise RuntimeError("test did not release the child")
                return process

            with patch("nass3cp.nathole.subprocess.Popen", side_effect=delayed_spawn):
                service.thread = threading.Thread(target=service._monitor, daemon=True)
                service.thread.start()
                closing = None
                try:
                    self.assertTrue(created.wait(5))
                    closing = threading.Thread(target=service.close, daemon=True)
                    closing.start()
                    self.assertTrue(service.closed.wait(2))
                    release.set()
                    closing.join(5)
                    self.assertFalse(closing.is_alive(), "shutdown left a daemon running")
                    self.assertFalse(service.thread.is_alive())
                    self.assertIsNotNone(children[0].poll())
                finally:
                    release.set()
                    for process in children:
                        if process.poll() is None:
                            process.kill()
                            process.wait(5)
                    if closing:
                        closing.join(5)
                    service.close()

    def test_configured_values_are_preferences_negotiated_against_the_peer(self):
        sys.path.insert(0, str(PROGRAM.parent))
        try:
            import nat4_rudp as rudp
        finally:
            sys.path.pop(0)
        tuned = rudp.ReliableUDP(("127.0.0.1", 1), "session", "0", "1", b"k" * 32, True, rate=0,
                                 chunk=500, window=32, queue=64)
        # A lower preference sends smaller packets, but never accepts less than the baseline.
        self.assertEqual((tuned.tx_chunk, tuned.tx_window, tuned.buffer), (500, 32, 64))
        self.assertEqual((tuned.rx_chunk, tuned.rx_window), (rudp.CHUNK, rudp.WINDOW))
        self.assertEqual(tuned.stats()["max_inflight_bytes"], 500 * 32)
        asyncio.run(tuned.write(b"x" * 1200))
        sizes = []
        while not tuned.tx_queue.empty():
            sizes.append(len(tuned.tx_queue.get_nowait()))
        self.assertEqual(sizes, [500, 500, 200])
        # A larger preference raises what this side accepts, but sending waits for the peer.
        larger = rudp.ReliableUDP(("127.0.0.1", 1), "session", "0", "1", b"k" * 32, True, rate=0,
                                  chunk=rudp.MAX_CHUNK + 100, window=rudp.MAX_WINDOW, queue=rudp.QUEUE * 2,
                                  credit=rudp.MAX_CREDIT + 1)
        capacity = min(rudp.MAX_WINDOW, (rudp.DEFAULT_BUFFER_BUDGET_MIB << 20) // rudp.MAX_CHUNK)
        self.assertEqual((larger.rx_chunk, larger.rx_window), (rudp.MAX_CHUNK, capacity))
        self.assertEqual((larger.tx_chunk, larger.tx_window), (rudp.CHUNK, rudp.WINDOW))
        self.assertEqual((larger.rx_credit, larger.tx_credit), (rudp.MAX_CREDIT, rudp.CREDIT_LIMIT))
        self.assertEqual(larger.buffer, rudp.QUEUE * 2)
        self.assertEqual(larger._advertisement(),
                         ((rudp.MAX_CREDIT >> 10) << 48) | (rudp.HELLO_TAG << 32)
                         | (rudp.MAX_CHUNK << 16) | capacity)
        larger._learn_peer(((rudp.MAX_CREDIT >> 10) << 48) | (rudp.HELLO_TAG << 32)
                           | (rudp.MAX_CHUNK << 16) | rudp.MAX_WINDOW)
        self.assertEqual((larger.tx_chunk, larger.tx_window, larger.tx_credit),
                         (rudp.MAX_CHUNK, capacity, rudp.MAX_CREDIT))
        # The smaller advertised limit wins in each direction.
        larger._learn_peer((512 << 48) | (rudp.HELLO_TAG << 32) | (1000 << 16) | 64)
        self.assertEqual((larger.tx_chunk, larger.tx_window, larger.tx_credit), (1000, 64, 512 * 1024))
        # An older peer puts a plain selective-ack mask in that field and changes nothing.
        larger._learn_peer(0)
        self.assertEqual((larger.tx_chunk, larger.tx_window, larger.tx_credit), (1000, 64, 512 * 1024))

    def test_transport_stats_line_from_the_worker_parses_into_the_snapshot(self):
        sys.path.insert(0, str(PROGRAM.parent))
        try:
            import nat4_rudp as rudp
        finally:
            sys.path.pop(0)
        channel = rudp.ReliableUDP(("127.0.0.1", 1), "session", "0", "1", b"k" * 32, True, rate=0)
        line = "[transport] stats " + " ".join("{}={}".format(name, value)
                                              for name, value in channel.stats().items())
        service = ServiceProcess(PROGRAM, Path("unused.json"))
        service._observe(line)
        transport = service.snapshot()["transport"]
        self.assertEqual((transport["cwnd"], transport["inflight"]), (4.0, 0))
        self.assertEqual((transport["window"], transport["chunk"]), (rudp.WINDOW, rudp.CHUNK))
        self.assertEqual((transport["active_window"], transport["ssthresh"]), (rudp.WINDOW, rudp.WINDOW))
        self.assertEqual(transport["rx_window"], rudp.DEFAULT_WINDOW)
        self.assertEqual(transport["buffer_budget_mib"], 128)
        self.assertEqual(transport["delivery_bps"], 0)
        self.assertEqual((transport["inflight_bytes"], transport["max_inflight_bytes"]),
                         (0, rudp.WINDOW * rudp.CHUNK))
        self.assertEqual((transport["sack_span"], transport["queue"]), (rudp.SACK_SPAN, rudp.QUEUE))
        self.assertEqual(transport["credit"], rudp.CREDIT_LIMIT)
        self.assertEqual(transport["active_credit"], rudp.CREDIT_LIMIT)
        self.assertEqual(transport["fast_retransmissions"], 0)
        self.assertIsNone(transport["srtt_ms"])
        self.assertEqual((transport["hmac_checks"], transport["hmac_failures"]), (0, 0))
        self.assertIsNone(transport["hmac_failure_rate"])

    def test_browser_enrolls_and_transfers_through_real_supervised_tunnel(self):
        sys.path.insert(0, str(PROGRAM.parent))
        try:
            import nat4_demo as n
        finally:
            sys.path.pop(0)
        with tempfile.TemporaryDirectory(prefix="nass3cp-nathole-test-") as temporary:
            base = Path(temporary)
            with n.Server(("127.0.0.1", 0), n.ServerConfig(rounds=2, round_ms=700)) as coordinator:
                config = config_for(base, NatholeConfig(n.addr_text(coordinator.address), PROGRAM))
                app = ServerApp(config)
                app.s3 = Mock()
                server = Nass3cpHTTPServer(("127.0.0.1", 0), RequestHandler, app)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                app.nathole = ServerTunnels(config.nathole, config.state_dir, n.addr_text(server.server_address))
                browser = None
                try:
                    app.nathole.start()
                    api = ApiClient("http://" + n.addr_text(server.server_address), "test-password", trusted_tunnel=True)
                    info = api.request("GET", "/v1/health")
                    self.assertEqual(info["transports"], ["s3", "nathole"])
                    browser = BrowserServer(api, ".", port=0, capabilities=info, download_concurrency=4)
                    browser_thread = threading.Thread(target=browser.serve_forever, daemon=True)
                    browser_thread.start()
                    cookie = None
                    def request(method, path, body=None, action=None):
                        headers = {"Cookie": cookie} if cookie else {}
                        if action:
                            headers["X-Nass3cp-Request"] = action
                        if isinstance(body, dict):
                            body = json.dumps(body).encode("utf-8")
                            headers["Content-Type"] = "application/json"
                        elif isinstance(body, bytes):
                            headers["Content-Type"] = "application/octet-stream"
                        connection = http.client.HTTPConnection("127.0.0.1", browser.server_port, timeout=10)
                        try:
                            connection.request(method, path, body=body, headers=headers)
                            response = connection.getresponse()
                            return response.status, dict(response.getheaders()), response.read()
                        finally:
                            connection.close()
                    def wait_item(kind, identifier, status):
                        deadline = time.monotonic() + 45
                        while time.monotonic() < deadline:
                            code, _, data = request("GET", "/api/" + kind)
                            self.assertEqual(code, 200)
                            item = next(value for value in json.loads(data)["items"] if value["id"] == identifier)
                            if item["status"] == status:
                                return item
                            self.assertNotIn(item["status"], ("failed", "cancelled"), item)
                            time.sleep(0.05)
                        self.fail("transfer did not finish: " + repr(item))
                    launch = urlsplit(browser.url)
                    status, headers, _ = request("GET", launch.path + "?" + launch.query)
                    self.assertEqual(status, 303)
                    cookie = headers["Set-Cookie"].split(";", 1)[0]
                    _, _, page = request("GET", "/")
                    self.assertIn(b'id="download-transport"', page)
                    self.assertIn(b'value="nathole"', page)
                    self.assertIn(b'value="s3"', page)
                    self.assertFalse(list(app.nathole.peer_directory.iterdir()))
                    payload = bytes(range(256)) * 1024
                    with patch("nass3cp.nathole.client_state_directory", return_value=base / "client-state"), patch.dict(
                            os.environ, {"NASS3CP_NATHOLE_KEYS": "", "NASS3CP_NATHOLE_PROGRAM": ""}):
                        code, _, data = request("POST", "/api/uploads", {"path": ".", "transport": "nathole",
                            "files": [{"name": "测试.bin", "size": len(payload), "mtime_ms": 123000}]}, "upload")
                        self.assertEqual(code, 202)
                        upload_id = json.loads(data)["enqueued_ids"][0]
                        code, _, data = request("PUT", "/api/uploads/" + upload_id + "/file", payload, "upload")
                        self.assertEqual(code, 202, data)
                        item = wait_item("uploads", upload_id, "complete")
                        self.assertEqual(item["transport"], "nathole")
                        self.assertTrue({"queue_ms", "path_check_ms", "stage_ms", "endpoint_ms", "put_ms",
                                         "nas_write_hash_ms", "nas_sync_ms"}.issubset(item["timings"]))
                        self.assertEqual(item["link"]["state"], "ready")
                        self.assertTrue(item["link"]["endpoint"].startswith("127.0.0.1:"))
                        self.assertEqual((config.allowed_roots[0] / "测试.bin").read_bytes(), payload)
                        code, _, data = request("POST", "/api/downloads", {
                            "paths": ["测试.bin"], "transport": "nathole"}, "download")
                        self.assertEqual(code, 202)
                        download_id = json.loads(data)["enqueued_ids"][0]
                        ready = wait_item("downloads", download_id, "ready")
                        self.assertEqual(ready["transport"], "nathole")
                        self.assertTrue({"queue_ms", "path_check_ms", "endpoint_ms", "headers_ms", "nas_hash_ms",
                                         "body_ms", "cache_write_hash_ms"}.issubset(ready["timings"]))
                        self.assertNotIn("browser_send_ms", ready["timings"])
                        link = ready["link"]
                        self.assertEqual(link["state"], "ready")
                        self.assertEqual(link["coordinator"], n.addr_text(coordinator.address))
                        self.assertTrue(link["room"].startswith("nass3cp-"))
                        self.assertTrue(link["endpoint"].startswith("127.0.0.1:"))
                        self.assertIs(link["direct"], True)
                        self.assertIs(link["mutual_tls"], True)
                        self.assertEqual(link["round_trips"], 3)
                        self.assertEqual(link["strategy"], "predict")
                        self.assertEqual(len(link["samples"]), 3)
                        deadline = time.monotonic() + 15
                        while time.monotonic() < deadline:
                            if ("nat_type" in link and "send_samples" in link.get("transport", {})
                                    and "send_samples" in link.get("nas", {}).get("transport", {})):
                                break
                            time.sleep(0.1)
                            _, _, data = request("GET", "/api/downloads")
                            link = next(value for value in json.loads(data)["items"]
                                        if value["id"] == download_id)["link"]
                        for transport in (link["transport"], link["nas"]["transport"]):
                            self.assertGreater(transport["send_samples"], 0)
                            for key in ("worker_cpu_percent", "tx_pps", "rx_pps", "stream_credit_pct", "send_bdp_pct"):
                                self.assertGreaterEqual(transport[key], 0)
                            self.assertLessEqual(transport["active_window"], transport["window"])
                            shares = [value for key, value in transport.items() if key.startswith("send_")
                                      and key.endswith("_pct")]
                            self.assertAlmostEqual(sum(shares), 100, delta=0.31)
                            self.assertGreater(transport["hmac_checks"], 0)
                            self.assertEqual(transport["hmac_failure_rate"],
                                             transport["hmac_failures"] / transport["hmac_checks"])
                        _, _, data = request("GET", "/api/uploads")
                        upload_link = json.loads(data)["items"][0]["link"]
                        self.assertIn("hmac_failure_rate", upload_link["transport"])
                        self.assertIn("hmac_failure_rate", upload_link["nas"]["transport"])
                        for kind in ("uploads", "downloads"):
                            code, _, data = request("GET", "/api/" + kind + "?link=shared")
                            self.assertEqual(code, 200)
                            compact = json.loads(data)
                            self.assertIn("send_samples", compact["link"]["transport"])
                            self.assertNotIn("link", compact["items"][0])
                            self.assertIn("timings", compact["items"][0])
                        self.assertEqual(link["nat_mapping"], "stable")
                        self.assertEqual(link["nat_filtering"], "address-restricted-or-full-cone")
                        self.assertEqual(link["nat_type"], "NAT1/NAT2")
                        code, _, data = request("GET", "/api/downloads/" + download_id + "/file")
                        self.assertEqual((code, data), (200, payload))
                        saved = wait_item("downloads", download_id, "complete")
                        self.assertGreaterEqual(saved["timings"]["browser_wait_ms"], 0)
                        self.assertGreaterEqual(saved["timings"]["browser_send_ms"], 0)
                        self.assertEqual(len(list(app.nathole.peer_directory.iterdir())), 1)
                        app.s3.assert_not_called()
                        self.assertEqual(app.s3.mock_calls, [])
                        self.assertFalse(list(config.allowed_roots[0].glob(".nass3cp-direct-*.part")))
                finally:
                    if browser:
                        browser.shutdown()
                        browser.server_close()
                        browser_thread.join(5)
                    app.nathole.close()
                    server.shutdown()
                    server.server_close()
                    thread.join(5)
                    app.stop()


if __name__ == "__main__":
    unittest.main()
