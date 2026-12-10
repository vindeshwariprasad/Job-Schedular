// Largest step each cron field accepts. Beyond these, "*/n" no longer means
// "every n" (e.g. "*/90 * * * *" only fires at minute 0, i.e. hourly).
export const UNIT_LIMITS = { minutes: 59, hours: 23, days: 30 };

/** Build a cron expression for "every N <unit>", or null if the input is invalid. */
export function buildCron(interval, unit) {
  const text = String(interval ?? "").trim();
  if (!/^\d+$/.test(text)) return null;
  const n = Number(text);
  if (n < 1 || n > (UNIT_LIMITS[unit] ?? 0)) return null;

  switch (unit) {
    case "minutes":
      return `*/${n} * * * *`;
    case "hours":
      return `0 */${n} * * *`;
    case "days":
      return `0 0 */${n} * *`;
    default:
      return null;
  }
}

/** Human-readable label for the expressions buildCron produces; raw cron otherwise. */
export function describeCron(cron) {
  const minMatch = cron.match(/^\*\/(\d+) \* \* \* \*$/);
  if (minMatch) return `Every ${minMatch[1]} minute${minMatch[1] === "1" ? "" : "s"}`;

  const hrMatch = cron.match(/^0 \*\/(\d+) \* \* \*$/);
  if (hrMatch) return `Every ${hrMatch[1]} hour${hrMatch[1] === "1" ? "" : "s"}`;

  const dayMatch = cron.match(/^0 0 \*\/(\d+) \* \*$/);
  if (dayMatch) return `Every ${dayMatch[1]} day${dayMatch[1] === "1" ? "" : "s"}`;

  return cron;
}
