const UTC_MINUS_4_OFFSET_MILLISECONDS = 4 * 60 * 60 * 1000;

const operatorTimestampFormatter = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
});

function formatOperatorTimestampUtcMinus4(value) {
  if (!value) return null;
  const timestamp = new Date(value);
  if (Number.isNaN(timestamp.getTime())) return null;
  const shiftedTimestamp = new Date(timestamp.getTime() - UTC_MINUS_4_OFFSET_MILLISECONDS);
  const parts = Object.fromEntries(
    operatorTimestampFormatter.formatToParts(shiftedTimestamp)
      .filter(({ type }) => type !== "literal")
      .map(({ type, value: partValue }) => [type, partValue]),
  );
  return `${parts.day} ${parts.month} ${parts.year} · ${parts.hour}:${parts.minute} UTC−4`;
}

const operatorDateFormatter = new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", day: "numeric", month: "short" });

function formatOperatorDateUtcMinus4(value, includeYear = true) {
  if (value === null || value === undefined || value === "") return null;
  const instant = new Date(value).getTime();
  if (!Number.isFinite(instant)) return null;
  const date = new Date(instant - UTC_MINUS_4_OFFSET_MILLISECONDS);
  const label = operatorDateFormatter.format(date);
  return includeYear ? `${label} ${date.getUTCFullYear()}` : label;
}

if (typeof module === "object" && module.exports) {
  module.exports = { formatOperatorTimestampUtcMinus4, formatOperatorDateUtcMinus4 };
}
