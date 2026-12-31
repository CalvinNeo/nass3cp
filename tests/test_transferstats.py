"""File and worker measurements without a network, worker process or real timers."""

import json
import unittest
from unittest.mock import Mock, patch

from nass3cp.transferstats import TransferStats


class TransferStatsTests(unittest.TestCase):
    def setUp(self):
        clock = patch("nass3cp.transferstats.time")
        self.clock = clock.start().monotonic
        self.addCleanup(clock.stop)
        self.clock.return_value = 0
        self.direct = Mock()
        self.progress = Mock()

    def test_download_measures_body_only_and_freezes_on_completion(self):
        stats = TransferStats()
        with stats.track(self.direct, self.progress) as progress:
            progress("waiting for nathole", 0, 0)
            self.assertIsNone(stats.snapshot())
            self.direct.watch_transfer.assert_not_called()
            self.clock.return_value = 10
            progress("nathole payload", 0, 400)
            self.assertEqual(self.progress.call_count, 1)
            self.clock.return_value = 10.5
            progress("download via nathole", 100, 400)
            self.assertNotIn("peak_bps", stats.snapshot())
            self.clock.return_value = 11
            progress("download via nathole", 300, 400)
            self.clock.return_value = 12
            progress("download via nathole", 400, 400)
            progress("verify download", 400, 400)
        snapshot = stats.snapshot()
        self.assertEqual((snapshot["elapsed_ms"], snapshot["bytes"], snapshot["average_bps"], snapshot["peak_bps"]),
                         (2000, 400, 200, 300))
        self.assertTrue(snapshot["finished"])
        self.direct.watch_transfer.return_value.assert_called_once_with()
        self.clock.return_value = 50
        self.direct.watch_transfer.call_args.args[0]("client", self.report(1))
        self.assertEqual(stats.snapshot(), snapshot)

    def test_short_resumed_put_counts_only_new_bytes_and_no_artificial_peak(self):
        stats = TransferStats(upload=True)
        with stats.track(object(), self.progress) as progress:
            progress("nathole payload", 90, 100)
            self.clock.return_value = 0.5
            progress("upload via nathole", 100, 100)
        snapshot = stats.snapshot()
        self.assertEqual((snapshot["bytes"], snapshot["average_bps"]), (10, 20))
        self.assertNotIn("peak_bps", snapshot)
        self.assertEqual(snapshot["client"], {})

    def test_resume_mismatch_resets_buckets_and_samples_without_leaking_a_subscription(self):
        stats = TransferStats(upload=True)
        with stats.track(self.direct, self.progress) as progress:
            progress("nathole payload", 1000, 5000)
            self.clock.return_value = 2
            progress("upload via nathole", 5000, 5000)
            stats.observe("client", self.report(1, worker_cpu_percent=90))
            progress("nathole payload", 0, 5000)
            self.clock.return_value = 7
            progress("upload via nathole", 5000, 5000)
        snapshot = stats.snapshot()
        self.assertEqual((snapshot["bytes"], snapshot["elapsed_ms"], snapshot["peak_bps"]), (5000, 5000, 1000))
        self.assertEqual(snapshot["client"], {})
        self.direct.watch_transfer.assert_called_once()
        self.direct.watch_transfer.return_value.assert_called_once_with()

    def test_failed_watch_or_cleanup_cannot_replace_a_transfer_error(self):
        for fail_start in (False, True):
            direct = Mock()
            if fail_start:
                direct.watch_transfer.side_effect = ValueError("bad observer")
            else:
                direct.watch_transfer.return_value.side_effect = ValueError("bad cleanup")
            stats = TransferStats()
            with self.subTest(fail_start=fail_start), self.assertRaisesRegex(OSError, "interrupted"):
                with stats.track(direct, self.progress) as progress:
                    progress("nathole payload", 0, 10)
                    raise OSError("interrupted")
            self.assertTrue(stats.snapshot()["finished"])

    @staticmethod
    def report(sequence, **fields):
        return dict({"sample_epoch": 123, "sample_no": sequence, "sample_ms": 2000}, **fields)

    def test_complete_intervals_and_counter_coverage_are_distinct(self):
        stats = TransferStats()
        with stats.track(self.direct, self.progress) as progress:
            progress("nathole payload", 0, 100)
            self.clock.return_value = 1
            stats.observe("client", self.report(1, sample_age_ms=1100, retransmissions=0))
            stats.observe("client", self.report(2, retransmissions=9, fast_retransmissions=4,
                                                worker_cpu_percent=99, ack_wait_peak_ms=400))
            self.assertEqual(stats.snapshot()["client"], {})
            self.clock.return_value = 3.5
            stats.observe("client", self.report(3, sample_age_ms=500, retransmissions=12, fast_retransmissions=5,
                                                worker_cpu_percent=50, send_samples=20, cwnd_mean=8, cwnd_min=3,
                                                ack_wait_peak_ms=65, rx_open_gaps=2, rx_payload_bps=300))
            self.clock.return_value = 7.5
            for wrong in (self.report(3), self.report(2), self.report(4, sample_epoch=456),
                          self.report(4, sample_ms=0), self.report(True), {}, None):
                stats.observe("client", wrong)
            stats.observe("client", self.report(4, sample_ms=4000, retransmissions=15, fast_retransmissions=6,
                                                worker_cpu_percent=80, send_samples=60, cwnd_mean=16, cwnd_min=5,
                                                ack_wait_peak_ms=45, rx_open_gaps=3, rx_payload_bps=200))
        client = stats.snapshot()["client"]
        self.assertEqual((client["intervals"], client["sampled_ms"], client["counter_intervals"]), (2, 6000, 2))
        self.assertEqual((client["cpu_mean"], client["cpu_peak"], client["busiest"]["worker_cpu_percent"]),
                         (70, 80, 50))
        self.assertEqual((client["cwnd_mean"], client["cwnd_min"], client["ack_wait_peak_ms"], client["rx_open_gaps"]),
                         (14, 3, 65, 3))
        self.assertEqual((client["retransmissions"], client["fast_retransmissions"], client["timeout_retransmissions"]),
                         (6, 2, 4))

    def test_busiest_intervals_follow_file_direction_and_only_keep_numeric_metrics(self):
        for upload in (False, True):
            stats = TransferStats(upload=upload)
            self.clock.return_value = 0
            with stats.track(self.direct, self.progress) as progress:
                progress("nathole payload", 0, 100)
                for sequence, rate in enumerate((100, 200), 1):
                    self.clock.return_value = sequence * 2
                    for side in ("nas", "client"):
                        stats.observe(side, self.report(sequence, tx_payload_bps=rate, rx_payload_bps=400 - rate,
                                                        tx_data_pps=12, rx_data_pps=14, worker_cpu_percent=sequence * 20,
                                                        send_cwnd_pct=40, send_rate_pct=150, stream_credit_pct=2,
                                                        srtt_ms=float("nan"), secret="not-a-metric"))
            snapshot = stats.snapshot()
            sender, receiver = ("client", "nas") if upload else ("nas", "client")
            self.assertEqual(snapshot[sender]["busiest"], {"tx_data_pps": 12, "worker_cpu_percent": 40,
                                                           "send_cwnd_pct": 40, "stream_credit_pct": 2})
            self.assertEqual(snapshot[receiver]["busiest"], {"rx_data_pps": 14, "worker_cpu_percent": 20})
            self.assertNotIn("not-a-metric", json.dumps(snapshot, allow_nan=False))
            snapshot[sender]["busiest"].clear()
            self.assertEqual(stats.snapshot()[sender]["busiest_bps"], 200)
            self.assertTrue(stats.snapshot()[sender]["busiest"])

    def test_counter_reset_is_not_counted_as_traffic(self):
        stats = TransferStats()
        with stats.track(self.direct, self.progress) as progress:
            progress("nathole payload", 0, 100)
            for sequence, count in ((1, 1000), (2, 10), (4, 110)):
                self.clock.return_value = sequence * 2
                stats.observe("nas", self.report(sequence, hmac_checks=count, hmac_failures=count // 100,
                                                 rx_settled=count, rx_missing=count // 50, data_packets=count,
                                                 retransmissions=count // 10, udp_rcvbuf=4096, buffer_budget_mib=64))
        nas = stats.snapshot()["nas"]
        self.assertEqual((nas["counter_intervals"], nas["data_packets"], nas["retransmissions"]), (2, 100, 10))
        self.assertEqual((nas["hmac_checks"], nas["hmac_failures"], nas["hmac_failure_rate"]), (100, 1, 0.01))
        self.assertEqual((nas["rx_settled"], nas["rx_missing"], nas["udp_rcvbuf"]), (100, 2, 4096))
        self.assertEqual(nas["buffer_budget_mib"], 64)
        self.assertNotIn("timeout_retransmissions", nas)
