/* Billing home. No claims submission and no mail send. */
(function () {
  function $(id) {
    return document.getElementById(id);
  }

  function bridge() {
    return window.clynotion;
  }

  async function openBilling() {
    const ui = bridge();
    ui.show("billing-panel");
    window.history.replaceState({}, "", "/#billing");
    const status = $("billing-status");
    ui.setStatus(status, "Loading…");
    try {
      const data = await ui.api("/billing");
      const links = $("billing-links");
      links.innerHTML = "";
      (data.links || []).forEach((link) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "ghost";
        button.textContent = link.name;
        button.addEventListener("click", () => {
          const href = link.href || "";
          const hash = href.indexOf("#");
          if (hash !== -1) window.location.hash = href.slice(hash);
        });
        links.appendChild(button);
      });
      paintActions(data.action_items || []);
      const obligations = $("billing-obligations");
      obligations.innerHTML = "";
      (data.obligations || []).forEach((item) => {
        const row = document.createElement("div");
        row.className = "due-row";
        const label = document.createElement("span");
        label.textContent = item.title;
        const done = document.createElement("button");
        done.type = "button";
        done.className = "ghost";
        done.textContent = "Mark done";
        done.addEventListener("click", async () => {
          try {
            await ui.api("/billing/obligations/" + item.obligation_id + "/complete", { method: "POST" });
            ui.setStatus(status, "Saved", "ok");
            await openBilling();
          } catch (error) {
            ui.setStatus(status, error.message || "Not saved", "error");
          }
        });
        row.appendChild(label);
        row.appendChild(done);
        obligations.appendChild(row);
      });
      const changes = $("billing-employee-changes");
      if (changes) {
        changes.innerHTML = "";
        (data.employee_changes || []).forEach((item) => {
          const row = document.createElement("div");
          row.className = "due-row";
          const label = document.createElement("span");
          label.textContent = item.line || ((item.summary || "Updated the record") + " (" + (item.actor || "") + ")");
          const done = document.createElement("button");
          done.type = "button";
          done.className = "ghost";
          done.textContent = "Mark reviewed";
          done.addEventListener("click", async () => {
            try {
              await ui.api("/billing/employee-changes/" + item.id + "/review", { method: "POST" });
              ui.setStatus(status, "Saved", "ok");
              await openBilling();
            } catch (error) {
              ui.setStatus(status, error.message || "Not saved", "error");
            }
          });
          row.appendChild(label);
          row.appendChild(done);
          changes.appendChild(row);
        });
        if (!(data.employee_changes || []).length) changes.textContent = "No unreviewed employee changes.";
      }
      const pending = $("billing-employee-pending");
      if (pending) {
        pending.innerHTML = "";
        (data.employee_pending || []).forEach((item) => {
          const row = document.createElement("div");
          row.className = "due-row";
          const label = document.createElement("span");
          label.textContent = (item.field_label || item.field) + (item.proposed ? ": " + item.proposed : "");
          if (item.overdue) {
            const badge = document.createElement("span");
            badge.className = "badge";
            badge.textContent = "Overdue";
            row.appendChild(badge);
          }
          const note = document.createElement("input");
          note.type = "text";
          note.placeholder = "Note to return";
          const approve = document.createElement("button");
          approve.type = "button";
          approve.className = "primary";
          approve.textContent = "Approve";
          approve.addEventListener("click", async () => {
            try {
              await ui.api("/billing/employee-pending/" + item.id + "/approve", { method: "POST" });
              ui.setStatus(status, "Saved", "ok");
              await openBilling();
            } catch (error) {
              ui.setStatus(status, error.message || "Not saved", "error");
            }
          });
          const sendBack = document.createElement("button");
          sendBack.type = "button";
          sendBack.className = "ghost";
          sendBack.textContent = "Return";
          sendBack.addEventListener("click", async () => {
            try {
              await ui.api("/billing/employee-pending/" + item.id + "/return", {
                method: "POST",
                json: { note: note.value },
              });
              ui.setStatus(status, "Saved", "ok");
              await openBilling();
            } catch (error) {
              ui.setStatus(status, error.message || "Not saved", "error");
            }
          });
          row.appendChild(label);
          row.appendChild(note);
          row.appendChild(approve);
          row.appendChild(sendBack);
          pending.appendChild(row);
        });
        if (!(data.employee_pending || []).length) pending.textContent = "No credentialing changes waiting.";
      }
      const box = $("billing-digest");
      box.checked = !!data.digest_enabled;
      box.disabled = !data.can_toggle_digest;
      box.onchange = async () => {
        try {
          await ui.api("/billing/digest", { method: "PUT", json: { enabled: box.checked } });
          ui.setStatus(status, "Saved", "ok");
        } catch (error) {
          box.checked = !box.checked;
          ui.setStatus(status, error.message || "Not saved", "error");
        }
      };
      const dateInput = $("billing-matrix-date");
      if (dateInput && !dateInput.value) {
        dateInput.value = new Date().toISOString().slice(0, 10);
      }
      await loadMatrix();
      await loadChanges();
      const load = $("billing-matrix-load");
      if (load) load.onclick = () => loadMatrix();
      ui.setStatus(status, "");
    } catch (error) {
      ui.setStatus(status, error.message || "Could not open Billing", "error");
    }
  }

  function paintActions(items) {
    const actions = $("billing-actions");
    if (!actions) return;
    actions.innerHTML = "";
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "due-row";
      const badge = document.createElement("span");
      badge.className = "meta";
      badge.textContent = item.band === "overdue" ? "Overdue" : item.band === "upcoming" ? "Upcoming" : "This week";
      const label = document.createElement("button");
      label.type = "button";
      label.className = "ghost";
      label.textContent = item.title;
      label.addEventListener("click", () => {
        const href = item.href || "";
        const hash = href.indexOf("#");
        if (hash !== -1) window.location.hash = href.slice(hash);
      });
      row.appendChild(badge);
      row.appendChild(label);
      actions.appendChild(row);
    });
    if (!items.length) actions.textContent = "Nothing due this week.";
  }

  async function loadMatrix() {
    const ui = bridge();
    const root = $("billing-matrix");
    const note = $("billing-matrix-note");
    if (!root) return;
    const on = ($("billing-matrix-date") && $("billing-matrix-date").value) || "";
    const data = await ui.api("/billing/eligibility" + (on ? "?on=" + encodeURIComponent(on) : ""));
    if (note) note.textContent = data.note || "";
    root.innerHTML = "";
    const words = {
      enrolled: "Enrolled",
      pending: "Pending",
      expired: "Enrollment expired",
      not_recorded: "No enrollment on file",
      not_billable: "Not billable",
      medicare: "Medicare",
      ma: "MA",
      performcare: "PerformCare",
      other: "Other",
    };
    const table = document.createElement("table");
    const head = document.createElement("tr");
    ["Clinician", "License", "PROMISe specialty", "Group", "Location", "Payer", "Program", "Status", "Why", "Effective", "Due"].forEach((label) => {
      const cell = document.createElement("th");
      cell.textContent = label;
      head.appendChild(cell);
    });
    table.appendChild(head);
    (data.cells || []).forEach((item) => {
      const row = document.createElement("tr");
      const status = words[item.status] || item.status || "";
      const program = words[item.billing_program] || "";
      [item.clinician, item.license_type, item.promise_specialty, item.group_assignment, item.service_location, item.payer, program, status, item.reason || "", item.effective_on, item.due_on].forEach((value) => {
        const cell = document.createElement("td");
        cell.textContent = value || "";
        row.appendChild(cell);
      });
      table.appendChild(row);
    });
    if (!(data.cells || []).length) {
      root.textContent = "No clinicians or payers to show.";
      return;
    }
    root.appendChild(table);
  }

  const changeWords = { address: "Address", ownership: "Ownership", adverse_action: "Adverse action" };

  async function loadChanges() {
    const ui = bridge();
    const root = $("billing-changes");
    if (!root) return;
    const data = await ui.api("/billing/reportable-changes");
    root.innerHTML = "";
    const clinician = document.createElement("select");
    const blank = document.createElement("option");
    blank.value = "";
    blank.textContent = "Choose a clinician";
    clinician.appendChild(blank);
    (data.clinicians || []).forEach((item) => {
      const option = document.createElement("option");
      option.value = item.id;
      option.textContent = item.name;
      clinician.appendChild(option);
    });
    const kind = document.createElement("select");
    [["address", "Address"], ["ownership", "Ownership"], ["adverse_action", "Adverse action"]].forEach((pair) => {
      const option = document.createElement("option");
      option.value = pair[0];
      option.textContent = pair[1];
      kind.appendChild(option);
    });
    const noted = document.createElement("input");
    noted.type = "date";
    const log = document.createElement("button");
    log.type = "button";
    log.className = "ghost";
    log.textContent = "Log this change";
    log.addEventListener("click", async () => {
      try {
        await ui.api("/billing/reportable-changes", {
          method: "POST",
          json: { subject_id: clinician.value, kind: kind.value, noted_on: noted.value },
        });
        ui.setStatus($("billing-status"), "Change logged. The task stays open until you attach proof.", "ok");
        await loadChanges();
        paintActions((await ui.api("/billing")).action_items || []);
      } catch (error) {
        ui.setStatus($("billing-status"), error.message || "Not saved", "error");
      }
    });
    root.appendChild(clinician);
    root.appendChild(kind);
    root.appendChild(noted);
    root.appendChild(log);
    (data.changes || []).forEach((item) => {
      const row = document.createElement("div");
      row.className = "due-row";
      const label = document.createElement("span");
      label.textContent = (changeWords[item.kind] || item.kind) + " for " + item.clinician + ", due " + item.due_on;
      const file = document.createElement("input");
      file.type = "file";
      const attach = document.createElement("button");
      attach.type = "button";
      attach.className = "ghost";
      attach.textContent = "Attach proof";
      attach.addEventListener("click", async () => {
        if (!file.files || !file.files[0]) {
          ui.setStatus($("billing-status"), "Choose a file first.", "error");
          return;
        }
        const body = new FormData();
        body.append("upload", file.files[0]);
        const response = await fetch("/billing/reportable-changes/" + item.id + "/proof", { method: "POST", credentials: "include", body: body });
        if (!response.ok) {
          ui.setStatus($("billing-status"), "Proof was not saved.", "error");
          return;
        }
        ui.setStatus($("billing-status"), "Proof attached. That change is closed.", "ok");
        await loadChanges();
        paintActions((await ui.api("/billing")).action_items || []);
      });
      row.appendChild(label);
      row.appendChild(file);
      row.appendChild(attach);
      root.appendChild(row);
    });
  }

  window.openBilling = openBilling;
  const home = $("btn-billing-home");
  if (home) {
    home.addEventListener("click", () => {
      window.location.href = "/";
    });
  }
})();
