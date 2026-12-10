import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { setupUser } from "../user";
import CursorPagination from "../../components/CursorPagination";

const items = (n) => Array.from({ length: n }, (_, i) => ({ id: i }));

function makePagination(overrides = {}) {
  return {
    cursor: null,
    direction: "next",
    pageNumber: 1,
    goNext: vi.fn(),
    goPrev: vi.fn(),
    reset: vi.fn(),
    ...overrides,
  };
}

describe("CursorPagination", () => {
  it("renders nothing without data", () => {
    const { container } = render(<CursorPagination page={undefined} pagination={makePagination()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing when everything fits on one page", () => {
    const page = { items: items(3), next_cursor: null, prev_cursor: null, has_more: false };
    const { container } = render(<CursorPagination page={page} pagination={makePagination()} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("first page: Previous disabled, Next enabled", () => {
    const page = { items: items(20), next_cursor: "n1", prev_cursor: null, has_more: true };
    render(<CursorPagination page={page} pagination={makePagination()} />);
    expect(screen.getByText("Page 1 · showing 20 items")).toBeInTheDocument();
    expect(screen.getByText("Previous")).toBeDisabled();
    expect(screen.getByText("Next")).toBeEnabled();
    expect(screen.queryByText("First")).not.toBeInTheDocument();
  });

  it("last page: Next disabled", () => {
    const page = { items: items(1), next_cursor: null, prev_cursor: "p", has_more: false };
    render(<CursorPagination page={page} pagination={makePagination({ cursor: "x", pageNumber: 2 })} />);
    expect(screen.getByText("Page 2 · showing 1 item")).toBeInTheDocument();
    expect(screen.getByText("Next")).toBeDisabled();
    expect(screen.getByText("Previous")).toBeEnabled();
  });

  it("Next and Previous pass the cursors from the response", async () => {
    const user = setupUser();
    const pagination = makePagination({ cursor: "x", pageNumber: 2 });
    const page = { items: items(20), next_cursor: "next-c", prev_cursor: "prev-c", has_more: true };
    render(<CursorPagination page={page} pagination={pagination} />);

    await user.click(screen.getByText("Next"));
    await user.click(screen.getByText("Previous"));

    expect(pagination.goNext).toHaveBeenCalledWith("next-c");
    expect(pagination.goPrev).toHaveBeenCalledWith("prev-c");
  });

  it("shows First from page 3 on and it resets", async () => {
    const user = setupUser();
    const pagination = makePagination({ cursor: "x", pageNumber: 3 });
    const page = { items: items(20), next_cursor: "n", prev_cursor: "p", has_more: true };
    render(<CursorPagination page={page} pagination={pagination} />);

    await user.click(screen.getByText("First"));
    expect(pagination.reset).toHaveBeenCalled();
  });

  it("buttons are disabled while a page is loading", () => {
    const page = { items: items(20), next_cursor: "n", prev_cursor: "p", has_more: true };
    render(
      <CursorPagination page={page} pagination={makePagination({ cursor: "x", pageNumber: 2 })} isFetching />,
    );
    expect(screen.getByText("Next")).toBeDisabled();
    expect(screen.getByText("Previous")).toBeDisabled();
  });

  it("counter shows 1 at the top even if the local count drifted", () => {
    // e.g. rows were deleted while navigating back
    const page = { items: items(5), next_cursor: "n", prev_cursor: null, has_more: true };
    render(<CursorPagination page={page} pagination={makePagination({ cursor: "x", pageNumber: 3 })} />);
    expect(screen.getByText(/^Page 1/)).toBeInTheDocument();
  });

  it("empty page after navigating offers a way back", async () => {
    const user = setupUser();
    const pagination = makePagination({ cursor: "x", pageNumber: 4 });
    const page = { items: [], next_cursor: null, prev_cursor: null, has_more: false };
    render(<CursorPagination page={page} pagination={pagination} />);

    expect(screen.getByText("No more items here.")).toBeInTheDocument();
    await user.click(screen.getByText("Back to first page"));
    expect(pagination.reset).toHaveBeenCalled();
  });

  it("is a labelled navigation landmark", () => {
    const page = { items: items(20), next_cursor: "n", prev_cursor: null, has_more: true };
    render(<CursorPagination page={page} pagination={makePagination()} />);
    expect(screen.getByRole("navigation", { name: "Pagination" })).toBeInTheDocument();
  });
});
