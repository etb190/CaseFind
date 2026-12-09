# CaseFind

CaseFind is a frontend-only single-page application for searching and reading
United States federal court opinions. It is a React + Vite app that talks to a
CaseFind-compatible HTTP API; this repository contains **no database, ingestion,
downloading, or server code**. The data and API live in a separate backend.

## Features

- **Home (`/`)**: centered search box with court dropdown, search scope, year
  range, and a Keyword / Concept switch when the API reports support.
- **Search scope**: `Case name` (default, also matches citations),
  `Opinion text`, or `Title & text`.
- **Results (`/search`)**: total count, pagination, court and filing metadata,
  official citations, snippets, and "Cited by N" counts.
- **Case reading (`/case/<id>`)**: readable serif column, preserved paragraph
  breaks, copy-citation button, and print styles.
- **Court names**: raw API court ids (e.g. `fed-appellate-ca8`) are translated
  client-side to full official names using `src/data/courts.json`.
- **Theme**: light and dark mode with a persisted preference.
- **Errors**: clear "couldn't reach the server" states with retry actions.

## Requirements

- Node.js 20.19+ (or 22.12+)
- npm

## Configure the backend

Copy `.env.example` to `.env.local` and point it at your API:

```bash
# URL the dev server proxies /api/* to
VITE_API_TARGET=http://localhost:8001

# Absolute API URL baked into the production build.
# Leave empty when the SPA and API share an origin.
VITE_API_BASE=
```

- `VITE_API_TARGET` is used by `npm run dev` only (avoids CORS during
  development).
- `VITE_API_BASE` is compiled into the bundle by `npm run build`. When empty,
  the app calls `/api/*` on its own origin.
- The build is static, so changing the backend requires a rebuild.
- The client sends `ngrok-skip-browser-warning: true` on API requests. If the
  backend is behind ngrok, allow that header in CORS preflights.

## Commands

```bash
npm install       # install dependencies
npm run dev       # Vite dev server on http://localhost:3000
npm run build     # static production build in dist/
npm run preview   # preview the built files
npm run lint      # TypeScript check
```

## Deployment

`npm run build` emits a static bundle in `dist/`. Serve that directory from any
static host or CDN. Set `VITE_API_BASE` before building if the API is on a
different origin than the SPA.

## Backend API contract

The front end calls these endpoints:

- `GET /api/search?q=&scope=&court_type=&year_from=&year_to=&page=`
  - `scope`: `title` (default), `text`, or `both`
  - `court_type`: `SCOTUS`, `F` (appeals), `FD` (district), `FS` (special) —
    single value or comma-separated
  - Returns `{ total, page, page_size, results: [...] }`
- `GET /api/case/<id>`
  - Returns the full case record, or 404 `{ error }`
- `GET /api/courts`
  - Returns `[ { value, label, count } ]`
- `GET /api/features`
  - Returns `{ semantic: boolean, mode?: "retrieval" | "nemotron", model?: string | null }`
- `GET /api/semantic?q=&scope=&court_type=&year_from=&year_to=&page=`
  - Concept search; returns the same shape as `/api/search` plus optional
    `ai_filtered`, `model`, `note`, and `took_ms`
