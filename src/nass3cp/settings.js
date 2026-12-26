"use strict";

(() => {
  const dialog = document.getElementById("settings-dialog");
  const toggle = document.getElementById("settings-toggle");
  if (!dialog || !toggle) return;
  const form = document.getElementById("settings-form");
  const problem = document.getElementById("settings-error");
  const strategy = document.getElementById("settings-strategy");
  const probes = document.getElementById("settings-probes");
  const numbers = ["fanout", "pps", "rate_kib", "port_min", "port_max", "chunk", "window", "queue",
    "credit"];

  function show(message) {
    problem.textContent = message;
    problem.hidden = !message;
  }

  async function request(body) {
    const response = await fetch("/api/settings", {
      method: body === undefined ? "GET" : "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: body === undefined ? {} : {"Content-Type": "application/json", "X-Nass3cp-Request": "settings"},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let data = null;
    try { data = await response.json(); }
    catch (_) { throw new Error("Unable to reach the local browser service."); }
    if (!response.ok) throw new Error((data && data.error) || "Settings request failed.");
    return data;
  }

  function fill(data) {
    const values = (data && data.nathole) || {};
    const describe = (data && data.describe) || {strategies: [], numbers: {}};
    if (describe.strategies.length && strategy.options.length !== describe.strategies.length) {
      strategy.replaceChildren(...describe.strategies.map(name => {
        const option = document.createElement("option");
        option.value = name;
        option.textContent = name;
        return option;
      }));
    }
    if (values.strategy) strategy.value = values.strategy;
    for (const name of numbers) {
      const input = document.getElementById("settings-" + name);
      const range = describe.numbers[name] || {};
      if (range.min !== undefined) input.min = String(range.min);
      if (range.max !== undefined) input.max = String(range.max);
      if (values[name] !== undefined) input.value = String(values[name]);
    }
    probes.value = (values.probes || []).join(", ");
  }

  toggle.addEventListener("click", async () => {
    show("");
    try { fill(await request()); }
    catch (error) { show(error.message); }
    if (!dialog.open) dialog.showModal();
  });
  document.getElementById("settings-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", event => {
    const bounds = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientX < bounds.left || event.clientX > bounds.right ||
        event.clientY < bounds.top || event.clientY > bounds.bottom)) dialog.close();
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    show("");
    const body = {strategy: strategy.value, probes: probes.value};
    for (const name of numbers) {
      const raw = document.getElementById("settings-" + name).value.trim();
      const value = Number(raw);
      if (raw === "" || !Number.isInteger(value)) {
        show("Every numeric field needs a whole number.");
        return;
      }
      body[name] = value;
    }
    try {
      fill(await request(body));
      dialog.close();
    } catch (error) { show(error.message); }
  });
})();
