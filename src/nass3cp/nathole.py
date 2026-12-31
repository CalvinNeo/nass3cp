"""Optional nathole process control, peer enrollment and local credential profiles."""

import hashlib
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from . import settings as tunnel_settings
from .config import NatholeConfig
from .errors import ConfigError, Nass3cpError
from .transferstats import REPORT_FLOATS, REPORT_INTS


LOG = logging.getLogger("nass3cp.nathole")
KEY_FILES = ("ca.pem", "cert.pem", "key.pem", "secret.key")
ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")

# Worker log lines that describe the current link. Only these structured fields
# are kept for the local browser; arbitrary log text is never forwarded to it.
_LINK_LINES = (
    ("waiting", re.compile(r"^\[[^\]]+\] waiting for the second peer in room (?P<room>\S+)\s*$")),
    ("round", re.compile(r"^\[[^\]]+\] round=(?P<round>\d+) samples=\[(?P<samples>[^\]]*)\] (?P<label>\S+) "
                         r"strategy=(?P<strategy>\S+) advertised=(?P<advertised>\S+) sockets=(?P<sockets>\d+)\s*$")),
    ("verified", re.compile(r"^\[[^\]]+\] VERIFIED round=(?P<round>\d+) local=(?P<local>\S+) remote=(?P<remote>\S+) "
                            r"payload=\S+ round_trips=(?P<round_trips>\d+)\s*$")),
    ("result", re.compile(r"^\[[^\]]+\] (?P<result>DIRECT_OK|NO_DIRECT_PATH) pongs=(?P<pongs>\d+) "
                          r"remote=(?P<remote>\S+) mean_rtt_ms=(?P<rtt>[0-9.]+)\s*$")),
    ("ready", re.compile(r"^\[tunnel\] TUNNEL_READY (?:listen|target)=(?P<endpoint>\S+) mutual_TLS=(?P<mutual>\S+)\s*$")),
    ("closed", re.compile(r"^\[tunnel\] closed sent_bytes=(?P<sent>\d+) received_bytes=(?P<received>\d+) "
                          r"retransmissions=(?P<retransmissions>\d+)\s*$")),
    ("nat", re.compile(r"^\[[^\]]+\] NAT mapping=(?P<mapping>\S+) filtering=(?P<filtering>\S+) "
                       r"type=(?P<type>\S+)(?:\s+samples=\[[^\]]*\])?\s*$")),
    ("stats", re.compile(r"^\[transport\] stats (?P<fields>\S+(?: \S+)*)\s*$")),
)
_ATTEMPT_FIELDS = ("round", "samples", "label", "strategy", "advertised", "sockets", "local", "round_trips")


def remove_private_tree(path: Path, parent: Path) -> None:
    resolved = path.resolve()
    if path.is_symlink() or resolved.parent != parent.resolve():
        raise ConfigError("refusing to remove a credential directory outside its parent")
    shutil.rmtree(str(resolved))


def lock_profile(folder: Path) -> Any:
    handle = (folder / "session.lock").open("a+b")
    try:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError as exc:
        handle.close()
        raise Nass3cpError("this NAS nathole profile is already active in another browser session") from exc


def private_directory(path: Path) -> None:
    """Create an owner-only directory, including a real Windows DACL."""
    if path.is_symlink():
        raise ConfigError("credential directories must not be symbolic links")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "nt":
        identity = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                  capture_output=True, text=True, timeout=10,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        match = re.search(r"S-1-5-[0-9-]+", identity.stdout)
        if identity.returncode or not match:
            raise ConfigError("cannot determine the current user for credential permissions")
        result = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r",
                                 "*%s:(OI)(CI)F" % match.group(), "*S-1-5-18:(OI)(CI)F"],
                                capture_output=True, timeout=10,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode:
            raise ConfigError("cannot protect the credential directory")
    else:
        path.chmod(0o700)


def write_private(path: Path, data: str) -> None:
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(8))
    try:
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temporary), str(path))
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def validate_program(program: Path) -> None:
    if not program.is_file() or not program.with_name("nat4_service.py").is_file():
        raise ConfigError("nathole is enabled but its service is unavailable; initialize third_party/nathole "
                          "or configure nathole.program")


def validate_keys(folder: Path, server: bool) -> None:
    try:
        secret = bytes.fromhex((folder / "secret.key").read_text(encoding="ascii").strip())
        if len(secret) != 32:
            raise ValueError("wrong secret length")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cafile=str(folder / "ca.pem"))
        context.load_cert_chain(str(folder / "cert.pem"), str(folder / "key.pem"))
    except (OSError, ValueError) as exc:
        raise ConfigError("invalid nathole credential bundle") from exc


