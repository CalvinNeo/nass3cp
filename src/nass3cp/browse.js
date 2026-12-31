"use strict";

const formatHmacFailures = transport => {
  const {hmac_checks: checks, hmac_failures: failures, hmac_failure_rate: rate} = transport;
  if (!Number.isSafeInteger(checks) || !Number.isSafeInteger(failures)) return "";
  if (checks === 0) return "0 / 0 (no checks yet)";
  if (!Number.isFinite(rate)) return "";
  const percent = rate > 0 && rate < 0.0001 ? "<0.01%" : (rate * 100).toFixed(2) + "%";
  return failures + " / " + checks + " (" + percent + ")";
};

const formatPayloadRate = value => (value / 1048576).toFixed(2) + " MiB/s (" +
  (value * 8 / 1000000).toFixed(2) + " Mbps)";

const formatRatio = (count, total) => {
  const percent = 100 * count / total;
  return percent > 0 && percent < 0.01 ? "<0.01%" : percent.toFixed(2) + "%";
};

const sendLimits = transport => {
  const states = [["cwnd", "congestion window"], ["window", "negotiated window"],
    ["bdp", "adaptive window"], ["rate", "pacing"],
    ["paused", "peer paused"], ["empty", "queue empty"], ["ready", "ready to send"]];
  return states.map(([key, label]) => [transport["send_" + key + "_pct"], label])
    .filter(([value]) => Number.isFinite(value) && value > 0)
    .sort(([left], [right]) => right - left)
    .map(([value, label]) => label + " " + value.toFixed(1) + "%").join(" · ");
};

const addRecoverySignals = (add, side, report) => {
  const group = (label, entries) => {
    const parts = entries.filter(([key]) => Number.isFinite(report[key]))
      .map(([key, name, unit]) => name + " " + report[key] + (unit || ""));
    if (parts.length) add(side + " " + label, parts.join(" · "));
  };
  group("timeout patterns", [["tail_timeouts", "tail"], ["timeout_bursts", "consecutive runs"],
    ["burst_packets", "packets in runs"], ["sack_timeouts", "later SACK seen"]]);
  group("ACK timing", [["ack_wait_peak_ms", "max wait", " ms"], ["ack_send_peak_ms", "max local prep", " ms"],
    ["slow_acks", "wait ≥75% of timeout"]]);
  group("event loop", [["loop_lag_peak_ms", "max lag", " ms"], ["loop_stalls", "lags ≥25 ms"]]);
  if (Number.isSafeInteger(report.rx_missing) && Number.isSafeInteger(report.rx_settled) &&
      report.rx_settled > 0 && report.rx_missing <= report.rx_settled) {
    add(side + " UDP gaps", report.rx_missing + " / " + report.rx_settled + " aged out (" +
      formatRatio(report.rx_missing, report.rx_settled) + ") · not proof of network loss");
  }
  group("UDP arrivals", [["rx_open_gaps", report.intervals ? "max open gaps" : "open gaps"], ["rx_reordered", "late packets"],
    ["duplicate_data", "duplicate DATA"]]);
};

const addBufferDetails = (add, side, report) => {
  if (Number.isSafeInteger(report.buffer_budget_mib) && report.buffer_budget_mib > 0) {
    add(side + " payload budget", report.buffer_budget_mib.toLocaleString() + " MiB per queue or window");
  }
  if (Number.isSafeInteger(report.udp_rcvbuf)) {
    add(side + " UDP receive buffer", report.udp_rcvbuf.toLocaleString() + " B (SO_RCVBUF)");
  }
};

