# Optional nathole transfers in the browser

nathole remains an independent project in the optional `third_party/nathole`
submodule. It supplies authenticated, encrypted TCP forwarding over a punched
UDP path. nass3cp owns the file API, NAS password authorization, device enrollment,
and browser upload/download queues.

## Enable the NAS service

Initialize the pinned source on the NAS and each browser client:

```bash
git submodule update --init third_party/nathole
```

Add this block to the existing NAS JSON configuration; keep the existing `tls`,
`auth`, `allowed_roots`, `state_dir`, `search`, and S3 settings:

```json
"nathole": {
  "enabled": true,
  "coordinator": {
    "host": "203.0.113.10",
    "port": 40000
  }
}
```

Replace the example IPv4 address with the existing coordinator's address. For
port P, it needs TCP P and UDP P, P+1, P+2. The coordinator exchanges candidates
and probes addresses; it does not relay file data or provide fallback when UDP
hole punching fails. A NAS without S3 credentials may omit the `s3` block when
nathole is explicitly enabled. Such a NAS offers only nathole in the browser;
S3 copy commands remain unavailable. Existing configured S3 behavior is unchanged.

An absent `nathole` block, an omitted `enabled` field, or `enabled: false` disables
the entire integration: no nathole subprocess, network connection, credential
directory, registration endpoint, or nathole-specific environment expansion.
Disabled installations do not need the submodule or OpenSSL. `enabled` must be a
JSON boolean. The shipped NAS configuration does not enable this feature.

On startup, nass3cp-server starts a supervised nathole daemon and a separate
loopback HTTP listener for the tunnel. It preserves the existing NAS listener
and TLS settings. On shutdown it closes the daemon's control pipe and stops its
workers. The independent nathole supervisor retries pairing timeouts and broken
connections. Its authenticated ready event identifies the current client port.

With an independently installed checkout, set `nathole.program` to its absolute
`nat4_tunnel.py` path. Relative paths resolve against the NAS JSON file. The
checkout must include `nat4_service.py`. A packaged nass3cp client may set
`NASS3CP_NATHOLE_PROGRAM` to the corresponding local script. The program never
downloads dependencies automatically.

## Choose a transfer method

Run the existing `browse` command against the NAS control endpoint. Choose **S3**
or **nathole** in the upload form or next to **Download selected**. The choice is
saved on each queued file and retained when retrying it. There is no transport
command-line switch. If nathole is disabled, the existing S3 UI is retained.

nathole uses nass3cp's whole-file `GET /v1/files?path=...` and
`PUT /v1/files?path=...` APIs through the tunnel. A single shared slot serializes
nathole uploads and downloads in a browser session; the NAS also admits only one
direct file transfer at a time. S3 concurrency settings do not change this limit.
Direct transfers do not use S3 objects, chunk scheduling, pipeline or parallel
mode. Existing S3 transfers retain their current behavior.

Files use bounded buffers, progress reporting and SHA-256 verification. Uploads
are staged in the destination directory and published atomically without
overwriting existing files. This publication uses a hard link and therefore needs
a NAS filesystem supporting hard links. Downloads stay in the existing local
temporary cache until verified before the browser can save them. Passwords,
root restrictions, ordinary-file checks and maximum file sizes still apply.

Tunnel reconnection does not restore an interrupted TCP stream or replay an
upload. Retry downloads from the beginning. For a resumable upload, the NAS
keeps a `.nass3cp-direct-*.part` file and matching `.json` record in the
destination directory. Use **Refresh folder** to recover interrupted entries
after a restart. Select the same local file to resume: the client checks the
path, size, modification time and SHA-256 digest before using the stored offset.
Older NAS versions without `GET /v1/files/resume` receive the whole file.

**Cancel** on an interrupted entry sends `DELETE /v1/files/resume` with that
entry's path and key. The NAS rejects a mismatched record or a busy direct slot
with HTTP 409. If deletion fails, the entry stays in the queue for retry.
Cancellation cannot undo a completed upload. Resumable uploads also trigger
cleanup of partials untouched for 24 hours in the same directory.

