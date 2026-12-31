"""Bounded per-file measurements for browser transfers over a shared tunnel."""

from contextlib import contextmanager, suppress
import math
import threading
import time


COUNTERS = ("data_packets", "retransmissions", "fast_retransmissions", "backoffs", "tail_timeouts", "sack_timeouts",
            "timeout_bursts", "burst_packets", "slow_acks", "loop_stalls", "rx_missing", "rx_settled",
            "rx_reordered", "duplicate_data", "hmac_checks", "hmac_failures")
SEND_SHARES = ("send_empty_pct", "send_cwnd_pct", "send_window_pct", "send_bdp_pct", "send_rate_pct",
               "send_ready_pct", "send_paused_pct")
PEAK_TIMES = ("ack_wait_peak_ms", "ack_send_peak_ms", "loop_lag_peak_ms")
REPORT_INTS = COUNTERS + ("sample_epoch", "sample_no", "sample_ms", "udp_rcvbuf", "buffer_budget_mib", "rx_open_gaps",
                          "tx_data_pps", "rx_data_pps", "tx_payload_bps", "rx_payload_bps")
REPORT_FLOATS = ("cwnd_mean", "cwnd_min", "tx_data_mean_bytes", "rx_data_mean_bytes") + PEAK_TIMES


def _number(value):
    return type(value) in (int, float) and 0 <= value <= 2 ** 53 - 1 and math.isfinite(value)


class _WorkerStats:
    """Use complete intervals and only difference counters within a worker epoch."""

    def __init__(self, sending):
        self.sending = sending
        self.previous = None
        self.totals = {}
        self.cpu_total = self.cpu_ms = self.cwnd_total = self.cwnd_count = 0

    def observe(self, report, elapsed):
        epoch, sequence = report.get("sample_epoch"), report.get("sample_no")
        if (type(epoch) is not int or type(sequence) is not int or not 0 <= epoch < 2 ** 48
                or not 1 <= sequence <= 2 ** 53 - 1):
            return
        age = report.get("sample_age_ms", 0)
        if not _number(age) or age > elapsed * 1000:
            return
        duration = report.get("sample_ms")
        if type(duration) is not int or not 0 < duration <= 60000:
            return
        previous = self.previous
        if previous is not None and (epoch != previous["sample_epoch"] or sequence <= previous["sample_no"]):
            return
        self.previous = {name: report[name] for name in COUNTERS + ("sample_epoch", "sample_no") if name in report}
        if type(report.get("udp_rcvbuf")) is int and 0 < report["udp_rcvbuf"] <= 2 ** 32:
            self.totals["udp_rcvbuf"] = report["udp_rcvbuf"]
        budget = report.get("buffer_budget_mib")
        if type(budget) is int and 0 < budget <= 2 ** 53 - 1:
            self.totals["buffer_budget_mib"] = budget
        if previous is not None:
            deltas = {}
            for name in COUNTERS:
                before, after = previous.get(name), report.get(name)
                if type(before) is int and type(after) is int and _number(before) and _number(after):
                    if after < before:
                        deltas.clear()
                        break
                    deltas[name] = after - before
            for part, whole in (("hmac_failures", "hmac_checks"), ("rx_missing", "rx_settled")):
                if part not in deltas or deltas[part] > deltas.get(whole, -1):
                    deltas.pop(part, None)
                    deltas.pop(whole, None)
            if deltas:
                for name, delta in deltas.items():
                    self.totals[name] = self.totals.get(name, 0) + delta
                intervals = sequence - previous["sample_no"]
                self.totals["counter_intervals"] = self.totals.get("counter_intervals", 0) + intervals
        if duration + age > elapsed * 1000:
            return
        self.totals["intervals"] = self.totals.get("intervals", 0) + 1
        self.totals["sampled_ms"] = self.totals.get("sampled_ms", 0) + duration
        for name in PEAK_TIMES + ("rx_open_gaps",):
            value = report.get(name)
            if _number(value):
                self.totals[name] = max(self.totals.get(name, 0), value)
        cpu = report.get("worker_cpu_percent")
        if _number(cpu):
            self.cpu_total += cpu * duration
            self.cpu_ms += duration
            self.totals["cpu_peak"] = max(self.totals.get("cpu_peak", 0), cpu)
        direction = "tx" if self.sending else "rx"
        rate = report.get(direction + "_payload_bps")
        if _number(rate) and rate > self.totals.get("busiest_bps", 0):
            self.totals["busiest_bps"] = rate
            fields = ("worker_cpu_percent", direction + "_data_pps", direction + "_data_mean_bytes", "srtt_ms")
            if self.sending:
                fields += SEND_SHARES + ("stream_credit_pct",)
            self.totals["busiest"] = {key: report[key] for key in fields if _number(report.get(key))
                                      and (not key.endswith("_pct") or report[key] <= 100)}
        count = report.get("send_samples")
        mean, minimum = report.get("cwnd_mean"), report.get("cwnd_min")
        if (type(count) is int and 0 < count <= 100000 and _number(minimum) and _number(mean)
                and 1 <= minimum <= mean <= 65535):
            self.cwnd_total += mean * count
            self.cwnd_count += count
            self.totals["cwnd_min"] = min(self.totals.get("cwnd_min", minimum), minimum)

    def summary(self):
        result = dict(self.totals)
        if "busiest" in result:
            result["busiest"] = dict(result["busiest"])
        if self.cpu_ms:
            result["cpu_mean"] = round(self.cpu_total / self.cpu_ms, 1)
        if self.cwnd_count:
            result["cwnd_mean"] = round(self.cwnd_total / self.cwnd_count, 2)
        total, fast = result.get("retransmissions"), result.get("fast_retransmissions")
        if total is not None and fast is not None and fast <= total:
            result["timeout_retransmissions"] = total - fast
        checks, failures = result.get("hmac_checks"), result.get("hmac_failures")
        if checks and failures is not None and failures <= checks:
            result["hmac_failure_rate"] = failures / checks
        return result