const addFilePerformance = (add, item, upload) => {
  const stats = item.performance;
  if (!stats) return;
  const amount = stats.bytes.toLocaleString() + " B" + (Number.isSafeInteger(item.size) && item.size !== stats.bytes ?
    " of " + item.size.toLocaleString() + " B" : "");
  add(upload ? "File payload · PUT" : "File payload · body", amount + " in " + stats.elapsed_ms + " ms" +
    (stats.finished ? "" : " · in progress"));
  if (Number.isFinite(stats.average_bps)) add("File average", formatPayloadRate(stats.average_bps));
  if (Number.isFinite(stats.peak_bps)) add("File peak (≥1 s)", formatPayloadRate(stats.peak_bps));
  for (const [side, worker] of [["Client", stats.client], ["NAS", stats.nas]]) {
    if (!worker) continue;
    const label = side + " · file";
    add(label + " samples", worker.intervals ? worker.intervals + " intervals · " + worker.sampled_ms + " ms" :
      "No full interval captured");
    if (Number.isFinite(worker.cpu_mean)) {
      add(label + " CPU", worker.cpu_mean.toFixed(1) + "% average · " + worker.cpu_peak.toFixed(1) + "% peak of one core");
    }
    const peak = worker.busiest;
    if (peak) {
      const sending = (side === "Client") === upload;
      const direction = sending ? "tx" : "rx";
      const parts = [formatPayloadRate(worker.busiest_bps)];
      if (Number.isFinite(peak.worker_cpu_percent)) parts.push(peak.worker_cpu_percent.toFixed(1) + "% CPU");
      if (Number.isFinite(peak[direction + "_data_pps"])) parts.push(peak[direction + "_data_pps"] + " DATA/s");
      if (Number.isFinite(peak[direction + "_data_mean_bytes"])) parts.push(peak[direction + "_data_mean_bytes"] + " B/DATA");
      if (Number.isFinite(peak.srtt_ms)) parts.push(peak.srtt_ms + " ms smoothed RTT");
      add(label + (sending ? " peak TX" : " peak RX"), parts.join(" · "));
      if (sending) {
        add(label + " at peak TX", sendLimits(peak));
        if (Number.isFinite(peak.stream_credit_pct)) {
          add(label + " zero credit at peak TX", peak.stream_credit_pct.toFixed(1) + "% of samples");
        }
      }
    }
    if (Number.isFinite(worker.cwnd_mean)) {
      add(label + " cwnd", worker.cwnd_mean + " average · " + worker.cwnd_min + " minimum (packets)");
    }
    const retries = [["timeout_retransmissions", "timeouts"], ["fast_retransmissions", "fast"], ["backoffs", "backoffs"]]
      .filter(([key]) => Number.isSafeInteger(worker[key])).map(([key, name]) => worker[key] + " " + name);
    if (Number.isSafeInteger(worker.retransmissions) && worker.data_packets > 0 && worker.retransmissions <= worker.data_packets) {
      retries.unshift(worker.retransmissions + " / " + worker.data_packets + " DATA (" +
        formatRatio(worker.retransmissions, worker.data_packets) + ")");
    }
    if (retries.length) add(label + " sampled retries", retries.join(" · ") + " over " + worker.counter_intervals + " intervals");
    add(label + " sampled HMAC failures", formatHmacFailures(worker));
    addBufferDetails(add, label, worker);
    addRecoverySignals(add, label, worker);
  }
};

const addFileTimings = (add, timings) => {
  if (!timings || typeof timings !== "object") return;
  const group = (title, fields) => {
    const parts = fields.filter(([key]) => Number.isSafeInteger(timings[key]) && timings[key] >= 0)
      .map(([key, label]) => label + " " + timings[key] + " ms");
    if (parts.length) add(title, parts.join(" · "));
  };
  group("File setup", [["queue_ms", "queue"], ["path_check_ms", "path checks"], ["stage_ms", "browser staging"],
    ["slot_ms", "direct slot wait"], ["endpoint_ms", "tunnel endpoint setup"]]);
  group("Upload preparation", [["client_hash_ms", "client read + SHA-256"], ["probe_ms", "resume probe"]]);
  group("Upload PUT", [["put_ms", "total"]]);
  group("NAS work within PUT", [["nas_prepare_ms", "setup"], ["nas_rehash_ms", "incl. partial rehash"],
    ["nas_write_hash_ms", "write + SHA-256"], ["nas_sync_ms", "flush + fsync"]]);
  group("Download headers", [["headers_ms", "wait"], ["nas_hash_ms", "incl. NAS read + SHA-256"]]);
  group("Download body", [["body_ms", "total"], ["cache_write_hash_ms", "incl. cache write + SHA-256"]]);
  group("Browser delivery", [["browser_wait_ms", "wait for save request"], ["browser_send_ms", "cache to browser"]]);
};

