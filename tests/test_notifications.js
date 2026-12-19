const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const {
  NotificationController,
  enableWebPush,
  formatNotificationTimestamp,
  safeNotificationPath,
  supportsWebPush,
} = require("../app/static/notifications.js");

async function testInboxBulkActionsUseDistinctConfirmedEndpoints() {
  const controller = Object.create(NotificationController.prototype);
  const mutations = [];
  let refreshCount = 0;
  controller.mutateInbox = async (url) => { mutations.push(url); };
  controller.refreshInbox = async () => { refreshCount += 1; };

  await controller.markAllRead();
  assert.deepEqual(mutations, ["/api/notifications/inbox/mark-all-read"]);
  assert.equal(refreshCount, 1);

  const originalConfirm = global.confirm;
  const confirmations = [];
  try {
    global.confirm = (message) => {
      confirmations.push(message);
      return false;
    };
    await controller.clearInbox();
    assert.equal(mutations.length, 1, "cancelling must not clear the inbox");
    assert.equal(refreshCount, 1);
    assert.equal(
      confirmations[0],
      "Clear Notification Inbox?\n\n"
        + "This removes all delivery-history entries from the inbox.\n"
        + "Canonical EDGE events and history are retained.",
    );

    global.confirm = () => true;
    await controller.clearInbox();
    assert.deepEqual(mutations, [
      "/api/notifications/inbox/mark-all-read",
      "/api/notifications/inbox/clear",
    ]);
    assert.equal(refreshCount, 2);
  } finally {
    global.confirm = originalConfirm;
  }
}

async function testHeaderOnlyControllerLoadsSharedActionsWithoutPushSetup() {
  const controller = Object.create(NotificationController.prototype);
  const listeners = new Map();
  const element = (name) => ({
    addEventListener(type, listener) { listeners.set(`${name}:${type}`, listener); },
  });
  controller.button = null;
  controller.inboxButton = element("inbox");
  controller.inboxClose = element("close");
  controller.markAllReadButton = element("mark-all");
  controller.clearInboxButton = element("clear");
  controller.inboxDialog = { close() {} };
  let inboxRefreshes = 0;
  let configLoads = 0;
  controller.refreshInbox = async () => { inboxRefreshes += 1; };
  controller.loadConfig = async () => { configLoads += 1; };

  await controller.initialize();

  assert.equal(inboxRefreshes, 1);
  assert.equal(configLoads, 0, "header-only pages must not start Web Push setup");
  for (const binding of ["inbox:click", "close:click", "mark-all:click", "clear:click"]) {
    assert.equal(typeof listeners.get(binding), "function", `${binding} should be bound`);
  }
}

function fakeSubscription(endpoint = "https://push.example.test/device") {
  return {
    endpoint,
    toJSON() {
      return {
        endpoint,
        keys: { p256dh: "A".repeat(87), auth: "B".repeat(22) },
      };
    },
  };
}

async function testGrantedPermissionPath() {
  const subscription = fakeSubscription();
  const fetchCalls = [];
  let subscribedWith = null;
  const registration = {
    pushManager: {
      async getSubscription() { return null; },
      async subscribe(options) {
        subscribedWith = options;
        return subscription;
      },
    },
  };
  const result = await enableWebPush({
    navigatorObject: {
      serviceWorker: {
        async register(url, options) {
          assert.equal(url, "/service-worker.js?v=independent-mss-1");
          assert.deepEqual(options, { scope: "/" });
          return registration;
        },
      },
    },
    notificationObject: {
      permission: "default",
      async requestPermission() { return "granted"; },
    },
    async fetchImpl(url, options) {
      fetchCalls.push({ url, options });
      return { ok: true };
    },
    vapidPublicKey: "AAAA",
  });

  assert.equal(result.state, "subscribed");
  assert.equal(result.subscription, subscription);
  assert.equal(subscribedWith.userVisibleOnly, true);
  assert.ok(subscribedWith.applicationServerKey instanceof Uint8Array);
  assert.equal(fetchCalls.length, 1);
  assert.equal(fetchCalls[0].url, "/api/notifications/subscriptions");
  assert.equal(fetchCalls[0].options.method, "POST");
  assert.equal(JSON.parse(fetchCalls[0].options.body).endpoint, subscription.endpoint);
}