def _read_system_cpu() -> Any:
    """Return (idle_ticks, total_ticks) from /proc/stat, or None when unavailable."""
    try:
        with open("/proc/stat", "r", encoding="ascii") as handle:
            fields = handle.readline().split()
    except (OSError, ValueError):
        return None
    if not fields or fields[0] != "cpu":
        return None
    try:
        numbers = [int(value) for value in fields[1:9]]
    except ValueError:
        return None
    if len(numbers) < 4:
        return None
    return numbers[3] + (numbers[4] if len(numbers) > 4 else 0), sum(numbers)


def _read_process_cpu(pid: Any) -> Any:
    """Return utime+stime clock ticks of one process, or None when unavailable."""
    try:
        with open("/proc/%d/stat" % int(pid), "r", encoding="ascii") as handle:
            line = handle.read()
        fields = line[line.rindex(")") + 2:].split()
        return int(fields[11]) + int(fields[12])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def _read_load() -> Any:
    """Return the three load averages from /proc/loadavg, or None."""
    try:
        with open("/proc/loadavg", "r", encoding="ascii") as handle:
            fields = handle.read().split()
        return [round(float(value), 2) for value in fields[:3]]
    except (OSError, ValueError, IndexError):
        return None


def _read_memory() -> Any:
    """Return the used-memory percentage from /proc/meminfo, or None."""
    values: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as handle:
            for line in handle:
                name, _, rest = line.partition(":")
                if name in ("MemTotal", "MemAvailable"):
                    values[name] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        return None
    total, available = values.get("MemTotal"), values.get("MemAvailable")
    if not total or available is None or total <= 0:
        return None
    return round(100.0 * (total - available) / total, 1)


def _clock_ticks() -> float:
    try:
        ticks = float(os.sysconf("SC_CLK_TCK"))
    except (AttributeError, OSError, ValueError):
        return 100.0
    return ticks if ticks > 0 else 100.0


