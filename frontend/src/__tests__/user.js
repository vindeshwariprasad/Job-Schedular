import userEvent, { PointerEventsCheckLevel } from "@testing-library/user-event";

/**
 * Shared user-event setup for all component/page tests.
 *
 * Why: before every click and keystroke, user-event checks whether the
 * target has `pointer-events: none` by calling jsdom's getComputedStyle,
 * which is very slow. Measured on the Register page, it made tests ~4x
 * slower, and under CI-like load (suite running alongside other work)
 * tests intermittently hit the timeout.
 *
 * Trade-off: tests no longer fail if an element is blocked purely by CSS
 * `pointer-events: none`. Our UI disables controls with the `disabled`
 * attribute (still enforced by user-event), never with that CSS rule.
 *
 * Use `setupUser()` instead of `userEvent.setup()`; options pass through.
 */
export function setupUser(options = {}) {
  return userEvent.setup({ pointerEventsCheck: PointerEventsCheckLevel.Never, ...options });
}