async function testDeniedPermissionPath() {
  let subscribeCalled = false;
  let fetchCalled = false;
  const result = await enableWebPush({
    navigatorObject: {
      serviceWorker: {
        async register() {
          return {
            pushManager: {
              async getSubscription() { return null; },
              async subscribe() {
                subscribeCalled = true;
                return fakeSubscription();
              },
            },
          };
        },
      },
    },
    notificationObject: {
      permission: "default",
      async requestPermission() { return "denied"; },
    },
    async fetchImpl() {
      fetchCalled = true;
      return { ok: true };
    },
    vapidPublicKey: "AAAA",
  });

  assert.equal(result.state, "denied");
  assert.equal(subscribeCalled, false);
  assert.equal(fetchCalled, false);
}

async function testExpiredSubscriptionIsRenewed() {
  let unsubscribed = false;
  const expired = {
    ...fakeSubscription("https://push.example.test/expired"),
    async unsubscribe() { unsubscribed = true; },
  };
  const renewed = fakeSubscription("https://push.example.test/renewed");
  let postCount = 0;
  const result = await enableWebPush({
    navigatorObject: {
      serviceWorker: {
        async register() {
          return {
            pushManager: {
              async getSubscription() { return expired; },
              async subscribe() { return renewed; },
            },
          };
        },
      },
    },
    notificationObject: { permission: "granted" },
    async fetchImpl() {
      postCount += 1;
      return postCount === 1 ? { ok: false, status: 410 } : { ok: true, status: 201 };
    },
    vapidPublicKey: "AAAA",
  });

  assert.equal(unsubscribed, true);
  assert.equal(postCount, 2);
  assert.equal(result.subscription, renewed);
}

