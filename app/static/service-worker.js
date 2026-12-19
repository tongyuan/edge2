const EDGE_ORIGIN = self.location.origin;
const SYMBOL_PATTERN = /^[A-Z0-9][A-Z0-9:._-]{0,39}$/;
const UUID_PATTERN = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const CANDIDATE_PATTERN = /^[a-f0-9]{64}$/;
const OPERATOR_CARD_SECTIONS = new Set([
  "active-mrz",
  "migration-history",
  "post-activation",
]);

function safeNotificationPath(candidate, requireMss = false, requireStdev = false) {
  try {
    const parsed = new URL(typeof candidate === "string" ? candidate : "/", EDGE_ORIGIN);
    if (parsed.origin !== EDGE_ORIGIN || ((requireMss || requireStdev) && parsed.pathname !== "/mrz/symbols")) return "/";
    const symbol = parsed.searchParams.get("symbol");
    if (!symbol || !SYMBOL_PATTERN.test(symbol)) return "/";
    if (parsed.pathname === "/mrz/watchlists") {
      const transition = parsed.searchParams.get("transition");
      if (!transition || !/^[1-9][0-9]*$/.test(transition)) return "/";
      return `/mrz/watchlists?group=all&window=20D&symbol=${encodeURIComponent(symbol)}&transition=${transition}`;
    }
    if (parsed.pathname === "/") return `/?symbol=${encodeURIComponent(symbol)}`;
    if (parsed.pathname === "/mrz/symbols") {
      const event = parsed.searchParams.get("event");
      const kind = parsed.searchParams.get("event_kind");
      if (requireStdev || kind === "STDEV_OBSERVATION" || event?.startsWith("stdev:")) {
        const at = parsed.searchParams.get("as_known_at") || "";
        const instrument = parsed.searchParams.get("instrument_id");
        if (requireMss || kind !== "STDEV_OBSERVATION" || !/^stdev:[^\u0000-\u001f\u007f]{1,160}$/.test(event || "")
          || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(at)
          || !Number.isFinite(Date.parse(at)) || (instrument && !UUID_PATTERN.test(instrument))) return "/";
        const params = new URLSearchParams({ symbol, tab: "map", event, event_kind: kind, as_known_at: at });
        if (instrument) params.set("instrument_id", instrument);
        return `/mrz/symbols?${params}`;
      }
      if (requireMss || event?.startsWith("mss:") || event?.startsWith("mss-invalidation:") || ["BULLISH_MSS", "BEARISH_MSS", "BULLISH_MSS_INVALIDATED", "BEARISH_MSS_INVALIDATED"].includes(kind)) {
        const checkpoint = parsed.searchParams.get("checkpoint") || "";
        const instrument = parsed.searchParams.get("instrument_id") || "";
        const [epoch, publication, extra] = checkpoint.split(":");
        const invalidation = kind === "BULLISH_MSS_INVALIDATED" || kind === "BEARISH_MSS_INVALIDATED";
        const prefix = invalidation ? "mss-invalidation:" : "mss:";
        if (!event?.startsWith(prefix) || !UUID_PATTERN.test(event.slice(prefix.length))
          || !["BULLISH_MSS", "BEARISH_MSS", "BULLISH_MSS_INVALIDATED", "BEARISH_MSS_INVALIDATED"].includes(kind)
          || !UUID_PATTERN.test(epoch) || !/^[1-9][0-9]*$/.test(publication || "")
          || extra !== undefined || !UUID_PATTERN.test(instrument)) return "/";
        const params = new URLSearchParams({
          symbol, tab: "map", event, event_kind: kind, checkpoint, instrument_id: instrument,
        });
        return `/mrz/symbols?${params}`;
      }
      const development = parsed.searchParams.get("development");
      if (kind === "STRUCTURAL_EH_CONFIRMED" || kind === "STRUCTURAL_EL_CONFIRMED") {
        const checkpoint = parsed.searchParams.get("checkpoint") || "";
        const instrument = parsed.searchParams.get("instrument_id") || "";
        const [epoch, publication, extra] = checkpoint.split(":");
        if (!/^SD:[a-f0-9]{24}$/.test(development || "") || event !== development
          || !UUID_PATTERN.test(epoch) || !/^[1-9][0-9]*$/.test(publication || "")
          || extra !== undefined || !UUID_PATTERN.test(instrument)) return "/";
        const params = new URLSearchParams({symbol, tab: "map", development, event,
          event_kind: kind, checkpoint, instrument_id: instrument});
        return `/mrz/symbols?${params}`;
      }
      if (development && /^[1-9][0-9]*$/.test(development)) {
        return `/mrz/symbols?symbol=${encodeURIComponent(symbol)}&focus=migration-path&development=${development}`;
      }
      return `/mrz/symbols?symbol=${encodeURIComponent(symbol)}`;
    }
    if (parsed.pathname === "/mrz/pressure") return `/mrz/events?symbol=${encodeURIComponent(symbol)}`;
    if (
      parsed.pathname === "/mrz/events"
      && parsed.searchParams.get("type") === "historical-pressure"
    ) {
      return `/mrz/events?symbol=${encodeURIComponent(symbol)}`;
    }
    if (parsed.pathname === "/mrz/pressure-history") {
      return `/mrz/events?symbol=${encodeURIComponent(symbol)}`;
    }
    if (parsed.pathname === "/diagnostics/mrz-robustness") {
      const section = parsed.hash.startsWith("#") ? parsed.hash.slice(1) : "";
      if (!OPERATOR_CARD_SECTIONS.has(section)) return "/";
      return `/diagnostics/mrz-robustness?symbol=${encodeURIComponent(symbol)}#${section}`;
    }
    if (parsed.pathname !== "/diagnostics/activation-feasibility") return "/";
    const candidateIdentity = parsed.searchParams.get("candidate");
    if (!candidateIdentity || !CANDIDATE_PATTERN.test(candidateIdentity)) return "/";
    return `/diagnostics/activation-feasibility?symbol=${encodeURIComponent(symbol)}&candidate=${encodeURIComponent(candidateIdentity)}#current-production-near-misses`;
  } catch {
    return "/";
  }
}

