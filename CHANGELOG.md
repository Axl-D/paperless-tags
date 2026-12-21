# Changelog

## 0.1.0 — 2026-12-21

First public release.

- Sign-in with Paperless-ngx credentials; token kept server-side in memory only.
- Tag-first browsing: sidebar filters (include/exclude, AND/OR), year/untagged facets, sort, quick-add on cards, drag-and-drop.
- Hybrid full-text search (Paperless OCR/content `query`) with infinite scroll, next-page preloading and an LRU page cache.
- Detail drawer with preview, download, inline title rename and editable metadata (created date calendar, filterable correspondent picker, document type).
- Triage mode, bulk tag operations through Paperless `bulk_edit` tasks, trash with Undo and restore panel.
- Tag management: rename, delete (with in-use warning) and color picker.
- Mobile layout (single-column cards, touch controls) and PWA manifest/service worker app shell.
- Strict allowlist proxy, CSRF/origin checks, CSP, bounded worker pool, streaming parser, hardened non-root container.