const addTunnelDiagnostics = (add, side, transport) => {
  if (Number.isFinite(transport.worker_cpu_percent)) {
    add(side + " tunnel CPU", transport.worker_cpu_percent.toFixed(1) + "% of one core");
  }
  if (Number.isFinite(transport.tx_pps) && Number.isFinite(transport.rx_pps)) {
    add(side + " UDP packets/s", transport.tx_pps + " sent · " + transport.rx_pps + " checked");
  }
  addBufferDetails(add, side, transport);
  for (const direction of ["tx", "rx"]) {
    const pps = transport[direction + "_data_pps"], size = transport[direction + "_data_mean_bytes"];
    if (Number.isFinite(pps) && Number.isFinite(size)) {
      add(side + (direction === "tx" ? " new DATA" : " delivered DATA"), pps + " packets/s · " + size + " B/packet");
    }
  }
  addRecoverySignals(add, side, transport);
  if (Number.isSafeInteger(transport.backoffs)) add(side + " congestion backoffs", String(transport.backoffs));
  if (Number.isSafeInteger(transport.active_window) && Number.isSafeInteger(transport.window)) {
    add(side + " adaptive window", transport.active_window + " packets · negotiated max " + transport.window);
  }
  if (Number.isSafeInteger(transport.active_credit) && Number.isSafeInteger(transport.credit)) {
    add(side + " stream credit target", transport.active_credit.toLocaleString() + " B · negotiated max " +
      transport.credit.toLocaleString() + " B");
  }
  if (Number.isSafeInteger(transport.fast_retransmissions) && Number.isSafeInteger(transport.retransmissions)) {
    add(side + " fast retransmissions", transport.fast_retransmissions + " of " + transport.retransmissions);
  }
  if (Number.isFinite(transport.ssthresh)) {
    add(side + " slow-start threshold", transport.ssthresh.toFixed(1) + " packets");
  }
  if (Number.isSafeInteger(transport.delivery_bps) && transport.delivery_bps > 0) {
    add(side + " delivery estimate", (transport.delivery_bps / 1048576).toFixed(2) + " MiB/s");
  }
  if (Number.isFinite(transport.base_rtt_ms)) {
    add(side + " base RTT", transport.base_rtt_ms.toFixed(2) + " ms");
  }
  if (transport.send_samples > 0) {
    add(side + " send samples (" + transport.send_samples + ")", sendLimits(transport));
    if (Number.isFinite(transport.stream_credit_pct)) {
      add(side + " zero stream credit", transport.stream_credit_pct.toFixed(1) + "% of samples");
    }
  }
  if (transport.peer_paused === 1) add(side + " peer paused", "yes");
};

const addTransportExtras = (add, side, transport) => {
  if (typeof transport.reorder === "number") {
    add(side + " reorder buffer", transport.reorder + " packets");
  }
  if (typeof transport.rttvar_ms === "number") {
    add(side + " RTT variation", transport.rttvar_ms.toFixed(1) + " ms");
  }
  if (typeof transport.retransmissions_recent === "number") {
    add(side + " retransmissions in interval", String(transport.retransmissions_recent));
  }
  const implied = (value, direction) => {
    if (typeof value === "number") {
      add(side + " implied in flight (" + direction + ")", value.toFixed(1) + " packets per RTT");
    }
  };
  implied(transport.implied_inflight_send, "sending");
  implied(transport.implied_inflight_receive, "receiving");
};

const addNasLinkStatus = (add, link) => {
  const poll = link.nas_poll;
  if (poll && typeof poll === "object") {
    const parts = [poll.state === "ok" ? "ok" : poll.state + (poll.detail ? " (" + poll.detail + ")" : "")];
    if (typeof poll.age_seconds === "number") {
      parts.push("last success " + poll.age_seconds.toFixed(0) + " s ago");
    }
    add("NAS link poll", parts.join(" · "));
  }
  const nas = link.nas;
  if (nas && typeof nas === "object" && !(nas.transport && typeof nas.transport === "object")) {
    add("NAS transport stats", "not reported by the NAS worker");
  }
};