def _poll_failure(error: BaseException) -> str:
    """Classify one failed NAS link request without forwarding its text."""
    from urllib.error import HTTPError, URLError
    if isinstance(error, HTTPError):
        return "http_%d" % error.code
    if isinstance(error, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(error, URLError):
        return "timeout" if isinstance(error.reason, (TimeoutError, socket.timeout)) else "unreachable"
    if isinstance(error, ValueError):
        return "invalid_response"
    return "error"


class HostSampler:
    """NAS CPU, load and memory figures from /proc, without external dependencies."""

    def __init__(self) -> None:
        self.previous: Any = None

    def sample(self, pids: Any) -> Dict[str, Any]:
        now = time.monotonic()
        system = _read_system_cpu()
        workers = {str(pid): _read_process_cpu(pid) for pid in pids}
        previous = self.previous
        self.previous = (now, system, workers)
        value: Dict[str, Any] = {}
        load, memory = _read_load(), _read_memory()
        if load is not None:
            value["load"] = load
        if memory is not None:
            value["mem_percent"] = memory
        if previous is None:
            return value
        elapsed = now - previous[0]
        if elapsed <= 0:
            return value
        if system is not None and previous[1] is not None:
            idle, total = system[0] - previous[1][0], system[1] - previous[1][1]
            if total > 0:
                value["cpu_percent"] = round(max(0.0, min(100.0, 100.0 * (1 - idle / total))), 1)
        ticks = _clock_ticks()
        usage = {}
        for name, current in workers.items():
            before = previous[2].get(name)
            if before is None or current is None:
                continue
            usage[name] = round(max(0.0, 100.0 * (current - before) / (elapsed * ticks)), 1)
        if usage:
            value["worker_cpu_percent"] = usage
        return value


class ServiceProcess:
    """Own one nathole daemon; its independent supervisor owns the tunnel workers."""

    def __init__(self, program: Path, config_file: Path):
        self.program, self.config_file = program, config_file
        self.process: Any = None
        self.closed = threading.Event()
        self.condition = threading.Condition(threading.RLock())
        self.started = False
        self.peers: Dict[str, str] = {}
        self.link: Dict[str, Any] = {}
        self.retries = 0
        self.responses: Dict[str, Any] = {}
        self.thread: Optional[threading.Thread] = None
        self.pids: Dict[str, Any] = {}
        self.transport_samples: Dict[Optional[str], Tuple[float, Dict[str, Any]]] = {}
        self.on_transport = None

    def start(self) -> None:
        validate_program(self.program)
        self.thread = threading.Thread(target=self._monitor, daemon=True, name="nathole-service")
        self.thread.start()
        deadline = time.monotonic() + 10
        with self.condition:
            while not self.started and not self.closed.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.condition.wait(remaining)
            started = self.started
        if not started:
            self.close()
            raise Nass3cpError("nathole service did not start; check its program and credential configuration")

    def _log(self, stream: Any) -> None:
        for line in stream:
            text = line.rstrip()
            LOG.info("%s", text)
            self._observe(text)

    def _observe(self, text: str) -> None:
        """Record link facts from one worker log line without keeping its text."""
        for kind, pattern in _LINK_LINES:
            match = pattern.match(text)
            if match is None:
                continue
            with self.condition:
                if kind in ("waiting", "round"):
                    # A new attempt supersedes the in-progress fields only. The
                    # last final result and tunnel counters stay for diagnosis.
                    for name in _ATTEMPT_FIELDS:
                        self.link.pop(name, None)
                if kind == "waiting":
                    self.link["room"] = match.group("room")
                elif kind == "round":
                    self.link.update(round=int(match.group("round")),
                                     samples=[value.strip() for value in match.group("samples").split(",")
                                              if value.strip()],
                                     label=match.group("label"), strategy=match.group("strategy"),
                                     advertised=match.group("advertised"), sockets=int(match.group("sockets")))
                elif kind == "verified":
                    self.link.update(round=int(match.group("round")), local=match.group("local"),
                                     remote=match.group("remote"), round_trips=int(match.group("round_trips")))
                elif kind == "result":
                    remote = match.group("remote")
                    self.link.update(direct=match.group("result") == "DIRECT_OK", pongs=int(match.group("pongs")),
                                     remote=None if remote == "none" else remote,
                                     mean_rtt_ms=float(match.group("rtt")))
                elif kind == "ready":
                    self.link["mutual_tls"] = match.group("mutual") == "true"
                    # A new tunnel starts with fresh counters and rates.
                    self.link.pop("transport", None)
                    self.transport_samples.pop(None, None)
                elif kind == "nat":
                    self.link.update(nat_mapping=match.group("mapping"),
                                     nat_filtering=match.group("filtering"), nat_type=match.group("type"))
                elif kind == "stats":
                    self._observe_transport(match.group("fields"))
                else:
                    self.link.update(tunnel_sent=int(match.group("sent")),
                                     tunnel_received=int(match.group("received")),
                                     retransmissions=int(match.group("retransmissions")))
            return

    _TRANSPORT_FIELDS = ("cwnd", "inflight", "window", "chunk", "srtt_ms", "rttvar_ms", "rto_ms",
                         "retransmissions", "data_packets", "sent_bytes", "received_bytes",
                         "tx_queue", "rx_queue", "reorder", "rejected")
    # Configuration and derived fields that older workers do not report.
    _TRANSPORT_OPTIONAL = ("cwnd_bytes", "inflight_bytes", "max_inflight_bytes", "sack_span", "queue",
                           "rate", "keepalive", "idle_timeout", "credit_limit", "block",
                           "max_streams", "stats_interval", "peer_chunk", "peer_window",
                           "rx_chunk", "rx_window", "credit", "peer_credit", "rx_credit",
                           "worker_pid", "hmac_checks", "hmac_failures", "worker_cpu_percent",
                           "tx_pps", "rx_pps", "send_samples", "send_empty_pct", "send_paused_pct",
                           "send_window_pct", "send_cwnd_pct", "send_rate_pct", "send_ready_pct",
                           "stream_credit_pct", "peer_paused", "active_window", "ssthresh",
                           "base_rtt_ms", "delivery_bps", "send_bdp_pct", "active_credit") + REPORT_INTS + REPORT_FLOATS

    def _observe_transport(self, fields: str) -> None:
        """Record one periodic transport sample and derive rates from the previous one."""
        values: Dict[str, Any] = {}
        known = self._TRANSPORT_FIELDS + self._TRANSPORT_OPTIONAL
        for item in fields.split(" "):
            name, separator, raw = item.partition("=")
            if not separator or name not in known:
                continue
            if raw == "None":
                if name == "srtt_ms":
                    values[name] = None
                continue
            try:
                value = int(raw) if raw.lstrip("-").isdigit() else float(raw)
            except ValueError:
                continue
            if value < 0 or (isinstance(value, float) and not math.isfinite(value)):
                continue
            if name.endswith("_pct") and value > 100:
                continue
            if name in REPORT_INTS and (not isinstance(value, int) or value > 2 ** 53 - 1):
                continue
            if (name in ("send_samples", "tx_pps", "rx_pps", "active_window", "delivery_bps", "active_credit")
                    and not isinstance(value, int)):
                continue
            if name == "peer_paused" and value not in (0, 1):
                continue
            values[name] = value
        if not all(name in values for name in self._TRANSPORT_FIELDS):
            return
        if (values.get("sample_epoch", 0) >= 2 ** 48 or values.get("sample_no") == 0
                or not 0 < values.get("sample_ms", 1) <= 60000):
            for name in ("sample_epoch", "sample_no", "sample_ms"):
                values.pop(name, None)
        for name in ("active_window", "ssthresh", "cwnd_mean", "cwnd_min"):
            if name in values and not 1 <= values[name] <= values["window"]:
                values.pop(name)
        for name, limit in (("tx_data_mean_bytes", "chunk"), ("rx_data_mean_bytes", "rx_chunk")):
            if name in values and not 0 < values[name] <= values.get(limit, 0):
                values.pop(name)
        if values.get("rx_missing", 0) > values.get("rx_settled", 0):
            values.pop("rx_missing")
        if "udp_rcvbuf" in values and not 0 < values["udp_rcvbuf"] <= 2 ** 32:
            values.pop("udp_rcvbuf")
        if values.get("buffer_budget_mib") == 0:
            values.pop("buffer_budget_mib")
        if "active_credit" in values and not 1 <= values["active_credit"] <= values.get("credit", 0) <= 65535 * 1024:
            values.pop("active_credit")
        if values.get("fast_retransmissions", 0) > values["retransmissions"]:
            values.pop("fast_retransmissions")
        checks, failures = values.get("hmac_checks"), values.get("hmac_failures")
        if isinstance(checks, int) and isinstance(failures, int) and 0 <= failures <= checks:
            values["hmac_failure_rate"] = failures / checks if checks else None
        else:
            values.pop("hmac_checks", None)
            values.pop("hmac_failures", None)
        worker_pid = values.pop("worker_pid", None)
        peer = next((name for name, pid in self.pids.items() if pid == worker_pid), None)
        if worker_pid is None and len(self.pids) == 1:
            peer = next(iter(self.pids))
        if worker_pid is not None and peer is None and (self.pids or self.on_transport is not None):
            return
        now = time.monotonic()
        previous = self.transport_samples.get(peer)
        if previous and previous[1].get("sample_epoch") != values.get("sample_epoch"):
            previous = None
        if (previous and "sample_epoch" in values and "sample_no" in values
                and values["sample_no"] <= previous[1].get("sample_no", 0)):
            return
        if values["data_packets"] > 0:
            values["loss_total"] = round(values["retransmissions"] / values["data_packets"], 4)
        if previous is not None:
            sampled_at, counters = previous
            elapsed = now - sampled_at
            if elapsed > 0:
                values["sent_bps"] = int(max(0, values["sent_bytes"] - counters["sent_bytes"]) / elapsed)
                values["received_bps"] = int(max(0, values["received_bytes"] - counters["received_bytes"]) / elapsed)
                retries = max(0, values["retransmissions"] - counters["retransmissions"])
                values["retransmissions_recent"] = retries
                packets = values["data_packets"] - counters["data_packets"]
                if packets > 0:
                    values["loss"] = round(retries / packets, 4)
                # Packets in flight implied by the measured rate over one smoothed round trip.
                srtt_ms, chunk = values.get("srtt_ms"), values.get("chunk")
                if isinstance(srtt_ms, (int, float)) and srtt_ms > 0 and isinstance(chunk, int) and chunk > 0:
                    for name, key in (("implied_inflight_send", "sent_bps"),
                                      ("implied_inflight_receive", "received_bps")):
                        if values[key] > 0:
                            values[name] = round(values[key] * srtt_ms / 1000 / chunk, 2)
        self.transport_samples[peer] = (now, values)
        self.link["transport"] = values
        if self.on_transport is not None and peer == "nas" and peer in self.peers:
            self.on_transport("client", values)

    def worker_pids(self) -> Dict[str, Any]:
        """Return the current tunnel worker process identifiers."""
        with self.condition:
            return dict(self.pids)

    def snapshot(self, peer: Optional[str] = None) -> Dict[str, Any]:
        """Return the current link facts for the local browser."""
        with self.condition:
            endpoint = self.peers.get("nas" if peer is None else peer)
            if self.closed.is_set():
                state = "stopped"
            elif self.process is None or not self.started:
                state = "starting"
            elif endpoint is not None:
                state = "ready"
            else:
                state = "waiting"
            value = dict(self.link) if peer is None else {}
            if peer is not None and peer in self.transport_samples:
                sampled_at, transport = self.transport_samples[peer]
                value["transport"] = dict(transport, sample_age_ms=round((time.monotonic() - sampled_at) * 1000))
            value.update(state=state, endpoint=endpoint, retries=self.retries)
            return value

    def _monitor(self) -> None:
        delay = 1.0
        while not self.closed.is_set():
            process = None
            reader = None
            try:
                process = subprocess.Popen(
                    [sys.executable, "-B", "-u", str(self.program), "daemon", "--config",
                     str(self.config_file), "--control-stdio"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                with self.condition:
                    self.process = process
                    if self.closed.is_set():
                        # Shutdown may arrive while Popen is still creating the child.
                        # The finally block closes its control pipe and reaps it.
                        continue
                reader = threading.Thread(target=self._log, args=(process.stderr,), daemon=True)
                reader.start()
                for line in process.stdout:
                    try:
                        value = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(value, dict) or value.get("version") != 1:
                        continue
                    with self.condition:
                        event = value.get("event")
                        if event in ("peer_starting", "peer_retry", "peer_removed"):
                            self.transport_samples.pop(value.get("name"), None)
                            if value.get("name") == "nas":
                                self.link.pop("transport", None)
                        if event == "started":
                            self.started = True
                        elif event == "peer_ready":
                            self.peers[value["name"]] = value["endpoint"]
                        elif event == "peer_retry":
                            self.peers.pop(value.get("name"), None)
                            self.pids.pop(value.get("name"), None)
                            self.retries += 1
                            retry_seconds = value.get("retry_seconds")
                            if isinstance(retry_seconds, (int, float)) and not isinstance(retry_seconds, bool):
                                self.link["retry_seconds"] = retry_seconds
                        elif event in ("peer_removed", "peer_starting"):
                            self.peers.pop(value.get("name"), None)
                            name, pid = value.get("name"), value.get("pid")
                            if event == "peer_starting" and isinstance(pid, int) and not isinstance(pid, bool):
                                self.pids[name] = pid
                            else:
                                self.pids.pop(name, None)
                        request_id = value.get("id")
                        if request_id in self.responses:
                            self.responses[request_id] = value
                        self.condition.notify_all()
            except OSError:
                LOG.error("could not launch the nathole service")
            finally:
                with self.condition:
                    self.started = False
                    self.peers.clear()
                    self.pids.clear()
                    self.transport_samples.clear()
                    self.link.pop("transport", None)
                    self.condition.notify_all()
                if process is not None:
                    try:
                        process.stdin.close()
                        process.wait(timeout=8)
                    except (OSError, subprocess.TimeoutExpired):
                        process.kill()
                        process.wait(timeout=5)
                    process.stdout.close()
                    if reader:
                        reader.join(timeout=1)
                    process.stderr.close()
            if not self.closed.is_set():
                LOG.warning("nathole service exited; retrying in %.0f seconds", delay)
                self.closed.wait(delay)
                delay = min(30, delay * 2)

    def reload(self) -> None:
        identifier = secrets.token_hex(8)
        deadline = time.monotonic() + 10
        with self.condition:
            while not self.started and not self.closed.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Nass3cpError("nathole service is unavailable")
                self.condition.wait(remaining)
            if self.closed.is_set():
                raise Nass3cpError("nathole service is closing")
            self.responses[identifier] = None
            try:
                self.process.stdin.write(json.dumps({"id": identifier, "command": "reload"}) + "\n")
                self.process.stdin.flush()
                while self.responses[identifier] is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not self.started:
                        raise Nass3cpError("nathole did not acknowledge the updated peers")
                    self.condition.wait(remaining)
                if self.responses[identifier].get("event") != "reloaded":
                    raise Nass3cpError("nathole rejected the updated peers")
            finally:
                self.responses.pop(identifier, None)

    def wait_peer(self, name: str, cancel: threading.Event, timeout: float = 150) -> str:
        deadline = time.monotonic() + timeout
        with self.condition:
            while name not in self.peers:
                if cancel.is_set() or self.closed.is_set():
                    raise Nass3cpError("nathole connection cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Nass3cpError("nathole could not establish a direct connection; retry or choose S3")
                self.condition.wait(min(remaining, 0.2))
            return self.peers[name]

    def close(self) -> None:
        self.closed.set()
        with self.condition:
            process = self.process
            if process is not None and process.poll() is None:
                try:
                    process.stdin.write('{"command":"stop"}\n')
                    process.stdin.flush()
                    process.stdin.close()
                except (OSError, ValueError):
                    pass
            self.condition.notify_all()
        if self.thread:
            self.thread.join(timeout=12)
            if self.thread.is_alive() and process is not None and process.poll() is None:
                process.kill()
                self.thread.join(timeout=5)


class ServerTunnels:
    def __init__(self, config: NatholeConfig, state_dir: Path, target: str):
        self.config, self.target = config, target
        self.directory = state_dir / "nathole"
        private_directory(self.directory)
        self.peer_directory = self.directory / "peers"
        private_directory(self.peer_directory)
        identity = self.directory / "identity"
        if not identity.exists():
            write_private(identity, secrets.token_hex(16))
        self.identity = identity.read_text(encoding="ascii").strip()
        if not ID_PATTERN.fullmatch(self.identity):
            raise ConfigError("invalid persisted nathole NAS identity")
        self.lock = threading.RLock()
        self.config_file = self.directory / "service.json"
        self.service = ServiceProcess(config.program, self.config_file)
        self.host = HostSampler()

    def _configuration(self) -> Dict[str, Any]:
        peers = []
        if self.config.keys_dir:
            peers.append({"name": "imported", "keys": str(self.config.keys_dir), "room": self.config.room})
        for folder in sorted(self.peer_directory.iterdir()):
            if folder.is_dir() and ID_PATTERN.fullmatch(folder.name):
                peers.append({"name": folder.name, "keys": str(folder), "room": self.room(folder.name)})
        if len(peers) > 32:
            raise ConfigError("at most 32 nathole peers are supported")
        for peer in peers:
            # rate_kib 0 asks the tunnel worker for no pacing cap on this side either.
            peer.update(role="serve", server=self.config.server, id="nas", target=self.target, rate_kib=0)
            for name in ("chunk", "window", "queue", "credit", "buffer_budget_mib"):
                value = getattr(self.config, name)
                if value is not None:
                    peer[name] = value
        return {"version": 1, "peers": peers}

    def room(self, identifier: str) -> str:
        return "nass3cp-" + self.identity + "-" + identifier

    def start(self) -> None:
        with self.lock:
            write_private(self.config_file, json.dumps(self._configuration()))
            self.service.start()

    def info(self) -> Dict[str, Any]:
        value = {"server_id": self.identity, "coordinator": self.config.server}
        if self.config.keys_dir is not None:
            value["imported_room"] = self.config.room
        return value

    def link(self, peer: Optional[str] = None) -> Dict[str, Any]:
        """Describe this side of the tunnel for an authenticated client."""
        value = self.service.snapshot(peer)
        value["host"] = self.host.sample(self.service.worker_pids().values())
        return value

    def register(self, body: Dict[str, Any]) -> Dict[str, Any]:
        identifier, bundle = body.get("id"), body.get("credentials")
        if not isinstance(identifier, str) or not ID_PATTERN.fullmatch(identifier):
            raise Nass3cpError("invalid device identifier")
        if not isinstance(bundle, dict) or set(bundle) != set(KEY_FILES):
            raise Nass3cpError("a registration requires the four NAS credential files")
        for value in bundle.values():
            if not isinstance(value, str) or not 1 <= len(value) <= 16384 or "\x00" in value:
                raise Nass3cpError("invalid credential file")
            try:
                value.encode("ascii")
            except UnicodeEncodeError as exc:
                raise Nass3cpError("credential files must use ASCII") from exc
        with self.lock:
            folder = self.peer_directory / identifier
            if folder.exists():
                if any((folder / name).read_text(encoding="ascii") != value for name, value in bundle.items()):
                    raise Nass3cpError("this device identifier is already registered with different credentials")
            else:
                if len(self._configuration()["peers"]) >= 32:
                    raise Nass3cpError("the nathole device limit has been reached")
                pending = self.peer_directory / ("pending-" + secrets.token_hex(16))
                private_directory(pending)
                try:
                    for name, value in bundle.items():
                        write_private(pending / name, value)
                    validate_keys(pending, True)
                    pending.rename(folder)
                finally:
                    if pending.exists():
                        remove_private_tree(pending, self.peer_directory)
            write_private(self.config_file, json.dumps(self._configuration()))
            self.service.reload()
            return dict(self.info(), id=identifier, room=self.room(identifier))

    def remove(self, identifier: str) -> None:
        if not ID_PATTERN.fullmatch(identifier):
            raise Nass3cpError("invalid device identifier")
        with self.lock:
            folder = self.peer_directory / identifier
            if not folder.is_dir():
                raise Nass3cpError("device is not registered")
            retired = self.peer_directory / ("removed-" + identifier)
            folder.rename(retired)
            try:
                write_private(self.config_file, json.dumps(self._configuration()))
                self.service.reload()
            except Exception:
                retired.rename(folder)
                write_private(self.config_file, json.dumps(self._configuration()))
                raise
            remove_private_tree(retired, self.peer_directory)

    def close(self) -> None:
        self.service.close()


def client_state_directory() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "nass3cp" / "nathole"
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "nass3cp" / "nathole"


class ClientTunnel:
    def __init__(self, api: Any, info: Dict[str, Any], program: Optional[Path] = None):
        self.api, self.info = api, info
        configured_program = os.environ.get("NASS3CP_NATHOLE_PROGRAM")
        self.program = program or (Path(configured_program).expanduser().resolve() if configured_program else
                                   Path(__file__).resolve().parents[2] / "third_party" / "nathole" / "nat4_tunnel.py")
        self.service: Optional[ServiceProcess] = None
        self.room: Optional[str] = None
        self.peer_name: Optional[str] = None
        self.profile_lock: Any = None
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.nas_link: Optional[Dict[str, Any]] = None
        self.nas_source = None
        self.poller: Optional[threading.Thread] = None
        self.poll_lock = threading.Lock()
        self._transfer_observer = None
        self.nas_poll: Dict[str, Any] = {"state": "pending", "detail": None, "attempts": 0, "at": None}

    def _connect(self) -> None:
        imported = os.environ.get("NASS3CP_NATHOLE_KEYS")
        if not imported and not self.api.trusted_connection:
            raise Nass3cpError("nathole registration requires verified HTTPS or an explicitly trusted encrypted tunnel")
        validate_program(self.program)
        identity = self.info.get("server_id")
        if not isinstance(identity, str) or not ID_PATTERN.fullmatch(identity):
            raise Nass3cpError("invalid NAS nathole identity")
        # A trust identity is bound to the original authenticated NAS endpoint.
        endpoint = hashlib.sha256(self.api.base_url.encode("utf-8")).hexdigest()[:16]
        folder = client_state_directory() / (endpoint + "-" + identity)
        private_directory(folder)
        self.profile_lock = lock_profile(folder)
        profile_file = folder / "profile.json"
        if imported:
            keys = Path(imported).expanduser().resolve()
            validate_keys(keys, False)
            if not self.info.get("imported_room"):
                raise Nass3cpError("the NAS has no imported nathole credentials configured")
            profile = {"room": self.info["imported_room"], "pending": False}
        elif profile_file.exists():
            profile = json.loads(profile_file.read_text(encoding="utf-8"))
            validate_keys(folder / "client", False)
        else:
            with tempfile.TemporaryDirectory(prefix="pair-", dir=str(folder)) as temporary:
                generated = Path(temporary) / "keys"
                result = subprocess.run([sys.executable, "-B", str(self.program), "keygen", "--out", str(generated)],
                                        capture_output=True, timeout=90,
                                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                if result.returncode:
                    raise Nass3cpError("could not generate nathole credentials; install OpenSSL on this client")
                identifier = secrets.token_hex(16)
                bundle = {name: (generated / "nas" / name).read_text(encoding="ascii") for name in KEY_FILES}
                # Keep pending material so a lost registration response can be retried idempotently.
                for role in ("client", "nas"):
                    destination = folder / role
                    private_directory(destination)
                    for name in KEY_FILES:
                        write_private(destination / name, (generated / role / name).read_text(encoding="ascii"))
                profile = {"id": identifier, "pending": True}
                write_private(profile_file, json.dumps(profile))
        if not imported:
            keys = folder / "client"
        if profile.get("pending"):
            bundle = {name: (folder / "nas" / name).read_text(encoding="ascii") for name in KEY_FILES}
            registered = self.api.request("POST", "/v1/nathole/peers", {"id": profile["id"], "credentials": bundle})
            profile = {"id": profile["id"], "room": registered["room"], "pending": False}
            write_private(profile_file, json.dumps(profile))
            remove_private_tree(folder / "nas", folder)
        self.room = profile["room"]
        self.peer_name = "imported" if imported else profile.get("id")
        config_file = folder / ("session-" + secrets.token_hex(8) + ".json")
        peer = {"name": "nas", "role": "connect", "server": self.info["coordinator"],
                "room": profile["room"], "id": "client", "keys": str(keys), "listen": "127.0.0.1:0"}
        # Stored settings apply to this new hole only; existing tunnels keep theirs.
        tunnel_settings.apply_to_peer(peer)
        configuration = {"version": 1, "peers": [peer]}
        write_private(config_file, json.dumps(configuration))
        self.service = ServiceProcess(self.program, config_file)
        self.service.on_transport = self._observe_transfer
        try:
            self.service.start()
        except Exception:
            self.service = None
            config_file.unlink()
            raise

    def watch_transfer(self, observer):
        """The direct slot serializes file bodies, including both transfer directions."""
        with self.poll_lock:
            self._transfer_observer = observer

        def unsubscribe():
            with self.poll_lock:
                if self._transfer_observer is observer:
                    self._transfer_observer = None

        return unsubscribe

    def _observe_transfer(self, side, transport):
        with self.poll_lock:
            observer = self._transfer_observer
        if observer is not None and isinstance(transport, dict):
            try:
                observer(side, transport)
            except Exception:
                LOG.debug("Skipping an invalid nathole transfer sample")

    def link_status(self) -> Dict[str, Any]:
        """Describe the current tunnel for the local browser without credentials."""
        status: Dict[str, Any] = {"coordinator": self.info.get("coordinator"),
                                  "nas_id": self.info.get("server_id"), "room": self.room}
        if self.service is None:
            status["state"] = "idle"
        else:
            status.update(self.service.snapshot())
            self._start_poller()
            with self.poll_lock:
                poll = dict(self.nas_poll)
            if poll["at"] is not None:
                poll["age_seconds"] = round(time.monotonic() - poll["at"], 1)
            status["nas_poll"] = poll
            source = status.get("endpoint"), self.service.worker_pids().get("nas")
            with self.poll_lock:
                if source == self.nas_source and self.nas_link is not None:
                    status["nas"] = self.nas_link
        return status

    def _tunnel_api(self, endpoint: str) -> Any:
        from .client import ApiClient
        host, port = endpoint.rsplit(":", 1)
        if not ipaddress.IPv4Address(host).is_loopback or not 1 <= int(port) <= 65535:
            raise Nass3cpError("invalid local nathole endpoint")
        api = ApiClient("http://" + endpoint, self.api.password, trusted_tunnel=True)
        # Local tunnel traffic must never be sent through environment HTTP proxies.
        from urllib.request import ProxyHandler, build_opener
        from .net import NoRedirectHandler
        api.opener = build_opener(ProxyHandler({}), NoRedirectHandler())
        return api

    def _start_poller(self) -> None:
        with self.poll_lock:
            if self.poller is not None or self.closed.is_set():
                return
            self.poller = threading.Thread(target=self._poll_nas, daemon=True, name="nathole-nas-link")
            self.poller.start()

    def _record_poll(self, state: str, detail: Optional[str]) -> None:
        """Remember how the last NAS link request ended, without keeping its text."""
        with self.poll_lock:
            previous = self.nas_poll
            self.nas_poll = {"state": state, "detail": detail, "attempts": previous["attempts"] + 1,
                             "at": time.monotonic() if state == "ok" else previous["at"]}

    def _poll_nas(self) -> None:
        """Keep the NAS side of the link fresh for the local browser panel."""
        from urllib.request import Request
        while not self.closed.wait(2.0):
            service = self.service
            if service is None:
                continue
            try:
                endpoint = service.snapshot().get("endpoint")
                if not endpoint:
                    continue
                source = endpoint, service.worker_pids().get("nas")
                api = self._tunnel_api(endpoint)
                headers = {"Authorization": "Bearer " + api.password}
                if self.peer_name:
                    headers["X-Nass3cp-Peer"] = self.peer_name
                request = Request(api.base_url + "/v1/nathole/link", headers=headers)
                requested_at = time.monotonic()
                with api.opener.open(request, timeout=2) as response:
                    value = json.loads(response.read(65536).decode("utf-8"))
                if service is not self.service or source != (service.snapshot().get("endpoint"),
                                                            service.worker_pids().get("nas")):
                    continue
            except Exception as exc:
                self._record_poll("error", _poll_failure(exc))
                continue  # An older NAS has no link endpoint, or the tunnel is busy.
            if isinstance(value, dict):
                self._record_poll("ok", None)
                with self.poll_lock:
                    self.nas_link = value
                    self.nas_source = source
                report = value.get("transport")
                if (isinstance(report, dict) and type(report.get("sample_age_ms")) is int
                        and report["sample_age_ms"] >= 0):
                    age = report["sample_age_ms"] + round(1000 * (time.monotonic() - requested_at))
                    self._observe_transfer("nas", dict(report, sample_age_ms=age))
            else:
                self._record_poll("error", "invalid_response")

    def endpoint(self, cancel: threading.Event) -> Any:
        with self.lock:
            if self.closed.is_set():
                raise Nass3cpError("nathole client is closing")
            if self.service is None:
                try:
                    self._connect()
                except Exception:
                    if self.profile_lock:
                        self.profile_lock.close()
                        self.profile_lock = None
                    raise
            endpoint = self.service.wait_peer("nas", cancel)
        api = self._tunnel_api(endpoint)
        self._start_poller()
        return api

    def close(self) -> None:
        self.closed.set()
        with self.lock:
            if self.service:
                self.service.close()
                try:
                    self.service.config_file.unlink()
                except FileNotFoundError:
                    pass
            if self.profile_lock:
                self.profile_lock.close()
                self.profile_lock = None
        if self.poller:
            self.poller.join(timeout=3)
            self.poller = None
