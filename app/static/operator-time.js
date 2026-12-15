const operatorTimeZone = "America/New_York";

const operatorTimestampFormatter = new Intl.DateTimeFormat("en-GB", {
  timeZone: operatorTimeZone,
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

const operatorZoneFormatter = new Intl.DateTimeFormat("en-US", {
  timeZone: operatorTimeZone,
  timeZoneName: "short",
});

const operatorDateFormatter = new Intl.DateTimeFormat("en-GB", {
  timeZone: operatorTimeZone,
  day: "numeric",
  month: "short",
  year: "numeric",
});

function operatorInstant(value) {
  if (value === null || value === undefined || value === "") return null;
  // A wall-clock string without an offset would depend on the device timezone.
  if (typeof value === "string" && !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value)) return null;
  const instant = new Date(value);
  return Number.isFinite(instant.getTime()) ? instant : null;
}

function formatOperatorTimestamp(value) {
  const instant = operatorInstant(value);
  if (!instant) return null;
  const parts = Object.fromEntries(
    operatorTimestampFormatter.formatToParts(instant).map(({ type, value }) => [type, value]),
  );
  const zone = operatorZoneFormatter.formatToParts(instant).find(({ type }) => type === "timeZoneName").value;
  return `${parts.day} ${parts.month} ${parts.year} · ${parts.hour}:${parts.minute} ${zone}`;
}

function formatOperatorDate(value, includeYear = true) {
  const instant = operatorInstant(value);
  if (!instant) return null;
  const { day, month, year } = Object.fromEntries(
    operatorDateFormatter.formatToParts(instant).map(({ type, value }) => [type, value]),
  );
  return includeYear ? `${day} ${month} ${year}` : `${day} ${month}`;
}

if (typeof module === "object" && module.exports) {
  module.exports = { formatOperatorTimestamp, formatOperatorDate };
}
