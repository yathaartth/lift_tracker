const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "static/app.js"), "utf8");
const startTime = 10_000;

class Element {
  constructor() {
    this.dataset = {};
    this.value = "";
    this.innerHTML = "";
    this.listeners = new Map();
    const classes = new Set();
    this.classList = {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
      toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
    };
  }

  set textContent(text) {
    this.text = text;
    this.innerHTML = "";
  }

  get textContent() {
    return this.text;
  }

  addEventListener(event, callback) {
    this.listeners.set(event, callback);
  }

  dispatch(event, detail = {}) {
    return this.listeners.get(event)?.({ preventDefault() {}, ...detail });
  }

  querySelectorAll() { return []; }
  removeAttribute() {}
  replaceChildren() { this.textContent = ""; }
}

function startClient() {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const streams = [];
  const requests = [];
  const ageLabels = [];
  let elapsedMs = 0;
  let tick;
  get("chooseRoomBtn").dataset.location = "room";

  class EventSource extends Element {
    constructor(url) {
      super();
      this.url = url;
      streams.push(this);
    }

    close() { this.closed = true; }
    state(data) { this.dispatch("state", { data: JSON.stringify(data) }); }
  }

  vm.runInNewContext(source, {
    document: {
      getElementById: get,
      querySelectorAll: (selector) => selector === "[data-ts]" ? ageLabels : [],
      documentElement: new Element(),
    },
    localStorage: {
      getItem: (key) => key === "lt_resident_profile_v1" ? JSON.stringify({
        hostelBlock: "HB 4", wing: "C Wing", floor: "8", nearEnd: "nitte", configured: true,
      }) : null,
      setItem() {},
    },
    EventSource,
    fetch: (url, options) => new Promise((resolve) => requests.push({
      url,
      options,
      respond: (data) => resolve({ ok: true, json: async () => data }),
    })),
    performance: { now: () => elapsedMs },
    setInterval: (callback) => { tick = callback; },
    setTimeout: () => 1,
    clearTimeout() {},
    console,
  }, { filename: "static/app.js" });

  return {
    get, streams, requests,
    trackAgeLabel(outage) {
      const label = new Element();
      label.getAttribute = (name) => name === "data-ts" ? String(startTime) : null;
      label.hasAttribute = (name) => name === "data-outage" && outage;
      ageLabels.push(label);
      return label;
    },
    advance: (seconds) => { elapsedMs += seconds * 1000; tick(); },
    switchBlock(block) {
      get("openSettingsBtn").dispatch("click");
      get("profileBlockSelect").value = block;
      get("profileForm").dispatch("submit");
    },
    openReport(liftId = 1) {
      get("allLiftsGrid").dispatch("click", {
        target: { closest: () => ({ dataset: { liftId } }) },
      });
    },
    chooseReportField(id, dataset) {
      get(id).dispatch("click", { target: { closest: () => ({ dataset }) } });
    },
  };
}

