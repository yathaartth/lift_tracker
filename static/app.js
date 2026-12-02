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
  let serverOffsetSec = null;
  let selectedLocation = null; // null until user picks "ground" or "room"
  let cooldownUntilMs = 0;
  let activeEventSource = null;
  let blockView = null;

  let residentProfile = loadProfile();

  // Modal draft state
  let draftView = null;
  let reportPending = false;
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
      els.submitReportBtn.disabled = reportPending;
      els.submitReportBtn.textContent = reportPending ? "Posting…" : "Post Update";
    }
  }

  function serverNowSec() {
    return performance.now() / 1000 + serverOffsetSec;
  }

  function reportAge(updatedAt) {
    return Math.max(0, serverNowSec() - updatedAt);
  }

  function formatAgo(age) {
    const diff = Math.floor(age);
    if (diff < 10) return "just now";
    if (diff < 60) return `${diff}s ago`;
    const mins = Math.floor(diff / 60);
    if (mins < 60) return `${mins}m ago`;
    return `${Math.floor(mins / 60)}h ago`;
  }

  function hasReport(lift) {
    return lift.report_count > 0 && Number.isFinite(lift.updated_at);
  }

  function formatReportAge(updatedAt, outage) {
    const age = reportAge(updatedAt);
    const limit = outage ? appState.outage_recheck_seconds : appState.position_max_age_seconds;
    const ago = formatAgo(age);
    const stale = age >= limit;
    const suffix = !stale ? "" : outage ? " · Please reconfirm" : " · Position out of date";
    return {
      text: `${outage ? "Outage reported" : "Last seen"} ${ago}${suffix}`,
      cls: stale ? "stale" : "fresh",
    };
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

  function getTargetWing(state) {
    const wings = getUniqueWings(state);
    if (!wings.length || !residentProfile.configured) return "";
    const target = residentProfile.wing.toLowerCase();
    const match = wings.find(
      (w) => w.toLowerCase() === target || w.toLowerCase().endsWith(` ${target}`)
    );
    return match || "";
  }

  const CORRIDOR_ROOMS = 30;
  const CORRIDOR_CURVE = 10;
  const ENTRANCE_X = CORRIDOR_ROOMS + CORRIDOR_CURVE / 2; // 35
  const T_FLIGHT = 3.0;
  const T_STOP = 8.0;
  const P_STOP = 0.2;
  const T_EFF = T_FLIGHT + P_STOP * T_STOP; // 4.6
  const T_WAKE = 5.0;
  const T_WALK = 2.5;
  const ALPHA_OVERSHOOT = 0.4;
  const STALE_GRACE_SEC = 60.0;
  const STALE_LAMBDA = 0.3;
  const TIE_BREAK_SEC = 10.0;
  const T_STAIRS_UP = 12.0;    // Moderate 21yo student with 3 kg backpack climbing up
  const T_STAIRS_DOWN = 8.0;   // Moderate 21yo student with 3 kg backpack climbing down

  function liftCorridorX(lift) {
    const wingLower = (lift.wing || "").toLowerCase();
    const nameLower = (lift.name || "").toLowerCase();
    const isDWing = wingLower.includes("d wing") || nameLower.includes("d wing") || lift.id === 3 || lift.id === 4;
    const isMarina = nameLower.includes("marina") || lift.zone === "Far End" || lift.id === 2 || lift.id === 4;
    if (isDWing) {
      return isMarina ? CORRIDOR_ROOMS * 2 + CORRIDOR_CURVE : CORRIDOR_ROOMS + CORRIDOR_CURVE;
    }
    return isMarina ? 0 : CORRIDOR_ROOMS;
  }

  function roomCorridorX(wing, nearEnd) {
    const p = nearEnd === "nitte" ? 5 : nearEnd === "marina" ? 25 : 15;
    if ((wing || "").toLowerCase().includes("d wing")) {
      return CORRIDOR_ROOMS + CORRIDOR_CURVE + p;
    }
    return CORRIDOR_ROOMS - p;
  }

  function projectLift(direction, floorIdx, walkIn, topIdx) {
    if (direction === "idle") {
      return { state: "idle", floor: floorIdx };
    }
    const moves = walkIn / T_EFF;
    if (direction === "up") {
      const projected = floorIdx + moves;
      if (projected >= topIdx) return { state: "idle", floor: topIdx };
      return { state: "up", floor: projected };
    }
    const projected = floorIdx - moves;
    if (projected <= 0) return { state: "idle", floor: 0 };
    return { state: "down", floor: projected };
  }

  function floorsToReach(projState, lPrime, callF, wantDir, topIdx) {
    if (projState === "idle") {
      return Math.abs(lPrime - callF);
    }
    if (wantDir === "up" && projState === "up" && lPrime <= callF) {
      return callF - lPrime;
    }
    if (wantDir === "down" && projState === "down" && lPrime >= callF) {
      return lPrime - callF;
    }
    const m = Math.max(lPrime, callF);
    const tUp = m + ALPHA_OVERSHOOT * (topIdx - m);
    if (projState === "up" && wantDir === "down") {
      return (tUp - lPrime) + (tUp - callF);
    }
    if (projState === "down" && wantDir === "up") {
      return lPrime + callF;
    }
    if (projState === "up" && wantDir === "up") {
      return (tUp - lPrime) + tUp + callF;
    }
    return lPrime + tUp + (tUp - callF);
  }

  function formatDuration(sec) {
    const rounded = Math.max(1, Math.round(sec));
    if (rounded < 60) return `≈ ${rounded} s`;
    const mins = Math.floor(rounded / 60);
    const rem = rounded % 60;
    return rem > 0 ? `≈ ${mins} min ${rem} s` : `≈ ${mins} min`;
  }

  function scoreLifts(lifts, state, roomFloor, wantDir, targetWing) {
    const floors = state.floors;
    const roomFloorIdx = floors.indexOf(roomFloor);
    if (roomFloorIdx === -1) return [];
    const topIdx = Math.max(1, floors.length - 1);
    const callF = selectedLocation === "ground" ? 0 : roomFloorIdx;

    const roomX = roomCorridorX(targetWing || residentProfile.wing, residentProfile.nearEnd);
    const startX = selectedLocation === "ground" ? ENTRANCE_X : roomX;
    const endX = selectedLocation === "ground" ? roomX : ENTRANCE_X;

    return lifts
      .filter((lift) => (
        !isUnavailable(lift.direction) && hasReport(lift) && floors.includes(lift.floor)
        && reportAge(lift.updated_at) < state.position_max_age_seconds
      ))
      .map((lift) => {
        const ageSec = reportAge(lift.updated_at);
        const liftX = liftCorridorX(lift);
        const walkIn = T_WALK * Math.abs(startX - liftX);
        const walkOut = T_WALK * Math.abs(liftX - endX);
        const walkTotal = walkIn + walkOut;
        const rideTime = roomFloorIdx * T_EFF;

        const liftIdx = floors.indexOf(lift.floor);
        const proj = projectLift(lift.direction, liftIdx, walkIn, topIdx);
        const dFloors = floorsToReach(proj.state, proj.floor, callF, wantDir, topIdx);
        const wait = proj.state === "idle" ? dFloors * T_FLIGHT + T_WAKE : dFloors * T_EFF;
        const stalePen = STALE_LAMBDA * Math.max(0, ageSec - STALE_GRACE_SEC);
        const total = walkTotal + wait + rideTime + stalePen;

        const sameWing = !targetWing || lift.wing === targetWing;
        return {
          lift,
          score: Math.round(total * 100) / 100,
          walk: Math.round(walkTotal * 100) / 100,
          sameWing,
        };
      })
      .sort((a, b) => a.score - b.score || a.walk - b.walk);
  }

  function computeRecommendation(state) {
    if (!selectedLocation) return { needsSelection: true };

    if (!residentProfile.configured) {
      return { needsProfile: true };
    }

    const roomFloor = state.floors.includes(residentProfile.floor)
      ? residentProfile.floor
      : state.floors[0];
    const roomIdx = Math.max(0, state.floors.indexOf(roomFloor));
    const wantDir = selectedLocation === "ground" ? "up" : "down";
    const targetWing = getTargetWing(state);
    const stairsRate = selectedLocation === "ground" ? T_STAIRS_UP : T_STAIRS_DOWN;
    const stairsTime = roomIdx * stairsRate;

    const ranked = scoreLifts(state.lifts, state, roomFloor, wantDir, targetWing);
    if (ranked.length > 0) {
      const minTotal = ranked[0].score;
      const nearBest = ranked.filter((r) => r.score - minTotal <= TIE_BREAK_SEC);
      nearBest.sort((a, b) => a.walk - b.walk || a.score - b.score);
      const top = nearBest[0];
      return {
        best: top.lift,
        totalSec: top.score,
        fromOtherWing: !top.sameWing,
        adviseStairs: roomIdx > 0 && stairsTime < top.score,
        stairsTime,
        myFloor: selectedLocation === "ground" ? state.floors[0] : roomFloor,
        wantDir,
      };
    }

    const allReportedUnavailable = state.lifts.length > 0 && state.lifts.every((lift) => (
      hasReport(lift) && isUnavailable(lift.direction)
      && reportAge(lift.updated_at) < state.outage_recheck_seconds
    ));
    return {
      best: null,
      allReportedUnavailable,
      adviseStairs: roomIdx > 0 && allReportedUnavailable,
      stairsTime,
      myFloor: selectedLocation === "ground" ? state.floors[0] : roomFloor,
      wantDir,
    };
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
      const title = rec.allReportedUnavailable ? "All lifts reported unavailable" : "No recent lift position";
      const message = rec.adviseStairs
        ? `Stairs are an option (${formatDuration(rec.stairsTime)})`
        : rec.allReportedUnavailable ? "" : "Check the lift in person or post a new report.";
      els.recommendedCardContainer.innerHTML = `
        <div class="rec-hero-card warn">
          <div class="rec-hero-left">
            <div class="rec-lift-name">${escapeHtml(title)}</div>
            ${message ? `<p class="muted">${escapeHtml(message)}</p>` : ""}
          </div>
        </div>
      `;
      return;
    }

    const best = rec.best;
    const meta = DIRECTION_META[best.direction] || DIRECTION_META.idle;
    const ago = formatReportAge(best.updated_at, false);
    const liftFloorText = best.floor === "G" ? "Ground (G)" : `Floor ${best.floor}`;
    const stairsHtml = rec.adviseStairs
      ? `<div class="rec-stairs-tip">Stairs faster (${formatDuration(rec.stairsTime)})</div>`
      : "";

    els.recommendedCardContainer.innerHTML = `
      <div class="rec-hero-card">
        <div class="rec-hero-left">
          <span class="rec-kicker">Recommended</span>
          <div class="rec-lift-name">${escapeHtml(best.name)}</div>
          ${stairsHtml}
          <span class="freshness ${ago.cls}" data-ts="${best.updated_at}">${ago.text}</span>
        </div>
        <div class="rec-hero-right">
          <div class="floor-display">
            <span class="floor-number">${escapeHtml(liftFloorText)}</span>
          </div>
          <span class="dir-badge ${best.direction}">${meta.arrow} ${meta.label}</span>
        </div>
      </div>
    `;
    return best.id;
  }

  function renderLiftCard(lift, bestId) {
    const meta = DIRECTION_META[lift.direction] || DIRECTION_META.idle;
    const reported = hasReport(lift);
    const isBest = lift.id === bestId;
    const unavail = reported && isUnavailable(lift.direction);
    const ago = reported ? formatReportAge(lift.updated_at, unavail) : null;
    const maxIdx = Math.max(1, appState.floors.length - 1);
    const floorIdx = Math.max(0, appState.floors.indexOf(lift.floor));
    const pct = Math.max(8, Math.round((floorIdx / maxIdx) * 100));

    return `
      <article class="lift-card ${isBest ? "recommended" : ""} ${unavail ? "unavailable-card" : ""}" data-lift-id="${lift.id}" tabindex="0">
        <div class="lift-top">
          <div>
            <div class="lift-name">${escapeHtml(lift.name)}</div>
          </div>
          <span class="best-pill${isBest ? "" : " hidden"}">Recommended</span>
        </div>

        ${reported ? `<div class="lift-middle">
          <div class="floor-display">
            <span class="floor-prefix">Floor</span>
            <span class="floor-number">${escapeHtml(lift.floor)}</span>
          </div>
          <span class="dir-badge ${lift.direction}">${meta.arrow} ${meta.label}</span>
        </div>

        <div class="floor-rail" aria-hidden="true">
          <div class="floor-rail-fill" style="width: ${pct}%"></div>
        </div>` : ""}

        ${lift.note ? `<div class="lift-note">“${escapeHtml(lift.note)}”</div>` : ""}

        <div class="lift-footer">
          ${reported
            ? `<span class="freshness ${ago.cls}" data-ts="${lift.updated_at}"${unavail ? " data-outage" : ""}>${ago.text}</span>`
            : '<span class="freshness">No reports yet</span>'}
          <button type="button" class="update-btn" data-lift-id="${lift.id}">Update</button>
        </div>
      </article>
    `;
  }

  function renderAllBlockLifts(bestId) {
    els.allLiftsSectionTitle.textContent = `All ${appState.building_name} Lifts (${appState.lifts.length})`;
    els.allLiftsGrid.innerHTML = appState.lifts.map((l) => renderLiftCard(l, bestId)).join("");
  }

  function renderAll() {
    if (!appState) return;
    renderAllBlockLifts(renderTopRecommendation());
    updateCooldownUI();
  }

  function refreshTicker() {
    document.querySelectorAll("[data-ts]").forEach((el) => {
      const ts = Number(el.getAttribute("data-ts"));
      const ago = formatReportAge(ts, el.hasAttribute("data-outage"));
      el.textContent = ago.text;
      el.className = `freshness ${ago.cls}`;
    });
    if (appState && selectedLocation && residentProfile.configured) {
      const bestId = renderTopRecommendation();
      els.allLiftsGrid.querySelectorAll("article[data-lift-id]").forEach((card) => {
        const isBest = Number(card.dataset.liftId) === bestId;
        card.classList.toggle("recommended", isBest);
        card.querySelector(".best-pill").classList.toggle("hidden", !isBest);
      });
    }
    updateCooldownUI();
  }

  function openReportModal(liftId) {
    if (!appState || reportPending) return;
    const lift = appState.lifts.find((l) => l.id === liftId);
    if (!lift) return;
    draftView = blockView;
    selectDraftLift(lift);
    els.reportNoteInput.value = "";
    els.reportError.classList.add("hidden");
    renderReportModalControls();
    updateCooldownUI();
    els.reportModal.classList.remove("hidden");
  }

  function selectDraftLift(lift) {
    draftLiftId = lift.id;
    if (!hasReport(lift) || reportAge(lift.updated_at) >= appState.position_max_age_seconds) {
      draftFloor = "";
      draftDirection = "";
      return;
    }
    draftFloor = lift.floor;
    draftDirection = lift.direction === "maintenance" ? "unavailable" : lift.direction;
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
    const blocks = Object.keys(HOSTEL_WINGS_MAP);
    if (!blocks.includes(blockView.block)) {
      blocks.unshift(blockView.block);
    }
    els.profileBlockSelect.innerHTML = blocks
      .map((b) => `<option value="${escapeHtml(b)}">${escapeHtml(b)}</option>`)
      .join("");
    els.profileBlockSelect.value = blocks.includes(residentProfile.hostelBlock)
      ? residentProfile.hostelBlock
      : blockView.block;

    populateProfileWingOptions(els.profileBlockSelect.value, residentProfile.wing);
    populateProfileFloorOptions(residentProfile.floor);
    els.profileEndSelect.value = residentProfile.nearEnd === "marina" ? "marina" : "nitte";
    els.settingsModal.classList.remove("hidden");
  }

  function applyState(newState, view) {
    if (view !== blockView || newState?.building_name !== view.block
        || !Number.isSafeInteger(newState.revision) || !Number.isFinite(newState.server_time)) {
      return false;
    }
    if (newState.my_cooldown_remaining > 0) {
      setCooldown(newState.my_cooldown_remaining);
    }
    if (!appState || newState.revision >= appState.revision) {
      const offset = newState.server_time - performance.now() / 1000;
      serverOffsetSec = Math.max(serverOffsetSec ?? offset, offset);
      if (!appState || newState.revision > appState.revision) {
        appState = newState;
        renderAll();
      }
    }
    return true;
  }

  function setConnectionStatus(status, text) {
    els.connectionBadge.className = `conn-badge ${status}`;
    els.connectionText.textContent = text;
  }

  function activateBlock(block) {
    if (activeEventSource) {
      activeEventSource.close();
    }
    const view = { block };
    blockView = view;
    appState = null;
    draftView = null;
    els.reportModal.classList.add("hidden");
    els.recommendedCardContainer.classList.add("hidden");
    els.recommendedCardContainer.replaceChildren();
    els.allLiftsSectionTitle.textContent = `All ${block} Lifts`;
    els.allLiftsGrid.textContent = "Loading lifts…";
    setConnectionStatus("connecting", "Connecting");
    loadBlockState(view);

    const evtSource = new EventSource(`/api/events?block=${encodeURIComponent(block)}`);
    activeEventSource = evtSource;

    evtSource.addEventListener("state", (event) => {
      if (view !== blockView) return;
      try {
        if (applyState(JSON.parse(event.data), view)) setConnectionStatus("live", "Live");
      } catch (err) {
        console.error("Failed to parse SSE state", err);
      }
    });

    evtSource.addEventListener("error", () => {
      if (view === blockView) setConnectionStatus("offline", "Offline");
    });
  }

  async function loadBlockState(view) {
    try {
      const response = await fetch(`/api/state?block=${encodeURIComponent(view.block)}`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      applyState(await response.json(), view);
    } catch (err) {
      if (view !== blockView) return;
      if (!appState) els.allLiftsGrid.textContent = "Couldn’t load lifts. Waiting for live updates.";
      console.error("Initial fetch failed", err);
    }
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
    if (!btn || !draftView || reportPending) return;
    const lift = appState.lifts.find((l) => l.id === Number(btn.dataset.liftTab));
    if (!lift) return;
    selectDraftLift(lift);
    renderReportModalControls();
  });

  els.modalFloorGrid.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-floor]");
    if (!btn || !draftView || reportPending) return;
    draftFloor = btn.dataset.floor;
    renderReportModalControls();
  });

  els.modalDirectionGrid.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-dir]");
    if (!btn || !draftView || reportPending) return;
    draftDirection = btn.dataset.dir;
    renderReportModalControls();
  });

  [els.closeReportModal, els.cancelReportBtn].forEach((btn) => {
    btn.addEventListener("click", () => {
      draftView = null;
      els.reportModal.classList.add("hidden");
    });
  });

  els.reportForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (draftView !== blockView || reportPending || remainingCooldownSec() > 0) return;
    if (!draftFloor || !draftDirection) {
      els.reportError.textContent = "Choose the lift’s floor and status.";
      els.reportError.classList.remove("hidden");
      return;
    }
    const view = draftView;
    reportPending = true;
    updateCooldownUI();
    els.reportError.classList.add("hidden");

    try {
      const res = await fetch(`/api/lifts/${draftLiftId}/report`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          floor: draftFloor,
          direction: draftDirection,
          note: els.reportNoteInput.value.trim(),
          block: view.block,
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
      applyState(data, view);
      if (view === blockView) showToast("Lift updated!");
      if (draftView === view) {
        draftView = null;
        els.reportModal.classList.add("hidden");
      }
    } catch (err) {
      if (draftView === view) {
        els.reportError.textContent = err.message;
        els.reportError.classList.remove("hidden");
      }
    } finally {
      reportPending = false;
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

    if (residentProfile.hostelBlock !== blockView.block) {
      activateBlock(residentProfile.hostelBlock);
    } else {
      renderAll();
    }
    els.settingsModal.classList.add("hidden");
    showToast("Saved your Hostel, Wing & Floor!");
  });

  activateBlock(residentProfile.configured ? residentProfile.hostelBlock : "HB 4");
  setInterval(refreshTicker, 1000);
})();