## HMAC failures in Details

For uploads and downloads, **Details** and **Copy** include **Client HMAC
failures** and **NAS HMAC failures** when each worker reports them. Each row
shows `failures / checks (percentage)` for incoming UDP packets on that tunnel,
including handshake, data, acknowledgements and keepalives. A new tunnel starts
fresh counters. With no checks yet, there is no percentage. A nonzero rate below
0.01% appears as `<0.01%`.

Packets dropped before authentication for an unexpected source or length do not
count. A duplicate that passes authentication counts as a check, not a failure.
The failure rate is not a loss estimate. A zero rate is not a reason to disable
authentication: TLS protects the byte stream, not the UDP control packets.

## Adaptive send windows

**Maximum packets in flight** in the nathole settings applies to new tunnels.
It defaults to 1,024 packets. Existing saved settings, including 256, are not
silently upgraded. The local preference and the peer's advertised receive
limit set the **negotiated maximum** for each direction. Without an advertisement
the sender assumes a peer limit of 256. A lower local send preference still
accepts the original 256-packet receive window for compatibility.

The sender enforces two smaller limits when sending new data:

- **Congestion window** limits outstanding packets. It starts at up to four.
  When a full flight is acknowledged without loss, slow start can double the
  window in one RTT. At the **slow-start threshold**, growth slows to about
  one packet per RTT. The first retry of a lost flight halves the window and
  lowers the threshold. ACKs for retries and receiver pauses do not fuel growth.
- **Adaptive window** bounds the sequence range ahead of the cumulative ACK.
  It starts at up to 256 packets. The sender estimates the bandwidth-delay
  product (BDP) using acknowledged payload bytes per second and a recent low
  RTT. The target is twice the estimated BDP in packets, subject to the
  negotiated maximum. Shrinking the window stops new sends as necessary;
  it does not discard data in flight or prevent retransmission.

**Details** shows the delivery estimate and base RTT when available. The
estimate is for the sending direction of the tunnel, not the file transfer
speed. Pacing, queue backpressure and per-stream credit still apply. No extra
probes or changes to ACK frequency are needed.

## Loss recovery and stream credit

The receiver tracks out-of-order packets in a rolling bitmap covering its
receive window. Every accepted DATA packet still gets an immediate authenticated
ACK with the low 64 bits. Later bits enter the advertised range as the cumulative
ACK advances. The sender aligns overlapping reports and counts a sequence only
once. Bit zero still pauses DATA and retries when the receive queue is full.

After three distinct later packets have been selectively acknowledged, the
sender gives the first gap 10–25 ms for reordering. If the gap persists and
the timeout is not yet due, it can retry that packet once early. This uses the
same pacing, congestion response and retry budget as timeout recovery. A short
tail without enough evidence, or loss of the early retry, still uses the timer.

**Stream credit** limits TCP payload awaiting credit from the other end. Browser
setting `0` (the default) asks the worker to negotiate an automatic ceiling.
The target is two active windows of payload rounded up to KiB, with a 1 MiB
floor unless the negotiated ceiling is lower. At 1,024 packets of 1,200 bytes,
two updated peers can use up to 2,400 KiB. A peer without a credit advertisement
is assumed to accept only 1 MiB. Saved fixed preferences (65,536–16,777,216
bytes) still apply and can be lowered by the peer. Change a saved `1048576`
to `0` to enable automatic sizing on the next connection.

The sender reserves up to 1 MiB per stream. Up to 16 streams share **one**
additional pool equal to the negotiated credit above 1 MiB. A smaller target
blocks new reads without dropping outstanding data. Only credit returned after
the peer drains TCP, or closing the stream, releases outstanding bytes.

## Performance in Details