(() => {
  const popovers = [...document.querySelectorAll(".tool-popover")];
  const dialog = document.getElementById("transfers-dialog");
  const toggle = document.getElementById("transfers-toggle");
  const badge = document.getElementById("transfer-count");
  if (!dialog) return;

  function closePopovers(except) {
    for (const popover of popovers) if (popover !== except) popover.open = false;
  }
  for (const popover of popovers) {
    popover.addEventListener("toggle", () => {
      if (!popover.open) return;
      closePopovers(popover);
      const input = popover.querySelector("input:not(:disabled)");
      if (input) { input.focus(); if (input.type === "text") input.select(); }
    });
  }
  document.addEventListener("pointerdown", event => {
    for (const popover of popovers) if (!popover.contains(event.target)) popover.open = false;
  });
  document.addEventListener("focusin", event => {
    for (const popover of popovers) if (!popover.contains(event.target)) popover.open = false;
  });
  document.addEventListener("keydown", event => {
    if (dialog.open) return;
    if (event.key === "Escape") {
      const open = popovers.find(popover => popover.open);
      if (open) { event.preventDefault(); open.open = false; open.querySelector("summary").focus(); }
    }
    if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
    const id = event.key.toLowerCase() === "k" ? "search-tools" :
      event.shiftKey && event.key.toLowerCase() === "g" ? "location-tools" : null;
    if (id) {
      event.preventDefault();
      const popover = document.getElementById(id);
      closePopovers(popover);
      popover.open = true;
      popover.querySelector("input").focus();
    }
  });
  function showTransfers() {
    closePopovers();
    if (!dialog.open) { toggle.focus(); dialog.showModal(); }
  }
  toggle.addEventListener("click", showTransfers);
  document.getElementById("transfers-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", event => {
    const bounds = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX < bounds.left || event.clientX > bounds.right ||
        event.clientY < bounds.top || event.clientY > bounds.bottom)) dialog.close();
  });
  document.addEventListener("nass3cp:show-transfers", showTransfers);
  document.addEventListener("nass3cp:transfers-changed", () => {
    const panels = [document.getElementById("uploads"), document.getElementById("downloads")];
    const pending = panels.reduce((total, panel) => total + Number(panel.dataset.pending || 0), 0);
    const hasError = panels.some(panel => panel.dataset.attention === "true") ||
      !document.getElementById("upload-error").hidden || !document.getElementById("download-error").hidden;
    document.getElementById("transfers-empty").hidden = panels.some(panel => !panel.hidden) || hasError;
    badge.hidden = !pending && !hasError;
    badge.textContent = hasError ? "!" : pending;
    badge.classList.toggle("has-error", hasError);
    const label = hasError ? "Transfers need attention" : pending ? "Transfers: " + pending + " pending" : "Transfers";
    toggle.setAttribute("aria-label", label);
    toggle.title = label;
  });
})();

