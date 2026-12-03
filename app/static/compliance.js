(function () {
  const $ = (id) => document.getElementById(id);
  let pendingTestId = "";
  let keepQaOpen = false;
  let screenToken = 0;

  function paintShell() {
    const loading = $("screening-loading");
    if (loading) loading.classList.remove("hidden");
  }

  function hideShellLoading() {
    const loading = $("screening-loading");
    if (loading) loading.classList.add("hidden");
  }

  function afterPaint() {
    return new Promise(function (resolve) {
      requestAnimationFrame(function () {
        requestAnimationFrame(resolve);
      });
    });
  }

  function ui() {
    return window.clynotion;
  }

  function namedSelect(label, options, blankText) {
    const wrap = document.createElement("label");
    wrap.textContent = label;
    const select = document.createElement("select");
    const blank = document.createElement("option");
    blank.value = "";
    blank.textContent = blankText;
    select.appendChild(blank);
    (options || []).forEach(function (item) {
      const option = document.createElement("option");
      option.value = item.value;
      option.textContent = item.text;
      select.appendChild(option);
    });
    wrap.appendChild(select);
    return { wrap: wrap, input: select };
  }

  function field(label, value) {
    const wrap = document.createElement("label");
    wrap.textContent = label;
    const input = document.createElement("input");
    input.value = value || "";
    wrap.appendChild(input);
    return { wrap: wrap, input: input };
  }

  function button(text, className, onclick) {
    const node = document.createElement("button");
    node.type = "button";
    node.className = className || "ghost";
    node.textContent = text;
    node.onclick = onclick;
    return node;
  }

  async function openScreening() {
    const root = $("screening-root");
    const status = $("screening-status");
    if (!root) return;
    const token = ++screenToken;
    paintShell();
    ui().setStatus(status, "");
    await afterPaint();
    if (token !== screenToken) return;
    try {
      const [settings, roster, history] = await Promise.all([
        ui().api("/compliance/settings"),
        ui().api("/compliance/roster"),
        ui().api("/compliance/screening"),
      ]);
      if (token !== screenToken) return;
      root.innerHTML = "";
      hideShellLoading();
      await renderScreening(root, settings, roster, history, { people: [] }, "", true);
      ui().setStatus(status, "");
      const controller = new AbortController();
      const timer = setTimeout(function () { controller.abort(); }, 8000);
      try {
        const reviews = await ui().api("/compliance/reviews/open", { signal: controller.signal });
        clearTimeout(timer);
        if (token !== screenToken) return;
        root.innerHTML = "";
        await renderScreening(root, settings, roster, history, reviews, "", false);
      } catch (error) {
        clearTimeout(timer);
        if (token !== screenToken) return;
        const reviewError = controller.signal.aborted
          ? "The review is taking too long. The rest of this page is ready."
          : "Possible-match review could not be loaded. The rest of this page is still available.";
        root.innerHTML = "";
        await renderScreening(root, settings, roster, history, { people: [] }, reviewError, false);
      }
    } catch (error) {
      if (token !== screenToken) return;
      hideShellLoading();
      ui().setStatus(status, error.message, "error");
    }
  }

  function renderReviews(root, reviews, mode) {
    const people = (reviews && reviews.people) || [];
    if (!people.length) return;
    const heading = document.createElement("h3");
    heading.textContent = mode === "test" ? "TEST possible matches" : "Possible matches to review";
    root.appendChild(heading);
    people.forEach(function (person) {
      const card = document.createElement("section");
      card.className = "review-card";
      card.id = "review-" + String(person.review_id || "");
      if (mode === "test" || person.test_record) {
        const badge = document.createElement("p");
        badge.className = "meta";
        badge.textContent = "TEST record. Not a real staff member.";
        card.appendChild(badge);
      }
      const header = document.createElement("h3");
      header.textContent = person.header || "";
      card.appendChild(header);
      if (person.summary) {
        const overall = document.createElement("p");
        const strong = document.createElement("strong");
        strong.textContent = person.summary;
        overall.appendChild(strong);
        card.appendChild(overall);
      }
      (person.lists || []).forEach(function (list) {
        const block = document.createElement("div");
        block.className = "review-list";
        const title = document.createElement("h4");
        title.textContent = list.list_label || list.list_name || "List";
        block.appendChild(title);
        const why = document.createElement("p");
        why.textContent = "Why this was flagged: " + (list.why || "");
        block.appendChild(why);
        const tied = String(list.alignment || "").indexOf("Probably the same exclusion") === 0;
        if (tied) {
          const line = document.createElement("p");
          const strong = document.createElement("strong");
          strong.textContent = (list.likelihood || "Needs a closer look") + " — probably the same exclusion as the OIG LEIE entry above.";
          line.appendChild(strong);
          block.appendChild(line);
        } else {
          const likelihood = document.createElement("p");
          const label = document.createElement("strong");
          label.textContent = (list.likelihood || "") + ".";
          likelihood.appendChild(label);
          if (list.likelihood_reason) {
            likelihood.appendChild(document.createElement("br"));
            likelihood.appendChild(document.createTextNode(list.likelihood_reason));
          }
          block.appendChild(likelihood);
          if (list.next_step) {
            const step = document.createElement("p");
            step.textContent = list.next_step;
            block.appendChild(step);
          }
          if (list.alignment) {
            const same = document.createElement("p");
            same.textContent = list.alignment;
            block.appendChild(same);
          }
        }
        if (list.sam_busy || (list.list_name === "sam" && list.detail_note)) {
          const busy = document.createElement("p");
          busy.textContent = list.sam_busy
            ? "SAM.gov was busy, so its details couldn't be loaded. Click Retry to try again."
            : (list.detail_note || "");
          block.appendChild(busy);
          block.appendChild(button("Retry", "ghost", async function () {
            try {
              const refreshed = await ui().api("/compliance/reviews/sam-retry", {
                method: "POST",
                json: { review_id: person.review_id },
              });
              const root = $("screening-root");
              const current = root && root._screen;
              if (!current) {
                await openScreening();
                return;
              }
              root.innerHTML = "";
              await renderScreening(root, current.settings, current.roster, current.history, refreshed, "", false);
            } catch (error) {
              ui().setStatus($("screening-status"), error.message, "error");
            }
          }));
        } else if (list.detail_note) {
          const note = document.createElement("p");
          note.className = "meta";
          note.textContent = list.detail_note;
          block.appendChild(note);
        }
        const table = document.createElement("table");
        table.className = "cmp";
        const head = document.createElement("tr");
        ["Field", "Exclusion list", "Our record", ""].forEach(function (label) {
          const cell = document.createElement("th");
          cell.textContent = label;
          head.appendChild(cell);
        });
        table.appendChild(head);
        const compared = {
          "Full name": true,
          "Date of birth": true,
          "NPI": true,
          "City": true,
          "State": true,
          "Specialty / discipline": true
        };
        function blankSide(value) {
          return !value || value === "Not available";
        }
        (list.rows || []).forEach(function (item) {
          const listBlank = blankSide(item.list_value);
          const staffBlank = blankSide(item.staff_value);
          const useful = item.mark === "Match" || item.mark === "Different" || !listBlank || item.staff_href || (compared[item.label] && !staffBlank);
          if (!useful) return;
          const tr = document.createElement("tr");
          const mark = item.mark || "Not available";
          tr.className = mark === "Match" ? "cmp-match" : (mark === "Different" ? "cmp-different" : "cmp-missing");
          const listText = list.sam_loaded && listBlank
            ? "SAM.gov's listing doesn't include this field."
            : (item.list_value || "");
          [item.label, listText, item.staff_value, mark].forEach(function (value, index) {
            const cell = document.createElement("td");
            if (index === 2 && item.staff_href) {
              const link = document.createElement("a");
              link.href = item.staff_href;
              link.textContent = value || "";
              cell.appendChild(link);
            } else {
              cell.textContent = value || "";
            }
            tr.appendChild(cell);
          });
          table.appendChild(tr);
        });
        block.appendChild(table);
        (list.links || []).forEach(function (link) {
          const anchor = document.createElement("a");
          anchor.href = link.url;
          anchor.target = "_blank";
          anchor.rel = "noopener";
          anchor.textContent = link.label;
          block.appendChild(anchor);
          block.appendChild(document.createTextNode(" "));
        });
        if (list.ssn_note) {
          const ssn = document.createElement("p");
          ssn.className = "meta";
          ssn.textContent = list.ssn_note;
          block.appendChild(ssn);
        }
        card.appendChild(block);
      });
      if ((person.lists || []).length > 1) {
        const applies = document.createElement("p");
        applies.className = "meta";
        applies.textContent = "This decision applies to both list hits for this person.";
        card.appendChild(applies);
      }
      const reasonWrap = document.createElement("label");
      reasonWrap.appendChild(document.createTextNode("Why isn't this the same person? "));
      const star = document.createElement("span");
      star.style.color = "var(--danger, #9b2c2c)";
      star.textContent = "*";
      star.setAttribute("aria-hidden", "true");
      reasonWrap.appendChild(star);
      const reason = document.createElement("input");
      reason.setAttribute("aria-required", "true");
      reasonWrap.appendChild(reason);
      card.appendChild(reasonWrap);
      const reasonHelp = document.createElement("p");
      reasonHelp.className = "meta";
      reasonHelp.textContent = "Required. This note is saved with the decision, for example the license or the state does not match.";
      card.appendChild(reasonHelp);
      const reasonError = document.createElement("p");
      reasonError.className = "warn danger";
      reasonError.hidden = true;
      card.appendChild(reasonError);
      const actions = person.consequences || {};
      const clearClass = person.likelihood === "Likely different person" ? "primary" : "ghost";
      const decisionButtons = [];
      function addDecision(text, className, decision, description, confirmText) {
        const pressed = button(text, className, function () {
          decide(person.review_id, decision, reason.value, {
            reason: reason,
            reasonError: reasonError,
            button: pressed,
            buttonError: under,
            buttons: decisionButtons,
            card: card,
          });
        });
        const under = document.createElement("p");
        under.className = "warn danger";
        under.hidden = true;
        decisionButtons.push(pressed);
        card.appendChild(pressed);
        card.appendChild(under);
        if (description) {
          const copy = document.createElement("p");
          copy.className = "meta";
          copy.textContent = description;
          card.appendChild(copy);
        }
        pressed._confirm = confirmText || "";
      }
      addDecision(
        "Not the same person — clear this match",
        clearClass,
        "not_the_same_person",
        actions.not_the_same_person || ""
      );
      addDecision(
        "Same person — confirmed exclusion",
        "danger",
        "confirmed_exclusion",
        actions.confirmed_exclusion || "",
        "This confirms the exclusion for every flagged list. This person cannot bill Medicaid or Medicare, and Activate stays blocked."
      );
      addDecision("Need more info", "ghost", "need_more_info", actions.need_more_info || "");
      root.appendChild(card);
    });
  }

  function showBeside(node, message) {
    node.hidden = false;
    node.textContent = message;
    node.scrollIntoView({ block: "nearest" });
  }

  async function decide(id, decision, note, spot) {
    const text = (note || "").trim();
    spot.reasonError.hidden = true;
    spot.reasonError.textContent = "";
    spot.buttons.forEach(function (node) {
      const next = node.nextElementSibling;
      if (next && next.classList && next.classList.contains("warn")) {
        next.hidden = true;
        next.textContent = "";
      }
    });
    if (!text) {
      showBeside(spot.reasonError, "Please type a short reason first.");
      showBeside(spot.buttonError, "Please type a short reason first.");
      spot.reason.focus();
      return;
    }
    if (spot.button._confirm && !window.confirm(spot.button._confirm)) return;
    const label = spot.button.textContent;
    spot.buttons.forEach(function (node) { node.disabled = true; });
    spot.button.textContent = "Saving…";
    try {
      await ui().api("/compliance/reviews/decide", {
        method: "POST",
        json: { review_id: id, decision: decision, note: text },
      });
      const saved = {
        not_the_same_person: "Cleared. Saved as not the same person, with your reason.",
        confirmed_exclusion: "Saved as a confirmed exclusion, with your reason.",
        need_more_info: "Saved. This review stays open while you get more information.",
      };
      const done = document.createElement("p");
      done.className = "meta";
      done.textContent = saved[decision] || "Saved.";
      spot.card.appendChild(done);
      done.scrollIntoView({ block: "nearest" });
      window.setTimeout(function () { openScreening(); }, 1200);
    } catch (error) {
      spot.buttons.forEach(function (node) { node.disabled = false; });
      spot.button.textContent = label;
      showBeside(spot.reasonError, error.message);
      showBeside(spot.buttonError, error.message);
    }
  }

  async function renderScreening(root, settings, roster, history, reviews, reviewError, reviewLoading) {
    root._screen = { settings: settings, roster: roster, history: history };
    const intro = document.createElement("p");
    intro.className = "meta";
    const counts = roster.counts || {};
    intro.textContent = "Screening roster: " + (counts.total || (roster.people || []).length)
      + " people (employees and paid outside supervisors). "
      + "Monthly schedule: " + (settings.monthly_screening_enabled ? "on" : "off")
      + ". SAM: " + settings.sam_status
      + ". " + settings.monthly_detail;
    root.appendChild(intro);
    if (reviewError) {
      const box = document.createElement("p");
      box.className = "warn";
      box.textContent = reviewError;
      root.appendChild(box);
    } else if (reviewLoading) {
      const loading = document.createElement("p");
      loading.className = "meta";
      loading.textContent = "Loading possible-match review…";
      root.appendChild(loading);
    }
    renderReviews(root, reviews);
    const reopenTools = keepQaOpen;
    const historyBlock = document.createElement("div");
    const historyHead = document.createElement("h3");
    historyHead.textContent = "Screening history";
    historyBlock.appendChild(historyHead);
    const historyNote = document.createElement("p");
    historyNote.className = "meta";
    historyNote.textContent = "Earlier checks, a screening for one person, and a saved PA Medicheck result.";
    historyBlock.appendChild(historyNote);
    const lookup = document.createElement("details");
    const lookupSummary = document.createElement("summary");
    lookupSummary.textContent = "Look up earlier checks";
    lookup.appendChild(lookupSummary);

    const people = (roster.people || []).map(function (item) {
      return { value: item.person_id, text: item.name };
    });
    const filters = document.createElement("div");
    filters.className = "cg-filters";
    const person = namedSelect("Staff member", people, "Anyone");
    const monthWrap = document.createElement("label");
    monthWrap.textContent = "Month";
    const month = document.createElement("input");
    month.type = "month";
    monthWrap.appendChild(month);
    const list = namedSelect("Which list", [
      { value: "leie", text: "OIG LEIE" },
      { value: "sam", text: "SAM.gov" },
      { value: "medicheck", text: "PA Medicheck" }
    ], "Any list");
    filters.appendChild(person.wrap);
    filters.appendChild(monthWrap);
    filters.appendChild(list.wrap);
    filters.appendChild(button("Filter", "ghost", async function () {
      const params = new URLSearchParams();
      if (person.input.value) params.set("person_id", person.input.value);
      if (month.value) params.set("month", month.value);
      if (list.input.value) params.set("list_name", list.input.value);
      const filtered = await ui().api("/compliance/screening?" + params.toString());
      drawRows(rows, filtered.results || [], filtered.resolutions || []);
    }));
    filters.appendChild(button("Download spreadsheet", "ghost", function () {
      download("/compliance/screening/export.csv");
    }));
    filters.appendChild(button("Download PDF", "ghost", function () {
      download("/compliance/screening/export.pdf");
    }));
    lookup.appendChild(filters);

    const runBox = document.createElement("div");
    const runLabel = document.createElement("p");
    runLabel.textContent = "Screen one person";
    runBox.appendChild(runLabel);
    const picker = namedSelect("Staff member", people, "Choose one person");
    runBox.appendChild(picker.wrap);
    runBox.appendChild(button("Screen this person", "primary", async function () {
      if (!picker.input.value) {
        ui().setStatus($("screening-status"), "Choose one person. This does not screen the roster.", "error");
        return;
      }
      ui().setStatus($("screening-status"), "Running…");
      try {
        await ui().api("/compliance/screening/run", { method: "POST", json: { person_id: picker.input.value } });
        await openScreening();
        ui().setStatus($("screening-status"), "Screening saved.", "ok");
      } catch (error) {
        ui().setStatus($("screening-status"), error.message, "error");
      }
    }));
    lookup.appendChild(runBox);
    historyBlock.appendChild(lookup);

    const manual = document.createElement("form");
    manual.className = "cg-form";
    const manualPerson = namedSelect("Staff member", people, "Choose one person");
    const manualDate = field("Date checked", "");
    manualDate.input.type = "date";
    const file = document.createElement("input");
    file.type = "file";
    file.accept = ".pdf,.png,.jpg,.jpeg,.webp";
    const manualTitle = document.createElement("p");
    manualTitle.textContent = "Save a PA Medicheck check";
    manual.appendChild(manualTitle);
    manual.appendChild(manualPerson.wrap);
    manual.appendChild(manualDate.wrap);
    manual.appendChild(file);
    manual.appendChild(button("Save PA Medicheck check", "ghost", async function () {
      const body = new FormData();
      body.set("person_id", manualPerson.input.value);
      body.set("checked_on", manualDate.input.value);
      if (file.files && file.files[0]) body.set("upload", file.files[0]);
      const headers = {};
      if (ui().state && ui().state.token) headers.Authorization = "Bearer " + ui().state.token;
      const response = await fetch("/compliance/medicheck/manual", { method: "POST", body: body, headers: headers, credentials: "include" });
      if (!response.ok) {
        ui().setStatus($("screening-status"), "Could not save the manual check.", "error");
        return;
      }
      await openScreening();
    }));
    lookup.appendChild(manual);

    const rows = document.createElement("div");
    rows.className = "due-list";
    historyBlock.appendChild(rows);
    drawRows(rows, (history.results || []).filter(function (item) { return item.kind !== "test"; }), history.resolutions || []);

    const qa = document.createElement("details");
    qa.className = "qa-tools";
    if (reopenTools) qa.open = true;
    keepQaOpen = false;
    const qaSummary = document.createElement("summary");
    qaSummary.textContent = "QA tools (test records only)";
    qa.appendChild(qaSummary);
    const qaLabel = document.createElement("p");
    qaLabel.className = "meta";
    qaLabel.textContent = "Fake records used only to test this feature; not real staff.";
    qa.appendChild(qaLabel);
    renderReviews(qa, { people: (reviews && reviews.test_people) || [] }, "test");
    const rosterRun = document.createElement("div");
    const rosterHelp = document.createElement("p");
    rosterHelp.className = "meta";
    rosterHelp.textContent = "This checks every staff member at once. Type SCREEN ROSTER, then press Run screening now.";
    const confirm = document.createElement("input");
    rosterRun.appendChild(rosterHelp);
    rosterRun.appendChild(confirm);
    rosterRun.appendChild(button("Run screening now", "ghost", async function () {
      ui().setStatus($("screening-status"), "Running roster…");
      try {
        await ui().api("/compliance/screening/run", { method: "POST", json: { confirm: confirm.value } });
        await openScreening();
      } catch (error) {
        ui().setStatus($("screening-status"), error.message, "error");
      }
    }));
    qa.appendChild(rosterRun);
    const fixture = document.createElement("div");
    const fixtureNote = document.createElement("p");
    fixtureNote.className = "meta";
    fixtureNote.textContent = "Record test match stores a labeled TEST possible match. No name list is required.";
    const testPicker = document.createElement("select");
    const testBlank = document.createElement("option");
    testBlank.value = "";
    testBlank.textContent = "Choose a test record";
    testPicker.appendChild(testBlank);
    (roster.test_people || []).forEach(function (item) {
      const option = document.createElement("option");
      option.value = item.person_id;
      option.textContent = item.name + " — " + item.person_id + (item.created_on ? " — created " + item.created_on : "");
      testPicker.appendChild(option);
    });
    const recordMatch = button("Record test match", "ghost", async function () {
      if (!testPicker.value) {
        ui().setStatus($("screening-status"), "Choose a test record. Real employees cannot be used here.", "error");
        return;
      }
      try {
        await ui().api("/compliance/screening/fixture", {
          method: "POST",
          json: { person_id: testPicker.value, list_name: "leie" },
        });
        pendingTestId = testPicker.value;
        keepQaOpen = true;
        await openScreening();
      } catch (error) {
        ui().setStatus($("screening-status"), error.message, "error");
      }
    });
    recordMatch.disabled = !(roster.test_people || []).length;
    fixture.appendChild(fixtureNote);
    fixture.appendChild(button("Create test hire", "ghost", async function () {
      try {
        const created = await ui().api("/compliance/test-hires", { method: "POST", json: {} });
        ui().setStatus($("screening-status"), "Test record created. No email was sent.", "ok");
        if (created && created.id) pendingTestId = "hire:" + created.id;
        keepQaOpen = true;
        await openScreening();
      } catch (error) {
        ui().setStatus($("screening-status"), error.message, "error");
      }
    }));
    fixture.appendChild(testPicker);
    if (pendingTestId) {
      testPicker.value = pendingTestId;
      pendingTestId = "";
    }
    const hiringLink = document.createElement("a");
    hiringLink.href = "#hiring";
    hiringLink.textContent = "Open Hiring";
    fixture.appendChild(hiringLink);
    fixture.appendChild(button("Screen this test record", "primary", async function () {
      if (!testPicker.value) {
        ui().setStatus($("screening-status"), "Choose a test record.", "error");
        return;
      }
      ui().setStatus($("screening-status"), "Running…");
      try {
        await ui().api("/compliance/screening/run", { method: "POST", json: { person_id: testPicker.value } });
        pendingTestId = testPicker.value;
        keepQaOpen = true;
        await openScreening();
        ui().setStatus($("screening-status"), "Test screening saved.", "ok");
      } catch (error) {
        ui().setStatus($("screening-status"), error.message, "error");
      }
    }));
    fixture.appendChild(recordMatch);
    qa.appendChild(fixture);
    const testRows = document.createElement("div");
    testRows.className = "due-list";
    qa.appendChild(testRows);
    if (qa.open) {
      const testHistory = await ui().api("/compliance/screening?include_test=1");
      drawRows(testRows, (testHistory.results || []).filter(function (item) { return item.kind === "test"; }), testHistory.resolutions || [], roster.test_people || []);
    } else {
      qa.addEventListener("toggle", async function () {
        if (!qa.open || testRows.childElementCount) return;
        const testHistory = await ui().api("/compliance/screening?include_test=1");
        drawRows(testRows, (testHistory.results || []).filter(function (item) { return item.kind === "test"; }), testHistory.resolutions || [], roster.test_people || []);
      });
    }
    historyBlock.appendChild(qa);
    if (((reviews && reviews.people) || []).length) {
      const earlier = document.createElement("details");
      earlier.className = "earlier-history";
      if (reopenTools) earlier.open = true;
      const earlierSummary = document.createElement("summary");
      earlierSummary.textContent = "See earlier screening history";
      earlier.appendChild(earlierSummary);
      earlier.appendChild(historyBlock);
      root.appendChild(earlier);
    } else {
      root.appendChild(historyBlock);
    }

    const wanted = (window.location.hash.split("review=")[1] || "").split("&")[0];
    if (wanted) {
      const card = document.getElementById("review-" + decodeURIComponent(wanted).replace(/[^A-Za-z0-9_-]/g, "-"));
      if (card) card.scrollIntoView();
    }
  }

  function drawRows(root, results, resolutions, testPeople) {
    root.innerHTML = "";
    const decided = {};
    const created = {};
    (testPeople || []).forEach(function (item) { created[item.person_id] = item.created_on || ""; });
    (resolutions || []).forEach(function (item) { decided[item.result_id] = item; });
    (results || []).forEach(function (item) {
      const row = document.createElement("div");
      row.className = "due-row";
      const text = document.createElement("div");
      const bits = [item.checked_at_et, item.display_name, item.list_name, item.result, item.detail].filter(Boolean);
      if (item.kind === "test") {
        bits.push(item.person_id);
        const createdOn = item.created_on || created[item.person_id];
        if (createdOn) bits.push("created " + createdOn);
      }
      if (decided[item.id] && decided[item.id].decision === "closed_test_record") {
        bits.push("Closed — test hire deleted");
      } else if (decided[item.id]) {
        const words = {
          not_the_same_person: "Not the same person",
          confirmed_exclusion: "Confirmed exclusion",
          need_more_info: "Need more info",
        };
        bits.push(words[decided[item.id].decision] || decided[item.id].decision);
        if (decided[item.id].note) bits.push(decided[item.id].note);
      }
      text.textContent = bits.join(" — ");
      row.appendChild(text);
      root.appendChild(row);
    });
    if (!results.length) {
      const empty = document.createElement("p");
      empty.className = "meta";
      empty.textContent = "No screening results yet.";
      root.appendChild(empty);
    }
  }

  async function resolve(id, decision, note) {
    try {
      await ui().api("/compliance/reviews/" + encodeURIComponent(id), {
        method: "POST",
        json: { decision: decision, note: note || "" },
      });
      await openScreening();
    } catch (error) {
      ui().setStatus($("screening-status"), error.message, "error");
    }
  }

  async function download(path) {
    const headers = {};
    if (ui().state && ui().state.token) headers.Authorization = "Bearer " + ui().state.token;
    const response = await fetch(path, { headers: headers, credentials: "include" });
    if (!response.ok) {
      ui().setStatus($("screening-status"), "Export failed.", "error");
      return;
    }
    const blob = await response.blob();
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = path.indexOf(".pdf") >= 0 ? "screening.pdf" : "screening.csv";
    link.click();
  }

  async function openAudit() {
    const root = $("audit-root");
    const status = $("audit-status");
    if (!root) return;
    ui().setStatus(status, "Loading…");
    root.innerHTML = "";
    try {
      const data = await ui().api("/compliance/audit");
      renderAudit(root, data);
      ui().setStatus(status, "");
    } catch (error) {
      ui().setStatus(status, error.message, "error");
    }
  }

  function renderAudit(root, data) {
    const filters = document.createElement("div");
    filters.className = "cg-filters";
    const person = field("Person", "");
    const action = field("Action", "");
    const objectType = field("Object", "");
    const start = field("From", "");
    const end = field("To", "");
    start.input.type = "date";
    end.input.type = "date";
    [person, action, objectType, start, end].forEach(function (item) { filters.appendChild(item.wrap); });
    filters.appendChild(button("Filter", "ghost", async function () {
      const params = new URLSearchParams();
      if (person.input.value) params.set("person", person.input.value.trim());
      if (action.input.value) params.set("action", action.input.value.trim());
      if (objectType.input.value) params.set("object_type", objectType.input.value.trim());
      if (start.input.value) params.set("start", start.input.value);
      if (end.input.value) params.set("end", end.input.value);
      const filtered = await ui().api("/compliance/audit?" + params.toString());
      drawAudit(list, filtered.entries || []);
    }));
    filters.appendChild(button("CSV", "ghost", function () { downloadAudit("/compliance/audit/export.csv"); }));
    filters.appendChild(button("PDF", "ghost", function () { downloadAudit("/compliance/audit/export.pdf"); }));
    if (!data.read_only) {
      filters.appendChild(button("Verify log", "primary", async function () {
        ui().setStatus($("audit-status"), "Checking…");
        try {
          const result = await ui().api("/compliance/audit/verify", { method: "POST" });
          ui().setStatus($("audit-status"), result.ok ? "Log verified." : "The log chain is broken.", result.ok ? "ok" : "error");
          await openAudit();
        } catch (error) {
          ui().setStatus($("audit-status"), error.message, "error");
        }
      }));
    }
    root.appendChild(filters);
    const check = document.createElement("p");
    check.className = "meta";
    check.textContent = data.integrity
      ? ("Last check " + data.integrity.at_et + " — " + (data.integrity.ok ? "intact" : "broken") + " — " + data.integrity.checked + " entries")
      : "No integrity check yet.";
    root.appendChild(check);
    const list = document.createElement("div");
    list.className = "history-log";
    root.appendChild(list);
    drawAudit(list, data.entries || []);
  }

  function drawAudit(root, entries) {
    root.innerHTML = "";
    entries.forEach(function (item) {
      const line = document.createElement("p");
      line.textContent = [item.ts_et, item.actor, item.actor_role, item.action, item.object_type, item.object_id].filter(Boolean).join(" — ");
      root.appendChild(line);
    });
  }

  async function downloadAudit(path) {
    const headers = {};
    if (ui().state && ui().state.token) headers.Authorization = "Bearer " + ui().state.token;
    const response = await fetch(path, { headers: headers, credentials: "include" });
    if (!response.ok) return;
    const blob = await response.blob();
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = path.indexOf(".pdf") >= 0 ? "audit.pdf" : "audit.csv";
    link.click();
  }

  let settingsPaint = 0;

  async function renderSettings() {
    const root = $("settings-compliance");
    if (!root || !ui()) return;
    const paint = ++settingsPaint;
    root.innerHTML = "";
    let data;
    try {
      data = await ui().api("/compliance/settings");
    } catch (error) {
      return;
    }
    if (paint !== settingsPaint) return;
    root.innerHTML = "";
    const title = document.createElement("h3");
    title.textContent = "Exclusion screening and audit log";
    root.appendChild(title);
    const monthly = document.createElement("label");
    const monthlyBox = document.createElement("input");
    monthlyBox.type = "checkbox";
    monthlyBox.checked = !!data.monthly_screening_enabled;
    monthly.appendChild(monthlyBox);
    monthly.appendChild(document.createTextNode(" Monthly exclusion screening"));
    root.appendChild(monthly);
    const monthlyNote = document.createElement("p");
    monthlyNote.className = "meta";
    monthlyNote.textContent = data.monthly_detail;
    root.appendChild(monthlyNote);
    const integrity = document.createElement("label");
    const integrityBox = document.createElement("input");
    integrityBox.type = "checkbox";
    integrityBox.checked = !!data.integrity_check_enabled;
    integrity.appendChild(integrityBox);
    integrity.appendChild(document.createTextNode(" Daily audit integrity check"));
    root.appendChild(integrity);
    const integrityNote = document.createElement("p");
    integrityNote.className = "meta";
    integrityNote.textContent = data.integrity_detail;
    root.appendChild(integrityNote);
    const drive = document.createElement("p");
    drive.className = "meta";
    drive.textContent = "Daily audit copy: " + data.drive_status + ". " + data.drive_detail;
    root.appendChild(drive);
    const folder = document.createElement("label");
    folder.textContent = "Shared Drive folder id";
    const folderInput = document.createElement("input");
    folderInput.value = data.drive_folder_id || "";
    folderInput.autocomplete = "off";
    folderInput.spellcheck = false;
    folder.appendChild(folderInput);
    root.appendChild(folder);
    const folderHelp = document.createElement("p");
    folderHelp.className = "meta";
    folderHelp.textContent = "Paste the id of the Shared Drive folder for the daily audit copy. Leave it blank to turn the copy off. Do not use a personnel folder.";
    root.appendChild(folderHelp);
    const sam = document.createElement("p");
    sam.className = "meta";
    sam.textContent = "SAM: " + data.sam_status;
    root.appendChild(sam);
    const officials = document.createElement("p");
    officials.className = "meta";
    officials.textContent = data.officials || "";
    root.appendChild(officials);
    const twoStep = document.createElement("p");
    twoStep.className = "meta";
    twoStep.textContent = data.two_step || "";
    root.appendChild(twoStep);
    const glass = document.createElement("p");
    glass.className = "meta";
    glass.textContent = data.break_glass || "";
    root.appendChild(glass);
    const idleLabel = document.createElement("label");
    idleLabel.appendChild(document.createTextNode("Sign out after "));
    const idleInput = document.createElement("input");
    idleInput.type = "number";
    idleInput.min = "5";
    idleInput.max = "60";
    idleInput.value = String(data.idle_minutes || 15);
    idleInput.style.width = "4.5rem";
    idleInput.style.margin = "0 0.35rem";
    idleLabel.appendChild(idleInput);
    idleLabel.appendChild(document.createTextNode(" minutes of inactivity"));
    root.appendChild(idleLabel);
    root.appendChild(button("Save compliance settings", "primary", async function () {
      try {
        await ui().api("/compliance/settings", {
          method: "PUT",
          json: {
            monthly_screening_enabled: monthlyBox.checked,
            integrity_check_enabled: integrityBox.checked,
            drive_folder_id: folderInput.value.trim(),
            idle_minutes: Number(idleInput.value),
          },
        });
        ui().setStatus($("settings-status"), "Compliance settings saved. Nothing ran.", "ok");
        await renderSettings();
      } catch (error) {
        ui().setStatus($("settings-status"), error.message, "error");
      }
    }));
    const backup = document.createElement("p");
    backup.className = "meta";
    backup.style.whiteSpace = "pre-line";
    backup.textContent = data.backup_status || "";
    root.appendChild(backup);
    const backupResult = document.createElement("p");
    backupResult.className = "status";
    const backupButton = button("Run backup now", "ghost", async function () {
      backupResult.textContent = "Running…";
      backupResult.className = "status";
      try {
        await ui().api("/compliance/backup", { method: "POST" });
        backupResult.className = "status";
        backupResult.textContent = "Backup copied. No email was sent.";
        await renderSettings();
      } catch (error) {
        backupResult.className = "status error";
        backupResult.textContent = error.message || "Backup did not run.";
        await renderSettings();
      }
    });
    root.appendChild(backupButton);
    root.appendChild(backupResult);
    const restoreResult = document.createElement("p");
    restoreResult.className = "status";
    const restoreButton = button("Run restore test", "ghost", async function () {
      restoreResult.textContent = "Running…";
      restoreResult.className = "status";
      try {
        await ui().api("/compliance/restore-test", { method: "POST" });
        restoreResult.className = "status";
        restoreResult.textContent = "Restore test passed. No email was sent.";
        await renderSettings();
      } catch (error) {
        restoreResult.className = "status error";
        restoreResult.textContent = error.message || "Restore test did not pass.";
        await renderSettings();
      }
    });
    root.appendChild(restoreButton);
    root.appendChild(restoreResult);
    if (window.clyLobby && window.clyLobby.renderSettings) window.clyLobby.renderSettings();
  }

  const screeningHome = $("btn-screening-home");
  if (screeningHome) screeningHome.addEventListener("click", function () { window.location.hash = ""; });
  const auditHome = $("btn-audit-home");
  if (auditHome) auditHome.addEventListener("click", function () { window.location.hash = ""; });

  window.clyCompliance = { openScreening: openScreening, paintShell: paintShell, openAudit: openAudit, renderSettings: renderSettings };
})();