async function testServiceWorkerPushAndClick() {
  const listeners = {};
  const shown = [];
  const navigated = [];
  const opened = [];
  const readRequests = [];
  let focusCount = 0;
  const existingClient = {
    url: "https://edge.example.test/diagnostics/activation-feasibility?symbol=OTHER",
    async navigate(url) { navigated.push(url); },
    async focus() { focusCount += 1; },
  };
  let currentClients = [existingClient];
  const self = {
    location: { origin: "https://edge.example.test" },
    async fetch(url, options) {
      readRequests.push({ url, options });
      return { ok: true };
    },
    addEventListener(type, listener) { listeners[type] = listener; },
    skipWaiting() {},
    registration: {
      async showNotification(title, options) { shown.push({ title, options }); },
    },
    clients: {
      async claim() {},
      async matchAll() { return currentClients; },
      async openWindow(url) { opened.push(url); },
    },
  };
  const source = fs.readFileSync(
    path.join(__dirname, "../app/static/service-worker.js"),
    "utf8",
  );
  const context = { self, URL, URLSearchParams, encodeURIComponent };
  vm.runInNewContext(source, context);

  assert.equal(typeof listeners.push, "function");
  assert.equal(typeof listeners.notificationclick, "function");
  assert.equal(listeners.fetch, undefined, "worker must not cache or intercept MRZ API reads");

  async function push(payload) {
    let work;
    listeners.push({
      data: { json() { return payload; } },
      waitUntil(promise) { work = promise; },
    });
    await work;
    return shown[shown.length - 1];
  }

  async function click(notification) {
    let work;
    listeners.notificationclick({
      notification: { data: notification.options.data, close() {} },
      waitUntil(promise) { work = promise; },
    });
    await work;
  }

  const activation = await push({
    event_id: "BTCUSDT:1:MRZ_ACTIVATED:event-4",
    source_event_key: "BTCUSDT:1:MRZ_ACTIVATED:event-4",
    event_type: "MRZ_ACTIVATED",
    title: "BTCUSDT MRZ Activated",
    body: "BTD · 77,309.19–77,436.91",
    symbol: "BTCUSDT",
    destination: "/mrz/symbols?symbol=BTCUSDT",
    url: "/mrz/symbols?symbol=BTCUSDT",
  });
  assert.equal(activation.options.data.event_type, "MRZ_ACTIVATED");
  assert.equal(
    activation.options.data.destination,
    "/mrz/symbols?symbol=BTCUSDT",
  );

  const migration = await push({
    event_id: "BTCUSDT:2:MRZ_MIGRATED:event-8",
    source_event_key: "BTCUSDT:2:MRZ_MIGRATED:event-8",
    event_type: "MRZ_MIGRATED",
    title: "BTCUSDT MRZ Migrated",
    body: "BTD · 77,309.19–77,436.91 → 78,919.34–79,030",
    symbol: "BTCUSDT",
    destination: "/mrz/symbols?symbol=BTCUSDT",
  });
  assert.equal(migration.options.data.event_type, "MRZ_MIGRATED");
  assert.equal(
    migration.options.data.destination,
    "/mrz/symbols?symbol=BTCUSDT",
  );

  const candidateIdentity = "a".repeat(64);
  const nearMissDestination = `/diagnostics/activation-feasibility?symbol=RGTI&candidate=${candidateIdentity}#current-production-near-misses`;
  const nearMiss = await push({
    event_id: `near-miss:RGTI:STR:${candidateIdentity}`,
    source_event_key: `near-miss:RGTI:STR:${candidateIdentity}`,
    event_type: "MRZ_NEAR_MISS",
    title: "RGTI MRZ Near Miss",
    body: "STR · 1.02% required · 1.00% production threshold",
    symbol: "RGTI",
    candidate_identity: candidateIdentity,
    destination: nearMissDestination,
  });
  assert.equal(nearMiss.options.data.event_type, "MRZ_NEAR_MISS");
  assert.equal(nearMiss.options.data.destination, nearMissDestination);

  await push({
    event_id: "POST_ACTIVATION_PRESSURE_CHANGED:ZECUSDT:event-4:event-6:DOWN",
    source_event_key: "POST_ACTIVATION_PRESSURE_CHANGED:ZECUSDT:event-4:event-6:DOWN",
    event_type: "POST_ACTIVATION_PRESSURE_CHANGED",
    title: "ZECUSDT · Downward Pressure",
    body: "Post-activation activity materially favors below-envelope observations",
    symbol: "ZECUSDT",
    destination: "/mrz/pressure?symbol=ZECUSDT",
  });
  assert.equal(shown.length, 3, "retired Pressure pushes are ignored");

  await click(activation);
  await click(migration);
  await click(nearMiss);
  assert.deepEqual(navigated, [
    "https://edge.example.test/mrz/symbols?symbol=BTCUSDT",
    "https://edge.example.test/mrz/symbols?symbol=BTCUSDT",
    `https://edge.example.test${nearMissDestination}`,
  ]);
  assert.equal(focusCount, 3, "the existing EDGE client is focused after navigation");
  assert.deepEqual(
    readRequests.slice(0, 3).map((request) => ({
      url: request.url,
      method: request.options.method,
      source_event_key: JSON.parse(request.options.body).source_event_key,
    })),
    [activation, migration, nearMiss].map((notification) => ({
      url: "/api/notifications/inbox/read-by-source",
      method: "POST",
      source_event_key: notification.options.data.source_event_key,
    })),
    "each push click marks only its canonical logical notification read",
  );

  currentClients = [];
  await click({ options: { data: {
    source_event_key: "POST_ACTIVATION_PRESSURE_CHANGED:ZECUSDT:event-4:event-6:DOWN",
    destination: "/mrz/events?symbol=ZECUSDT&type=historical-pressure",
  } } });
  assert.equal(
    opened[0],
    "https://edge.example.test/mrz/events?symbol=ZECUSDT",
    "an already displayed legacy Pressure notification opens operational history without Pressure UI",
  );

  const legacy = await push({
    event_id: "legacy",
    event_type: "MRZ_ACTIVATED",
    symbol: "BTCUSDT",
    url: "/?symbol=BTCUSDT",
  });
  assert.equal(legacy.options.data.destination, "/");
  await click(legacy);
  assert.equal(opened[1], "https://edge.example.test/");
  assert.equal(readRequests.length, 4, "legacy push without canonical identity stays unread");

  const external = await push({
    event_id: "invalid-external",
    event_type: "MRZ_ACTIVATED",
    symbol: "BTCUSDT",
    destination: "https://attacker.example/phish",
  });
  assert.equal(external.options.data.destination, "/");
  await click(external);
  assert.equal(opened[2], "https://edge.example.test/");
  assert.equal(readRequests.length, 4, "unsafe push without canonical identity stays unread");
  assert.equal(context.safeNotificationPath("https://attacker.example/phish"), "/");

  const pivot = "12345678-1234-1234-1234-123456789abc";
  const checkpoint = "9abcdef0-1234-1234-1234-123456789abc:73";
  const instrument = "456789ab-1234-1234-1234-123456789abc";
  const params = new URLSearchParams({
    symbol: "QACLOSED", tab: "map", event: `mss:${pivot}`,
    event_kind: "BEARISH_MSS", checkpoint, instrument_id: instrument,
  });
  const destination = `/mrz/symbols?${params}`;
  assert.equal(safeNotificationPath(destination, "https://edge.example.test"), destination);
  assert.equal(context.safeNotificationPath(destination.replace("%3A73", "%3A0")), "/");
  assert.equal(context.safeNotificationPath("/mrz/symbols?symbol=QACLOSED", true), "/");
  const pushCount = shown.length;
  await push({event_type: "MSS", destination: "/mrz/symbols?symbol=QACLOSED"});
  assert.equal(shown.length, pushCount);
  const mss = await push({
    event_type: "MSS", event_id: `mss:${pivot}`, source_event_key: `mss:${pivot}`,
    title: "QACLOSED · Bearish MSS", body: "Broken HL 117.50 · SELL · Deep Discount", destination,
  });
  assert.equal(mss.options.data.destination, destination);
  assert.equal(mss.options.tag, `edge-mrz:mss:${pivot}`);
  await click(mss);
  const landing = new URL(opened[3]);
  assert.equal(landing.searchParams.get("event"), `mss:${pivot}`);
  assert.equal(landing.searchParams.get("checkpoint"), checkpoint);
  const invalidationEvent = `mss-invalidation:${pivot}`;
  const invalidationPath = `/mrz/symbols?${new URLSearchParams({symbol: "QACLOSED", tab: "map", event: invalidationEvent, event_kind: "BEARISH_MSS_INVALIDATED", checkpoint, instrument_id: instrument})}`;
  const invalidation = await push({event_type: "MSS_INVALIDATED", event_id: invalidationEvent, source_event_key: invalidationEvent,
    title: "QACLOSED · Bearish MSS Invalidated", destination: invalidationPath});
  assert.equal(invalidation.options.data.destination, invalidationPath);
  assert.equal(invalidation.options.tag, `edge-mrz:${invalidationEvent}`);
  assert.notEqual(invalidation.options.tag, mss.options.tag);
  assert.equal(safeNotificationPath(invalidationPath, "https://edge.example.test", true), invalidationPath);
  assert.equal(safeNotificationPath(invalidationPath.replace("BEARISH_MSS_INVALIDATED", "BEARISH_MSS"), "https://edge.example.test", true), "/");
  const stdevEvent = "stdev:qa-observation";
  const cutoff = "2026-12-03T00:15:01.123456Z";
  const stdevPath = "/mrz/symbols?" + new URLSearchParams({
    symbol: "QACLOSED", tab: "map", event: stdevEvent, event_kind: "STDEV_OBSERVATION",
    as_known_at: cutoff, instrument_id: instrument,
  });
  const stdev = await push({event_type: "STDEV", event_id: stdevEvent,
    source_event_key: stdevEvent, destination: stdevPath});
  assert.equal(stdev.options.data.destination, stdevPath);
  assert.equal(safeNotificationPath(stdevPath, "https://edge.example.test", false, true), stdevPath);
  const countBeforeInvalidStdev = shown.length;
  await push({event_type: "STDEV", destination: "/mrz/symbols?symbol=QACLOSED"});
  assert.equal(shown.length, countBeforeInvalidStdev);
  await click(stdev);
  const stdevLanding = new URL(opened.at(-1));
  assert.equal(stdevLanding.searchParams.get("event"), stdevEvent);
  assert.equal(stdevLanding.searchParams.get("as_known_at"), cutoff);
  assert.equal(landing.searchParams.get("return"), "/mrz/watchlists?inbox=open");
  assert.equal(readRequests.length, 6);
  assert.equal(JSON.parse(readRequests.at(-1).options.body).source_event_key, stdevEvent);

  for (const kind of ["EH","EL"]) {
    const identity = "SD:"+"b".repeat(24);
    const native = "SD:"+ (kind==="EH"?"c":"d").repeat(24);
    const equalPath = "/mrz/symbols?" + new URLSearchParams({symbol:"QAEQUAL",tab:"map",development:identity,event:identity,
      event_kind:`STRUCTURAL_${kind}_CONFIRMED`,checkpoint,instrument_id:instrument});
    const notice = await push({event_type:"STRUCTURAL_DEVELOPMENT",event_id:native,source_event_key:native,
      title:`QAEQUAL · Equal level (${kind}) confirmed`,body:"Confirmed · Pivot 144.15",destination:equalPath});
    assert.equal(notice.options.tag,"edge-mrz:"+native);
    assert.equal(notice.options.data.destination,equalPath);
    assert.equal(safeNotificationPath(equalPath,"https://edge.example.test"),equalPath);
    assert.equal(context.safeNotificationPath(equalPath.replace("%3A73","%3A0")),"/");
    await click(notice);
    assert.equal(new URL(opened.at(-1)).searchParams.get("development"),identity);
    assert.equal(JSON.parse(readRequests.at(-1).options.body).source_event_key,native);
  }

}