(() => {
  const form = document.getElementById("search-form");
  if (!form) return;
  const start = document.getElementById("search-start");
  const cancel = document.getElementById("search-cancel");
  const close = document.getElementById("search-close");
  const progress = document.getElementById("search-progress");
  const bar = document.getElementById("search-bar");
  const status = document.getElementById("search-status");
  const counts = document.getElementById("search-counts");
  const percent = document.getElementById("search-percent");
  const scope = document.getElementById("search-scope");
  const traversal = document.getElementById("search-traversal");
  const estimate = document.getElementById("search-estimate");
  const current = document.getElementById("search-current");
  const error = document.getElementById("search-error");
  const results = document.getElementById("search-results");
  const rows = document.getElementById("search-rows");
  const empty = document.getElementById("search-empty");
  const directory = document.getElementById("directory-view");
  const active = new Set(["starting", "running", "cancelling"]);
  let job = null;
  let cursor = 0;
  let timer = null;
  let generation = 0;
  const storageKey = "nass3cp-file-search";

  function remember(value) {
    try {
      if (value) sessionStorage.setItem(storageKey, JSON.stringify(value));
      else sessionStorage.removeItem(storageKey);
    } catch (_) { /* Searching also works when session storage is disabled. */ }
  }

  async function request(url, body) {
    const response = await fetch(url, {
      method: body === undefined ? "GET" : "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: body === undefined ? {} : {"Content-Type": "application/json", "X-Nass3cp-Request": "search"},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const raw = await response.text();
    let data;
    try { data = JSON.parse(raw); } catch (_) { data = {error: raw || "Unable to reach the local browser service."}; }
    if (!response.ok) {
      const problem = new Error(typeof data.error === "string" ? data.error : "Search request failed.");
      problem.status = response.status;
      throw problem;
    }
    if (!Array.isArray(data.results)) throw new Error("Invalid search response from NAS.");
    return data;
  }

  function showError(message) {
    error.textContent = message;
    error.hidden = !message;
  }

  function size(bytes) {
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let value = bytes, unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
    return (unit ? value.toFixed(1) : value) + " " + units[unit];
  }

  function date(value) {
    if (value === null || value === undefined) return "N/A";
    const parsed = new Date(value / 1000000);
    return Number.isNaN(parsed.getTime()) ? "N/A" : parsed.toLocaleString("en-GB", {hour12: false});
  }

  function addResults(items) {
    for (const item of items) {
      const row = document.createElement("tr");
      const name = row.insertCell();
      name.className = "name";
      const select = document.createElement("input");
      select.type = "checkbox";
      select.className = "file-select";
      select.dataset.filePath = JSON.stringify(item.path);
      select.setAttribute("aria-label", "Select " + item.name);
      name.appendChild(select);
      const title = document.createElement("bdi");
      title.textContent = item.name;
      name.appendChild(title);
      const link = document.createElement("a");
      link.href = "/?" + new URLSearchParams({path: item.parent_path, cursor: "0"});
      link.className = "result-location";
      link.textContent = item.relative_path + " · Open folder";
      name.appendChild(link);
      const bytes = row.insertCell();
      bytes.className = "size";
      bytes.textContent = size(item.size);
      bytes.title = item.size.toLocaleString("en-US") + " bytes";
      const created = row.insertCell();
      created.className = "created";
      created.textContent = date(item.birthtime_ns);
      row.insertCell().textContent = date(item.mtime_ns);
      rows.appendChild(row);
    }
    cursor += items.length;
    empty.hidden = cursor > 0;
    document.dispatchEvent(new Event("nass3cp:files-changed"));
  }

  function render(data) {
    const labels = {starting: "Starting search…", running: "Searching…", cancelling: "Cancelling…",
      completed: "Search completed", cancelled: "Search cancelled", limited: "Result limit reached", failed: "Search failed"};
    status.textContent = labels[data.status] || data.status;
    const running = active.has(data.status);
    counts.textContent = data.scanned_entries.toLocaleString("en-US") + " scanned · " +
      data.results_count + " matches · " + data.directories_completed + "/" + data.directories_discovered +
      " folders done · " + data.elapsed_seconds + " s · Limit " + data.rate_limit + "/s";
    if (data.skipped_entries) counts.textContent += " · " + data.skipped_entries + " skipped";
    const excluded = data.exclude_dirs || [];
    scope.textContent = excluded.length ? "Excluded folders: " + excluded.join(", ") +
      " · " + (data.excluded_directories || 0) + " skipped" : "";
    scope.hidden = !excluded.length;
    traversal.textContent = (data.queued_directories || 0) + " folders queued. " +
      (data.skipped_entries || 0) + " entries skipped (unreadable, links, too deep or unsupported).";
    if (data.depth_first_directories) traversal.textContent += " " + data.depth_first_directories +
      " folders used depth-first scanning to keep the queue bounded; no folders were dropped because of the queue limit.";
    if (data.estimated_percent === null) {
      bar.removeAttribute("value");
      percent.textContent = "—";
      estimate.textContent = running ? "Discovering folders. The total size of the search is not known yet." :
        "Search stopped before enough folders were scanned to estimate progress.";
    } else {
      bar.value = data.estimated_percent;
      percent.textContent = (data.status === "completed" ? "" : "~") + data.estimated_percent + "%";
      estimate.textContent = data.status === "completed" ? "Finished scanning accessible files." :
        "Estimated progress: " + data.estimated_percent + "%. Based on observed folder sizes; may change as more folders are discovered.";
    }
    current.textContent = data.current_path ? (running ? "Scanning: " : "Last scanned: ") + data.current_path : "";
    showError(data.error || "");
    start.disabled = running;
    cancel.disabled = !running || data.status === "cancelling";
    if (!running && data.estimated_percent === null) bar.value = 0;
    empty.textContent = running ? "Waiting for results…" : "No matching files found.";
  }

  async function poll(version) {
    if (!job || version !== generation) return;
    try {
      const data = await request("/api/searches/" + job + "?cursor=" + cursor);
      if (version !== generation) return;
      addResults(data.results);
      render(data);
      if (data.next_cursor !== null || active.has(data.status)) {
        timer = setTimeout(() => poll(version), data.next_cursor !== null ? 100 : 1000);
      }
    } catch (problem) {
      if (version !== generation) return;
      if (problem.status >= 400 && problem.status < 500) {
        showError(problem.message);
        status.textContent = "Search is no longer available";
        start.disabled = false;
        cancel.disabled = true;
        bar.value = 0;
        job = null;
        remember(null);
        return;
      }
      showError(problem.message + " Retrying progress in 3 seconds…");
      timer = setTimeout(() => poll(version), 3000);
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (start.disabled) return;
    clearTimeout(timer);
    const version = ++generation;
    job = null;
    remember(null);
    cursor = 0;
    rows.textContent = "";
    empty.hidden = false;
    empty.textContent = "Waiting for results…";
    progress.hidden = results.hidden = false;
    directory.hidden = true;
    document.getElementById("folder-status").hidden = true;
    document.getElementById("search-tools").open = false;
    close.focus();
    document.dispatchEvent(new Event("nass3cp:files-changed"));
    start.disabled = true;
    cancel.disabled = true;
    close.disabled = true;
    status.textContent = "Starting search…";
    counts.textContent = estimate.textContent = current.textContent = "";
    percent.textContent = "—";
    scope.hidden = true;
    scope.textContent = traversal.textContent = "";
    bar.removeAttribute("value");
    showError("");
    try {
      const data = await request("/api/searches", {
        path: form.dataset.path.replace(/^nas:/, ""),
        pattern: document.getElementById("search-pattern").value,
        regex: document.getElementById("search-regex").checked,
        case_sensitive: document.getElementById("search-case").checked,
      });
      job = data.id;
      remember({id: job, path: form.dataset.path, pattern: data.pattern,
        regex: data.regex, case_sensitive: data.case_sensitive});
      addResults(data.results);
      render(data);
      timer = setTimeout(() => poll(version), 500);
    } catch (problem) {
      status.textContent = "Unable to start search";
      showError(problem.message);
      start.disabled = false;
      bar.value = 0;
      empty.textContent = "No search results.";
    } finally {
      close.disabled = false;
    }
  });

  cancel.addEventListener("click", async () => {
    if (!job) return;
    const version = generation;
    cancel.disabled = true;
    try {
      const data = await request("/api/searches/" + job + "/cancel", {});
      if (version === generation) {
        // Invalidate an in-flight poll before scheduling the final refresh.
        const nextVersion = ++generation;
        render(data);
        clearTimeout(timer);
        timer = setTimeout(() => poll(nextVersion), 100);
      }
    } catch (problem) {
      if (version === generation) { showError(problem.message); cancel.disabled = false; }
    }
  });

  close.addEventListener("click", async () => {
    close.disabled = true;
    try {
      if (job && start.disabled) await request("/api/searches/" + job + "/cancel", {});
      ++generation;
      clearTimeout(timer);
      job = null;
      remember(null);
      progress.hidden = results.hidden = true;
      directory.hidden = false;
      document.getElementById("folder-status").hidden = false;
      document.querySelector("#search-tools summary").focus();
      document.dispatchEvent(new Event("nass3cp:files-changed"));
      start.disabled = false;
      cancel.disabled = true;
    } catch (problem) {
      showError(problem.message);
    } finally {
      close.disabled = false;
    }
  });

  // Restore a same-folder search after refresh without starting a second disk scan.
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey));
    if (saved && saved.path === form.dataset.path && /^[0-9a-f]{32}$/.test(saved.id)) {
      job = saved.id;
      document.getElementById("search-pattern").value = saved.pattern;
      document.getElementById("search-regex").checked = saved.regex;
      document.getElementById("search-case").checked = saved.case_sensitive;
      progress.hidden = results.hidden = false;
      directory.hidden = true;
      document.getElementById("folder-status").hidden = true;
      start.disabled = true;
      cancel.disabled = false;
      status.textContent = "Restoring search…";
      poll(++generation);
    }
  } catch (_) { /* A missing or expired saved search can be started again. */ }
})();
