/* Supervisor of record. Plain words. Does not change payer enrollment. */
(function () {
  function $(id) {
    return document.getElementById(id);
  }

  function bridge() {
    return window.clynotion;
  }

  function fieldWrap(field, labelText, control) {
    const wrap = document.createElement("label");
    wrap.dataset.field = field;
    wrap.appendChild(document.createTextNode(labelText));
    wrap.appendChild(control);
    const error = document.createElement("span");
    error.className = "status error";
    error.hidden = true;
    wrap.appendChild(error);
    return wrap;
  }

  function clearErrors(root) {
    root.querySelectorAll("[data-field] span.status").forEach((item) => {
      item.hidden = true;
      item.textContent = "";
    });
  }

  function showError(root, field, message) {
    const wrap = root.querySelector('[data-field="' + field + '"]');
    if (!wrap) return false;
    const error = wrap.querySelector("span.status");
    error.hidden = false;
    error.textContent = message;
    wrap.scrollIntoView({ block: "nearest" });
    return true;
  }

  function messageFrom(error) {
    return { message: (error && error.message) || "Not saved", field: (error && error.field) || "" };
  }

  function option(value, text) {
    const item = document.createElement("option");
    item.value = value;
    item.textContent = text;
    return item;
  }

  async function renderSupervision() {
    const ui = bridge();
    const root = $("cg-supervision-section");
    if (!root) return;
    root.innerHTML = "";
    let data;
    try {
      data = await ui.api("/credentialing/supervision");
    } catch (error) {
      root.textContent = error.message || "Could not open supervision.";
      return;
    }
    const note = document.createElement("p");
    note.className = "meta";
    note.textContent = data.note || "";
    root.appendChild(note);

    const gaps = document.createElement("div");
    const gapTitle = document.createElement("h3");
    gapTitle.textContent = "Needs a supervisor";
    gaps.appendChild(gapTitle);
    if (!(data.gaps || []).length) {
      const empty = document.createElement("p");
      empty.className = "meta";
      empty.textContent = "Every pre-licensed clinician has a supervisor covering today.";
      gaps.appendChild(empty);
    } else {
      data.gaps.forEach((item) => {
        const row = document.createElement("p");
        row.textContent = item.name + " has no supervisor covering today.";
        gaps.appendChild(row);
      });
    }
    root.appendChild(gaps);

    const form = document.createElement("div");
    form.className = "cg-form";
    const heading = document.createElement("h3");
    heading.textContent = "Record a supervisor";
    form.appendChild(heading);
    const supervisee = document.createElement("select");
    supervisee.appendChild(option("", "Choose a clinician"));
    (data.supervisees || []).forEach((item) => {
      supervisee.appendChild(option(item.id, item.name + (item.license_type ? " (" + item.license_type + ")" : "")));
    });
    const kind = document.createElement("select");
    kind.appendChild(option("staff", "Someone on staff"));
    kind.appendChild(option("outside", "Outside supervisor"));
    const supervisor = document.createElement("select");
    supervisor.appendChild(option("", "Choose a supervisor"));
    (data.supervisors || []).forEach((item) => {
      supervisor.appendChild(option(item.id, item.name + (item.license_type ? " (" + item.license_type + ")" : "")));
    });
    const outsideName = document.createElement("input");
    outsideName.type = "text";
    const outsideLicense = document.createElement("input");
    outsideLicense.type = "text";
    const paid = document.createElement("select");
    paid.appendChild(option("", "Leave blank"));
    paid.appendChild(option("yes", "Yes"));
    paid.appendChild(option("no", "No"));
    const relationship = document.createElement("select");
    relationship.appendChild(option("licensure", "Licensure"));
    relationship.appendChild(option("billing", "Billing"));
    relationship.appendChild(option("both", "Both"));
    const started = document.createElement("input");
    started.type = "date";
    const ended = document.createElement("input");
    ended.type = "date";
    const relNote = document.createElement("input");
    relNote.type = "text";
    form.appendChild(fieldWrap("supervisee", "Clinician", supervisee));
    form.appendChild(fieldWrap("supervisor", "Supervisor on staff", supervisor));
    const outsideBlock = document.createElement("div");
    outsideBlock.hidden = true;
    outsideBlock.appendChild(fieldWrap("outside_name", "Outside supervisor name", outsideName));
    outsideBlock.appendChild(fieldWrap("outside_license", "Outside supervisor license", outsideLicense));
    outsideBlock.appendChild(fieldWrap("outside_paid", "Paid", paid));
    form.appendChild(fieldWrap("supervisor_kind", "Supervisor", kind));
    form.appendChild(outsideBlock);
    form.appendChild(fieldWrap("relationship_type", "What this covers", relationship));
    form.appendChild(fieldWrap("started_on", "Start date", started));
    form.appendChild(fieldWrap("ended_on", "End date, if it has ended", ended));
    form.appendChild(fieldWrap("note", "Note", relNote));
    kind.addEventListener("change", () => {
      const outside = kind.value === "outside";
      outsideBlock.hidden = !outside;
      supervisor.parentElement.hidden = outside;
    });
    const save = document.createElement("button");
    save.type = "button";
    save.className = "primary";
    save.textContent = "Save supervisor";
    save.addEventListener("click", async () => {
      clearErrors(form);
      const label = save.textContent;
      save.disabled = true;
      save.textContent = "Saving…";
      try {
        await ui.api("/credentialing/supervision/relationships", {
          method: "POST",
          json: {
            subject_id: supervisee.value,
            supervisor_kind: kind.value,
            supervisor_subject_id: supervisor.value,
            outside_name: outsideName.value,
            outside_license_type: outsideLicense.value,
            outside_paid: paid.value,
            relationship_type: relationship.value,
            started_on: started.value,
            ended_on: ended.value,
            note: relNote.value,
          },
        });
        ui.setStatus($("cg-status"), "Saved", "ok");
        await renderSupervision();
      } catch (error) {
        const parsed = messageFrom(error);
        if (!showError(form, parsed.field, parsed.message)) ui.setStatus($("cg-status"), parsed.message, "error");
        save.disabled = false;
        save.textContent = label;
      }
    });
    form.appendChild(save);
    root.appendChild(form);

    const list = document.createElement("div");
    const listTitle = document.createElement("h3");
    listTitle.textContent = "Supervisors on file";
    list.appendChild(listTitle);
    if (!(data.relationships || []).length) {
      const empty = document.createElement("p");
      empty.className = "meta";
      empty.textContent = "None recorded yet.";
      list.appendChild(empty);
    }
    (data.relationships || []).forEach((item) => {
      const card = document.createElement("div");
      card.className = "due-row";
      const text = document.createElement("p");
      const endedText = item.ended_on ? ", through " + item.ended_on : ", current";
      text.textContent = item.supervisee + " — " + item.relationship_label + " with " + item.supervisor + " (" + item.license_type + "), from " + item.started_on + endedText;
      card.appendChild(text);
      const mine = (data.approvals || []).filter((approval) => approval.relationship_id === item.id);
      mine.forEach((approval) => {
        const line = document.createElement("p");
        line.className = "meta";
        const through = approval.ended_on ? " through " + approval.ended_on : "";
        line.textContent = approval.program_label + ": " + approval.status_label + (approval.effective_on ? ", from " + approval.effective_on + through : "") + (approval.has_proof ? ". Proof attached." : "");
        card.appendChild(line);
      });
      if (item.relationship_type === "billing" || item.relationship_type === "both") {
        card.appendChild(approvalForm(ui, item.id));
      }
      list.appendChild(card);
    });
    root.appendChild(list);
  }

  function approvalForm(ui, relationshipId) {
    const form = document.createElement("div");
    const program = document.createElement("select");
    program.appendChild(option("medicare", "Medicare"));
    program.appendChild(option("ma", "MA / PerformCare"));
    program.appendChild(option("other", "Other"));
    const status = document.createElement("select");
    status.appendChild(option("not_approved", "Not approved"));
    status.appendChild(option("pending", "Pending"));
    status.appendChild(option("approved", "Approved"));
    const effective = document.createElement("input");
    effective.type = "date";
    const ended = document.createElement("input");
    ended.type = "date";
    const attestation = document.createElement("input");
    attestation.type = "text";
    const file = document.createElement("input");
    file.type = "file";
    form.appendChild(fieldWrap("program", "Program", program));
    form.appendChild(fieldWrap("approval_status", "Approval", status));
    form.appendChild(fieldWrap("effective_on", "Starts", effective));
    form.appendChild(fieldWrap("approval_ended_on", "Ends, if it ends", ended));
    form.appendChild(fieldWrap("attestation", "Attestation note", attestation));
    form.appendChild(fieldWrap("proof", "Proof, if you have it", file));
    const save = document.createElement("button");
    save.type = "button";
    save.className = "ghost";
    save.textContent = "Save approval";
    save.addEventListener("click", async () => {
      clearErrors(form);
      const label = save.textContent;
      save.disabled = true;
      save.textContent = "Saving…";
      try {
        const saved = await ui.api("/credentialing/supervision/approvals", {
          method: "POST",
          json: {
            relationship_id: relationshipId,
            program: program.value,
            status: status.value,
            effective_on: effective.value,
            ended_on: ended.value,
            attestation_note: attestation.value,
          },
        });
        if (file.files && file.files[0]) {
          const body = new FormData();
          body.append("upload", file.files[0]);
          const response = await fetch("/credentialing/supervision/approvals/" + saved.id + "/proof", {
            method: "POST",
            credentials: "include",
            body: body,
          });
          if (!response.ok) throw new Error("The approval was saved, but the proof file was not.");
        }
        ui.setStatus($("cg-status"), "Saved", "ok");
        await renderSupervision();
      } catch (error) {
        const parsed = messageFrom(error);
        if (!showError(form, parsed.field, parsed.message)) ui.setStatus($("cg-status"), parsed.message, "error");
        save.disabled = false;
        save.textContent = label;
      }
    });
    form.appendChild(save);
    return form;
  }

  window.renderSupervision = renderSupervision;
})();
