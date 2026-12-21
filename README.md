# paperless-tags

A fast, tag-first web UI for [Paperless-ngx](https://docs.paperless-ngx.com/): browse documents by tags, triage with a preview drawer, rename documents, and manage tags in bulk with drag-and-drop.

It is a small stdlib-only Python backend plus a dependency-free vanilla HTML/CSS/JS single-page app. No build step, no database, no CDN assets.

## Features

- Tag sidebar with document counts, include/exclude filters (AND/OR), year and untagged facets, search and sort
- Card grid with lazy thumbnails; tags bottom-aligned, quick-add `+` pill on every card
- Bidirectional drag-and-drop: drag a card (or a multi-document selection) onto a tag, or drag a tag onto a card/selection
- Detail drawer with Paperless preview, download and "Open in Paperless" links; inline title rename (Paperless renames the stored file)
- Full-screen triage mode with keyboard navigation (`←`/`→`, `Esc`) and tag toggles/creation
- Per-tag menu: rename or delete a tag (with in-use warning)
- Bulk operations through Paperless `bulk_edit` tasks with task-status polling and visible error reporting
- Move documents to the Paperless recycling bin behind a confirmation modal, with an Undo toast and a Trash panel to view and restore trashed documents
- Multi-tab/external change sync using HTTP ETag polling, plus an offline banner with Retry when Paperless is unreachable
- Responsive layout (desktop and mobile) and light/dark theming

## Quick start

The app expects an existing Paperless-ngx instance reachable over HTTP.

```bash
cp env.example .env   # optional — edit values as needed
docker compose up -d --build
curl -s http://localhost:8092/healthz
```

Default `docker-compose.yml` joins an external Docker network named `paperless_default` (the default network of a Paperless Compose stack) and reaches Paperless at `http://paperless:8000`. Adjust `PAPERLESS_URL`, the external network name, and published bindings for your setup.

Settings are environment variables (all optional; see `env.example`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `PAPERLESS_URL` | `http://paperless:8000` | Paperless base URL from inside the container |
| `PAPERLESS_PUBLIC_URL` | derived from request host | Browser-facing Paperless URL for "Open in Paperless" |
| `ALLOWED_ORIGINS` | empty | Extra allowed `Origin` values for reverse proxies |
| `COOKIE_SECURE` | off | Set to `1` behind HTTPS to mark the session cookie `Secure` |
| `PORT` | `8092` | Container listen port |
| `MAX_WORKERS` | `32` | Max concurrent request threads (extra requests get HTTP 503) |
| `UPSTREAM_TIMEOUT` | `120` | Seconds for upstream Paperless API calls |

For non-LAN use, put the app behind an HTTPS reverse proxy and set `COOKIE_SECURE=1`.

## Authentication and security model

- Users sign in with their **Paperless-ngx username and password** via `/login`. The server exchanges them at `POST /api/token/`, keeps the returned API token in an in-memory server-side session, and sets a signed `HttpOnly; SameSite=Strict` session cookie (30-day TTL). No passwords or tokens are stored on disk; a server restart logs everyone out. There are no app-owned credentials.
- Every API route except `/healthz`, `/login` and its static assets requires a valid session.
- Mutations require a same-origin `Origin` header and `Content-Type: application/json`, and pass a strict path/method/body allowlist before being forwarded with the signed-in user's Paperless token:
  - `PATCH /api/documents/{id}/` — `title` only
  - `POST /api/documents/bulk_edit/` — `delete`, `add_tag`, `remove_tag` with validated parameters
  - `POST /api/trash/` — `action: "restore"` only (permanent `empty` is forbidden)
  - tag create/rename/delete
  - asset reads: thumb, preview, download
  - local aggregate routes: `/api/bootstrap`, `/api/task-status`, `/api/trash-list`
- Responses include CSP, `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN` and referrer-policy headers. Upstream responses are streamed in chunks; `HEAD` returns no body.
- Failed logins are rate-limited per client IP.

## Development

No dependencies beyond Python 3.12+ standard library:

```bash
PAPERLESS_URL=http://your-paperless:8000 PORT=8092 python3 app/server.py
```

Static files are baked into the Docker image; rebuild after editing `app/static/` or `app/server.py`:

```bash
docker compose up -d --build
```

### Project layout

- `app/server.py` — HTTP server, session auth, allowlist proxy, bootstrap/task/trash endpoints
- `app/static/index.html`, `styles.css`, `app.js` — main SPA
- `app/static/login.html`, `login.css`, `login.js` — login page
- `Dockerfile`, `docker-compose.yml`, `env.example`

### Testing

There is no automated test suite yet. Manual checks used during development:

1. Backend with a cookie jar: login, bootstrap ETag/304, bulk tag add/remove + task polling, allowlist rejection cases, trash delete/restore cycle.
2. Browser: login, tag add/remove, multi-select bulk actions, trash + Undo, Trash panel restore, offline banner (block `/api/bootstrap*`), background ETag refresh, mobile viewport.
3. Concurrency: run a temporary instance with `MAX_WORKERS=2` and burst concurrent downloads to confirm `503` responses instead of unbounded threads.

## Known limitations / roadmap

- Bootstrap loads all active documents client-side; search is metadata/filename only (no Paperless full-text search yet) and there is no server pagination beyond the client-side views.
- Sessions are in memory (single process only).
- No automated tests/CI, no license yet, no published container image.
- Planned: editable `created`/correspondent/document_type, tag merge/colors, mobile touch alternative for drag-and-drop, deep-linked filter/drawer state, accessibility improvements, Paperless full-text search.
