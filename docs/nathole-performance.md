# Where nathole transfers spend time

The bottleneck depends on the workload. In these tests, the browser spent most
of a small download batch waiting to request files that were already ready.
For large files on loopback, both tunnel workers spent substantial CPU time
processing packets. At higher simulated round-trip times (RTTs), congestion window growth,
the limit on in-flight data and retransmissions mattered more. The measurements
do not justify disabling HMAC or reducing the default window for all networks.

## Tunnel throughput with immediate ACKs

These measurements predate [adaptive send windows](nathole.md#adaptive-send-windows),
incremental selective ACKs, [fast retransmission and automatic stream credit](nathole.md#loss-recovery-and-stream-credit).
They do not measure the effect of these changes.

With [nass3cp `4ad150a`](https://github.com/CalvinNeo/nass3cp/commit/4ad150a5233d492dcdf84dbe0576ead4ee5cdbc3)
held constant, we compared [nathole `ff75089`](https://github.com/CalvinNeo/nathole/commit/ff750894ad6d1276c060380ac04a30a01c7d96e0)
with [nathole `67909f8`](https://github.com/CalvinNeo/nathole/commit/67909f854c5b0ad074fcf409bd41487fcc23996a)
on both peers. **Each accepted DATA packet still gets an immediate authenticated
ACK.** Only local I/O and scheduling changed, not the wire format or ACK policy.

| Loopback environment | Median throughput, old → new (MiB/s) | Gain | New upload / download medians (MiB/s) | Receiver CPU, old → new (ms/MiB) |
|---|---:|---:|---:|---:|
| macOS, Python 3.12.15 | 34.60 → 52.41 | +51.5% | 52.14 / 52.86 | 28.12 → 18.16 |
| ARM64 Linux container, Python 3.13.18 | 42.51 → 90.13 | +112.0% | 89.28 / 91.19 | 22.34 → 10.31 |

The new workers avoid waking an idle sender for every incoming packet. Readers
wait for data or failure, blocked producers wake when queues drain or close,
and the send loop keeps a single 10 ms timer for periodic checks. On supported
selector loops, each UDP callback handles up to eight datagrams already available
on the punched socket. The TLS bridge writes up to eight queued fragments at
once without waiting for more. At those revisions, Windows and loops without a
usable socket duplicate retained single-datagram callbacks. Current workers also
try batching on Windows and fall back if the socket cannot be duplicated.

Both environments ran on the same Apple M4 Pro. Each used four fresh supervised
tunnels in old/new/new/old order, a 256-packet window, 1,200-byte payloads and
no pacing cap. Each tunnel warmed up with 48 MiB in each direction, then ran
two 64 MiB uploads and two 64 MiB downloads through the NAS file API. The table
uses eight transfers per version per environment, excluding tunnel setup and
browser staging or delivery. Receiver CPU measures worker user and system time
per MiB of file data, not host CPU utilization.

All 32 measured transfers (2 GiB) passed SHA-256 verification with mutual TLS
and UDP HMAC enabled. The final worker samples for the new version, including
warm-up, reported zero retransmissions and zero failures in 2,707,768 HMAC
checks. These are **loopback results**, not a comparison of operating systems
or a speed guarantee for Windows, physical NAS hardware or Internet paths.

## Large files: sender CPU and per-packet work

The original measurements in this and the following sections cover [nass3cp `a275d67`](https://github.com/CalvinNeo/nass3cp/commit/a275d672f09d81e65f2626de121319bc8b325599)
and its pinned [nathole `9631a44`](https://github.com/CalvinNeo/nathole/commit/9631a44b940806ffa40f0141672c52e1b97c3da3).
Those revisions added diagnostics and shared link snapshots without changing
polling intervals, the protocol, windows, pacing or authentication. The tests
did not measure a physical NAS, a public Internet path or S3.

The client, coordinator and NAS service ran on one Apple M4 Pro running macOS
and Python 3.12.15. Each of two rounds uploaded and downloaded a 96 MiB file and
verified the result with SHA-256. The control used the same NAS file API over
loopback HTTP. The other path used the supervised tunnel with hole punching,
authenticated UDP and mutual TLS. Enrollment and initial connection took another
1.23 seconds. The table excludes that setup, browser staging and browser delivery.

| Path | Upload (MiB/s) | Download (MiB/s) | Sending worker CPU (% of one logical core) |
|---|---:|---:|---:|
| Loopback HTTP | 511.36–513.12 | 639.98–641.48 | Not applicable |
| nathole tunnel | 15.89–16.56 | 15.45–16.35 | 98.3–98.8 |

Each tunneled transfer took 5.8–6.2 seconds. The initial read and SHA-256 pass
took 59–62 ms. NAS writes plus hashing took 112–116 ms and the file's
`flush` and `fsync` took 0–4 ms. Download cache writes plus hashing took
101–127 ms. These measurements include work inside other stages, so do not add
them to the request totals. Local file caching and storage performance may
differ substantially from a NAS with mechanical disks.

The last samples from the two workers showed a combined 734,784 inbound HMAC
checks across the tunnel session, with no failures or retransmissions. At steady
state the sender sent about 15,000 packets per second and checked a similar
number of incoming packets. Its outgoing queue often held 400–500 of 512
packets. A single busy worker can limit throughput even when host CPU looks low.

In a separate two-second `cProfile` sample on the sender, `datagram_received`
and `_run` accounted for 359 ms and 299 ms of self time, respectively. The
socket's `sendto` took 207 ms. The cumulative times for `hmac.new` and `digest`
totaled about 131 ms. Profiling changes execution speed; these figures identify
where to investigate, not how much time an optimization would save.

A separate test kept authentication enabled and advanced the cumulative ACK by
one packet at a time. Each window size ran for four rounds of 20,000 ACKs.

| Outstanding packets | 16 | 64 | 128 | 256 | 512 |
|---|---:|---:|---:|---:|---:|
| Median time per ACK (µs) | 4.57 | 8.69 | 11.17 | 16.00 | 25.82 |

The [receive handler scans outstanding packets](https://github.com/CalvinNeo/nathole/blob/9631a44b940806ffa40f0141672c52e1b97c3da3/nat4_rudp.py#L222)
and the [send loop scans them for timeouts](https://github.com/CalvinNeo/nathole/blob/9631a44b940806ffa40f0141672c52e1b97c3da3/nat4_rudp.py#L304).
The baseline for the newer comparison, `ff75089`, already processes newly
acknowledged sequence numbers incrementally and defers timeout scans until
the next retry is due. **Zero HMAC
failures do not make authentication redundant.** TLS protects the byte stream;
UDP acknowledgements and other control packets still need authentication.

## Higher latency: the window trade-off

These simulations exercised the reliable UDP layer only, without a real routed
network, NAS, browser or TLS. Each run started with a fresh connection, added
half the target RTT in each direction and verified the received content. The
loss case dropped only the first transmission of every thousandth DATA packet.

| Payload | Target RTT | Window limit (packets) | Dropped / retransmitted | MiB/s |
|---|---:|---:|---:|---:|
| 8 MiB | 5 ms | 256 | 0 / 0 | 12.32 |
| 8 MiB | 40 ms | 256 | 0 / 0 | 1.60 |
| 8 MiB | 40 ms | 256 | 7 / 7 | 0.91 |
| 8 MiB | 80 ms | 256 | 0 / 0 | 0.83 |
| 48 MiB | 40 ms | 256 | 0 / 0 | 3.87 |
| 48 MiB | 40 ms | 64 | 0 / 0 | 1.63 |

In the simulated revision, the congestion window [started at four packets](https://github.com/CalvinNeo/nathole/blob/9631a44b940806ffa40f0141672c52e1b97c3da3/nat4_rudp.py#L92)
and [grew by about `1/cwnd` per newly acknowledged packet](https://github.com/CalvinNeo/nathole/blob/9631a44b940806ffa40f0141672c52e1b97c3da3/nat4_rudp.py#L235).
It reached only about 118 packets by the end of the lossless 8 MiB runs. Even
with the previous window full, `256 × 1,200 B / 0.040 s` gives an ideal ceiling of
about 7.32 MiB/s before scheduling, framing and retransmission costs.

In a separate 48 MiB loopback comparison, reducing the window on both peers
from 256 to 64 improved upload/download throughput from 16.43/16.18 to
20.88/21.16 MiB/s. The same change hurt throughput at 40 ms in the simulation.
Raising per-stream credit from 1 MiB to 4 MiB instead yielded only 16.87/16.24
MiB/s on loopback. Zero credit can coincide with a full UDP queue; it does not
identify the bottleneck by itself. Both peers used the test settings. Raising
only the client's preferences cannot override the NAS receive limits.

## Small download batches: waiting for the browser

With a warm tunnel, a foreground Chrome tab and the default download concurrency
of one, the browser downloaded five 64 KiB files in sequence. The test used the
real page queue and local download endpoint. It intercepted automatic save
clicks, fetched the same URLs with `fetch` and verified each byte. This excluded
save dialogs, multiple-download permissions and the browser's final disk writes.

| Foreground polling schedule | Five files | Wait for the browser per file, files 2–5 |
|---|---:|---:|
| Default: first poll at 300 ms, then every second | 4.348 s | 982–986 ms |
| Experiment only: first and subsequent polls at 100 ms | 0.567 s | 78–82 ms |

The download body took just 2–3 ms per file. The [page triggers a save when it observes a ready file](https://github.com/CalvinNeo/nass3cp/blob/a275d672f09d81e65f2626de121319bc8b325599/src/nass3cp/downloads.js#L401),
and the [worker holds its slot until the browser takes the cached file](https://github.com/CalvinNeo/nass3cp/blob/a275d672f09d81e65f2626de121319bc8b325599/src/nass3cp/downloads.py#L254).
Consider readiness notifications or temporarily faster polling only while
automatic saves are pending. Back off when idle or hidden and keep the cache
bounded. **The 100 ms schedule was not shipped.**

Obtaining a local API client also took about 13 ms per file on an established
tunnel. In 40 calls to `_tunnel_api()`, the median was 12.71 ms. Profiling
attributed most of that time to loading system CA certificates during client
construction. Reusing a client for the same endpoint is worth testing, provided
it preserves loopback validation, proxy isolation and redirect rejection, and
invalidates the client on reconnect.

## Is 6 MiB/s a CPU ceiling?

Not from a single partial-load sample. For example, `3,570 / 0.651 × 1,200 /
1,048,576 ≈ 6.28 MiB/s` assumes that every packet carries a full DATA payload
and that packet rate scales linearly with worker CPU. **UDP packets/s** also
counts control traffic, and the receive count is HMAC checks, not delivered
DATA. A worker at 65.1% of one core might still be waiting on the other end,
the network or its application. A snapshot taken after the transfer shows
idle traffic, not the CPU cost of that file.

Start with **File average** and each worker's **peak TX** or **peak RX**.
Compare the observed DATA rate, mean payload size, CPU and sender limits from
the same interval. If one worker stays near a full core while the sender has
data ready and throughput stops growing, per-packet CPU cost is a plausible
limit. Otherwise look at the send-state shares, stream credit, backoffs, RTT
and the recovery evidence below. The two workers' peaks need not coincide.

Increasing DATA from 1,200 to 1,370 bytes adds 14.2% capacity **at the same
full-packet rate**, not necessarily 14.2% more file throughput. With the
85-byte transport header and HMAC plus 28 bytes of IPv4/UDP overhead, the
larger packet needs a 1,483-byte path MTU to avoid fragmentation. There is no
automatic MTU fallback. Both sides must allow the size, and the NAS requests
the sending size on downloads. See [transport settings](nathole.md#transport-settings).

There is no measured 30% gain from combining ACKs, 45% combined gain or
linear scaling guarantee for multiple tunnels here. Larger batches can delay
other callbacks. Multiple workers still share the path, storage and CPU.
Unconditionally retransmitting every apparent SACK hole can turn reordering
into needless retries. The current defaults remain eight datagrams per batch,
one immediate authenticated ACK per DATA packet and a 1,200-byte DATA payload.

## Diagnosing a live transfer

Update nass3cp and its submodule on both machines, restart the NAS service and
start a new browser session. Upload and download a file large enough to keep
each direction busy for at least 20 seconds. In **Transfers → Details → Copy**,
capture two snapshots a few seconds apart during steady transfer and one after
completion. Redact IP addresses, room names and device identifiers before
sharing. Missing fields from older workers do not mean zero.

| Observation | What to check first |
|---|---|
| Sender `tunnel CPU` near 100%, outgoing queue near capacity, packet rate flat | Per-packet CPU work. Check Client for uploads and NAS for downloads, not just the host average. |
| Receiver `tunnel CPU` near 100% | Check NAS for uploads and Client for downloads. Compare throughput and CPU time per MiB: a faster worker can still saturate a core. |
| Data queued, CPU available, `congestion window` dominates `send samples` | Smoothed RTT, retransmissions and window growth. Retransmissions are not a direct measure of physical packet loss. |
| Retransmissions rising | Compare `sampled retries`, `backoffs` and `timeout patterns` on the sender. A tail timeout with duplicate DATA at the receiver is consistent with an ACK arriving late or not at all. It does not prove this cause. |
| Consecutive timeouts or later SACK seen | Check for bursts of late arrivals and open gaps at the receiver. A later SACK proves a later packet arrived, not that earlier packets are permanently lost. |
| ACK wait approaches the timeout | Compare the receiver's local ACK preparation and both workers' event-loop lag. Send-to-confirmation time includes the network and scheduling on both ends. |
| UDP gaps age out | Check both workers' lag, HMAC failures and actual receive buffers before attributing gaps to the path. Kernel drops and extreme reordering are also possible. |
| High `zero stream credit` share | Compare `stream credit target` with the negotiated ceiling and check for a saved fixed value, competing streams or slow TCP drains. A full UDP queue may already be limiting progress. |
| High `negotiated window` share | Actual negotiated window, packet size, RTT and CPU together. A full window does not guarantee a larger one will help. |
| High `adaptive window` share | Compare the delivery estimate and base RTT with the negotiated maximum. The adaptive limit can bind before the negotiated maximum, particularly when a gap holds back the cumulative ACK. |
| High `pacing` or `peer paused` share | Check the pacing cap or receiver backpressure, queues and write times, respectively. `queue empty` is often normal on the receiver. |
| Long `File setup` | Separate queueing behind other files, path checks, browser staging, direct slot wait, connection and local API setup. |
| Long `Upload preparation`, `NAS work within PUT` or `Download headers` | Compare prehashing, resume probe, directory scan, resume metadata, partial rehash, writes and `fsync`. |
| Short `Download body`, long wait in `Browser delivery` | Browser polling, save policy or manual action rather than network throughput. |

The tunnel workers sample about every 50 ms and report about every two seconds.
The file rows preserve complete interval measurements and sampled counter
differences after completion. The live rows mix recent rates and cumulative
connection counters. Send states are mutually exclusive; zero stream credit is
measured separately and can overlap them. File measurements stay with the queue
entry and reset on retry. Durations marked `incl.` are part of their totals. See
the [Details field definitions](nathole.md#performance-in-details).

To limit monitoring overhead, the browser requests one shared link snapshot per
queue poll. Older clients can still request per-item links. Before the addition
of per-file performance summaries, with 1,000 synthetic
upload records and both peers reporting, the same information took 502,807
bytes of JSON instead of 3,224,083 (about 84% less). Median local response
construction and encoding time fell from 24.92 to 8.11 ms. This measures the
status endpoint, **not** an 84% improvement in file throughput.

At the measured revisions, 240 nass3cp tests passed on macOS and 41 nathole
tests passed in a Linux container. Chrome ran six uploads and five downloads, verified
their contents and checked **Details** and **Copy** in both directions. All
three affected browser scripts passed syntax checks.
