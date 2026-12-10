import { describe, it, expect } from "vitest";
import { buildCron, describeCron, UNIT_LIMITS } from "../../utils/cron";

describe("buildCron", () => {
  it.each([
    ["5", "minutes", "*/5 * * * *"],
    ["59", "minutes", "*/59 * * * *"],
    ["1", "hours", "0 */1 * * *"],
    ["23", "hours", "0 */23 * * *"],
    ["1", "days", "0 0 */1 * *"],
    ["30", "days", "0 0 */30 * *"],
    [" 7 ", "minutes", "*/7 * * * *"],
  ])("builds every %s %s", (n, unit, expected) => {
    expect(buildCron(n, unit)).toBe(expected);
  });

  it.each([
    ["60", "minutes"], // would be */60: fires once an hour, not every 60 minutes
    ["90", "minutes"],
    ["24", "hours"],
    ["31", "days"],
    ["0", "minutes"],
    ["-5", "minutes"],
    ["1.5", "minutes"],
    ["1e2", "minutes"],
    ["abc", "minutes"],
    ["", "minutes"],
    [null, "minutes"],
    ["5", "weeks"],
  ])("rejects %s %s", (n, unit) => {
    expect(buildCron(n, unit)).toBeNull();
  });

  it("limits match the backend's maximum step per field", () => {
    expect(UNIT_LIMITS).toEqual({ minutes: 59, hours: 23, days: 30 });
  });
});

describe("describeCron", () => {
  it.each([
    ["*/1 * * * *", "Every 1 minute"],
    ["*/5 * * * *", "Every 5 minutes"],
    ["0 */1 * * *", "Every 1 hour"],
    ["0 */2 * * *", "Every 2 hours"],
    ["0 0 */1 * *", "Every 1 day"],
    ["0 0 */3 * *", "Every 3 days"],
  ])("describes %s", (cron, text) => {
    expect(describeCron(cron)).toBe(text);
  });

  it("falls back to the raw expression for custom crons", () => {
    expect(describeCron("0 9 * * mon-fri")).toBe("0 9 * * mon-fri");
  });
});