class TransferStats:
    """Measure one body or PUT, independent of whether the browser is polling."""

    def __init__(self, *, upload=False):
        self.upload = upload
        self.lock = threading.Lock()
        self.started = self.finished = None
        self.workers = {}
        self.offset = self.amount = self.peak = 0

    def observe(self, side, report):
        with self.lock:
            if self.finished is None and side in self.workers and isinstance(report, dict):
                self.workers[side].observe(report, time.monotonic() - self.started)

    def _start(self, offset):
        with self.lock:
            self.started = self.bucket_start = time.monotonic()
            self.finished = None
            self.offset = offset
            self.amount = self.bucket_bytes = self.peak = 0
            self.workers = {"client": _WorkerStats(self.upload), "nas": _WorkerStats(not self.upload)}

    def _advance(self, completed):
        now = time.monotonic()
        with self.lock:
            self.amount = max(0, completed - self.offset)
            elapsed = now - self.bucket_start
            if elapsed >= 1.0:
                self.peak = max(self.peak, round((self.amount - self.bucket_bytes) / elapsed))
                self.bucket_start, self.bucket_bytes = now, self.amount

    @contextmanager
    def track(self, direct, progress):
        unsubscribe = None

        def measured(label, completed, total):
            nonlocal unsubscribe
            if label == "nathole payload":
                self._start(completed)
                watch = getattr(direct, "watch_transfer", None)
                if callable(watch) and unsubscribe is None:
                    with suppress(Exception):
                        unsubscribe = watch(self.observe)
                return
            if self.started is not None and label in ("upload via nathole", "download via nathole"):
                self._advance(completed)
            progress(label, completed, total)

        try:
            yield measured
        finally:
            with self.lock:
                self.finished = time.monotonic()
                for worker in self.workers.values():
                    worker.previous = None
            if callable(unsubscribe):
                with suppress(Exception):
                    unsubscribe()

    def snapshot(self):
        with self.lock:
            if self.started is None:
                return None
            elapsed = (self.finished if self.finished is not None else time.monotonic()) - self.started
            result = {"bytes": self.amount, "elapsed_ms": round(elapsed * 1000),
                      "finished": self.finished is not None}
            if elapsed > 0:
                result["average_bps"] = round(self.amount / elapsed)
                if self.peak:
                    result["peak_bps"] = self.peak
            for side, worker in self.workers.items():
                result[side] = worker.summary()
            return result