async function main() {
  assert.equal(supportsWebPush({
    navigator: { serviceWorker: {} },
    PushManager: function PushManager() {},
    Notification: function Notification() {},
  }), true);
  assert.equal(supportsWebPush({ navigator: {} }), false);
  assert.equal(
    safeNotificationPath(
      "/mrz/symbols?symbol=WLDUSDT",
      "https://edge.example.test",
    ),
    "/mrz/symbols?symbol=WLDUSDT",
  );
  assert.equal(
    safeNotificationPath(
      "/mrz/symbols?symbol=WLDUSDT&unsafe=ignored#unexpected",
      "https://edge.example.test",
    ),
    "/mrz/symbols?symbol=WLDUSDT",
  );
  assert.equal(
    safeNotificationPath(
      "/mrz/watchlists?group=all&window=20D&symbol=BTCUSDT&transition=17",
      "https://edge.example.test",
    ),
    "/mrz/watchlists?group=all&window=20D&symbol=BTCUSDT&transition=17",
  );
  assert.equal(
    safeNotificationPath(
      "/mrz/watchlists?symbol=BTCUSDT&transition=bad",
      "https://edge.example.test",
    ),
    "/",
  );
  assert.equal(
    safeNotificationPath(
      "/mrz/pressure?symbol=WLDUSDT",
      "https://edge.example.test",
    ),
    "/mrz/events?symbol=WLDUSDT",
  );
  assert.equal(
    safeNotificationPath(
      "/mrz/events?symbol=WLDUSDT&type=historical-pressure",
      "https://edge.example.test",
    ),
    "/mrz/events?symbol=WLDUSDT",
    "legacy Event History links resolve to operational history",
  );
  assert.equal(
    safeNotificationPath(
      "/mrz/pressure-history?symbol=WLDUSDT",
      "https://edge.example.test",
    ),
    "/mrz/events?symbol=WLDUSDT",
  );
  assert.equal(
    safeNotificationPath("/?symbol=WLDUSDT", "https://edge.example.test"),
    "/?symbol=WLDUSDT",
  );
  assert.equal(
    safeNotificationPath(
      "/diagnostics/mrz-robustness?symbol=WLDUSDT#post-activation",
      "https://edge.example.test",
    ),
    "/diagnostics/mrz-robustness?symbol=WLDUSDT#post-activation",
  );
  assert.equal(
    safeNotificationPath(
      "/diagnostics/mrz-robustness?symbol=WLDUSDT#active-mrz",
      "https://edge.example.test",
    ),
    "/diagnostics/mrz-robustness?symbol=WLDUSDT#active-mrz",
  );
  assert.equal(
    safeNotificationPath(
      "/diagnostics/mrz-robustness?symbol=WLDUSDT#migration-history",
      "https://edge.example.test",
    ),
    "/diagnostics/mrz-robustness?symbol=WLDUSDT#migration-history",
  );
  assert.equal(
    safeNotificationPath(
      "/diagnostics/mrz-robustness?symbol=WLDUSDT#unknown",
      "https://edge.example.test",
    ),
    "/",
  );
  assert.equal(
    safeNotificationPath(
      `/diagnostics/activation-feasibility?symbol=WLDUSDT&candidate=${"a".repeat(64)}#current-production-near-misses`,
      "https://edge.example.test",
    ),
    `/diagnostics/activation-feasibility?symbol=WLDUSDT&candidate=${"a".repeat(64)}#current-production-near-misses`,
  );
  assert.equal(
    safeNotificationPath(
      "/diagnostics/activation-feasibility?symbol=WLDUSDT&candidate=bad",
      "https://edge.example.test",
    ),
    "/",
  );
  assert.equal(
    safeNotificationPath("https://attacker.example/phish", "https://edge.example.test"),
    "/",
  );
  assert.equal(
    formatNotificationTimestamp(
      "2026-09-21T12:24:00Z",
      (value) => value === "2026-09-21T12:24:00Z"
        ? "21 Sep 2026 · 08:24 UTC−4"
        : null,
    ),
    "21 Sep 2026 · 08:24 UTC−4",
  );
  assert.equal(
    formatNotificationTimestamp(null, () => null),
    "Time unavailable",
  );
  await testGrantedPermissionPath();
  await testDeniedPermissionPath();
  await testExpiredSubscriptionIsRenewed();
  await testServiceWorkerPushAndClick();
  await testInboxBulkActionsUseDistinctConfirmedEndpoints();
  await testHeaderOnlyControllerLoadsSharedActionsWithoutPushSetup();
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