async function markInboxNotificationRead(sourceEventKey) {
  if (typeof sourceEventKey !== "string" || sourceEventKey.length === 0) return;
  try {
    await self.fetch("/api/notifications/inbox/read-by-source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_event_key: sourceEventKey }),
    });
  } catch {
    // Navigation remains authoritative; an uncertain match stays unread.
  }
}

self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  let payload = {};
  try {
    payload = event.data ? event.data.json() : {};
  } catch {
    payload = {};
  }
  if (payload.event_type === "POST_ACTIVATION_PRESSURE_CHANGED") return;
  const eventId = typeof payload.event_id === "string" ? payload.event_id : "unknown";
  const sourceEventKey = typeof payload.source_event_key === "string"
    ? payload.source_event_key
    : null;
  const eventType = [
    "MRZ_ACTIVATED",
    "MRZ_MIGRATED",
    "MRZ_NEAR_MISS",
    "STRUCTURAL_DEVELOPMENT",
    "MSS",
    "MSS_INVALIDATED",
    "STDEV",
  ].includes(payload.event_type)
    ? payload.event_type
    : null;
  if (!eventType) return;
  const destination = safeNotificationPath(payload.destination, ["MSS", "MSS_INVALIDATED"].includes(eventType), eventType === "STDEV");
  if (["MSS", "MSS_INVALIDATED", "STDEV"].includes(eventType) && destination === "/") return;
  event.waitUntil(self.registration.showNotification(payload.title || "EDGE MRZ", {
    body: payload.body || "An authoritative MRZ changed.",
    icon: "/static/edge-intel-radar-icon-192.png",
    badge: "/static/edge-intel-radar-icon-192.png",
    tag: `edge-mrz:${eventId}`,
    renotify: false,
    data: {
      event_id: eventId,
      source_event_key: sourceEventKey,
      event_type: eventType,
      symbol: typeof payload.symbol === "string" ? payload.symbol : null,
      destination,
      url: destination,
    },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const isMss = ["MSS","MSS_INVALIDATED"].includes(event.notification.data?.event_type);
  const isStdev = event.notification.data?.event_type === "STDEV";
  const path = safeNotificationPath(event.notification.data?.destination, isMss, isStdev);
  if (isStdev && path === "/") return;
  const targetUrl = new URL(path, EDGE_ORIGIN);
  event.waitUntil((async () => {
    const readPromise = markInboxNotificationRead(
      event.notification.data?.source_event_key,
    );
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const existing = windows.find((client) => {
      try {
        return new URL(client.url).origin === EDGE_ORIGIN;
      } catch {
        return false;
      }
    });
    if ((isMss || isStdev) && path !== "/") {
      const origin = new URL(existing?.url || "/mrz/watchlists", EDGE_ORIGIN);
      if (origin.pathname !== "/mrz/watchlists") {
        origin.pathname = "/mrz/watchlists";
        origin.search = "?group=all&window=24H";
      }
      origin.searchParams.set("inbox", "open");
      targetUrl.searchParams.set("return", `${origin.pathname}${origin.search}`);
    }
    if (existing) {
      try {
        if (typeof existing.navigate === "function") {
          const navigated = await existing.navigate(targetUrl.href);
          await Promise.allSettled([readPromise, (navigated || existing).focus()]);
          return;
        }
      } catch {
        // Fall through to a direct destination launch.
      }
    }
    await Promise.allSettled([readPromise, self.clients.openWindow(targetUrl.href)]);
  })());
});
