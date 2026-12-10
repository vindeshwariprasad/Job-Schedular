import { describe, it, expect } from "vitest";
import { cursorParams } from "../../api/pagination";

describe("cursorParams", () => {
  it("first page sends only the size", () => {
    expect(cursorParams()).toEqual({ size: 20 });
    expect(cursorParams({ size: 50 })).toEqual({ size: 50 });
  });

  it("navigation sends cursor and direction", () => {
    expect(cursorParams({ cursor: "abc", direction: "prev", size: 10 })).toEqual({
      size: 10,
      cursor: "abc",
      direction: "prev",
    });
  });

  it("direction defaults to next", () => {
    expect(cursorParams({ cursor: "abc" })).toEqual({ size: 20, cursor: "abc", direction: "next" });
  });

  it("a null cursor means the first page even if a direction is given", () => {
    expect(cursorParams({ cursor: null, direction: "prev" })).toEqual({ size: 20 });
  });
});
