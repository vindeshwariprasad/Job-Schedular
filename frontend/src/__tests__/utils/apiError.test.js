import { describe, it, expect } from "vitest";
import { getApiErrorDetail, getApiErrorMessage } from "../../utils/apiError";

const withDetail = (detail) => ({ response: { data: { detail } } });

describe("getApiErrorMessage", () => {
  it("uses the message from a structured error", () => {
    const err = withDetail({ error_code: "INVALID_CRON", message: "hour value '25' is out of range 0-23" });
    expect(getApiErrorMessage(err)).toBe("hour value '25' is out of range 0-23");
  });

  it("uses a plain string detail", () => {
    expect(getApiErrorMessage(withDetail("Too many requests."))).toBe("Too many requests.");
  });

  it("uses the first FastAPI validation message", () => {
    const err = withDetail([{ msg: "Value error, bad input" }]);
    expect(getApiErrorMessage(err)).toBe("bad input");
  });

  it("never returns an object (the bug this helper replaced)", () => {
    expect(getApiErrorMessage(withDetail({ error_code: "X" }), "fallback")).toBe("fallback");
    expect(getApiErrorMessage(withDetail([{}]), "fallback")).toBe("fallback");
  });

  it("falls back for network errors and undefined", () => {
    expect(getApiErrorMessage(new Error("Network Error"), "fallback")).toBe("fallback");
    expect(getApiErrorMessage(undefined)).toBe("Something went wrong");
  });
});

describe("getApiErrorDetail", () => {
  it("returns the structured detail object", () => {
    const detail = { error_code: "INVALID_CRON", message: "m", position: 2 };
    expect(getApiErrorDetail(withDetail(detail))).toEqual(detail);
  });

  it("returns null for strings, arrays and missing responses", () => {
    expect(getApiErrorDetail(withDetail("text"))).toBeNull();
    expect(getApiErrorDetail(withDetail([{ msg: "x" }]))).toBeNull();
    expect(getApiErrorDetail(new Error("boom"))).toBeNull();
  });
});
