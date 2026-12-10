# Job Scheduler: Frontend

The dashboard for the [Job Scheduler](../README.md): a React single-page app
for jobs, schedules, executions, the dead letter queue, queues and metrics,
with live updates over WebSocket.

**Stack:** React 19 · Vite 7 · React Router 7 · TanStack Query 5 (server state) ·
TanStack Table 8 · Tailwind CSS 4 · Recharts 3 · axios · Vitest + React Testing Library.

## Run it

Needs Node 20 and the API running on `http://localhost:8000` (see the root README).

```bash
npm ci            # exact versions from package-lock.json
npm run dev       # http://localhost:5173
```

The app always calls **same-origin** paths (`/api/v1`, `/ws`, `/health`),
exactly as it does in production behind nginx. In development the Vite server
proxies them to the API, so no CORS setup is needed:

| Setting | Default | Use |
|---|---|---|
| `VITE_DEV_API_TARGET` (dev server) | `http://localhost:8000` | Where `npm run dev` forwards `/api`, `/ws`, `/health` |
| `VITE_API_URL` (build time) | `/api/v1` | Only if the API is served from a different origin than the UI |

```bash
VITE_DEV_API_TARGET=http://localhost:18000 npm run dev   # API on another port
```

## Test, lint, build

```bash
npm test          # all tests once (Vitest, jsdom)
npm run test:watch
npm run test:coverage   # with a coverage report (coverage/, git-ignored)
npm run lint      # ESLint
npm run build     # production build into dist/
npm run preview   # serve the build locally
```

- **Tests:** 359 tests in 44 files, 85% line coverage. They mock the HTTP layer, so they need no backend. Shared helpers: `src/__tests__/test-utils.jsx` (mock data) and `src/__tests__/user.js` (`setupUser()`, a faster user-event setup).
- **On Windows:** run the tests from PowerShell/CMD in a path that starts with `C:\`. From Git Bash (`/c/...`) a drive-letter case mismatch makes every suite fail with *"Vitest failed to find the current suite"*.
- **On low-memory machines:** limit parallelism with `npx vitest run --maxWorkers=2`.
- Tests that call the API through the browser and nginx (no mocks) live outside this folder: the end-to-end smoke test (`scripts/smoke_test.py`) and the screenshot run (`scripts/screenshots.py`).

## How it's organised

```
src/
├── api/          axios calls, one file per area (auth.js sets the base URL + JWT header)
├── hooks/        TanStack Query hooks (useJobs, useExecutions, useMetrics, …) and
│                 useExecutionWebSocket (live updates → query invalidation)
├── pages/        Dashboard, Jobs, JobDetail, Executions, DLQ, Queues, Metrics, Login, Register
├── components/   tables, CursorPagination, Schedule + CronPreview, EventTimeline,
│                 DependencyPicker, ConfirmModal, ErrorBoundary, …
├── context/      AuthContext (JWT in localStorage), ThemeContext (light/dark)
├── layout/       app shell + sidebar
├── utils/        small helpers
├── routes.jsx    routes (all but login/register are protected)
└── __tests__/    tests, mirroring the folders above
```

**Patterns worth knowing**

- **Server state lives in TanStack Query.** No global store. Pages poll where it makes sense; when the WebSocket is connected, they refresh on push instead.
- **Cursor pagination:** `useCursorPagination` keeps `{cursor, direction}`, resets when filters change, and keeps the previous page on screen while the next one loads.
- **Loading vs failure:** each dashboard section waits only for its own data. A source that failed shows "—" and a note, never a page-wide spinner; the DLQ page shows a Retry error state, never a misleading "empty".
- **Cron preview:** the schedule form asks the API (`POST /schedules/preview`) for the next runs as you type (debounced), so the server's validation is the single source of truth.
- **Results and timelines:** job results and execution timelines are rendered as plain text by React, never as HTML, because they can contain third-party content.

## Docker

`Dockerfile` builds the app (`npm ci && npm run build`) and serves `dist/` with
nginx. `nginx.conf` falls back to `index.html` for client-side routes and
proxies `/api`, `/ws` and `/health` to the `api` service, forwarding the
original `Host` including the port (so any redirect from the API stays correct).
