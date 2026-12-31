"use strict";

(() => {
  const start = document.getElementById("download-selected");
  if (!start) return;
  const clear = document.getElementById("selection-clear");
  const count = document.getElementById("selection-count");
  const error = document.getElementById("download-error");
  const panel = document.getElementById("downloads");
  const summary = document.getElementById("download-summary");
  const rows = document.getElementById("download-rows");
  const terminal = new Set(["complete", "cancelled", "failed", "expired"]);
  const rowViews = new Map();
  const expanded = new Set();
  const selectionKey = "nass3cp-file-selection";
  const requestedKey = "nass3cp-requested-downloads";
  const automaticKey = "nass3cp-automatic-downloads";
  let selected = new Set();
  let requested = new Set();
  let automatic = new Set();
  let timer;
  let generation = 0;
  let submitting = false;
  let pollError = "";

  function restore(key, valid) {
    try {
      const value = JSON.parse(sessionStorage.getItem(key));
      return new Set(Array.isArray(value) ? value.filter(valid).slice(0, 1000) : []);
    } catch (_) { return new Set(); }
  }
  function persist(key, value) {
    try { sessionStorage.setItem(key, JSON.stringify([...value])); } catch (_) { /* Optional persistence. */ }
  }
  function showError(message, reveal = true) {
    error.textContent = message;
    error.hidden = !message;
    document.dispatchEvent(new Event("nass3cp:transfers-changed"));
    if (message && reveal) document.dispatchEvent(new Event("nass3cp:show-transfers"));
  }
  function pathOf(box) {
    try { return JSON.parse(box.dataset.filePath); } catch (_) { return null; }
  }
  function visibleBoxes() {
    const container = document.getElementById("directory-view").hidden ?
      document.getElementById("search-results") : document.getElementById("directory-view");
    return [...container.querySelectorAll(".file-select")];
  }
  function refreshSelection() {
    for (const box of document.querySelectorAll(".file-select")) {
      box.checked = selected.has(pathOf(box));
      box.closest("tr").classList.toggle("is-selected", box.checked);
    }
    const visible = visibleBoxes();
    const checked = visible.filter(box => box.checked).length;
    for (const box of document.querySelectorAll(".select-all")) {
      box.checked = visible.length > 0 && checked === visible.length;
      box.indeterminate = checked > 0 && checked < visible.length;
      box.disabled = !visible.length;
    }
    count.textContent = selected.size + (selected.size === 1 ? " file selected" : " files selected");
    document.getElementById("selection-bar").hidden = !selected.size;
    start.disabled = submitting || !selected.size;
    clear.disabled = submitting || !selected.size;
    persist(selectionKey, selected);
  }
  function select(path, checked) {
    if (typeof path !== "string" || !path) return;
    if (!checked) selected.delete(path);
    else if (selected.size < 1000) selected.add(path);
    else showError("Select up to 1,000 files at a time.");
  }
  document.addEventListener("change", event => {
    const box = event.target;
    if (box.matches(".file-select")) select(pathOf(box), box.checked);
    else if (box.matches(".select-all")) {
      for (const file of visibleBoxes()) select(pathOf(file), box.checked);
    } else return;
    refreshSelection();
  });
  document.addEventListener("nass3cp:files-changed", refreshSelection);
  clear.addEventListener("click", () => { selected.clear(); refreshSelection(); showError(""); });

  async function request(url, body) {
    const response = await fetch(url, {
      method: body === undefined ? "GET" : "POST", credentials: "same-origin", cache: "no-store",
      headers: body === undefined ? {} : {"Content-Type": "application/json", "X-Nass3cp-Request": "download"},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let data;
    try { data = await response.json(); } catch (_) { throw new Error("Unable to reach the local browser service."); }
    if (!response.ok) throw new Error(data.error || "Download request failed.");
    if (!Array.isArray(data.items)) throw new Error("Invalid download response.");
    return data;
  }
  function bytes(value) {
    if (value === null || value === undefined) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++; }
    return (unit ? value.toFixed(1) : value) + " " + units[unit];
  }
  function element(tag, className, parent) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    parent.appendChild(node);
    return node;
  }
  function createRow(item) {
    const row = element("tr", "", rows);
    const file = element("td", "name", row);
    const name = element("bdi", "", file);
    const path = element("div", "download-path", file);
    const status = element("td", "download-status", row);
    const phase = element("span", "", status);
    const problem = element("div", "download-problem", status);
    const meter = element("td", "download-meter", row);
    const bar = element("progress", "", meter);
    bar.max = 100;
    bar.setAttribute("aria-label", "Download progress for " + item.name);
    const detail = element("span", "download-bytes", meter);
    const actions = element("td", "download-actions", row);
    const save = element("a", "button", actions);
    save.textContent = "Save file";
    save.href = "/api/downloads/" + item.id + "/file";
    save.download = item.name;
    save.addEventListener("click", () => { requested.add(item.id); persist(requestedKey, requested); });
    const cancel = element("button", "secondary", actions);
    cancel.type = "button";
    cancel.textContent = "Cancel";
    cancel.setAttribute("aria-label", "Cancel download of " + item.name);
    cancel.addEventListener("click", async () => {
      cancel.disabled = true;
      try { await mutate("/api/downloads/" + item.id + "/cancel", {}); }
      catch (problem) { showError(problem.message); cancel.disabled = false; }
    });
    const retry = element("button", "secondary", actions);
    retry.type = "button";
    retry.textContent = "Resume again";
    retry.setAttribute("aria-label", "Resume download of " + item.name);
    retry.addEventListener("click", async () => {
      retry.disabled = true;
      // Resume this same entry instead of queueing a new download task.
      try { await mutate("/api/downloads/" + item.id + "/resume", {}); }
      catch (problem) { showError(problem.message); }
      finally { retry.disabled = false; }
    });
    const details = element("button", "secondary", actions);
    details.type = "button";
    details.textContent = "Details";
    details.hidden = true;
    details.setAttribute("aria-label", "Show nathole link details for " + item.name);
    details.addEventListener("click", () => {
      if (expanded.has(item.id)) expanded.delete(item.id);
      else expanded.add(item.id);
      updateLink(view, view.item);
    });
    const view = {row, name, path, phase, problem, bar, detail, save, cancel, retry, details, item,
      linkRow: null, linkCell: null, linkList: null, linkCopy: null, linkSignature: null, linkFields: null};
    return view;
  }
  function linkText(value) {
    return typeof value === "string" ? value : (typeof value === "number" ? String(value) : "");
  }
  function linkFields(link, item) {
    const states = {idle: "Not started", starting: "Starting", waiting: "Waiting for the peer (hole punching)",
      ready: "Ready", stopped: "Stopped"};
    const fields = [["State", states[link.state] || linkText(link.state) || "Unknown"]];
    const add = (label, value) => { if (value) fields.push([label, value]); };
    addFilePerformance(add, item, false);
    addFileTimings(add, item.timings);
    if (item.performance) add("Live tunnel", item.link ? "Shared · latest interval and counters since connection" : "Unavailable");
    add("Coordinator", linkText(link.coordinator));
    add("Room", linkText(link.room));
    add("NAS identity", linkText(link.nas_id));
    add("Local endpoint", linkText(link.endpoint));
    add("Peer address", linkText(link.remote));
    if (typeof link.mean_rtt_ms === "number") add("Mean RTT", link.mean_rtt_ms.toFixed(1) + " ms");
    if (typeof link.round_trips === "number") add("Verified round trips", String(link.round_trips));
    if (link.direct === true) add("Last result", "Direct path");
    else if (link.direct === false) add("Last result", "No direct path");
    if (typeof link.nat_type === "string") add("NAT type", link.nat_type);
    if (typeof link.nat_mapping === "string") add("NAT mapping", link.nat_mapping);
    if (typeof link.nat_filtering === "string") add("NAT filtering", link.nat_filtering);
    if (typeof link.round === "number") add("Hole-punching round", String(link.round));
    if (typeof link.strategy === "string") {
      add("Strategy", link.strategy + (typeof link.label === "string" ? " (" + link.label + ")" : ""));
    }
    if (Array.isArray(link.samples)) {
      const samples = link.samples.filter(value => typeof value === "string");
      if (samples.length) add("Public mappings", samples.join(", "));
    }
    add("Advertised", linkText(link.advertised));
    if (typeof link.retries === "number" && link.retries > 0) add("Retries", String(link.retries));
    if (typeof link.mutual_tls === "boolean") add("Mutual TLS", link.mutual_tls ? "yes" : "no");
    if (typeof link.tunnel_sent === "number" && typeof link.tunnel_received === "number") {
      add("Last tunnel bytes", bytes(link.tunnel_sent) + " sent · " + bytes(link.tunnel_received) + " received");
    }
    if (typeof link.retransmissions === "number") add("Last tunnel retransmissions", String(link.retransmissions));
    const rate = value => (typeof value === "number" ? bytes(value) + "/s" : "");
    const percent = value => (typeof value === "number" ? (value * 100).toFixed(2) + "%" : "");
    const transport = link.transport;
    if (transport && typeof transport === "object") {
      if (typeof transport.cwnd === "number") add("Congestion window", transport.cwnd.toFixed(1) + " packets");
      if (typeof transport.inflight === "number") {
        add("In flight", transport.inflight + " packets" +
          (typeof transport.window === "number" ? " of " + transport.window : ""));
      }
      if (typeof transport.inflight_bytes === "number") add("In-flight bytes", bytes(transport.inflight_bytes));
      if (typeof transport.chunk === "number") add("Packet size", transport.chunk + " B");
      if (typeof transport.window === "number" && typeof transport.chunk === "number") {
        add("Max in flight", transport.window + " packets · " + bytes(transport.window * transport.chunk));
      }
      if (typeof transport.queue === "number") add("Queue capacity", transport.queue + " packets");
      if (typeof transport.peer_chunk === "number" || typeof transport.peer_window === "number") {
        add("Peer limits", (typeof transport.peer_chunk === "number" ? transport.peer_chunk + " B packets" : "") +
          (typeof transport.peer_window === "number" ? " · window " + transport.peer_window : "") +
          (typeof transport.peer_credit === "number" ? " · credit " + bytes(transport.peer_credit) : ""));
      }
      if (typeof transport.rx_chunk === "number" || typeof transport.rx_window === "number") {
        add("Accepts up to", (typeof transport.rx_chunk === "number" ? transport.rx_chunk + " B packets" : "") +
          (typeof transport.rx_window === "number" ? " · window " + transport.rx_window : "") +
          (typeof transport.rx_credit === "number" ? " · credit " + bytes(transport.rx_credit) : ""));
      }
      if (typeof transport.sack_span === "number") add("Selective-ack span", transport.sack_span + " packets");
      if (typeof transport.rate === "number") {
        add("Pacing cap", transport.rate > 0 ? bytes(transport.rate) + "/s" : "none");
      }
      if (typeof transport.credit === "number") add("Stream credit", bytes(transport.credit));
      else if (typeof transport.credit_limit === "number") add("Stream credit", bytes(transport.credit_limit));
      if (typeof transport.keepalive === "number") add("Keepalive", transport.keepalive + " s");
      if (typeof transport.srtt_ms === "number") add("Smoothed RTT", transport.srtt_ms.toFixed(1) + " ms");
      if (typeof transport.rto_ms === "number") add("Retransmit timeout", transport.rto_ms.toFixed(0) + " ms");
      if (typeof transport.retransmissions === "number") add("Retransmissions", String(transport.retransmissions));
      add("Recent retry ratio", percent(transport.loss));
      addTransportExtras(add, "Client", transport);
      add("Client HMAC failures", formatHmacFailures(transport));
      addTunnelDiagnostics(add, "Client", transport);
      if (typeof transport.sent_bps === "number" || typeof transport.received_bps === "number") {
        add("Throughput", rate(transport.sent_bps) + " sent · " + rate(transport.received_bps) + " received");
      }
      if (typeof transport.tx_queue === "number" && typeof transport.rx_queue === "number") {
        add("Queues", transport.tx_queue + " out · " + transport.rx_queue + " in");
      }
    }
    addNasLinkStatus(add, link);
    const nas = link.nas;
    if (nas && typeof nas === "object") {
      const host = nas.host && typeof nas.host === "object" ? nas.host : {};
      if (typeof host.cpu_percent === "number") add("NAS CPU", host.cpu_percent.toFixed(1) + "%");
      if (Array.isArray(host.load)) add("NAS load", host.load.join(" / "));
      if (typeof host.mem_percent === "number") add("NAS memory", host.mem_percent.toFixed(1) + "%");
      const workers = host.worker_cpu_percent;
      if (workers && typeof workers === "object" && !Number.isFinite(nas.transport?.worker_cpu_percent)) {
        const values = Object.keys(workers).map(key => workers[key]).filter(value => typeof value === "number");
        if (values.length) add("NAS tunnel CPU", values.map(value => value.toFixed(1) + "%").join(", "));
      }
      const remote = nas.transport;
      if (remote && typeof remote === "object") {
        if (typeof remote.cwnd === "number") add("NAS congestion window", remote.cwnd.toFixed(1) + " packets");
        if (typeof remote.inflight === "number") add("NAS in flight", remote.inflight + " packets");
        if (typeof remote.srtt_ms === "number") add("NAS smoothed RTT", remote.srtt_ms.toFixed(1) + " ms");
        if (typeof remote.retransmissions === "number") add("NAS retransmissions", String(remote.retransmissions));
        add("NAS recent retry ratio", percent(remote.loss));
        addTransportExtras(add, "NAS", remote);
        add("NAS HMAC failures", formatHmacFailures(remote));
        addTunnelDiagnostics(add, "NAS", remote);
        if (typeof remote.tx_queue === "number" && typeof remote.rx_queue === "number") {
          add("NAS queues", remote.tx_queue + " out · " + remote.rx_queue + " in");
        }
        if (typeof remote.chunk === "number" || typeof remote.window === "number") {
          const parts = [];
          if (typeof remote.chunk === "number") parts.push(remote.chunk + " B packets");
          if (typeof remote.window === "number") parts.push("window " + remote.window);
          if (typeof remote.sack_span === "number") parts.push("SACK " + remote.sack_span);
          if (typeof remote.queue === "number") parts.push("queue " + remote.queue);
          if (typeof remote.rate === "number") {
            parts.push("pacing " + (remote.rate > 0 ? bytes(remote.rate) + "/s" : "none"));
          }
          if (typeof remote.credit === "number") parts.push("credit " + bytes(remote.credit));
          else if (typeof remote.credit_limit === "number") parts.push("credit " + bytes(remote.credit_limit));
          add("NAS transport config", parts.join(" · "));
        }
        if (typeof remote.sent_bps === "number" || typeof remote.received_bps === "number") {
          add("NAS throughput", rate(remote.sent_bps) + " sent · " + rate(remote.received_bps) + " received");
        }
      }
    }
    return fields;
  }
  function linkPlainText(fields) {
    return fields.map(([label, value]) => label + ": " + value).join("\n");
  }
  async function copyLink(view) {
    const text = linkPlainText(view.linkFields || []);
    let copied = false;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        copied = true;
      }
    } catch (_) { copied = false; }
    if (!copied) {
      // Select the panel text so the browser's own copy command still works.
      const range = document.createRange();
      range.selectNodeContents(view.linkList);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      try { copied = document.execCommand("copy"); } catch (_) { copied = false; }
    }
    view.linkCopy.textContent = copied ? "Copied" : "Press Ctrl+C";
    setTimeout(() => { view.linkCopy.textContent = "Copy"; }, 1500);
  }
  function updateLink(view, item) {
    const link = item && item.transport === "nathole" && item.link && typeof item.link === "object" ? item.link : null;
    view.details.hidden = !link && !item.performance;
    if (view.details.hidden) {
      expanded.delete(item.id);
      if (view.linkRow) view.linkRow.hidden = true;
      return;
    }
    const open = expanded.has(item.id);
    view.details.textContent = open ? "Hide details" : "Details";
    view.details.setAttribute("aria-expanded", open ? "true" : "false");
    if (!open) {
      if (view.linkRow) view.linkRow.hidden = true;
      return;
    }
    if (!view.linkRow) {
      view.linkRow = document.createElement("tr");
      view.linkRow.className = "download-link";
      view.linkRow.id = "download-link-" + item.id;
      view.linkCell = element("td", "", view.linkRow);
      view.linkCell.colSpan = 4;
      const toolbar = element("div", "link-toolbar", view.linkCell);
      view.linkCopy = element("button", "secondary", toolbar);
      view.linkCopy.type = "button";
      view.linkCopy.textContent = "Copy";
      view.linkCopy.setAttribute("aria-label", "Copy nathole link details");
      view.linkCopy.addEventListener("click", () => { copyLink(view); });
      view.linkList = element("dl", "link-details", view.linkCell);
      view.details.setAttribute("aria-controls", view.linkRow.id);
    }
    if (view.row.nextSibling !== view.linkRow) view.row.after(view.linkRow);
    view.linkRow.hidden = false;
    // Rebuild only when a value changed, so a text selection survives polling.
    const fields = linkFields(link || {}, item);
    const signature = JSON.stringify(fields);
    if (view.linkSignature === signature) return;
    view.linkSignature = signature;
    view.linkFields = fields;
    view.linkList.textContent = "";
    for (const [label, value] of fields) {
      element("dt", "", view.linkList).textContent = label;
      element("dd", "", view.linkList).textContent = value;
    }
  }
  function render(data) {
    panel.hidden = !data.items.length;
    const live = data.items.filter(item => !terminal.has(item.status));
    const queued = live.filter(item => item.status === "queued").length;
    panel.dataset.pending = live.length;
    panel.dataset.attention = data.items.some(item => item.status === "failed" || item.status === "expired");
    document.dispatchEvent(new Event("nass3cp:transfers-changed"));
    const direct = data.items.some(item => item.transport === "nathole");
    const s3 = data.items.some(item => item.transport !== "nathole");
    summary.textContent = live.length + " pending · " + queued + " queued · " +
      (direct ? "nathole: one file at a time" + (s3 ? " · S3 concurrency: " + data.concurrency : "") :
        "File concurrency: " + data.concurrency);
    const ids = new Set(data.items.map(item => item.id));
    for (const [id, view] of rowViews) {
      if (!ids.has(id)) {
        view.row.remove();
        if (view.linkRow) view.linkRow.remove();
        rowViews.delete(id);
        expanded.delete(id);
      }
    }
    requested = new Set([...requested].filter(id => ids.has(id)));
    automatic = new Set([...automatic].filter(id => ids.has(id)));
    for (const item of data.items) {
      if (!/^[0-9a-f]{32}$/.test(item.id)) continue;
      let view = rowViews.get(item.id);
      if (!view) { view = createRow(item); rowViews.set(item.id, view); }
      view.name.textContent = item.name;
      view.path.textContent = item.path;
      view.phase.textContent = item.phase + (item.transport === "nathole" ? " · nathole" : "");
      view.problem.textContent = item.error || "";
      view.problem.hidden = !item.error;
      const delivered = item.status === "sending" || item.status === "complete";
      const amount = delivered ? item.sent : item.received;
      const measured = item.size !== null && item.status !== "queued" && item.status !== "preparing";
      const percent = item.size ? Math.min(100, Math.floor(amount / item.size * 100)) :
        (["ready", "sending", "complete"].includes(item.status) ? 100 : 0);
      if (measured || terminal.has(item.status)) view.bar.value = percent;
      else view.bar.removeAttribute("value");
      view.detail.textContent = measured ? percent + "% · " + bytes(amount) + " / " + bytes(item.size) : bytes(item.size);
      if (item.status === "downloading" && item.bytes_per_second > 0) view.detail.textContent += " · " + bytes(item.bytes_per_second) + "/s";
      view.save.hidden = item.status !== "ready";
      view.cancel.hidden = terminal.has(item.status);
      view.cancel.disabled = item.status === "cancelling";
      view.retry.hidden = !["failed", "cancelled", "expired"].includes(item.status);
      // The native browser handles saving and its own partial file. Never buffer
      // large downloads in a JavaScript Blob. A blocked automatic save can be retried manually.
      if (item.status === "ready" && !item.error && automatic.has(item.id) && !requested.has(item.id)) {
        requested.add(item.id);
        persist(requestedKey, requested);
        view.save.click();
      }
      if (item.transport === "nathole" && data.link) item.link = data.link;
      view.item = item;
      updateLink(view, item);
    }
    persist(requestedKey, requested);
    persist(automaticKey, automatic);
  }
  async function poll(version) {
    try {
      const data = await request("/api/downloads?link=shared");
      if (version !== generation) return;
      render(data);
      if (pollError && error.textContent === pollError) showError("");
      pollError = "";
    } catch (problem) {
      if (version === generation) {
        pollError = problem.message + " Retrying progress…";
        showError(pollError, false);
      }
    } finally {
      if (version === generation) timer = setTimeout(() => poll(version), document.hidden ? 3000 : 1000);
    }
  }
  async function mutate(url, body) {
    clearTimeout(timer);
    const version = ++generation;
    try {
      const data = await request(url, body);
      // Only the tab that queued a file automatically saves it. Other tabs can
      // still show progress or save manually without racing duplicate downloads.
      for (const id of data.enqueued_ids || []) if (/^[0-9a-f]{32}$/.test(id)) automatic.add(id);
      persist(automaticKey, automatic);
      if (version === generation) { showError(""); render(data); }
      return data;
    } finally {
      if (version === generation) timer = setTimeout(() => poll(version), 300);
    }
  }
  start.addEventListener("click", async () => {
    if (!selected.size || submitting) return;
    submitting = true;
    const paths = [...selected];
    refreshSelection();
    try {
      const transport = document.getElementById("download-transport");
      await mutate("/api/downloads", {paths, transport: transport ? transport.value : "s3"});
      for (const path of paths) selected.delete(path);
      document.dispatchEvent(new Event("nass3cp:show-transfers"));
      panel.scrollIntoView({block: "nearest", behavior: "smooth"});
    } catch (problem) { showError(problem.message); }
    finally { submitting = false; refreshSelection(); }
  });

  selected = restore(selectionKey, value => typeof value === "string" && value.length > 0 && value.length <= 8192);
  requested = restore(requestedKey, value => typeof value === "string" && /^[0-9a-f]{32}$/.test(value));
  automatic = restore(automaticKey, value => typeof value === "string" && /^[0-9a-f]{32}$/.test(value));
  refreshSelection();
  poll(generation);
})();
