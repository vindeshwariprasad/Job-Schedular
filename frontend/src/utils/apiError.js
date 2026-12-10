/**
 * Extract the structured error body from an axios error.
 *
 * The API returns errors as `{ detail: { error_code, message, ...extra } }`,
 * FastAPI validation errors as `{ detail: [{ msg, ... }] }`, and a few
 * middleware errors as `{ detail: "text" }`.
 */
export function getApiErrorDetail(err) {
  const detail = err?.response?.data?.detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail)) return detail;
  return null;
}

/** Return a human-readable message for any API error shape (never an object). */
export function getApiErrorMessage(err, fallback = "Something went wrong") {
  const detail = err?.response?.data?.detail;
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const msg = detail[0]?.msg;
    return typeof msg === "string" ? msg.replace("Value error, ", "") : fallback;
  }
  if (detail && typeof detail.message === "string" && detail.message) return detail.message;
  return fallback;
}