See the [nathole performance report](nathole-performance.md#tunnel-throughput-with-immediate-acks)
for throughput and receiver CPU measurements, simulated latency and browser save
delays. Update the submodule on both peers and restart their workers to use the
new scheduling and bounded I/O batches. No protocol or configuration change is
required. Each accepted DATA packet is still authenticated and acknowledged
immediately.

Use **Copy** during steady transfer and again after completion. The tunnel rows
describe the **latest interval on a shared connection**, not the selected file.
Look at the client as the sender for uploads and the NAS for downloads. Each
worker reports roughly every two seconds; the NAS snapshot is fetched separately
so the two intervals need not coincide. Missing measurements from older versions
are omitted. A short transfer may finish between samples.

The local browser polls `GET /api/uploads?link=shared` and
`GET /api/downloads?link=shared` for a single top-level `link` per queue, shared
only by nathole rows. Without the query parameter the API keeps returning a
`link` on each nathole item. File `timings` always stay on individual items.

- **Tunnel CPU** measures the worker process, not the whole host. 100% is one
  logical core. **UDP packets/s** counts outgoing packets and incoming packets
  checked by HMAC, including control traffic. High packet rates, a persistently
  full outgoing queue and a saturated core suggest per-packet processing costs.
- **Send samples** classify the next DATA packet roughly every 50 ms after UDP
  authentication. The first matching state wins: queue empty, peer paused,
  negotiated window full, adaptive window full, congestion window full,
  pacing, or ready to send.
  The shares are observations, not measured stall durations or loss rates.
  If CPU is low and the queue stays busy, compare the window, smoothed RTT and
  retransmissions. `min(active_window, floor(cwnd)) × chunk / RTT` is only an
  ideal upper bound for a full, in-order flight, not expected file throughput.
- **Fast retransmissions** are a subset of total retransmissions on this tunnel,
  not an additional packet count or proof that the original packet was lost.
- **Stream credit target** is the current per-stream limit before sharing, not
  the bytes remaining. **Zero stream credit** counts samples with at least one
  unfinished sending stream unable to spend credit, including the shared limit.
  It can overlap any state. An already full UDP queue
  means that more credit alone may not improve throughput. A paused peer
  indicates receive-side backpressure rather than packet loss.
- **Reorder buffer** counts packets that arrived out of order and wait for a
  missing one. A nonzero value during a transfer means a lost packet holds back
  delivery until it is retransmitted.
- **RTT variation** is the smoothed deviation behind the retransmit timeout.
- **Retransmissions in interval** counts retransmissions since the previous
  sample. **Recent loss** divides the same count by the data packets of that
  interval and is omitted when the interval sent none.
- **Implied in flight** is `rate × smoothed RTT ÷ packet size` for the sending
  and receiving direction. Compare it with the congestion window: a value at the
  window floor means the sender is window-limited, a much smaller value means it
  had less data queued. The smoothed RTT only updates while that side sends
  data, so a side that only receives can show a stale RTT.
- **NAS link poll** reports whether the NAS answered the link request and how the
  last attempt ended, without forwarding its text. **NAS transport stats**
  appears when the NAS answered but its worker reports no transport samples.

**File timings** belong to one queue entry and reset on retry. Values are rounded
wall-clock milliseconds, including zero. Direct HTTP timings become available
after the verified transfer; they remain on the entry when the tunnel goes idle.

| Row | What the duration includes |
|---|---|
| File setup | Queue wait until the browser starts sending an upload or a worker picks up a download, control API path checks, local upload staging, wait for the shared direct slot, then obtaining the tunnel endpoint (including any first connection and client setup). |
| Upload preparation | Client read and SHA-256 pass over the staged file, then the resume probe. |
| Upload PUT | Request through verified NAS confirmation, including any automatic full retry after a resume mismatch. |
| NAS work within PUT | Setup includes the partial-file sweep, resume metadata and any partial rehash. Write + SHA-256 accumulates work on received blocks, excluding network reads. Flush + fsync measures the uploaded file. These durations are inside PUT, not extra time. |
| Download headers | Request through response headers, including the NAS read and SHA-256 pass. |
| Download body | Receiving and verifying the file, including local cache writes and hashing. |
| Browser delivery | Wait from ready to the browser's save request, then serving the verified cache. Waiting can include UI polling or user action. Delivery ends when the local service finishes sending, not when the browser flushes to disk. |

Do not add nested durations or subtract them to infer pure network time: the
two machines can work concurrently. A long browser wait with a short body
points to the save path; a large slot wait indicates another direct transfer.

## First device registration

The first nathole transfer automatically generates a dedicated pairing bundle on
the client and submits only its NAS half through the existing authenticated NAS
API. OpenSSL is needed on that client for generation, not on the NAS. The NAS
persists the credentials and reloads its peer registry without interrupting
unchanged devices. Each device has its own room, TLS credentials and UDP secret.
The private CA signing material is discarded after creating this dedicated pair;
runtime peers keep only the four required credential files.

Registration requires a trusted control channel **before** the new tunnel exists:

- Verified HTTPS works with the existing `--ca-file` option when needed.
- HTTP through an existing authenticated, encrypted tunnel uses the existing
  explicit `--no-tls` option. Loopback registration is accepted (for example, an
  SSH local port forward). For an encrypted overlay arriving from a non-loopback
  address, explicitly set `nathole.trusted_http_registration: true` on the NAS.
  This setting is a deployment assertion, not additional encryption; do not use
  it on an unprotected listener or network.
- `--insecure` HTTPS is not accepted for new registration. Neither a NAS password
  nor a private network address alone makes plaintext HTTP confidential.

The public coordinator is not a credential-registration channel. If the NAS
control endpoint is not already reachable through a trusted channel, bootstrap
registration needs such a channel first (or use previously paired credentials).
There is no unauthenticated enrollment listener. Clients never upload their own
TLS private key to the NAS; they transmit the separately generated NAS bundle.

Client credentials live under `%LOCALAPPDATA%\nass3cp\nathole` on Windows, or
`$XDG_STATE_HOME/nass3cp/nathole` (default `~/.local/state/nass3cp/nathole`) elsewhere.
Profiles are bound to the original NAS endpoint and persistent NAS identity,
not a temporary localhost tunnel port. Windows directories get a DACL restricted
to the current user and SYSTEM; Unix directories/files use 0700/0600. No NAS
password is included in these profiles. NAS peers live under
`<state_dir>/nathole/peers/<device-id>`. The service does not enforce a location
for them: if that directory sits inside an `allowed_roots` entry, clients that can
read the share through the file API can also read the tunnel credentials, so prefer
keeping `state_dir` and `keys_dir` outside shared roots.
Registration retries reuse pending credentials after a lost response.
Only one browser session can own the same local NAS profile at a time; an OS file
lock prevents concurrent key generation and conflicting connections to its room.

Certificates generated by nathole expire after 365 days. Renewal is not automatic:
revoke the old device, remove its local profile while browse is stopped, and
register again. The authenticated trusted-channel endpoint
`POST /v1/nathole/peers/<device-id>/remove` with `{}` revokes a device and closes its
active worker. Peer directories identify the registered device IDs. Up to 32
device slots are supported, including the optional imported pair.

## Import an existing tunnel-keys pair

Keep NAS and client halves from the same generation. Add the NAS half to the
enabled block:

```json
"keys_dir": "/private/nathole/tunnel-keys/nas",
"room": "my-existing-pair"
```

Set `NASS3CP_NATHOLE_KEYS` in the client's environment (or the source launcher's
ignored `config/client.env`) to the corresponding `tunnel-keys/client` directory.
The client uses the imported room advertised by the NAS and skips new key
generation and registration. The NAS uses peer ID `nas`, and the integrated
client uses ID `client`. Existing key material remains compatible; stop manually
launched tunnels using the same room before using the managed service.

## Validation

`--check-config` validates enabled paths and imported credentials without starting
a child or connecting to a coordinator. Run the normal nass3cp test suite for
disabled behavior, direct file integrity, cancellation, queue selection and local
end-to-end registration plus actual tunnel transfers. The independent submodule
has its own service and transport tests. Local tests do not establish success
rates or throughput across real NATs. Both integrated peers default to no fixed
pacing cap (`rate_kib=0`); congestion control still applies. The standalone
tunnel defaults to 512 KiB/s per direction.
