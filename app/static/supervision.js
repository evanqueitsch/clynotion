/* Supervisor of record. Saved rows stay on the page and can be ended. */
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

  function showError(root, field, message) {
    const wrap = root.querySelector('[data-field="' + field + '"] span.status');
    if (!wrap) return false;
    wrap.hidden = false;
    wrap.textContent = message;
    wrap.parentElement.scrollIntoView({ block: "nearest" });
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

  function select(pairs, selected) {
    const control = document.createElement("select");
    pairs.forEach((pair) => control.appendChild(option(pair[0], pair[1])));
    if (selected) control.value = selected;
    return control;
  }

  function dateInput(value) {
    const control = document.createElement("input");
    control.type = "date";
    control.value = value || "";
    return control;
  }

  function textInput(value) {
    const control = document.createElement("input");
    control.type = "text";
    control.value = value || "";
    return control;
  }

  async function saveRecord(button, request) {
    const label = button.textContent;
    button.disabled = true;
    button.textContent = "Saving…";
    try {
      const saved = await request();
      bridge().setStatus($("cg-status"), "Saved", "ok");
      await renderSupervision();
      return saved;
    } catch (error) {
      const parsed = messageFrom(error);
      const form = button.closest("div");
      if (!showError(form, parsed.field, parsed.message)) bridge().setStatus($("cg-status"), parsed.message, "error");
      button.disabled = false;
      button.textContent = label;
      return null;
    }
  }

  async function renderSupervision(prefillId) {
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

    const add = document.createElement("button");
    add.type = "button";
    add.className = "ghost";
    add.textContent = "Add a supervisor";
    const addForm = relationshipForm(ui, data, null);
    addForm.hidden = true;
    add.addEventListener("click", () => {
      addForm.hidden = false;
    });
    root.appendChild(add);
    root.appendChild(addForm);
    const known = (data.supervisees || []).some((item) => item.id === prefillId);
    if (prefillId && known) {
      addForm.hidden = false;
      const clinician = addForm.querySelector('[data-field="supervisee"] select');
      if (clinician) {
        clinician.value = prefillId;
        addForm.scrollIntoView({ block: "nearest" });
        clinician.focus();
      }
    }

    const listTitle = document.createElement("h3");
    listTitle.textContent = "Supervisors on file";
    root.appendChild(listTitle);
    const split = document.createElement("p");
    split.className = "meta";
    split.textContent = "A clinician can have one supervisor on staff and one outside supervisor at the same time.";
    root.appendChild(split);
    if (!(data.relationships || []).length) {
      const empty = document.createElement("p");
      empty.className = "meta";
      empty.textContent = "None recorded yet.";
      root.appendChild(empty);
    }
    const grouped = [];
    (data.relationships || []).forEach((item) => {
      let group = grouped.find((entry) => entry.id === item.subject_id);
      if (!group) {
        group = { id: item.subject_id, name: item.supervisee, items: [] };
        grouped.push(group);
      }
      group.items.push(item);
    });
    grouped.forEach((group) => {
      const heading = document.createElement("h3");
      heading.textContent = group.name;
      root.appendChild(heading);
      group.items.forEach((item) => root.appendChild(savedRelationship(ui, data, item)));
    });
    root.appendChild(whoSupervised(ui, data));
  }

  function whoSupervised(ui, data) {
    const box = document.createElement("div");
    const title = document.createElement("h3");
    title.textContent = "Who supervised on this date";
    box.appendChild(title);
    const clinician = select(
      [["", "Choose a clinician"]].concat((data.supervisees || []).map((item) => [item.id, item.name]))
    );
    const day = dateInput("");
    const show = document.createElement("button");
    show.type = "button";
    show.className = "ghost";
    show.textContent = "Show supervisors";
    const answer = document.createElement("div");
    show.addEventListener("click", async () => {
      answer.innerHTML = "";
      try {
        const found = await ui.api(
          "/credentialing/supervision/on?subject_id=" + encodeURIComponent(clinician.value) + "&on=" + encodeURIComponent(day.value)
        );
        if (!(found.relationships || []).length) {
          answer.textContent = "No supervisor covers that date.";
          return;
        }
        found.relationships.forEach((item) => {
          const line = document.createElement("p");
          line.textContent = item.kind_label + ": " + item.supervisor + " (" + item.license_type + "), " + item.relationship_label;
          answer.appendChild(line);
        });
      } catch (error) {
        answer.textContent = (error && error.message) || "Could not look that up.";
      }
    });
    box.appendChild(fieldWrap("who_clinician", "Clinician", clinician));
    box.appendChild(fieldWrap("who_date", "Date", day));
    box.appendChild(show);
    box.appendChild(answer);
    return box;
  }

  function relationshipForm(ui, data, saved) {
    const form = document.createElement("div");
    form.className = "cg-form";
    const supervisee = select(
      [["", "Choose a clinician"]].concat((data.supervisees || []).map((item) => [item.id, item.name + (item.license_type ? " (" + item.license_type + ")" : "")])),
      saved ? saved.subject_id : ""
    );
    const kind = select([["staff", "Someone on staff"], ["outside", "Outside supervisor"]], saved ? saved.supervisor_kind : "staff");
    const supervisor = select(
      [["", "Choose a supervisor"]].concat((data.supervisors || []).map((item) => [item.id, item.name + (item.license_type ? " (" + item.license_type + ")" : "")])),
      saved ? saved.supervisor_subject_id : ""
    );
    const outsideName = textInput(saved && saved.supervisor_kind === "outside" ? saved.supervisor : "");
    const outsideLicense = textInput(saved && saved.supervisor_kind === "outside" ? saved.license_type : "");
    const paid = select([["", "Leave blank"], ["yes", "Yes"], ["no", "No"]], saved ? saved.outside_paid : "");
    const relationship = select([["licensure", "Licensure"], ["billing", "Billing"], ["both", "Both"]], saved ? saved.relationship_type : "licensure");
    const started = dateInput(saved ? saved.started_on : "");
    const ended = dateInput(saved ? saved.ended_on : "");
    const relNote = textInput(saved ? saved.note : "");
    form.appendChild(fieldWrap("supervisee", "Clinician", supervisee));
    form.appendChild(fieldWrap("supervisor_kind", "Supervisor", kind));
    form.appendChild(fieldWrap("supervisor", "Supervisor on staff", supervisor));
    const outsideBlock = document.createElement("div");
    outsideBlock.appendChild(fieldWrap("outside_name", "Outside supervisor name", outsideName));
    outsideBlock.appendChild(fieldWrap("outside_license", "Outside supervisor license", outsideLicense));
    outsideBlock.appendChild(fieldWrap("outside_paid", "Paid", paid));
    form.appendChild(outsideBlock);
    form.appendChild(fieldWrap("relationship_type", "What this covers", relationship));
    form.appendChild(fieldWrap("started_on", "Start date", started));
    form.appendChild(fieldWrap("ended_on", "Last day covered", ended));
    form.appendChild(fieldWrap("note", "Note", relNote));
    const syncKind = () => {
      const outside = kind.value === "outside";
      outsideBlock.hidden = !outside;
      supervisor.parentElement.hidden = outside;
    };
    kind.addEventListener("change", syncKind);
    syncKind();
    const save = document.createElement("button");
    save.type = "button";
    save.className = saved ? "ghost" : "primary";
    save.textContent = saved ? "Save changes" : "Save supervisor";
    save.addEventListener("click", () => {
      const body = {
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
      };
      const path = saved
        ? "/credentialing/supervision/relationships/" + saved.id
        : "/credentialing/supervision/relationships";
      saveRecord(save, () => ui.api(path, { method: saved ? "PUT" : "POST", json: body }));
    });
    form.appendChild(save);
    return form;
  }

  function savedRelationship(ui, data, item) {
    const card = document.createElement("div");
    card.className = "due-row";
    const title = document.createElement("p");
    const endedText = item.ended_on ? " Last day covered " + item.ended_on + "." : " Current.";
    title.textContent = item.supervisee + " — " + item.relationship_label + " with " + item.supervisor + " (" + item.license_type + ")." + endedText;
    card.appendChild(title);
    card.appendChild(relationshipForm(ui, data, item));
    const mine = (data.approvals || []).filter((approval) => approval.relationship_id === item.id);
    mine.forEach((approval) => card.appendChild(approvalForm(ui, item.id, approval)));
    if (item.relationship_type === "billing" || item.relationship_type === "both") {
      const add = document.createElement("button");
      add.type = "button";
      add.className = "ghost";
      add.textContent = "Add approval";
      const blank = approvalForm(ui, item.id, null);
      blank.hidden = true;
      add.addEventListener("click", () => {
        blank.hidden = false;
      });
      card.appendChild(add);
      card.appendChild(blank);
    }
    return card;
  }

  function approvalForm(ui, relationshipId, saved) {
    const form = document.createElement("div");
    form.className = "cg-form";
    if (saved) {
      const heading = document.createElement("p");
      heading.textContent = "Saved approval: " + saved.program_label + ", " + saved.status_label + (saved.ended_on ? ", last day covered " + saved.ended_on : ", still open");
      form.appendChild(heading);
    }
    const program = select([["medicare", "Medicare"], ["ma", "MA / PerformCare"], ["other", "Other"]], saved ? saved.program : "medicare");
    const status = select([["not_approved", "Not approved"], ["pending", "Pending"], ["approved", "Approved"]], saved ? saved.status : "not_approved");
    const effective = dateInput(saved ? saved.effective_on : "");
    const ended = dateInput(saved ? saved.ended_on : "");
    const attestation = textInput(saved ? saved.attestation_note : "");
    const file = document.createElement("input");
    file.type = "file";
    form.appendChild(fieldWrap("program", "Program", program));
    form.appendChild(fieldWrap("approval_status", "Approval", status));
    form.appendChild(fieldWrap("effective_on", "Starts", effective));
    form.appendChild(fieldWrap("approval_ended_on", "Last day covered", ended));
    form.appendChild(fieldWrap("attestation", "Attestation note", attestation));
    form.appendChild(fieldWrap("proof", "Proof, if you have it", file));
    const save = document.createElement("button");
    save.type = "button";
    save.className = "ghost";
    save.textContent = saved ? "Save changes" : "Save approval";
    save.addEventListener("click", () => {
      const body = {
        relationship_id: relationshipId,
        program: program.value,
        status: status.value,
        effective_on: effective.value,
        ended_on: ended.value,
        attestation_note: attestation.value,
      };
      const path = saved
        ? "/credentialing/supervision/approvals/" + saved.id
        : "/credentialing/supervision/approvals";
      saveRecord(save, async () => {
        const stored = await ui.api(path, { method: saved ? "PUT" : "POST", json: body });
        if (file.files && file.files[0]) {
          const upload = new FormData();
          upload.append("upload", file.files[0]);
          const response = await fetch("/credentialing/supervision/approvals/" + stored.id + "/proof", {
            method: "POST",
            credentials: "include",
            body: upload,
          });
          if (!response.ok) throw new Error("The approval was saved, but the proof file was not.");
        }
        return stored;
      });
    });
    form.appendChild(save);
    return form;
  }

  window.renderSupervision = renderSupervision;
})();
