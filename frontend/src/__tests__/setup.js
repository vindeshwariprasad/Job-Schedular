import "@testing-library/jest-dom";
import { act, cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// Flush all pending microtasks (resolved promises) before cleanup.
// This prevents React "not wrapped in act()" warnings caused by
// async operations (e.g. AuthProvider's getMe()) that resolve after
// the test body finishes but before the component unmounts.
afterEach(async () => {
  await act(async () => {
    // Drain the microtask queue so pending setState calls complete
    // while the component tree is still mounted.
  });
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
  MockWebSocket.instances = [];
});

// Mock window.matchMedia
Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: vi.fn().mockImplementation((query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })),
});

// Mock ResizeObserver (needed by Recharts)
global.ResizeObserver = vi.fn().mockImplementation(() => ({
  observe: vi.fn(),
  unobserve: vi.fn(),
  disconnect: vi.fn(),
}));

// Mock WebSocket
class MockWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;
    MockWebSocket.instances.push(this);
    setTimeout(() => {
      this.readyState = 1;
      this.onopen?.();
    }, 0);
  }
  send() {}
  close() {
    this.readyState = 3;
    this.onclose?.();
  }
}
MockWebSocket.instances = [];
MockWebSocket.CONNECTING = 0;
MockWebSocket.OPEN = 1;
MockWebSocket.CLOSING = 2;
MockWebSocket.CLOSED = 3;
global.WebSocket = MockWebSocket;
