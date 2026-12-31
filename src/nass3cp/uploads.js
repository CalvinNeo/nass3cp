"use strict";

(() => {
  const form = document.getElementById("upload-form");
  if (!form) return;
  const chooser = document.getElementById("upload-files");
  const start = document.getElementById("upload-start");
  const selection = document.getElementById("upload-selection");
  const error = document.getElementById("upload-error");
  const panel = document.getElementById("uploads");
  const summary = document.getElementById("upload-summary");
  const rows = document.getElementById("upload-rows");
  const folder = form.dataset.path.replace(/^nas:/, "") || ".";
  const terminal = new Set(["complete", "failed", "cancelled", "interrupted"]);
  const rescan = document.getElementById("folder-refresh");
  const scanStatus = document.getElementById("rescan-status");
  const views = new Map();
  const expanded = new Set();
  const localFiles = new Map();
  const cancelling = new Set();
  let state = {items: [], busy: false};
  const sending = new Map();
  let submitting = false;
  let timer;
  let generation = 0;
  let pollError = "";
  let pending = null; // folder and transport for a file that must be chosen again

  function showError(message, reveal = true) {
    error.textContent = message;
    error.hidden = !message;
    document.dispatchEvent(new Event("nass3cp:transfers-changed"));
    if (message && reveal) document.dispatchEvent(new Event("nass3cp:show-transfers"));
  }
  function bytes(value) {
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let index = 0;
    while (value >= 1024 && index < units.length - 1) { value /= 1024; index++; }
    return (index ? value.toFixed(1) : value) + " " + units[index];
  }
  function updateSelection() {
    const files = [...chooser.files];
    start.disabled = chooser.disabled || submitting || !files.length;
    selection.textContent = files.length ? files.length + " local file(s) · " +
      bytes(files.reduce((sum, file) => sum + file.size, 0)) : "No local files selected";
  }
  async function request(url, body) {
    const response = await fetch(url, {
      method: body === undefined ? "GET" : "POST", credentials: "same-origin", cache: "no-store",
      headers: body === undefined ? {} : {"Content-Type": "application/json", "X-Nass3cp-Request": "upload"},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let data;
    try { data = await response.json(); }
    catch (_) { throw new Error("Unable to reach the local browser service."); }
    if (!response.ok) throw new Error(data.error || "Upload request failed.");
    if (!Array.isArray(data.items)) throw new Error("Invalid upload response.");
    return data;
  }
  function element(tag, className, parent) {
    const node = document.createElement(tag);
    node.className = className;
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
    bar.setAttribute("aria-label", "Upload progress for " + item.name);
    const detail = element("span", "download-bytes", meter);
    const actions = element("td", "download-actions", row);
    const cancel = element("button", "secondary", actions);
    cancel.type = "button";
    cancel.textContent = "Cancel";
    cancel.setAttribute("aria-label", "Cancel upload of " + item.name);
    cancel.addEventListener("click", async () => {
      cancel.disabled = true;
      cancelling.add(item.id);
      try {
        await request("/api/uploads/" + item.id + "/cancel", {});
        for (const entry of sending.values()) {
          if (entry.id === item.id) entry.xhr.abort();
        }
        localFiles.delete(item.id);
        refresh();
      } catch (problem) { showError(problem.message); cancel.disabled = false; }
      finally { cancelling.delete(item.id); }
    });
    const retry = element("button", "secondary", actions);
    retry.type = "button";
    retry.textContent = "Retry";
    retry.addEventListener("click", async () => {
      const file = localFiles.get(item.id);
      retry.disabled = true;
      try {
        // Resume this same queue entry instead of creating a new upload task.
        await request("/api/uploads/" + item.id + "/resume", {});
        cancelling.delete(item.id);
        if (file) {
          localFiles.set(item.id, file);
          showError("");
          refresh();
        } else {
          // Ask for the same file again and attach it to this same entry.
          pending = {id: item.id, name: item.name, size: item.size, transport: item.transport};
          const choice = document.getElementById("upload-transport");
          if (choice) choice.value = item.transport;
          document.getElementById("transfers-dialog").close();
          document.getElementById("upload-tools").open = true;
          chooser.click();
        }
      } catch (problem) { showError(problem.message); }
      finally { retry.disabled = false; }
    });
    const discard = element("button", "secondary", actions);
    discard.type = "button";
    discard.textContent = "Cancel";
    discard.hidden = true;
    discard.setAttribute("aria-label", "Cancel " + item.name + " and delete its stored upload on the NAS");
    discard.addEventListener("click", async () => {
      discard.disabled = true;
      try {
        await request("/api/uploads/" + item.id + "/discard", {});
        showError("");
        refresh();
      } catch (problem) { showError(problem.message); discard.disabled = false; }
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
    const view = {row, name, path, phase, problem, bar, detail, cancel, retry, discard, details, item,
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
    addFilePerformance(add, item, true);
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
      view.linkRow.id = "upload-link-" + item.id;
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
    state = data;
    panel.hidden = !data.items.length;
    const pending = data.items.filter(item => !terminal.has(item.status)).length;
    const completed = data.items.filter(item => item.status === "complete").length;
    panel.dataset.pending = pending;
    panel.dataset.attention = data.items.some(item => item.status === "failed" || item.status === "interrupted");
    document.dispatchEvent(new Event("nass3cp:transfers-changed"));
    summary.textContent = pending + " pending · " + completed + " uploaded · One file at a time per method";
    const ids = new Set(data.items.map(item => item.id));
    for (const [id, view] of views) {
      if (!ids.has(id)) {
        view.row.remove();
        if (view.linkRow) view.linkRow.remove();
        views.delete(id);
        localFiles.delete(id);
        expanded.delete(id);
      }
    }
    for (const item of data.items) {
      if (!/^[0-9a-f]{32}$/.test(item.id)) continue;
      let view = views.get(item.id);
      if (!view) { view = createRow(item); views.set(item.id, view); }
      view.name.textContent = item.name;
      view.path.textContent = item.path;
      view.phase.textContent = item.phase + (item.transport === "nathole" ? " · nathole" : "");
      view.problem.textContent = item.error || (item.status === "waiting" && !localFiles.has(item.id) ?
        "Choose this local file again to upload it." : "");
      view.problem.hidden = !view.problem.textContent;
      const local = item.status === "receiving";
      const amount = local ? item.received : item.sent;
      const percent = item.size ? Math.min(100, Math.floor(amount / item.size * 100)) :
        (item.status === "complete" ? 100 : 0);
      view.bar.value = percent;
      view.detail.textContent = percent + "% · " + bytes(amount) + " / " + bytes(item.size);
      if (local) view.detail.textContent += " · Local copy";
      if (item.status === "uploading" && item.bytes_per_second > 0) {
        view.detail.textContent += " · " + bytes(item.bytes_per_second) + "/s";
      }
      if (item.status === "verifying") view.bar.removeAttribute("value");
      view.cancel.hidden = terminal.has(item.status);
      view.cancel.disabled = item.status === "cancelling" || cancelling.has(item.id);
      view.retry.hidden = !["failed", "cancelled", "interrupted"].includes(item.status);
      view.retry.textContent = "Resume again";
      // A stored NAS partial can be thrown away instead of resumed.
      view.discard.hidden = !(item.transport === "nathole" && item.stored === true &&
        terminal.has(item.status) && item.status !== "complete");
      if (item.status === "complete") localFiles.delete(item.id);
      if (item.transport === "nathole" && data.link) item.link = data.link;
      view.item = item;
      updateLink(view, item);
    }
    pump();
  }
  async function queue(files, destination, selectedTransport) {
    const choice = document.getElementById("upload-transport");
    const transport = selectedTransport || (choice ? choice.value : "s3");
    const data = await request("/api/uploads", {path: destination, transport, files: files.map(file => ({
      name: file.name, size: file.size, mtime_ms: Math.max(0, file.lastModified),
    }))});
    if (!Array.isArray(data.enqueued_ids) || data.enqueued_ids.length !== files.length) {
      throw new Error("Invalid upload queue response.");
    }
    data.enqueued_ids.forEach((id, index) => localFiles.set(id, files[index]));
    showError("");
    refresh();
  }
  function sendFile(item, transport) {
    const xhr = new XMLHttpRequest();
    sending.set(transport, {id: item.id, xhr});
    xhr.open("PUT", "/api/uploads/" + item.id + "/file");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.setRequestHeader("X-Nass3cp-Request", "upload");
    // Sending a File streams it through the browser without reading it into JS memory.
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) return;
      if (xhr.status === 409) return; // Another tab may have claimed this transfer method's slot.
      let message = "Local file transfer failed. Select the file again to retry.";
      try { message = JSON.parse(xhr.responseText).error || message; } catch (_) { /* Plain HTTP error. */ }
      showError(message);
      localFiles.delete(item.id);
    };
    xhr.onerror = () => {
      if (!cancelling.has(item.id)) showError("Local file transfer was interrupted. Select the file again to retry.");
      localFiles.delete(item.id);
    };
    xhr.onloadend = () => {
      const current = sending.get(transport);
      if (current && current.xhr === xhr) sending.delete(transport);
      refresh();
    };
    xhr.send(localFiles.get(item.id));
  }
  function pump() {
    // Each transfer method owns one slot, so an S3 file never waits for a nathole file.
    const busy = state.busy_transports || {};
    const methods = new Set(state.items.map(item => item.transport));
    for (const transport of methods) {
      if (sending.has(transport) || busy[transport]) continue;
      const item = state.items.find(value => value.transport === transport && value.status === "waiting" &&
        localFiles.has(value.id) && !cancelling.has(value.id));
      if (item) sendFile(item, transport);
    }
  }
  async function poll(version) {
    try {
      const data = await request("/api/uploads?link=shared");
      if (version !== generation) return;
      if (pollError && error.textContent === pollError) showError("");
      pollError = "";
      render(data);
    } catch (problem) {
      if (version === generation) {
        pollError = problem.message + " Retrying progress…";
        showError(pollError, false);
      }
    } finally {
      if (version === generation) timer = setTimeout(() => poll(version), document.hidden ? 3000 : 1000);
    }
  }
  function refresh() {
    clearTimeout(timer);
    const version = ++generation;
    timer = setTimeout(() => poll(version), 100);
  }
  function showScan(message) {
    scanStatus.textContent = message;
    scanStatus.hidden = !message;
  }
  async function rescanFolder() {
    if (!rescan || rescan.disabled) return;
    rescan.disabled = true;
    rescan.setAttribute("aria-busy", "true");
    showScan("Scanning this folder for interrupted uploads…");
    document.dispatchEvent(new Event("nass3cp:show-transfers"));
    try {
      const data = await request("/api/uploads/rescan", {path: folder});
      showError("");
      render(data);
      const scan = data.scan || {};
      let message = scan.found ? "Found " + scan.found + " interrupted upload(s) in this folder: " +
        (scan.added || 0) + " added, " + (scan.listed || 0) + " already listed, " +
        (scan.skipped || 0) + " skipped." : "No interrupted uploads found in this folder.";
      if (scan.unreadable) {
        message += " " + scan.unreadable + " state file(s) could not be read" +
          (scan.problem ? ": " + scan.problem : ".");
      }
      if (scan.truncated) message += " Only the first part of this folder was scanned.";
      showScan(message);
    } catch (problem) {
      showScan("");
      showError(problem.message);
    } finally {
      rescan.disabled = false;
      rescan.removeAttribute("aria-busy");
      document.dispatchEvent(new Event("nass3cp:show-transfers"));
    }
  }
  if (rescan) rescan.addEventListener("click", rescanFolder);
  chooser.addEventListener("change", updateSelection);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submitting || !chooser.files.length) return;
    submitting = true;
    updateSelection();
    try {
      const target = pending || {folder, transport: undefined};
      pending = null;
      if (target.id) {
        // A resumed entry takes the same file again; it never becomes a new task.
        const chosen = [...chooser.files].find(value => value.name === target.name && value.size === target.size);
        if (!chosen) {
          showError("Choose the same file again: " + target.name);
          return;
        }
        localFiles.set(target.id, chosen);
        cancelling.delete(target.id);
        showError("");
        refresh();
      } else {
        await queue([...chooser.files], target.folder, target.transport);
      }
      chooser.value = "";
      document.getElementById("upload-tools").open = false;
      document.dispatchEvent(new Event("nass3cp:show-transfers"));
    } catch (problem) { showError(problem.message); }
    finally { submitting = false; updateSelection(); }
  });
  window.addEventListener("beforeunload", event => {
    if (sending.size || state.items.some(item => item.status === "waiting" && localFiles.has(item.id))) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  updateSelection();
  poll(generation);
})();
