(function () {
  const ui = () => window.clynotion;
  const $ = (id) => document.getElementById(id);
  let pollTimer = 0;
  let seenAlerts = {};
  let audioCtx = null;

  function beep() {
    try {
      audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.frequency.value = 880;
      gain.gain.value = 0.05;
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start();
      osc.stop(audioCtx.currentTime + 0.2);
    } catch (error) { /* sound is optional */ }
  }

  function notify(text) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    try { new Notification("Clynotion", {body: text}); } catch (error) { /* ignore */ }
  }

  function showAlerts(alerts) {
    const box = $("lobby-alert");
    const list = $("lobby-alert-list");
    if (!box || !list) return;
    list.innerHTML = "";
    alerts.forEach(function (alert) {
      const key = (alert.alert_id || alert.id) + ":" + (alert.missed_count || 0);
      if (!seenAlerts[key]) {
        seenAlerts[key] = true;
        beep();
        notify(alert.badge ? alert.text + ". " + alert.badge : alert.text);
      }
      const row = document.createElement("div");
      row.className = "lobby-alert-row";
      const text = document.createElement("p");
      text.textContent = alert.text;
      row.appendChild(text);
      if (alert.badge) {
        const badge = document.createElement("p");
        badge.className = "lobby-alert-badge";
        badge.textContent = alert.badge;
        row.appendChild(badge);
      }
      if (alert.kind === "front_desk") {
        const got = document.createElement("button");
        got.type = "button";
        got.textContent = "Got it";
        got.addEventListener("click", function () { ack(alert.id); });
        const helped = document.createElement("button");
        helped.type = "button";
        helped.className = "ghost";
        helped.textContent = "Helped at front desk";
        helped.addEventListener("click", function () { ack(alert.id); });
        row.appendChild(got);
        row.appendChild(helped);
      } else {
        const start = document.createElement("button");
        start.type = "button";
        start.className = "primary";
        start.textContent = "Start session";
        start.addEventListener("click", function () { act(alert.id, "/start"); });
        const later = document.createElement("button");
        later.type = "button";
        later.className = "ghost";
        later.textContent = "Start later";
        later.addEventListener("click", function () { act(alert.id, "/later"); });
        row.appendChild(start);
        row.appendChild(later);
      }
      list.appendChild(row);
    });
    box.classList.remove("hidden");
    box.setAttribute("aria-hidden", "false");
  }

  function hideAlert() {
    const box = $("lobby-alert");
    const list = $("lobby-alert-list");
    if (list) list.innerHTML = "";
    if (!box) return;
    box.classList.add("hidden");
    box.setAttribute("aria-hidden", "true");
  }

  async function poll() {
    if (!ui()) return;
    try {
      const data = await ui().api("/lobby/poll");
      const alerts = (data && data.alerts) || [];
      if (alerts.length) showAlerts(alerts);
      else hideAlert();
    } catch (error) {
      if (error.status === 401) window.clearInterval(pollTimer);
    }
  }

  function onAuth(signedIn) {
    window.clearInterval(pollTimer);
    const button = $("btn-top-lobby");
    if (button) button.classList.toggle("hidden", !signedIn);
    if (!signedIn) {
      hideAlert();
      return;
    }
    if ("Notification" in window && Notification.permission === "default") {
      Notification.requestPermission().catch(function () {});
    }
    poll();
    pollTimer = window.setInterval(poll, 15000);
  }

  async function act(id, path) {
    if (!id) return;
    await ui().api("/lobby/sessions/" + id + path, {method: "POST"});
    poll();
    if (path === "/later") window.location.hash = "#lobby";
  }

  async function ack(id) {
    if (!id) return;
    await ui().api("/lobby/sessions/" + id + "/ack", {method: "POST"});
    poll();
  }

  function renderSettings() {
    const root = $("settings-lobby");
    if (!root || !ui()) return;
    root.innerHTML = "";
    const hash = window.location.hash || "";
    if (hash === "#settings-lobby" || hash.indexOf("section=lobby") >= 0) {
      window.setTimeout(function () { root.scrollIntoView({block: "start"}); }, 0);
    }
    const title = document.createElement("h3");
    title.textContent = "Lobby check-in";
    title.style.cursor = "pointer";
    title.title = "Link to this section";
    title.addEventListener("click", function () {
      if ((window.location.hash || "") !== "#settings-lobby") window.location.hash = "#settings-lobby";
    });
    root.appendChild(title);
    const help = document.createElement("p");
    help.className = "meta";
    help.textContent = "Export the client list from SimplePractice as a CSV. Use columns for client ID, first name, last name, date of birth, assigned clinician, and an optional MA column. Names are not stored.";
    root.appendChild(help);
    const file = document.createElement("input");
    file.type = "file";
    file.accept = ".csv,text/csv";
    const upload = document.createElement("button");
    upload.type = "button";
    upload.className = "primary";
    upload.textContent = "Upload client list";
    const status = document.createElement("p");
    status.className = "status";
    upload.addEventListener("click", async function () {
      if (!file.files || !file.files[0]) return;
      const body = new FormData();
      body.append("file", file.files[0]);
      status.textContent = "Reading…";
      try {
        const res = await fetch("/lobby/roster", {method: "POST", body: body, credentials: "include"});
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || "Upload did not finish.");
        status.textContent = "Imported " + data.imported + ", updated " + data.updated + ", unmatched clinicians " + data.unmatched_clinicians + ".";
        renderMap(data.labels || []);
        renderClients();
      } catch (error) {
        status.textContent = error.message;
      }
    });
    root.appendChild(file);
    root.appendChild(upload);
    root.appendChild(status);
    const mapHost = document.createElement("div");
    root.appendChild(mapHost);
    const listHost = document.createElement("div");
    root.appendChild(listHost);
    function renderMap(labels) {
      mapHost.innerHTML = "";
      if (!labels.length) return;
      const note = document.createElement("p");
      note.textContent = "Match each clinician name from the file to a staff member.";
      mapHost.appendChild(note);
    }
    async function renderClients() {
      listHost.innerHTML = "";
      const data = await ui().api("/lobby/roster");
      (data.labels || []).forEach(function () {});
      const unmatched = (data.clients || []).filter(function (row) { return row.clinician_label; });
      if (unmatched.length) {
        const labels = {};
        unmatched.forEach(function (row) { labels[row.clinician_label] = (labels[row.clinician_label] || 0) + 1; });
        Object.keys(labels).forEach(function (label) {
          const row = document.createElement("p");
          const select = document.createElement("select");
          const blank = document.createElement("option");
          blank.value = "";
          blank.textContent = "Choose a staff member";
          select.appendChild(blank);
          (data.clinicians || []).forEach(function (person) {
            const opt = document.createElement("option");
            opt.value = person.id;
            opt.textContent = person.name;
            select.appendChild(opt);
          });
          const save = document.createElement("button");
          save.type = "button";
          save.textContent = "Save match";
          save.addEventListener("click", async function () {
            const body = {labels: {}};
            body.labels[label] = select.value;
            await ui().api("/lobby/roster/map", {method: "POST", json: body});
            renderClients();
          });
          row.appendChild(document.createTextNode(label + " (" + labels[label] + ") "));
          row.appendChild(select);
          row.appendChild(save);
          listHost.appendChild(row);
        });
      }
      (data.clients || []).forEach(function (row) {
        const line = document.createElement("p");
        line.className = "meta";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = !!row.ma;
        box.addEventListener("change", async function () {
          await ui().api("/lobby/clients/" + encodeURIComponent(row.client_id) + "/ma", {method: "POST", json: {ma: box.checked}});
        });
        line.appendChild(box);
        line.appendChild(document.createTextNode(" MA " + row.client_id + (row.clinician_id ? "" : " (no clinician)")));
        listHost.appendChild(line);
      });
    }
    const deviceName = document.createElement("input");
    deviceName.placeholder = "Device name";
    const pair = document.createElement("button");
    pair.type = "button";
    pair.textContent = "Create pairing code";
    const code = document.createElement("p");
    code.className = "meta";
    pair.addEventListener("click", async function () {
      const data = await ui().api("/lobby/devices/code", {method: "POST", json: {name: deviceName.value || "Lobby iPad"}});
      code.textContent = "Pairing code: " + data.code + ". Open /kiosk on the iPad and enter it.";
      renderDevices();
    });
    root.appendChild(deviceName);
    root.appendChild(pair);
    root.appendChild(code);
    const devices = document.createElement("div");
    root.appendChild(devices);
    async function renderDevices() {
      devices.innerHTML = "";
      const data = await ui().api("/lobby/devices");
      (data.devices || []).forEach(function (device) {
        const line = document.createElement("p");
        line.className = "meta";
        line.textContent = device.name + (device.revoked ? " (revoked)" : "") + (device.last_seen ? " last seen " + device.last_seen : "");
        if (!device.revoked) {
          const revoke = document.createElement("button");
          revoke.type = "button";
          revoke.textContent = "Revoke";
          revoke.addEventListener("click", async function () {
            await ui().api("/lobby/devices/" + device.id + "/revoke", {method: "POST"});
            renderDevices();
          });
          line.appendChild(revoke);
        }
        devices.appendChild(line);
      });
    }
    renderClients().catch(function () {});
    renderDevices().catch(function () {});
  }

  function correctionForm(row, refresh) {
    const wrap = document.createElement("span");
    const field = document.createElement("select");
    [["start", "Start"], ["end", "End"]].forEach(function (pair) {
      const opt = document.createElement("option");
      opt.value = pair[0];
      opt.textContent = pair[1];
      field.appendChild(opt);
    });
    const value = document.createElement("input");
    value.type = "datetime-local";
    const reason = document.createElement("input");
    reason.placeholder = "Reason";
    const save = document.createElement("button");
    save.type = "button";
    save.textContent = "Save correction";
    save.addEventListener("click", async function () {
      if (!value.value || !reason.value.trim()) return;
      await ui().api("/lobby/sessions/" + row.id + "/correct", {
        method: "POST",
        json: {field: field.value, value: new Date(value.value).toISOString(), reason: reason.value.trim()},
      });
      const status = $("lobby-status") || $("lobby-audit-status");
      if (status) status.textContent = "Saved. The original time is still on the record.";
      refresh();
    });
    wrap.appendChild(field);
    wrap.appendChild(value);
    wrap.appendChild(reason);
    wrap.appendChild(save);
    return wrap;
  }

  function clockOnly(display) {
    const match = String(display || "").match(/(\d{1,2}:\d{2} [AP]M)/);
    return match ? match[1] : String(display || "");
  }

  function timePhrase(label, current, original) {
    if (!current) return "";
    if (original && original !== current) {
      return label + " " + current + " Corrected (was " + clockOnly(original) + ")";
    }
    return label + " " + current;
  }

  function staffLabel(row) {
    const name = row.clinician_name || "";
    if (name && name.indexOf("gw:") !== 0) return name;
    return row.clinician_email || "";
  }

  function sessionLine(row) {
    const block = document.createElement("p");
    const bits = [row.client_id || "Unmatched", staffLabel(row), row.status, row.ma ? "MA" : ""].filter(Boolean);
    let text = bits.join(" · ") + " checked in " + (row.checked_in_display || "");
    const start = timePhrase("start", row.started_display, row.original_start_display);
    const end = timePhrase("end", row.ended_display, row.original_end_display);
    if (start) text += " · " + start;
    if (end) text += " · " + end;
    if (row.ended_at) {
      const seconds = Number(row.duration_seconds) || 0;
      text += " · " + Math.floor(seconds / 60) + "m " + (seconds % 60) + "s";
    }
    if (row.status === "acknowledged") text += " · acknowledged " + (row.acknowledged_display || "") + (row.acknowledged_by ? " by " + row.acknowledged_by : "");
    block.textContent = text;
    if (!row.unmatched && (row.status === "checked_in" || row.status === "needs_review")) {
      const start = document.createElement("button");
      start.type = "button";
      start.textContent = "Start";
      start.addEventListener("click", async function () {
        await ui().api("/lobby/sessions/" + row.id + "/start", {method: "POST"});
        openMine();
      });
      block.appendChild(start);
    }
    block.appendChild(correctionForm(row, openMine));
    if (!row.unmatched && (row.status === "in_progress" || (row.status === "needs_review" && row.started_at))) {
      const end = document.createElement("button");
      end.type = "button";
      end.textContent = "End session";
      end.addEventListener("click", async function () {
        await ui().api("/lobby/sessions/" + row.id + "/end", {method: "POST"});
        openMine();
      });
      block.appendChild(end);
      if (row.started_at) {
        const timer = document.createElement("span");
        const tick = function () {
          const startMs = Date.parse(row.started_at);
          const seconds = Math.max(0, Math.floor((Date.now() - startMs) / 1000));
          const min = Math.floor(seconds / 60);
          timer.textContent = " " + min + "m " + (seconds % 60) + "s";
        };
        tick();
        window.setInterval(tick, 1000);
        block.appendChild(timer);
      }
    }
    return block;
  }

  async function openMine() {
    if ((window.location.hash || "") !== "#lobby") {
      window.location.hash = "#lobby";
      return;
    }
    ui().show("lobby-panel");
    const root = $("lobby-root");
    root.innerHTML = "";
    const data = await ui().api("/lobby/sessions?scope=mine");
    (data.sessions || []).forEach(function (row) { root.appendChild(sessionLine(row)); });
    const audit = document.createElement("button");
    audit.type = "button";
    audit.className = "ghost";
    audit.textContent = "Session audit";
    audit.addEventListener("click", function () { window.location.hash = "#lobby-audit"; });
    root.appendChild(audit);
  }

  async function openAudit() {
    if ((window.location.hash || "") !== "#lobby-audit") {
      window.location.hash = "#lobby-audit";
      return;
    }
    ui().show("lobby-audit-panel");
    const root = $("lobby-audit-root");
    root.innerHTML = "";
    const client = document.createElement("input");
    client.placeholder = "Client ID";
    const clinician = document.createElement("input");
    clinician.placeholder = "Clinician";
    const day = document.createElement("input");
    day.type = "date";
    const start = document.createElement("input");
    start.type = "date";
    const end = document.createElement("input");
    end.type = "date";
    const ma = document.createElement("input");
    ma.type = "checkbox";
    const status = document.createElement("select");
    ["", "alerting", "checked_in", "in_progress", "ended", "needs_review"].forEach(function (value) {
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = value || "Any status";
      status.appendChild(opt);
    });
    const go = document.createElement("button");
    go.type = "button";
    go.textContent = "Filter";
    const csv = document.createElement("a");
    csv.textContent = "Download CSV";
    const print = document.createElement("button");
    print.type = "button";
    print.textContent = "Print";
    const integrity = document.createElement("p");
    integrity.className = "meta";
    const table = document.createElement("div");
    function query() {
      const params = new URLSearchParams();
      if (client.value) params.set("client_id", client.value.trim());
      if (clinician.value) params.set("clinician", clinician.value.trim());
      if (day.value) params.set("date", day.value);
      if (start.value) params.set("start", start.value);
      if (end.value) params.set("end", end.value);
      if (ma.checked) params.set("ma", "1");
      if (status.value) params.set("status", status.value);
      return params.toString();
    }
    async function load(checkIntegrity) {
      const extra = checkIntegrity ? (query() ? "&" : "") + "integrity=1" : "";
      const data = await ui().api("/lobby/audit?" + query() + extra);
      table.innerHTML = "";
      if (data.integrity) {
        integrity.textContent = data.integrity.ok
          ? "Audit chain intact (" + data.integrity.checked + " entries)."
          : "Audit chain needs review.";
      }
      (data.sessions || []).forEach(function (row) {
        const line = document.createElement("p");
        const bits = [row.client_id || "Unmatched", staffLabel(row), row.ma ? "MA" : "", row.status, row.checked_in_display];
        const start = timePhrase("start", row.started_display, row.original_start_display);
        const end = timePhrase("end", row.ended_display, row.original_end_display);
        if (start) bits.push(start);
        if (end) bits.push(end);
        (row.corrections || []).forEach(function (item) {
          bits.push(item.reason || "");
          bits.push(item.actor || "");
        });
        line.textContent = bits.filter(Boolean).join(" · ");
        line.appendChild(correctionForm(row, function () { load(false); }));
        table.appendChild(line);
      });
      csv.href = "/lobby/audit.csv?" + query();
    }
    go.addEventListener("click", function () { load().catch(function (error) { integrity.textContent = error.message; }); });
    print.addEventListener("click", function () {
      load(true).then(function () { window.print(); }).catch(function (error) { integrity.textContent = error.message; });
    });
    [client, clinician, day, start, end, ma, status, go, csv, print, integrity, table].forEach(function (node) { root.appendChild(node); });
    load().catch(function (error) { integrity.textContent = error.message; });
  }

  const mine = $("btn-top-lobby");
  if (mine) mine.addEventListener("click", function () { openMine(); });
  const home = $("btn-lobby-home");
  if (home) home.addEventListener("click", function () { window.location.hash = ""; });
  const auditHome = $("btn-lobby-audit-home");
  if (auditHome) auditHome.addEventListener("click", function () { window.location.hash = ""; });

  window.clyLobby = {onAuth: onAuth, renderSettings: renderSettings, openMine: openMine, openAudit: openAudit};
})();
