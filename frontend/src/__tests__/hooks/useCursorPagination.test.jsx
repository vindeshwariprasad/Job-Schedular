import { describe, it, expect } from "vitest";
import { renderHook, act } from "@testing-library/react";
import { useCursorPagination } from "../../hooks/useCursorPagination";

describe("useCursorPagination", () => {
  it("starts on the first page with no cursor", () => {
    const { result } = renderHook(() => useCursorPagination());
    expect(result.current.cursor).toBeNull();
    expect(result.current.direction).toBe("next");
    expect(result.current.pageNumber).toBe(1);
  });

  it("goNext moves forward and counts pages", () => {
    const { result } = renderHook(() => useCursorPagination());
    act(() => result.current.goNext("c2"));
    expect(result.current).toMatchObject({ cursor: "c2", direction: "next", pageNumber: 2 });
    act(() => result.current.goNext("c3"));
    expect(result.current.pageNumber).toBe(3);
  });

  it("goNext without a cursor does nothing", () => {
    const { result } = renderHook(() => useCursorPagination());
    act(() => result.current.goNext(null));
    expect(result.current.pageNumber).toBe(1);
    expect(result.current.cursor).toBeNull();
  });

  it("goPrev moves back with the prev cursor", () => {
    const { result } = renderHook(() => useCursorPagination());
    act(() => result.current.goNext("c2"));
    act(() => result.current.goNext("c3"));
    act(() => result.current.goPrev("p2"));
    expect(result.current).toMatchObject({ cursor: "p2", direction: "prev", pageNumber: 2 });
  });

  it("goPrev without a cursor returns to the first page", () => {
    const { result } = renderHook(() => useCursorPagination());
    act(() => result.current.goNext("c2"));
    act(() => result.current.goPrev(null));
    expect(result.current).toMatchObject({ cursor: null, direction: "next", pageNumber: 1 });
  });

  it("page counter never goes below 1", () => {
    const { result } = renderHook(() => useCursorPagination());
    act(() => result.current.goPrev("p0"));
    expect(result.current.pageNumber).toBe(1);
  });

  it("reset returns to the first page", () => {
    const { result } = renderHook(() => useCursorPagination());
    act(() => result.current.goNext("c2"));
    act(() => result.current.goNext("c3"));
    act(() => result.current.reset());
    expect(result.current).toMatchObject({ cursor: null, direction: "next", pageNumber: 1 });
  });

  it("changing the reset key (filter) restarts from the first page immediately", () => {
    const { result, rerender } = renderHook(({ key }) => useCursorPagination(key), {
      initialProps: { key: "ALL" },
    });
    act(() => result.current.goNext("c2"));
    expect(result.current.cursor).toBe("c2");

    rerender({ key: "FAILED" });
    // The stale cursor (from the ALL filter) must never be used with FAILED.
    expect(result.current.cursor).toBeNull();
    expect(result.current.pageNumber).toBe(1);
  });

  it("same reset key keeps the position", () => {
    const { result, rerender } = renderHook(({ key }) => useCursorPagination(key), {
      initialProps: { key: "ALL" },
    });
    act(() => result.current.goNext("c2"));
    rerender({ key: "ALL" });
    expect(result.current.cursor).toBe("c2");
  });
});