function snapshot(block = "HB 4", {
  revision = 0, reportCount = 0, floor = "G", direction = "idle", reportedAt = startTime,
  serverTime = startTime,
} = {}) {
  return {
    building_name: block, revision, server_time: serverTime,
    position_max_age_seconds: 120, outage_recheck_seconds: 1800,
    cooldown_seconds: 10, floors: ["G", "7", "8"],
    lifts: [{
      id: 1, name: `${block} C Wing Nitte End Lift`, wing: `${block} C Wing`,
      floor, direction, report_count: reportCount, updated_at: reportCount ? reportedAt : null,
    }],
  };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

test("unreported lifts show no position and require a floor and status to submit", async () => {
  const app = startClient();
  app.streams[0].state(snapshot());
  app.get("chooseRoomBtn").dispatch("click");
  assert.match(app.get("allLiftsGrid").innerHTML, /No reports yet/);
  assert.doesNotMatch(app.get("allLiftsGrid").innerHTML, /floor-number|dir-badge/);
  assert.match(app.get("recommendedCardContainer").innerHTML, /No recent lift position/);

  app.openReport();
  await app.get("reportForm").dispatch("submit");
  assert.match(app.get("reportError").textContent, /Choose the lift’s floor and status/);
  assert.equal(app.requests.length, 1);

  app.chooseReportField("modalFloorGrid", { floor: "8" });
  app.chooseReportField("modalDirectionGrid", { dir: "down" });
  const submitted = app.get("reportForm").dispatch("submit");
  assert.deepEqual(JSON.parse(app.requests[1].options.body),
    { floor: "8", direction: "down", note: "", block: "HB 4" });
  app.requests[1].respond(snapshot("HB 4", { revision: 1, reportCount: 1, floor: "8" }));
  await submitted;
});

test("a position expires without another event and a new report restores the recommendation", () => {
  const app = startClient();
  app.streams[0].state(snapshot("HB 4", { revision: 1, reportCount: 1, floor: "8" }));
  const label = app.trackAgeLabel(false);
  app.get("chooseRoomBtn").dispatch("click");
  app.advance(119);
  assert.match(app.get("recommendedCardContainer").innerHTML, /Recommended/);
  assert.equal(label.textContent, "Last seen 1m ago");
  app.advance(1);
  assert.match(app.get("recommendedCardContainer").innerHTML, /No recent lift position/);
  assert.equal(label.textContent, "Last seen 2m ago · Position out of date");

  app.streams[0].state(snapshot("HB 4", {
    revision: 2, reportCount: 2, floor: "7", reportedAt: startTime + 120, serverTime: startTime + 120,
  }));
  assert.match(app.get("recommendedCardContainer").innerHTML, /Floor 7/);
});

test("outage reports persist and ask for reconfirmation at the deadline", () => {
  const app = startClient();
  app.streams[0].state(snapshot("HB 4", { revision: 1, reportCount: 1, direction: "unavailable" }));
  const label = app.trackAgeLabel(true);
  app.get("chooseRoomBtn").dispatch("click");
  app.advance(1799);
  assert.match(app.get("recommendedCardContainer").innerHTML, /All lifts reported unavailable/);
  app.advance(1);
  assert.match(app.get("recommendedCardContainer").innerHTML, /No recent lift position/);
  assert.doesNotMatch(app.get("recommendedCardContainer").innerHTML, /Stairs/);

  assert.match(app.get("allLiftsGrid").innerHTML, /Lift Unavailable/);
  assert.equal(label.textContent, "Outage reported 30m ago · Please reconfirm");
});

test("rapid block switching clears old cards and ignores old fetches and stream events", async () => {
  const app = startClient();
  app.streams[0].state(snapshot());
  app.switchBlock("HB 5");
  assert.equal(app.get("allLiftsGrid").innerHTML, "");
  assert.equal(app.get("allLiftsGrid").textContent, "Loading lifts…");
  app.switchBlock("HB 6");
  assert.equal(app.streams[0].closed, true);
  assert.equal(app.streams[1].closed, true);

  app.streams[2].state(snapshot("HB 4", { revision: 10 }));
  assert.equal(app.get("allLiftsGrid").innerHTML, "");
  app.streams[2].state(snapshot("HB 6", { revision: 2 }));
  app.requests[0].respond(snapshot("HB 4", { revision: 3 }));
  app.requests[1].respond(snapshot("HB 5", { revision: 4 }));
  app.streams[1].state(snapshot("HB 5", { revision: 5 }));
  app.streams[1].dispatch("error");
  await settle();
  assert.match(app.get("allLiftsGrid").innerHTML, /HB 6 C Wing/);
  assert.equal(app.get("connectionText").textContent, "Live");
});

test("returning to the same block ignores messages from its previous visit", async () => {
  const app = startClient();
  app.switchBlock("HB 5");
  app.switchBlock("HB 4");
  app.streams[2].state(snapshot("HB 4", { revision: 1, reportCount: 1, floor: "7" }));
  app.streams[0].state(snapshot("HB 4", { revision: 2, reportCount: 1, floor: "8" }));
  app.requests[0].respond(snapshot("HB 4", { revision: 3, reportCount: 1, floor: "8" }));
  await settle();
  assert.match(app.get("allLiftsGrid").innerHTML, /floor-number">7/);
  assert.doesNotMatch(app.get("allLiftsGrid").innerHTML, /floor-number">8/);
});

test("older snapshots for the current block cannot replace a newer revision", async () => {
  const app = startClient();
  app.streams[0].state(snapshot("HB 4", { revision: 4, reportCount: 1, floor: "8" }));
  app.requests[0].respond(snapshot("HB 4", { revision: 2, reportCount: 1, floor: "7" }));
  app.streams[0].state(snapshot("HB 4", { revision: 3, reportCount: 1, floor: "7" }));
  await settle();
  assert.match(app.get("allLiftsGrid").innerHTML, /floor-number">8/);
});

test("switching blocks closes an unsent report and cannot retarget it", async () => {
  const app = startClient();
  app.streams[0].state(snapshot("HB 4", { revision: 1, reportCount: 1, floor: "8" }));
  app.openReport();
  app.switchBlock("HB 5");
  assert.equal(app.get("reportModal").classList.contains("hidden"), true);
  await app.get("reportForm").dispatch("submit");
  assert.equal(app.requests.length, 2);
  assert.ok(app.requests.every((request) => !request.options));
});

test("a pending report stays bound to its original block and cannot be submitted twice", async () => {
  const app = startClient();
  app.streams[0].state(snapshot("HB 4", { revision: 1, reportCount: 1, floor: "8" }));
  app.openReport();
  const submitted = app.get("reportForm").dispatch("submit");
  app.advance(1);
  assert.equal(app.get("submitReportBtn").disabled, true);
  await app.get("reportForm").dispatch("submit");
  assert.equal(app.requests.length, 2);
  assert.equal(JSON.parse(app.requests[1].options.body).block, "HB 4");

  app.switchBlock("HB 5");
  app.streams[1].state(snapshot("HB 5", { revision: 2 }));
  app.requests[1].respond(snapshot("HB 4", { revision: 3, reportCount: 2 }));
  await submitted;
  assert.match(app.get("allLiftsGrid").innerHTML, /HB 5 C Wing/);
  assert.doesNotMatch(app.get("allLiftsGrid").innerHTML, /HB 4 C Wing/);
});

test("a delayed report response cannot overwrite a newer live update for the same block", async () => {
  const app = startClient();
  app.streams[0].state(snapshot("HB 4", { revision: 1, reportCount: 1, floor: "8" }));
  app.openReport();
  const submitted = app.get("reportForm").dispatch("submit");
  app.streams[0].state(snapshot("HB 4", { revision: 3, reportCount: 3, floor: "7" }));
  app.requests[1].respond(snapshot("HB 4", { revision: 2, reportCount: 2, floor: "8" }));
  await submitted;
  assert.match(app.get("allLiftsGrid").innerHTML, /floor-number">7/);
  assert.equal(app.get("reportModal").classList.contains("hidden"), true);
});
