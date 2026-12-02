(() => {
  const DIRECTION_META = {
    up: { label: "Going Up", arrow: "▲" },
    down: { label: "Going Down", arrow: "▼" },
    idle: { label: "Idle", arrow: "●" },
    unavailable: { label: "Lift Unavailable", arrow: "⚠" },
    maintenance: { label: "Lift Unavailable", arrow: "⚠" },
  };

  const PROFILE_KEY = "lt_resident_profile_v1";
  const HOSTEL_WINGS_MAP = {
    "HB 1": ["C Wing", "D Wing"],
    "HB 2": ["C Wing", "D Wing"],
    "HB 3": ["C Wing", "D Wing"],
    "HB 4": ["C Wing", "D Wing"],
    "HB 5": ["C Wing", "D Wing"],
    "HB 6": ["C Wing", "D Wing"],
  };

  let appState = null;
  let serverOffsetMs = 0;
  let selectedLocation = null; // null until user picks "ground" or "room"
  let cooldownUntilMs = 0;
  let activeEventSource = null;

  let residentProfile = loadProfile();

  // Modal draft state
  let draftLiftId = 1;
  let draftFloor = "G";
  let draftDirection = "up";

  const els = {
    chooseGroundBtn: document.getElementById("chooseGroundBtn"),
    chooseRoomBtn: document.getElementById("chooseRoomBtn"),
    recommendedCardContainer: document.getElementById("recommendedCardContainer"),
    allLiftsSectionTitle: document.getElementById("allLiftsSectionTitle"),
    allLiftsGrid: document.getElementById("allLiftsGrid"),
    cooldownHint: document.getElementById("cooldownHint"),
    connectionBadge: document.getElementById("connectionBadge"),
    connectionText: document.getElementById("connectionText"),
    themeToggleBtn: document.getElementById("themeToggleBtn"),
    // Report modal
    reportModal: document.getElementById("reportModal"),
    closeReportModal: document.getElementById("closeReportModal"),
    cancelReportBtn: document.getElementById("cancelReportBtn"),
    reportForm: document.getElementById("reportForm"),
    modalLiftTabs: document.getElementById("modalLiftTabs"),
    modalFloorGrid: document.getElementById("modalFloorGrid"),
    modalDirectionGrid: document.getElementById("modalDirectionGrid"),
    reportNoteInput: document.getElementById("reportNoteInput"),
    reportError: document.getElementById("reportError"),
    submitReportBtn: document.getElementById("submitReportBtn"),
    // Settings modal
    openSettingsBtn: document.getElementById("openSettingsBtn"),
    settingsModal: document.getElementById("settingsModal"),
    closeSettingsModal: document.getElementById("closeSettingsModal"),
    profileForm: document.getElementById("profileForm"),
    cancelProfileBtn: document.getElementById("cancelProfileBtn"),
    profileBlockSelect: document.getElementById("profileBlockSelect"),
    profileWingSelect: document.getElementById("profileWingSelect"),
    profileFloorSelect: document.getElementById("profileFloorSelect"),
    profileEndSelect: document.getElementById("profileEndSelect"),
    toast: document.getElementById("toast"),
  };

  function loadProfile() {
    const fallback = {
      hostelBlock: "HB 4",
      wing: "C Wing",
      floor: "1",
      nearEnd: "nitte",
      configured: false,
    };
    try {
      const raw = localStorage.getItem(PROFILE_KEY);
      if (!raw) return fallback;
      const parsed = JSON.parse(raw);
      const block = String(parsed.hostelBlock || "HB 4");
      let wing = String(parsed.wing || "C Wing");
      if (wing.startsWith(`${block} `)) {
        wing = wing.slice(block.length + 1);
      }
      const nearEnd = parsed.nearEnd === "marina" ? "marina" : "nitte";
      return {
        hostelBlock: block,
        wing,
        floor: String(parsed.floor || "1"),
        nearEnd,
        configured: Boolean(parsed.configured && parsed.floor),
      };
    } catch (_) {
      return fallback;
    }
  }

  function saveProfile(profile) {
    residentProfile = profile;
    try {
      localStorage.setItem(PROFILE_KEY, JSON.stringify(profile));
    } catch (_) {}
  }

  // 2-Mode Theme Setup
  function applyTheme(theme) {
    if (theme === "dark") {
      document.documentElement.setAttribute("data-theme", "dark");
      els.themeToggleBtn.textContent = "☀️";
      els.themeToggleBtn.title = "Switch to light mode";
    } else {
      document.documentElement.removeAttribute("data-theme");
      els.themeToggleBtn.textContent = "🌙";
      els.themeToggleBtn.title = "Switch to dark mode";
    }
    try {
      localStorage.setItem("lt_theme", theme);
    } catch (_) {}
  }

  (function initTheme() {
    let saved = "light";
    try {
      const stored = localStorage.getItem("lt_theme");
      if (stored === "dark" || stored === "light") saved = stored;
    } catch (_) {}
    applyTheme(saved);
  })();

  els.themeToggleBtn.addEventListener("click", () => {
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    applyTheme(isDark ? "light" : "dark");
  });

  function showToast(msg) {
    els.toast.textContent = msg;
    els.toast.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => {
      els.toast.classList.add("hidden");
    }, 2600);
  }

  function setCooldown(seconds) {
    if (seconds > 0) {
      cooldownUntilMs = Math.max(cooldownUntilMs, Date.now() + seconds * 1000);
    }
    updateCooldownUI();
  }

  function remainingCooldownSec() {
    return Math.max(0, Math.ceil((cooldownUntilMs - Date.now()) / 1000));
  }

  function updateCooldownUI() {
    const rem = remainingCooldownSec();
    document.querySelectorAll(".update-btn").forEach((btn) => {
      if (rem > 0) {
        btn.disabled = true;
        btn.textContent = `Wait ${rem}s`;
      } else {
        btn.disabled = false;
        btn.textContent = "Update";
      }
    });
    if (rem > 0) {
      els.cooldownHint.textContent = `Wait ${rem}s (1 lift update / 10s)`;
      els.cooldownHint.classList.remove("hidden");
      els.submitReportBtn.disabled = true;
      els.submitReportBtn.textContent = `Wait ${rem}s`;
    } else {
      els.cooldownHint.classList.add("hidden");
      els.submitReportBtn.disabled = false;
      els.submitReportBtn.textContent = "Post Update";
    }
  }

  function formatAgo(unixSeconds) {
    const nowSec = (Date.now() + serverOffsetMs) / 1000;
    const diff = Math.max(0, Math.floor(nowSec - unixSeconds));
    if (diff < 10) return { text: "Just now", cls: "fresh" };
    if (diff < 60) return { text: `${diff}s ago`, cls: "fresh" };
    const mins = Math.floor(diff / 60);
    if (mins < 10) return { text: `${mins}m ago`, cls: "" };
    if (mins < 60) return { text: `${mins}m ago`, cls: "stale" };
    const hrs = Math.floor(mins / 60);
    return { text: `${hrs}h ago`, cls: "stale" };
  }

  function isUnavailable(dir) {
    return dir === "unavailable" || dir === "maintenance";
  }

  function getUniqueWings(state) {
    if (!state) return [];
    const seen = new Set();
    const wings = [];
    for (const l of state.lifts) {
      if (l.wing && !seen.has(l.wing)) {
        seen.add(l.wing);
        wings.push(l.wing);
      }
    }
    return wings;
  }

  function getChosenBlockName(state) {
    if (residentProfile.configured && residentProfile.hostelBlock) {
      return residentProfile.hostelBlock;
    }
    return state ? state.building_name : "HB 4";
  }

  function getTargetWing(state) {
    const wings = getUniqueWings(state);
    if (!wings.length || !residentProfile.configured) return "";
    const target = residentProfile.wing.toLowerCase();
    const match = wings.find(
      (w) => w.toLowerCase() === target || w.toLowerCase().endsWith(` ${target}`)
    );
    return match || "";
  }

  function scoreLifts(lifts, state, myFloor, wantDir, targetWing) {
    const floors = state.floors;
    const myIdx = floors.indexOf(myFloor);
    if (myIdx === -1) return [];
    const nowSec = (Date.now() + serverOffsetMs) / 1000;

    return lifts
      .filter((l) => !isUnavailable(l.direction))
      .map((lift) => {
        const liftIdx = floors.indexOf(lift.floor);
        const dist = Math.abs(liftIdx - myIdx);
        const ageSec = Math.max(0, nowSec - lift.updated_at);

        let score = dist * 10;
        if (lift.direction === "idle") {
          score += 2;
        } else if (wantDir === "up") {
          if (lift.direction === "up" && liftIdx <= myIdx) score -= 5;
          else if (lift.direction === "up" && liftIdx > myIdx) score += 25;
          else if (lift.direction === "down" && liftIdx >= myIdx) score += 12;
          else score += 20;
        } else {
          if (lift.direction === "down" && liftIdx >= myIdx) score -= 5;
          else if (lift.direction === "down" && liftIdx < myIdx) score += 25;
          else if (lift.direction === "up" && liftIdx <= myIdx) score += 12;
          else score += 20;
        }

        if (wantDir === "up" && lift.zone === "Near Entrance") {
          score -= 1;
        }
        const sameWing = !targetWing || lift.wing === targetWing;
        if (!sameWing) {
          score += selectedLocation === "ground" ? 15 : 35;
        } else if (selectedLocation === "room" && residentProfile.nearEnd) {
          const isMarinaLift = lift.name.toLowerCase().includes("marina") || lift.zone === "Far End";
          const isNitteLift = lift.name.toLowerCase().includes("nitte") || lift.zone === "Near Entrance";
          if (residentProfile.nearEnd === "nitte" && isMarinaLift) score += 12;
          if (residentProfile.nearEnd === "marina" && isNitteLift) score += 12;
        }
        if (ageSec > 300) score += Math.min(30, (ageSec - 300) / 30);
        return { lift, score, sameWing };
      })
      .sort((a, b) => a.score - b.score);
  }

  function computeRecommendation(state) {
    if (!selectedLocation) return { needsSelection: true };

    if (!residentProfile.configured) {
      return { needsProfile: true };
    }

    const myFloor = selectedLocation === "ground"
      ? state.floors[0]
      : (state.floors.includes(residentProfile.floor) ? residentProfile.floor : state.floors[0]);
    const wantDir = selectedLocation === "ground" ? "up" : "down";
    const targetWing = getTargetWing(state);

    const ranked = scoreLifts(state.lifts, state, myFloor, wantDir, targetWing);
    if (ranked.length > 0) {
      return {
        best: ranked[0].lift,
        fromOtherWing: !ranked[0].sameWing,
        myFloor,
        wantDir,
      };
    }

    return { best: null, myFloor, wantDir };
  }

  function renderTopRecommendation() {
    if (!appState) return;

    els.chooseGroundBtn.classList.toggle("active", selectedLocation === "ground");
    els.chooseRoomBtn.classList.toggle("active", selectedLocation === "room");

    const rec = computeRecommendation(appState);
    if (rec.needsSelection) {
      els.recommendedCardContainer.classList.add("hidden");
      els.recommendedCardContainer.innerHTML = "";
      return;
    }

    els.recommendedCardContainer.classList.remove("hidden");

    if (rec.needsProfile) {
      els.recommendedCardContainer.innerHTML = `
        <div class="rec-setup-card">
          <div>
            <div class="rec-kicker">One-time setup</div>
            <div class="rec-lift-name">Save your Hostel Block, Wing &amp; Floor</div>
            <p class="muted">We'll remember it in this browser so you get instant lift recommendations.</p>
          </div>
          <button type="button" id="inlineOpenProfileBtn" class="btn btn-primary">Save My Details</button>
        </div>
      `;
      const btn = document.getElementById("inlineOpenProfileBtn");
      if (btn) btn.addEventListener("click", openSettingsModal);
      return;
    }

    if (!rec.best) {
      els.recommendedCardContainer.innerHTML = `
        <div class="rec-hero-card warn">
          <div class="rec-hero-left">
            <span class="rec-kicker">No Working Lifts</span>
            <div class="rec-lift-name">All lifts are currently marked Lift Unavailable</div>
          </div>
        </div>
      `;
      return;
    }

    const best = rec.best;
    const meta = DIRECTION_META[best.direction] || DIRECTION_META.idle;
    const ago = formatAgo(best.updated_at);
    const liftFloorText = best.floor === "G" ? "Ground (G)" : `Floor ${best.floor}`;
    const kicker = rec.fromOtherWing
      ? `Your wing lifts are unavailable — nearest working lift (${best.wing})`
      : "Recommended";

    els.recommendedCardContainer.innerHTML = `
      <div class="rec-hero-card">
        <div class="rec-hero-left">
          <span class="rec-kicker">${escapeHtml(kicker)}</span>
          <div class="rec-lift-name">${escapeHtml(best.name)}</div>
          <span class="freshness ${ago.cls}" data-ts="${best.updated_at}">Updated ${ago.text}</span>
        </div>
        <div class="rec-hero-right">
          <div class="floor-display">
            <span class="floor-number">${escapeHtml(liftFloorText)}</span>
          </div>
          <span class="dir-badge ${best.direction}">${meta.arrow} ${meta.label}</span>
        </div>
      </div>
    `;
  }

  function renderLiftCard(lift, bestId) {
    const meta = DIRECTION_META[lift.direction] || DIRECTION_META.idle;
    const ago = formatAgo(lift.updated_at);
    const isBest = lift.id === bestId;
    const unavail = isUnavailable(lift.direction);
    const maxIdx = Math.max(1, appState.floors.length - 1);
    const floorIdx = Math.max(0, appState.floors.indexOf(lift.floor));
    const pct = Math.max(8, Math.round((floorIdx / maxIdx) * 100));

    return `
      <article class="lift-card ${isBest ? "recommended" : ""} ${unavail ? "unavailable-card" : ""}" data-lift-id="${lift.id}" tabindex="0">
        <div class="lift-top">
          <div>
            <div class="lift-name">${escapeHtml(lift.name)}</div>
          </div>
          ${isBest ? `<span class="best-pill">Recommended</span>` : ""}
        </div>

        <div class="lift-middle">
          <div class="floor-display">
            <span class="floor-prefix">Floor</span>
            <span class="floor-number">${escapeHtml(lift.floor)}</span>
          </div>
          <span class="dir-badge ${lift.direction}">${meta.arrow} ${meta.label}</span>
        </div>

        <div class="floor-rail" aria-hidden="true">
          <div class="floor-rail-fill" style="width: ${pct}%"></div>
        </div>

        ${lift.note ? `<div class="lift-note">“${escapeHtml(lift.note)}”</div>` : ""}

        <div class="lift-footer">
          <span class="freshness ${ago.cls}" data-ts="${lift.updated_at}">${ago.text}</span>
          <button type="button" class="update-btn" data-lift-id="${lift.id}">Update</button>
        </div>
      </article>
    `;
  }

  function renderAllBlockLifts() {
    if (!appState) return;
    const rec = computeRecommendation(appState);
    const bestId = rec && rec.best ? rec.best.id : null;
    const chosenBlock = getChosenBlockName(appState);

    els.allLiftsSectionTitle.textContent = `All ${chosenBlock} Lifts (${appState.lifts.length})`;
    els.allLiftsGrid.innerHTML = appState.lifts.map((l) => renderLiftCard(l, bestId)).join("");
  }

  function renderAll() {
    if (!appState) return;
    renderTopRecommendation();
    renderAllBlockLifts();
    updateCooldownUI();
  }

  function refreshTicker() {
    document.querySelectorAll("[data-ts]").forEach((el) => {
      const ts = Number(el.getAttribute("data-ts"));
      const ago = formatAgo(ts);
      el.textContent = ago.text;
      el.className = `freshness ${ago.cls}`;
    });
    if (appState && selectedLocation) renderTopRecommendation();
    updateCooldownUI();
  }

  function openReportModal(liftId) {
    if (!appState) return;
    const lift = appState.lifts.find((l) => l.id === liftId) || appState.lifts[0];
    draftLiftId = lift.id;
    draftFloor = lift.floor;
    draftDirection = lift.direction === "maintenance" ? "unavailable" : lift.direction;
    els.reportNoteInput.value = "";
    els.reportError.classList.add("hidden");
    renderReportModalControls();
    updateCooldownUI();
    els.reportModal.classList.remove("hidden");
  }

  function renderReportModalControls() {
    if (!appState) return;
    els.modalLiftTabs.innerHTML = appState.lifts
      .map(
        (l) =>
          `<button type="button" class="chip-btn ${l.id === draftLiftId ? "active" : ""}" data-lift-tab="${l.id}">${escapeHtml(l.name)}</button>`
      )
      .join("");

    els.modalFloorGrid.innerHTML = appState.floors
      .map(
        (f) =>
          `<button type="button" class="floor-btn ${f === draftFloor ? "active" : ""}" data-floor="${escapeHtml(f)}">${escapeHtml(f)}</button>`
      )
      .join("");

    els.modalDirectionGrid.querySelectorAll(".dir-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.dir === draftDirection);
    });
  }

  function getWingsForBlock(block) {
    if (HOSTEL_WINGS_MAP[block]) {
      return HOSTEL_WINGS_MAP[block];
    }
    if (appState && block === appState.building_name) {
      const serverWings = getUniqueWings(appState).map((w) =>
        w.startsWith(`${block} `) ? w.slice(block.length + 1) : w
      );
      if (serverWings.length) return serverWings;
    }
    return ["C Wing", "D Wing"];
  }

  function populateProfileWingOptions(block, preferredWing) {
    const wings = getWingsForBlock(block);
    els.profileWingSelect.innerHTML = wings
      .map((w) => `<option value="${escapeHtml(w)}">${escapeHtml(w)}</option>`)
      .join("");
    if (preferredWing && wings.includes(preferredWing)) {
      els.profileWingSelect.value = preferredWing;
    }
  }

  function populateProfileFloorOptions(preferredFloor) {
    const floors = appState ? appState.floors : ["G", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"];
    els.profileFloorSelect.innerHTML = floors
      .map((f) => `<option value="${escapeHtml(f)}">${f === "G" ? "Ground (G)" : `Floor ${escapeHtml(f)}`}</option>`)
      .join("");
    if (preferredFloor && floors.includes(preferredFloor)) {
      els.profileFloorSelect.value = preferredFloor;
    }
  }

  function openSettingsModal() {
    if (!appState) return;
    const blocks = Object.keys(HOSTEL_WINGS_MAP);
    if (!blocks.includes(appState.building_name)) {
      blocks.unshift(appState.building_name);
    }
    els.profileBlockSelect.innerHTML = blocks
      .map((b) => `<option value="${escapeHtml(b)}">${escapeHtml(b)}</option>`)
      .join("");
    els.profileBlockSelect.value = blocks.includes(residentProfile.hostelBlock)
      ? residentProfile.hostelBlock
      : appState.building_name;

    populateProfileWingOptions(els.profileBlockSelect.value, residentProfile.wing);
    populateProfileFloorOptions(residentProfile.floor);
    els.profileEndSelect.value = residentProfile.nearEnd === "marina" ? "marina" : "nitte";
    els.settingsModal.classList.remove("hidden");
  }

  function applyState(newState) {
    if (newState && typeof newState.server_time === "number") {
      serverOffsetMs = newState.server_time * 1000 - Date.now();
    }
    if (newState && typeof newState.my_cooldown_remaining === "number" && newState.my_cooldown_remaining > 0) {
      setCooldown(newState.my_cooldown_remaining);
    }
    appState = newState;
    renderAll();
  }

  function setConnectionStatus(status, text) {
    els.connectionBadge.className = `conn-badge ${status}`;
    els.connectionText.textContent = text;
  }

  function connectSSE() {
    if (activeEventSource) {
      activeEventSource.close();
      activeEventSource = null;
    }
    setConnectionStatus("connecting", "Connecting");
    const block = encodeURIComponent(getChosenBlockName(appState));
    const evtSource = new EventSource(`/api/events?block=${block}`);
    activeEventSource = evtSource;

    evtSource.addEventListener("open", () => {
      setConnectionStatus("live", "Live");
    });

    evtSource.addEventListener("state", (event) => {
      try {
        const parsed = JSON.parse(event.data);
        applyState(parsed);
        setConnectionStatus("live", "Live");
      } catch (err) {
        console.error("Failed to parse SSE state", err);
      }
    });

    evtSource.addEventListener("error", () => {
      setConnectionStatus("offline", "Offline");
    });
  }

  function loadBlockState() {
    const block = encodeURIComponent(getChosenBlockName(appState));
    return fetch(`/api/state?block=${block}`)
      .then((r) => r.json())
      .then(applyState)
      .catch((err) => console.error("Initial fetch failed", err));
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Ground vs Room selection
  [els.chooseGroundBtn, els.chooseRoomBtn].forEach((btn) => {
    btn.addEventListener("click", () => {
      selectedLocation = btn.dataset.location;
      renderAll();
    });
  });

  els.allLiftsGrid.addEventListener("click", (e) => {
    const target = e.target.closest("[data-lift-id]");
    if (target) {
      openReportModal(Number(target.dataset.liftId));
    }
  });

  els.modalLiftTabs.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-lift-tab]");
    if (!btn) return;
    draftLiftId = Number(btn.dataset.liftTab);
    const lift = appState.lifts.find((l) => l.id === draftLiftId);
    if (lift) {
      draftFloor = lift.floor;
      draftDirection = lift.direction === "maintenance" ? "unavailable" : lift.direction;
    }
    renderReportModalControls();
  });

  els.modalFloorGrid.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-floor]");
    if (!btn) return;
    draftFloor = btn.dataset.floor;
    renderReportModalControls();
  });

  els.modalDirectionGrid.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-dir]");
    if (!btn) return;
    draftDirection = btn.dataset.dir;
    renderReportModalControls();
  });

  [els.closeReportModal, els.cancelReportBtn].forEach((btn) => {
    btn.addEventListener("click", () => els.reportModal.classList.add("hidden"));
  });

  els.reportForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (remainingCooldownSec() > 0) {
      updateCooldownUI();
      return;
    }
    els.submitReportBtn.disabled = true;
    els.reportError.classList.add("hidden");

    try {
      const res = await fetch(`/api/lifts/${draftLiftId}/report`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          floor: draftFloor,
          direction: draftDirection,
          note: els.reportNoteInput.value.trim(),
          block: getChosenBlockName(appState),
        }),
      });
      const data = await res.json();
      if (res.status === 429) {
        if (typeof data.retry_after === "number") setCooldown(data.retry_after);
        throw new Error(data.error || "Please wait 10s between updates.");
      }
      if (!res.ok) {
        throw new Error(data.error || "Failed to submit update");
      }
      setCooldown(data.cooldown_seconds || 10);
      applyState(data);
      els.reportModal.classList.add("hidden");
      showToast("Lift updated!");
    } catch (err) {
      els.reportError.textContent = err.message;
      els.reportError.classList.remove("hidden");
    } finally {
      updateCooldownUI();
    }
  });

  // Settings Modal handlers
  els.openSettingsBtn.addEventListener("click", openSettingsModal);
  [els.closeSettingsModal, els.cancelProfileBtn].forEach((btn) => {
    btn.addEventListener("click", () => els.settingsModal.classList.add("hidden"));
  });

  els.profileBlockSelect.addEventListener("change", () => {
    populateProfileWingOptions(els.profileBlockSelect.value, null);
  });

  els.profileForm.addEventListener("submit", (e) => {
    e.preventDefault();
    saveProfile({
      hostelBlock: els.profileBlockSelect.value,
      wing: els.profileWingSelect.value,
      floor: els.profileFloorSelect.value,
      nearEnd: els.profileEndSelect.value,
      configured: true,
    });

    if (!selectedLocation) {
      selectedLocation = "room";
    }

    loadBlockState();
    connectSSE();
    els.settingsModal.classList.add("hidden");
    showToast("Saved your Hostel, Wing & Floor!");
  });

  loadBlockState();
  connectSSE();
  setInterval(refreshTicker, 1000);
})();
