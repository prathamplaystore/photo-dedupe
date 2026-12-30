/* photodedupe local web UI — 100% offline vanilla JS */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  // Bootstrap session token from meta tag or ?token= and strip URL bar.
  function initToken() {
    const meta = document.querySelector('meta[name="photodedupe-token"]');
    const params = new URLSearchParams(window.location.search);
    const fromUrl = params.get("token");
    const token = (meta && meta.getAttribute("content")) || fromUrl || "";
    if (fromUrl) {
      params.delete("token");
      const clean = window.location.pathname + (params.toString() ? "?" + params.toString() : "");
      window.history.replaceState({}, "", clean);
    }
    return token;
  }

  const SESSION_TOKEN = initToken();

  const state = {
    step: 1,
    folders: [""],
    foldersHydrated: false,
    appState: null,
    settings: { similarity_distance: 7, workers: 8, near_matching_enabled: true },
    draftSettings: { similarity_distance: 7, workers: 8, near_matching_enabled: true },
    filter: "all",
    groups: [],
    pageOffset: 0,
    pageLimit: 50,
    groupTotal: 0,
    currentIndex: 0,
    quarantinePlan: null,
    quarantineView: "plan", // 'plan' | 'done' | 'undone'
    lastApplyResult: null,
    lastUndoResult: null,
    activeUndoBatch: null,
    pendingBulkStrategy: null,
    pendingBulkSource: null, // 'review' | 'quarantine'
    pollTimer: null,
  };

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n} B`;
    const units = ["KB", "MB", "GB", "TB"];
    let val = n / 1024;
    for (const unit of units) {
      if (val < 1024 || unit === "TB") {
        return `${val >= 100 ? val.toFixed(0) : val.toFixed(1)} ${unit}`;
      }
      val /= 1024;
    }
    return `${val.toFixed(1)} TB`;
  }

  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function api(method, path, body) {
    const headers = {};
    if (SESSION_TOKEN) {
      headers["X-Session-Token"] = SESSION_TOKEN;
    }
    const opts = { method, headers, credentials: "same-origin" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      data = {};
    }
    if (!res.ok) {
      const err = new Error(data.error || `Request failed (${res.status}).`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function showGlobalBanner(msg) {
    const el = $("global-banner");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function setInlineError(id, msg) {
    const el = $(id);
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  // --- Navigation -----------------------------------------------------------

  function goToStep(stepNum) {
    state.step = stepNum;
    document.querySelectorAll(".screen").forEach((s, idx) => {
      s.classList.toggle("active", idx + 1 === stepNum);
    });
    document.querySelectorAll(".step-btn").forEach((btn) => {
      const n = Number(btn.dataset.step);
      btn.classList.toggle("active", n === stepNum);
      btn.classList.toggle("done", n < stepNum);
    });

    updateStickyBar();

    if (stepNum === 2) {
      refreshScanStatus();
      startPolling();
    } else {
      stopPolling();
    }
    if (stepNum === 3) {
      loadGroups();
    }
    if (stepNum === 4) {
      loadQuarantinePlan();
    }
  }

  function updateStickyBar() {
    const bar = $("sticky-bar");
    const counts = (state.appState && state.appState.counts) || {};
    const show = state.step === 3 && (counts.groups || 0) > 0;
    bar.classList.toggle("hidden", !show);
    if (!show) return;

    const plan = state.quarantinePlan;
    const copies = plan ? plan.total_files : 0;
    const bytes = plan ? plan.total_bytes : 0;
    const copyWord = copies === 1 ? "copy" : "copies";
    $("sticky-count").textContent = `${copies} ${copyWord} approved to quarantine`;
    $("sticky-space").textContent = `${formatBytes(bytes)} to free · Nothing deleted`;
    $("go-quarantine-plan-btn").disabled = copies === 0;
  }

  // --- State & Step 1 -------------------------------------------------------

  async function refreshState() {
    const data = await api("GET", "/api/state");
    state.appState = data;
    state.settings = data.settings || state.settings;

    const roots = data.scan_roots || [];
    if (!state.foldersHydrated) {
      state.foldersHydrated = true;
      const userAlreadyTyped = state.folders.some((f) => (f || "").trim().length > 0);
      if (!userAlreadyTyped) {
        if (roots.length > 0) {
          state.folders = roots.map((r) => r.path || "");
        } else {
          state.folders = [""];
        }
        renderFolderList();
      }
    }

    const counts = data.counts || {};
    if (counts.groups > 0) {
      $("resume-review-text").textContent =
        `Saved scan has ${counts.groups} duplicate ${counts.groups === 1 ? "group" : "groups"} (${formatBytes(counts.total_wasted_bytes)} found).`;
      $("resume-review-row").classList.remove("hidden");
    } else {
      $("resume-review-row").classList.add("hidden");
    }

    $("count-all").textContent = String(counts.groups || 0);
    $("count-exact").textContent = String(counts.exact_groups || 0);
    $("count-similar").textContent = String(counts.similar_groups || 0);

    const batch = data.last_batch;
    if (batch && !batch.undone_at && (batch.file_count || 0) > 0) {
      state.activeUndoBatch = batch;
    } else {
      state.activeUndoBatch = null;
    }

    try {
      state.quarantinePlan = await api("GET", "/api/quarantine/plan");
    } catch (_) {
      state.quarantinePlan = null;
    }
    updateStickyBar();
    return data;
  }

  const MAX_FOLDERS = 10;

  function renderFolderList() {
    const container = $("folder-list");
    container.classList.toggle("single", state.folders.length === 1);
    container.innerHTML = "";

    state.folders.forEach((pathVal, idx) => {
      const card = document.createElement("div");
      card.className = "folder-card";

      const subtitle =
        idx === 0
          ? "Main library"
          : idx === 1
          ? "Backup or external drive"
          : "Extra folder or drive";
      const placeholder =
        idx === 0
          ? "e.g. C:\\Users\\You\\Pictures or /Users/you/Pictures"
          : "e.g. F:\\Backup or /Volumes/Backup";
      const removeBtn =
        state.folders.length > 1
          ? `<button type="button" class="btn btn-ghost btn-sm remove-folder-btn" data-idx="${idx}">Remove</button>`
          : "";

      card.innerHTML = `
        <div class="folder-card-head">
          <span class="folder-label">Folder ${idx + 1} · ${subtitle}</span>
          <div class="btn-row">
            ${removeBtn}
            <button type="button" class="btn btn-secondary btn-sm pick-folder-btn" data-idx="${idx}">Choose folder…</button>
          </div>
        </div>
        <label class="sr-only" for="folder-input-${idx}">Folder ${idx + 1} path</label>
        <input type="text" class="path-input folder-path-input" id="folder-input-${idx}" data-idx="${idx}" value="${escapeHtml(pathVal)}" placeholder="${escapeHtml(placeholder)}" autocomplete="off" />
        <div class="folder-card-foot">Includes subfolders · Read-only</div>
      `;
      container.appendChild(card);
    });

    container.querySelectorAll(".folder-path-input").forEach((input) => {
      input.addEventListener("input", () => {
        const i = Number(input.dataset.idx);
        state.folders[i] = input.value;
      });
    });

    container.querySelectorAll(".pick-folder-btn").forEach((btn) => {
      btn.addEventListener("click", () => pickFolderAt(Number(btn.dataset.idx)));
    });

    container.querySelectorAll(".remove-folder-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const i = Number(btn.dataset.idx);
        if (state.folders.length > 1) {
          state.folders.splice(i, 1);
          renderFolderList();
        }
      });
    });

    $("add-folder-btn").disabled = state.folders.length >= MAX_FOLDERS;
  }

  async function pickFolderAt(idx) {
    setInlineError("step1-error", "");
    const beforeLen = state.folders.length;
    try {
      const res = await api("POST", "/api/pick-folder", {});
      if (res.path) {
        if (idx < state.folders.length && state.folders.length === beforeLen) {
          state.folders[idx] = res.path;
        } else if (state.folders.length < MAX_FOLDERS) {
          state.folders.push(res.path);
        }
        renderFolderList();
      } else if (res.unsupported) {
        setInlineError(
          "step1-error",
          "Folder picker window isn't available here. Paste or type the folder path directly in the box."
        );
      }
    } catch (err) {
      setInlineError("step1-error", err.message);
    }
  }

  async function startScan() {
    setInlineError("step1-error", "");
    const drives = [];
    state.folders.forEach((raw) => {
      const trimmed = (raw || "").trim();
      if (trimmed) {
        const label = `drive_${String.fromCharCode(97 + drives.length)}`;
        drives.push({ label, path: trimmed });
      }
    });

    if (drives.length === 0) {
      setInlineError("step1-error", "Choose at least one photo folder before starting the scan.");
      return;
    }
    try {
      const snap = await api("POST", "/api/scan/start", { drives });
      renderScanStatus(snap);
      goToStep(2);
    } catch (err) {
      setInlineError("step1-error", err.message);
    }
  }

  // --- Step 2: Scan Progress ------------------------------------------------

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(refreshScanStatus, 500);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  async function refreshScanStatus() {
    try {
      const snap = await api("GET", "/api/scan/status");
      renderScanStatus(snap);
      if (snap.state === "completed") {
        stopPolling();
        await refreshState();
      } else if (snap.state === "idle" || snap.state === "error") {
        stopPolling();
      }
    } catch (_) {
      stopPolling();
    }
  }

  function renderScanStatus(snap) {
    if (!snap) return;
    const stages = snap.stages || [];
    stages.forEach((st) => {
      const row = document.querySelector(`.stage-row[data-stage="${st.id}"]`);
      if (!row) return;
      row.classList.remove("running", "done", "paused");
      if (st.status === "running") row.classList.add("running");
      if (st.status === "done") row.classList.add("done");
      if (st.status === "paused") row.classList.add("paused");

      const dot = row.querySelector(".stage-dot");
      dot.textContent = st.status === "done" ? "✓" : st.status === "running" ? "●" : st.status === "paused" ? "‖" : "○";

      const statusEl = row.querySelector(".stage-status");
      let pct = 0;
      if (st.status === "done") {
        pct = 100;
        statusEl.textContent = st.detail || "Done";
      } else if (st.status === "waiting") {
        pct = 0;
        statusEl.textContent = "Waiting…";
      } else {
        if (st.total && st.total > 0) {
          pct = Math.min(100, Math.round((st.done / st.total) * 100));
          statusEl.textContent = `${st.detail || "Working"} (${st.done.toLocaleString()} / ${st.total.toLocaleString()})`;
        } else {
          pct = st.done > 0 ? 55 : 15;
          statusEl.textContent = st.detail || `${st.done.toLocaleString()} found`;
        }
      }
      row.querySelector(".progress-fill").style.width = `${pct}%`;
    });

    const isDisconnected = snap.state === "disconnected" || snap.state === "error";
    $("drive-error-banner").classList.toggle("hidden", !isDisconnected);
    if (isDisconnected) {
      $("drive-error-text").textContent = snap.error || "Scan paused safely. Click Resume to continue.";
    }

    const pauseBtn = $("pause-resume-btn");
    const contBtn = $("continue-review-btn");

    if (snap.state === "completed") {
      $("scan-heading").textContent = "Scan complete";
      $("scan-meta-text").textContent = "Read-only scan finished — 0 files changed.";
      pauseBtn.textContent = "Pause";
      pauseBtn.disabled = true;
      contBtn.disabled = false;
    } else if (snap.state === "paused" || snap.state === "disconnected") {
      $("scan-heading").textContent = snap.state === "disconnected" ? "Drive disconnected — scan paused" : "Scan paused";
      $("scan-meta-text").textContent = "Progress saved locally. Resume anytime.";
      pauseBtn.textContent = "Resume";
      pauseBtn.disabled = false;
      contBtn.disabled = true;
    } else if (snap.state === "running") {
      $("scan-heading").textContent = "Scanning your folders (read-only)";
      $("scan-meta-text").textContent = "Read-only scan in progress — 0 files changed.";
      pauseBtn.textContent = "Pause";
      pauseBtn.disabled = false;
      contBtn.disabled = true;
    } else {
      $("scan-heading").textContent = "Ready to scan";
      pauseBtn.disabled = true;
      contBtn.disabled = !(state.appState && state.appState.counts && state.appState.counts.groups > 0);
    }
  }

  async function togglePauseResume() {
    const snap = await api("GET", "/api/scan/status");
    if (snap.state === "running") {
      const next = await api("POST", "/api/scan/pause", {});
      renderScanStatus(next);
    } else if (snap.state === "paused" || snap.state === "disconnected") {
      const next = await api("POST", "/api/scan/resume", {});
      renderScanStatus(next);
      startPolling();
    }
  }

  // --- Step 3: Focus Card Review --------------------------------------------

  async function loadGroups(targetIndex) {
    await refreshState();
    const desired = typeof targetIndex === "number" ? Math.max(0, targetIndex) : state.currentIndex;
    const pageStart = Math.floor(desired / state.pageLimit) * state.pageLimit;
    const res = await api(
      "GET",
      `/api/groups?filter=${encodeURIComponent(state.filter)}&offset=${pageStart}&limit=${state.pageLimit}`
    );
    state.groupTotal = res.total || 0;
    state.pageOffset = pageStart;
    state.groups = res.groups || [];
    if (state.groupTotal > 0 && desired >= state.groupTotal) {
      const clamped = state.groupTotal - 1;
      const clampedPage = Math.floor(clamped / state.pageLimit) * state.pageLimit;
      if (clampedPage !== pageStart) {
        const res2 = await api(
          "GET",
          `/api/groups?filter=${encodeURIComponent(state.filter)}&offset=${clampedPage}&limit=${state.pageLimit}`
        );
        state.pageOffset = clampedPage;
        state.groups = res2.groups || [];
      }
      state.currentIndex = clamped;
    } else {
      state.currentIndex = Math.max(0, desired);
    }
    renderReview();
  }

  async function jumpToGroupIndex(nextIndex) {
    if (nextIndex < 0 || nextIndex >= state.groupTotal) return;
    if (nextIndex < state.pageOffset || nextIndex >= state.pageOffset + state.groups.length) {
      await loadGroups(nextIndex);
    } else {
      state.currentIndex = nextIndex;
      renderReview();
    }
  }

  function currentGroup() {
    const localIdx = state.currentIndex - state.pageOffset;
    if (localIdx < 0 || localIdx >= state.groups.length) return null;
    return state.groups[localIdx];
  }

  function renderReview() {
    const counts = (state.appState && state.appState.counts) || {};
    const totalAll = counts.groups || 0;
    $("review-empty-state").classList.toggle("hidden", totalAll > 0);
    $("review-main-view").classList.toggle("hidden", totalAll === 0);
    updateStickyBar();
    if (totalAll === 0) return;

    document.querySelectorAll(".filter-pill").forEach((pill) => {
      pill.classList.toggle("active", pill.dataset.filter === state.filter);
    });

    // Bulk panel
    const exactCount = counts.exact_groups || 0;
    const similarCount = counts.similar_groups || 0;
    $("bulk-exact-row").classList.toggle("hidden", exactCount === 0);
    $("bulk-similar-row").classList.toggle("hidden", similarCount === 0);
    $("bulk-panel").classList.toggle("hidden", exactCount === 0 && similarCount === 0);

    const plan = state.quarantinePlan;
    const approvedExact = plan && plan.breakdown ? plan.breakdown.exact_groups : 0;
    const allExactApproved = exactCount > 0 && approvedExact >= exactCount;
    $("bulk-exact-text").innerHTML = allExactApproved
      ? `<strong>${exactCount} exact ${exactCount === 1 ? "group" : "groups"}</strong> approved (keeping the best copy in each).`
      : `<strong>${exactCount} exact ${exactCount === 1 ? "group" : "groups"}</strong> are byte-for-byte identical.`;
    $("bulk-exact-btn").textContent = allExactApproved ? "Exact copies approved ✓ (undo)" : `Approve all ${exactCount} exact`;
    $("bulk-exact-btn").classList.toggle("btn-active", allExactApproved);

    const activeStrat = plan ? plan.similar_strategy : null;
    const approvedSimilar = plan && plan.breakdown ? plan.breakdown.similar_groups : 0;
    if (approvedSimilar > 0 && activeStrat === "keep_original") {
      $("bulk-similar-text").innerHTML =
        `<strong>${similarCount} smaller &amp; similar ${similarCount === 1 ? "group" : "groups"}</strong> — keeping originals, quarantining smaller copies.`;
    } else if (approvedSimilar > 0 && activeStrat === "keep_smaller") {
      $("bulk-similar-text").innerHTML =
        `<strong>${similarCount} smaller &amp; similar ${similarCount === 1 ? "group" : "groups"}</strong> — keeping smaller copies, quarantining originals.`;
    } else {
      $("bulk-similar-text").innerHTML =
        `<strong>${similarCount} smaller &amp; similar ${similarCount === 1 ? "group" : "groups"}</strong> — pick one to bulk-approve:`;
    }

    $("bulk-keep-originals-btn").classList.toggle("btn-active", activeStrat === "keep_original");
    $("bulk-keep-smaller-btn").classList.toggle("btn-active", activeStrat === "keep_smaller");

    const g = currentGroup();
    const hasFiltered = Boolean(g && state.groupTotal > 0);
    $("focus-stage").classList.toggle("hidden", !hasFiltered);
    $("filter-empty-note").classList.toggle("hidden", hasFiltered);
    if (!hasFiltered) {
      $("group-counter").textContent = "Group 0 of 0";
      $("prev-group-btn").disabled = true;
      $("next-group-btn").disabled = true;
      return;
    }

    $("group-counter").textContent = `Group ${state.currentIndex + 1} of ${state.groupTotal}`;
    $("prev-group-btn").disabled = state.currentIndex === 0;
    $("footer-prev-btn").disabled = state.currentIndex === 0;
    $("next-group-btn").disabled = state.currentIndex >= state.groupTotal - 1;
    $("footer-next-btn").textContent =
      state.currentIndex >= state.groupTotal - 1 ? "Approve & finalize →" : "Approve & next →";

    const keeper = g.members.find((m) => m.is_selected_keep) || g.members[0];
    $("group-title").textContent = keeper ? keeper.filename : `Group ${g.group_id}`;
    $("group-match-tag").textContent =
      g.match_type === "exact"
        ? `Exact copy · ${formatBytes(g.wasted_bytes)} to free`
        : `Smaller & similar · ${formatBytes(g.wasted_bytes)} to free`;

    const decTag = $("group-decision-tag");
    decTag.classList.remove("hidden", "approved", "skipped");
    if (g.decision_status === "approved") {
      decTag.textContent = "Approved";
      decTag.classList.add("approved");
    } else if (g.decision_status === "skipped") {
      decTag.textContent = "Skipped — keeping all copies";
      decTag.classList.add("skipped");
    } else {
      decTag.classList.add("hidden");
    }

    $("skip-group-btn").textContent = g.decision_status === "skipped" ? "Include group again" : "Skip group";
    $("approve-group-btn").textContent = g.decision_status === "approved" ? "Approved ✓" : "Approve group";
    $("approve-group-btn").classList.toggle("btn-active", g.decision_status === "approved");

    const reasons = (g.keeper_reasons || []).join(" · ");
    $("group-why-note").textContent =
      g.decision_status === "skipped"
        ? "This group is skipped — all copies stay untouched."
        : reasons
        ? `Suggested keeper: ${reasons}.`
        : "Suggested keeper based on file details and folder location.";

    // Pin selected keeper first so comparison stays steady across 2 or 3+ copies.
    const ordered = [...g.members].sort((a, b) => (b.is_selected_keep ? 1 : 0) - (a.is_selected_keep ? 1 : 0));
    const grid = $("compare-grid");
    grid.innerHTML = "";

    ordered.forEach((m) => {
      const skipped = g.decision_status === "skipped";
      const isKeep = !skipped && m.is_selected_keep;
      const card = document.createElement("div");
      card.className = "photo-card " + (skipped ? "is-skipped" : isKeep ? "is-keep" : "is-quarantine");

      const badgeClass = skipped ? "skipped" : isKeep ? "keep" : "quarantine";
      const badgeText = skipped ? "Kept (skipped)" : isKeep ? "Keep" : "Move to quarantine";
      const cuesHtml = (m.cues || [])
        .map((c) => `<span class="cue-chip">${escapeHtml(c)}</span>`)
        .join("");

      const footerHtml = skipped
        ? `<span class="keep-note">Staying untouched</span>`
        : isKeep
        ? `<span class="keep-note">✓ Staying in its original folder</span>`
        : `<span class="keep-note">Moves to _duplicates_review</span>
           <button type="button" class="btn btn-secondary btn-sm keep-instead-btn" data-path="${escapeHtml(m.path)}">Keep this instead</button>`;

      card.innerHTML = `
        <div class="card-badge-row">
          <span class="status-badge ${badgeClass}">${badgeText}</span>
          <span class="size-label">${formatBytes(m.size_bytes)}</span>
        </div>
        <div class="photo-mat">
          <img src="${escapeHtml(m.thumb_url)}" alt="${escapeHtml(m.filename)}" loading="lazy" />
          <span class="mat-size-pill">${formatBytes(m.size_bytes)}</span>
        </div>
        <div>
          <div class="file-title">${escapeHtml(m.filename)}</div>
          <div class="file-path">${escapeHtml(m.path)}</div>
        </div>
        <div class="cue-list">${cuesHtml}</div>
        <div class="card-footer-action">${footerHtml}</div>
      `;
      grid.appendChild(card);
    });

    grid.querySelectorAll(".keep-instead-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api("POST", `/api/groups/${encodeURIComponent(g.group_key)}/decision`, {
          status: "approved",
          keep_path: btn.dataset.path,
        });
        await loadGroups();
      });
    });
  }

  async function saveCurrentGroupDecision(status, advance) {
    const g = currentGroup();
    if (!g) return;
    await api("POST", `/api/groups/${encodeURIComponent(g.group_key)}/decision`, {
      status,
      keep_path: g.selected_keep,
    });
    if (advance) {
      if (state.currentIndex < state.groupTotal - 1) {
        await loadGroups(state.currentIndex + 1);
      } else {
        await refreshState();
        goToStep(4);
      }
    } else {
      await loadGroups(state.currentIndex);
    }
  }

  // --- Bulk Double-Confirmation Modal ---------------------------------------

  async function openSimilarConfirmModal(strategy, source) {
    try {
      const preview = await api("POST", "/api/groups/bulk", {
        match_type: "similar",
        action: "preview",
        strategy,
      });
      state.pendingBulkStrategy = strategy;
      state.pendingBulkSource = source;

      const n = preview.group_count || 0;
      const keptBytes = formatBytes(preview.kept_bytes || 0);
      const qCount = preview.quarantine_count || 0;
      const qBytes = formatBytes(preview.quarantine_bytes || 0);

      if (strategy === "keep_original") {
        $("confirm-modal-title").textContent = `Confirm: Keep all ${n} originals?`;
        $("modal-kept-text").innerHTML =
          `<strong>${preview.kept_count} full-size originals</strong> (${keptBytes}) stay untouched in your folders.`;
        $("modal-quarantined-text").innerHTML =
          `<strong>${qCount} smaller / compressed copies</strong> (${qBytes}) will be queued for <span class="mono">_duplicates_review</span>.`;
        $("modal-confirm-btn").textContent = "Confirm: Keep all originals";
      } else {
        $("confirm-modal-title").textContent = `Confirm: Keep all ${n} smaller / compressed copies?`;
        $("modal-kept-text").innerHTML =
          `<strong>${preview.kept_count} smaller / compressed copies</strong> (${keptBytes}) stay in your folders.`;
        $("modal-quarantined-text").innerHTML =
          `<strong>${qCount} full-size originals</strong> (${qBytes}) will be queued for <span class="mono">_duplicates_review</span> (reversible with Undo).`;
        $("modal-confirm-btn").textContent = "Confirm: Keep all smaller copies";
      }
      const manualNote = $("modal-manual-note");
      const manualCount = preview.manual_preserved || 0;
      if (manualCount > 0) {
        manualNote.textContent =
          `Your ${manualCount} hand-picked ${manualCount === 1 ? "group stays" : "groups stay"} untouched.`;
        manualNote.classList.remove("hidden");
      } else {
        manualNote.classList.add("hidden");
      }
      $("modal-confirm-btn").disabled = n === 0;
      $("confirm-modal").classList.remove("hidden");
    } catch (err) {
      showGlobalBanner(err.message);
    }
  }

  function closeConfirmModal() {
    state.pendingBulkStrategy = null;
    state.pendingBulkSource = null;
    $("confirm-modal").classList.add("hidden");
  }

  async function confirmSimilarBulk() {
    if (!state.pendingBulkStrategy) return;
    const strategy = state.pendingBulkStrategy;
    const source = state.pendingBulkSource;
    closeConfirmModal();
    try {
      await api("POST", "/api/groups/bulk", {
        match_type: "similar",
        strategy,
        confirmed: true,
      });
      state.quarantineView = "plan";
      if (source === "quarantine") {
        await loadQuarantinePlan();
      } else {
        await loadGroups();
      }
    } catch (err) {
      showGlobalBanner(err.message);
    }
  }

  // --- Step 4: Quarantine & Undo --------------------------------------------

  async function loadQuarantinePlan() {
    setInlineError("step4-error", "");
    await refreshState();
    renderQuarantine();
  }

  function renderQuarantine() {
    $("quarantine-plan-view").classList.toggle("hidden", state.quarantineView !== "plan");
    $("quarantine-done-view").classList.toggle("hidden", state.quarantineView !== "done");
    $("quarantine-undone-view").classList.toggle("hidden", state.quarantineView !== "undone");

    const undoBatch = state.activeUndoBatch;
    const showLastBatch = Boolean(undoBatch && state.quarantineView === "plan");
    $("last-batch-banner").classList.toggle("hidden", !showLastBatch);
    if (showLastBatch) {
      const n = undoBatch.file_count || 0;
      const word = n === 1 ? "copy" : "copies";
      $("last-batch-title").textContent =
        `Last quarantine batch (#${undoBatch.batch_id}): ${n} ${word} (${formatBytes(undoBatch.total_bytes || 0)})`;
      $("last-batch-sub").textContent =
        `Saved in ${undoBatch.quarantine_root} — Undo anytime even after refreshing or restarting.`;
    }

    const plan = state.quarantinePlan;
    if (state.quarantineView === "plan" && plan) {
      const b = plan.breakdown || {};
      const copies = plan.total_files || 0;
      $("plan-copies-count").textContent = `${copies} ${copies === 1 ? "copy" : "copies"}`;
      $("plan-space-freed").textContent = formatBytes(plan.total_bytes || 0);
      $("plan-skipped-note").textContent =
        b.skipped_groups > 0
          ? `${b.skipped_groups} skipped ${b.skipped_groups === 1 ? "group" : "groups"} left untouched`
          : "All approved groups ready";
      const roots = plan.quarantine_roots || [];
      $("plan-dest-path").textContent = roots.length ? roots.join(" · ") : "Inside each source drive";
      $("move-to-quarantine-btn").disabled = copies === 0;

      const strat = plan.similar_strategy;
      const similarDesc =
        strat === "keep_smaller"
          ? `Keep smaller copies · Move ${b.similar_files || 0} originals to <span class="mono">_duplicates_review</span>`
          : strat === "custom"
          ? `Custom per-group picks · Move ${b.similar_files || 0} to <span class="mono">_duplicates_review</span>`
          : `Keep originals · Move ${b.similar_files || 0} smaller copies to <span class="mono">_duplicates_review</span>`;

      $("plan-table-body").innerHTML = `
        <tr>
          <td><strong>Exact copies</strong> (photos &amp; videos)</td>
          <td>${b.exact_groups || 0}</td>
          <td>Keep 1 original · Move ${b.exact_files || 0} to <span class="mono">_duplicates_review</span></td>
          <td>${formatBytes(b.exact_bytes || 0)}</td>
        </tr>
        <tr>
          <td><strong>Smaller &amp; similar copies</strong> (photos)</td>
          <td>${b.similar_groups || 0}</td>
          <td>${similarDesc}</td>
          <td>${formatBytes(b.similar_bytes || 0)}</td>
        </tr>
        <tr>
          <td><strong>Skipped groups</strong></td>
          <td>${b.skipped_groups || 0}</td>
          <td>Kept untouched in original folders</td>
          <td>0 B</td>
        </tr>
      `;
    }

    if (state.quarantineView === "done" && state.lastApplyResult) {
      const r = state.lastApplyResult;
      const icon = $("confirm-icon");
      const heading = $("confirm-heading");
      const warnings = r.manifest_warnings || [];
      const hasMoved = (r.moved || 0) > 0;
      icon.classList.toggle("confirm-ok", hasMoved && !r.errors);
      icon.classList.toggle("confirm-warn", !hasMoved || Boolean(r.errors));
      icon.textContent = hasMoved && !r.errors ? "✓" : "!";

      if (!hasMoved) {
        heading.textContent = "No files were moved";
        const parts = [];
        if (r.skipped) parts.push(`${r.skipped} skipped (already moved, modified, or missing keeper)`);
        if (r.errors) parts.push(`${r.errors} could not be moved`);
        $("confirm-message").textContent =
          (parts.length ? parts.join(" · ") + ". " : "") + "Your photos were left untouched.";
        $("open-quarantine-btn").classList.add("hidden");
        $("undo-move-btn").classList.add("hidden");
        $("done-back-review-btn").classList.remove("hidden");
      } else {
        const word = r.moved === 1 ? "copy" : "copies";
        heading.textContent = r.errors
          ? "Moved copies with some warnings"
          : "Copies safely moved to quarantine";
        let extra = "";
        if (r.skipped) extra += ` ${r.skipped} skipped safely.`;
        if (r.errors) extra += ` ${r.errors} could not be moved.`;
        if (warnings.length) extra += ` ${escapeHtml(warnings[0])}`;
        $("confirm-message").innerHTML =
          `Moved ${r.moved} ${word} to <span class="mono">_duplicates_review</span> (${formatBytes(r.total_bytes)} freed). Nothing was deleted — click Undo anytime to put them back.${extra}`;
        $("open-quarantine-btn").classList.remove("hidden");
        $("undo-move-btn").classList.remove("hidden");
        $("done-back-review-btn").classList.add("hidden");
        $("open-quarantine-btn").disabled = !r.batch_id;
        $("undo-move-btn").disabled = !r.batch_id;
      }
    }

    if (state.quarantineView === "undone" && state.lastUndoResult) {
      const u = state.lastUndoResult;
      const word = u.restored === 1 ? "copy" : "copies";
      const extra =
        u.conflicts > 0
          ? ` (${u.conflicts} skipped because a different file already exists at the original spot.)`
          : " Nothing was lost.";
      $("undo-message").innerHTML =
        `Restored ${u.restored} ${word} from <span class="mono">_duplicates_review</span> to their original folders.${extra}`;
    }
  }

  async function applyQuarantine() {
    setInlineError("step4-error", "");
    $("move-to-quarantine-btn").disabled = true;
    try {
      const res = await api("POST", "/api/quarantine/apply", {});
      state.lastApplyResult = res;
      state.quarantineView = "done";
      $("quarantine-toast").classList.add("hidden");
      await refreshState();
      renderQuarantine();
    } catch (err) {
      setInlineError("step4-error", err.message);
      $("move-to-quarantine-btn").disabled = false;
    }
  }

  async function undoQuarantine(explicitBatchId) {
    const batchId =
      explicitBatchId ||
      (state.lastApplyResult && state.lastApplyResult.batch_id) ||
      (state.activeUndoBatch && state.activeUndoBatch.batch_id) ||
      null;
    try {
      const res = await api("POST", "/api/quarantine/undo", batchId ? { batch_id: batchId } : {});
      state.lastUndoResult = res;
      state.quarantineView = "undone";
      await refreshState();
      renderQuarantine();
    } catch (err) {
      setInlineError("step4-error", err.message);
      const toast = $("quarantine-toast");
      toast.textContent = err.message;
      toast.classList.remove("hidden");
    }
  }

  async function openQuarantineFolder(explicitBatchId) {
    const batchId =
      explicitBatchId ||
      (state.lastApplyResult && state.lastApplyResult.batch_id) ||
      (state.activeUndoBatch && state.activeUndoBatch.batch_id) ||
      null;
    if (!batchId) return;
    try {
      const res = await api("POST", "/api/open-folder", { batch_id: batchId });
      showGlobalBanner(`Opened ${res.opened}`);
      setTimeout(() => showGlobalBanner(""), 3500);
      const toast = $("quarantine-toast");
      toast.textContent = `Opened ${res.opened}`;
      toast.classList.remove("hidden");
    } catch (err) {
      setInlineError("step4-error", err.message);
      const toast = $("quarantine-toast");
      toast.textContent = err.message;
      toast.classList.remove("hidden");
    }
  }

  // --- Tucked-away Settings Drawer -----------------------------------------

  function renderSettingsDrawer() {
    const d = state.draftSettings;
    document.querySelectorAll("[data-setting-distance]").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.settingDistance) === Number(d.similarity_distance));
    });
    document.querySelectorAll("[data-setting-workers]").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.settingWorkers) === Number(d.workers));
    });
    document.querySelectorAll("[data-setting-near]").forEach((btn) => {
      btn.classList.toggle("active", (btn.dataset.settingNear === "true") === Boolean(d.near_matching_enabled));
    });
  }

  async function openSettingsDrawer() {
    setInlineError("settings-error", "");
    $("settings-status-note").textContent = "";
    try {
      state.settings = await api("GET", "/api/settings");
    } catch (_) {
      // Keep cached values
    }
    state.draftSettings = { ...state.settings };
    renderSettingsDrawer();
    $("settings-drawer").classList.remove("hidden");
  }

  function closeSettingsDrawer() {
    $("settings-drawer").classList.add("hidden");
  }

  async function saveSettings() {
    setInlineError("settings-error", "");
    $("save-settings-btn").disabled = true;
    $("settings-status-note").textContent = "Applying…";
    try {
      const res = await api("POST", "/api/settings", state.draftSettings);
      state.settings = res.settings;
      closeSettingsDrawer();
      if (res.regrouped) {
        showGlobalBanner("Updated photo similarity and re-grouped your scan without re-scanning.");
        setTimeout(() => showGlobalBanner(""), 4500);
        if (state.step === 3) {
          state.currentIndex = 0;
          await loadGroups();
        } else if (state.step === 4) {
          await loadQuarantinePlan();
        } else {
          await refreshState();
        }
      }
    } catch (err) {
      setInlineError("settings-error", err.message);
      $("settings-status-note").textContent = "";
    } finally {
      $("save-settings-btn").disabled = false;
    }
  }

  // --- Wire Event Listeners -------------------------------------------------

  document.querySelectorAll(".step-btn").forEach((btn) => {
    btn.addEventListener("click", () => goToStep(Number(btn.dataset.step)));
  });

  $("add-folder-btn").addEventListener("click", () => {
    if (state.folders.length < MAX_FOLDERS) {
      state.folders.push("");
      renderFolderList();
    }
  });
  $("start-scan-btn").addEventListener("click", startScan);
  $("resume-review-btn").addEventListener("click", () => goToStep(3));

  renderFolderList();

  $("pause-resume-btn").addEventListener("click", togglePauseResume);
  $("error-resume-btn").addEventListener("click", async () => {
    const next = await api("POST", "/api/scan/resume", {});
    renderScanStatus(next);
    startPolling();
  });
  $("continue-review-btn").addEventListener("click", () => goToStep(3));

  document.querySelectorAll(".filter-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      state.filter = pill.dataset.filter;
      state.currentIndex = 0;
      loadGroups();
    });
  });

  $("prev-group-btn").addEventListener("click", () => jumpToGroupIndex(state.currentIndex - 1));
  $("footer-prev-btn").addEventListener("click", () => jumpToGroupIndex(state.currentIndex - 1));
  $("next-group-btn").addEventListener("click", () => jumpToGroupIndex(state.currentIndex + 1));
  $("footer-next-btn").addEventListener("click", () => saveCurrentGroupDecision("approved", true));
  $("approve-group-btn").addEventListener("click", () => {
    const g = currentGroup();
    if (!g) return;
    saveCurrentGroupDecision(g.decision_status === "approved" ? "pending" : "approved", false);
  });
  $("skip-group-btn").addEventListener("click", () => {
    const g = currentGroup();
    if (!g) return;
    saveCurrentGroupDecision(g.decision_status === "skipped" ? "pending" : "skipped", false);
  });

  $("bulk-exact-btn").addEventListener("click", async () => {
    const counts = (state.appState && state.appState.counts) || {};
    const approvedExact =
      state.quarantinePlan && state.quarantinePlan.breakdown ? state.quarantinePlan.breakdown.exact_groups : 0;
    const action = counts.exact_groups > 0 && approvedExact >= counts.exact_groups ? "clear" : "approve";
    await api("POST", "/api/groups/bulk", { match_type: "exact", action });
    await loadGroups(state.currentIndex);
  });

  document.querySelectorAll("[data-similar-action]").forEach((btn) => {
    btn.addEventListener("click", () => openSimilarConfirmModal(btn.dataset.similarAction, "review"));
  });

  $("modal-cancel-btn").addEventListener("click", closeConfirmModal);
  $("confirm-modal").addEventListener("click", (e) => {
    if (e.target === $("confirm-modal")) closeConfirmModal();
  });
  $("modal-confirm-btn").addEventListener("click", confirmSimilarBulk);

  $("go-quarantine-plan-btn").addEventListener("click", () => {
    state.quarantineView = "plan";
    goToStep(4);
  });
  $("empty-pick-again-btn").addEventListener("click", () => goToStep(1));
  $("back-to-review-btn").addEventListener("click", () => goToStep(3));
  $("done-back-review-btn").addEventListener("click", () => {
    state.quarantineView = "plan";
    goToStep(3);
  });
  $("move-to-quarantine-btn").addEventListener("click", applyQuarantine);
  $("open-quarantine-btn").addEventListener("click", () => openQuarantineFolder());
  $("undo-move-btn").addEventListener("click", () => undoQuarantine());
  $("banner-open-quarantine-btn").addEventListener("click", () =>
    openQuarantineFolder(state.activeUndoBatch && state.activeUndoBatch.batch_id)
  );
  $("banner-undo-move-btn").addEventListener("click", () =>
    undoQuarantine(state.activeUndoBatch && state.activeUndoBatch.batch_id)
  );
  $("after-undo-review-btn").addEventListener("click", () => {
    state.quarantineView = "plan";
    goToStep(3);
  });
  $("after-undo-plan-btn").addEventListener("click", () => {
    state.quarantineView = "plan";
    loadQuarantinePlan();
  });
  $("start-new-scan-btn").addEventListener("click", () => {
    state.quarantineView = "plan";
    goToStep(1);
  });

  $("open-settings-btn").addEventListener("click", openSettingsDrawer);
  $("close-settings-btn").addEventListener("click", closeSettingsDrawer);
  $("cancel-settings-btn").addEventListener("click", closeSettingsDrawer);
  $("settings-drawer").addEventListener("click", (e) => {
    if (e.target === $("settings-drawer")) closeSettingsDrawer();
  });
  $("save-settings-btn").addEventListener("click", saveSettings);

  document.querySelectorAll("[data-setting-distance]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.draftSettings.similarity_distance = Number(btn.dataset.settingDistance);
      renderSettingsDrawer();
    });
  });
  document.querySelectorAll("[data-setting-workers]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.draftSettings.workers = Number(btn.dataset.settingWorkers);
      renderSettingsDrawer();
    });
  });
  document.querySelectorAll("[data-setting-near]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.draftSettings.near_matching_enabled = btn.dataset.settingNear === "true";
      renderSettingsDrawer();
    });
  });

  $("quit-app-btn").addEventListener("click", async () => {
    try {
      await api("POST", "/api/shutdown", {});
      showGlobalBanner("photodedupe has stopped safely. You can close this browser tab.");
    } catch (_) {
      showGlobalBanner("Server stopped. You can close this tab.");
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeConfirmModal();
      closeSettingsDrawer();
      return;
    }
    if (state.step === 3 && $("confirm-modal").classList.contains("hidden") && $("settings-drawer").classList.contains("hidden")) {
      if (e.target && ["INPUT", "TEXTAREA"].includes(e.target.tagName)) return;
      if (e.key === "ArrowLeft" && state.currentIndex > 0) {
        jumpToGroupIndex(state.currentIndex - 1);
      } else if (e.key === "ArrowRight" && state.currentIndex < state.groupTotal - 1) {
        jumpToGroupIndex(state.currentIndex + 1);
      }
    }
  });

  // Boot
  refreshState().then((data) => {
    if (data && data.scan_status && data.scan_status.state === "running") {
      goToStep(2);
    }
  }).catch((err) => {
    showGlobalBanner(err.message || "Could not connect to local photodedupe server.");
  });
})();
