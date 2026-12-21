/* Paperless Tags — POC SPA */
(() => {
  "use strict";

  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const hue = (name) => { let h = 0; for (const ch of String(name || "")) h = (h * 31 + ch.codePointAt(0)) % 360; return h; };
  function hexToHue(hex) {
    const m = /^#([0-9a-f]{6})$/i.exec(String(hex || ""));
    if (!m) return null;
    const n = parseInt(m[1], 16);
    const r = ((n >> 16) & 255) / 255, g = ((n >> 8) & 255) / 255, b = (n & 255) / 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b), d = max - min;
    if (!d) return 0;
    let h;
    if (max === r) h = (g - b) / d + (g < b ? 6 : 0);
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    return Math.round(h * 60) % 360;
  }
  function tagHue(t, name = "") {
    if (t && t.color) {
      const h = hexToHue(t.color);
      if (h != null) return h;
    }
    return hue(t ? t.name : name);
  }
  function tagHueById(id, fallbackName = "") {
    return tagHue(tagObj(id), fallbackName);
  }
  const SEARCH_PAGE_SIZE = 48;
  const SEARCH_CACHE_MAX = 48;

  const state = {
    docs: [],
    docMap: new Map(),
    tags: [],
    tagsMap: new Map(),
    correspondents: new Map(),
    docTypes: new Map(),
    includeTags: new Set(),
    excludeTags: new Set(),
    years: new Set(),
    matchAll: true,
    search: "",
    tagSearch: "",
    sort: "created-desc",
    needsTags: false,
    selected: new Set(),
    visibleIds: [],
    activeDocId: null,
    drawerOpen: false,
    triageOn: false,
    triageIds: [],
    triageIdx: 0,
    triageFilter: "",
    triagePreviewDocId: null,
    suggestIdx: 0,
    loading: false,
    paperlessUrl: null,
    etag: null,
    lastSync: 0,
    trashOpen: false,
    cardPopDocId: null,
    cardPopQuery: "",
    cardPopIdx: 0,
    searchMode: false,
    searchIds: [],
    searchTotal: 0,
    searchPage: 0,
    searchHasMore: false,
    searchLoading: false,
    searchReqId: 0,
    searchKey: "",
    searchCache: new Map(),
  };

  // Loads are coalesced (queued) instead of dropped; tag/trash mutations are serialized
  // in a FIFO chain and bump mutationEpoch so a stale in-flight bootstrap is discarded.
  let loadQueued = null;
  let loadWaiters = [];
  let mutationChain = Promise.resolve();
  let pendingMutations = 0;
  let mutationEpoch = 0;

  function enqueueMutation(fn) {
    const run = mutationChain.then(fn, fn);
    mutationChain = run.catch(() => {});
    return run;
  }

  // ---------- API helpers ----------
  async function api(path, opts = {}) {
    const res = await fetch(path, opts);
    if (res.status === 401) {
      location.href = "/login";
      throw new Error("authentication required");
    }
    if (!res.ok) {
      let msg = `${res.status}`;
      try { const t = await res.text(); msg = t.slice(0, 200) || msg; } catch (_) {}
      throw new Error(msg);
    }
    if (res.status === 204) return null;
    const ct = res.headers.get("Content-Type") || "";
    return ct.includes("json") ? res.json() : res.text();
  }
  const jsonReq = (method, body) => ({
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

  function toast(msg, kind = "", action = null) {
    const el = document.createElement("div");
    el.className = "toast " + kind;
    const span = document.createElement("span");
    span.textContent = msg;
    el.appendChild(span);
    const ttl = action ? 7000 : (kind === "error" ? 4200 : 2200);
    let dismissed = false;
    const dismiss = () => {
      if (dismissed) return;
      dismissed = true;
      el.style.opacity = "0"; el.style.transition = "opacity .2s";
      setTimeout(() => el.remove(), 220);
    };
    if (action && typeof action.fn === "function") {
      const btn = document.createElement("button");
      btn.className = "toast-action";
      btn.textContent = action.label || "Undo";
      btn.type = "button";
      btn.addEventListener("click", () => { dismiss(); try { action.fn(); } catch (_) {} });
      el.appendChild(btn);
    }
    $("#toasts").appendChild(el);
    setTimeout(dismiss, ttl);
  }

  function showOffline(msg) {
    const banner = $("#offlineBanner");
    if (!banner) return;
    $("#offlineText").textContent = "Cannot reach Paperless" + (msg ? `: ${msg}` : ".");
    banner.classList.remove("hidden");
  }
  function hideOffline() {
    const banner = $("#offlineBanner");
    if (banner) banner.classList.add("hidden");
  }

  function corrName(d) { return state.correspondents.get(d.correspondent) || ""; }
  function typeName(d) { return state.docTypes.get(d.document_type) || ""; }
  function tagObj(id) { return state.tagsMap.get(id); }
  function tagName(id) { const t = state.tagsMap.get(id); return t ? t.name : ""; }
  function docTags(d) { return d.tags || []; }
  function cardTagChip(id, docId) {
    const t = tagObj(id);
    const name = t ? t.name : `#${id}`;
    return `<span class="tag-chip" data-tag-id="${id}" style="--h:${tagHueById(id, name)}" title="Filter by “${esc(name)}”">${esc(name)}<span class="chip-x" data-remove-doc-tag="${docId}" data-rm-tag-id="${id}" title="Remove “${esc(name)}” from this document">✕</span></span>`;
  }

  // ---------- Data loading ----------
  function loadData(refresh = false, quiet = false, background = false) {
    // Every caller gets a promise that resolves only after the WHOLE coalesced load
    // chain (including queued follow-ups) has drained.
    const done = new Promise((resolve) => loadWaiters.push(resolve));
    if (state.loading) {
      const q = loadQueued || { refresh: false, quiet: true, background: true };
      if (refresh) q.refresh = true;
      if (!quiet) q.quiet = false;
      if (!background) q.background = false;
      loadQueued = q;
      return done;
    }
    state.loading = true;
    const epoch = mutationEpoch;
    (async () => {
      try {
        const headers = {};
        if (!refresh && state.etag) headers["If-None-Match"] = state.etag;
        const res = await fetch("/api/bootstrap" + (refresh ? "?refresh=1" : ""), { headers, cache: "no-store" });
        if (res.status === 401) {
          location.href = "/login";
          return;
        }
        if (res.status === 304) {
          hideOffline();
          state.lastSync = Date.now();
          if (refresh && !quiet) toast("Up to date");
          return;
        }
        if (!res.ok) {
          let msg = `${res.status}`;
          try { const t = await res.text(); msg = t.slice(0, 150) || msg; } catch (_) {}
          throw new Error(msg);
        }
        const data = await res.json();
        if (data.error) throw new Error(data.error);
        if (mutationEpoch !== epoch || pendingMutations > 0) {
          // A local tag/trash mutation happened while this snapshot was in flight:
          // discard the stale snapshot (never clobber optimistic state) and reload
          // now if nothing is pending, otherwise the mutation completion reloads.
          state.etag = null;
          if (pendingMutations === 0) loadQueued = { refresh: true, quiet: true, background: true };
          return;
        }
        state.etag = res.headers.get("ETag") || null;
        state.docs = data.documents || [];
        state.docMap = new Map(state.docs.map((d) => [d.id, d]));
        state.tags = (data.tags || []).map((t) => ({ ...t }));
        state.tagsMap = new Map(state.tags.map((t) => [t.id, t]));
        state.correspondents = new Map((data.correspondents || []).map((c) => [c.id, c.name]));
        state.docTypes = new Map((data.document_types || []).map((c) => [c.id, c.name]));
        state.paperlessUrl = (data.paperless_url || "").replace(/\/+$/, "") || null;
        // prune stale ids from filters/selection
        for (const id of [...state.includeTags]) if (!state.tagsMap.has(id)) state.includeTags.delete(id);
        for (const id of [...state.excludeTags]) if (!state.tagsMap.has(id)) state.excludeTags.delete(id);
        for (const id of [...state.selected]) if (!state.docMap.has(id)) state.selected.delete(id);
        hideOffline();
        state.lastSync = Date.now();
        renderAll();
        if (refresh && !quiet) toast(`Refreshed — ${state.docs.length} documents`);
      } catch (e) {
        if (String(e.message).includes("authentication")) return;
        showOffline(e.message);
        if (!background) toast("Could not load Paperless: " + e.message, "error");
      } finally {
        state.loading = false;
        const q = loadQueued;
        loadQueued = null;
        if (q) {
          loadData(q.refresh, q.quiet, q.background);
        } else {
          const ws = loadWaiters;
          loadWaiters = [];
          ws.forEach((resolve) => resolve());
        }
      }
    })();
    return done;
  }

  // ---------- Hybrid search (Paperless full-text + paged infinite scroll) ----------
  function orderingParam() {
    const map = { "created-desc": "-created", "created-asc": "created", "added-desc": "-added", "title-asc": "title", "title-desc": "-title" };
    return map[state.sort] || "-created";
  }
  function searchQueryState() {
    const q = state.search.trim();
    if (!q) return null;
    const years = [...state.years].sort();
    return {
      q,
      inc: [...state.includeTags].sort((a, b) => a - b).join(","),
      exc: [...state.excludeTags].sort((a, b) => a - b).join(","),
      match: state.matchAll ? "all" : "any",
      year: years.length === 1 ? years[0] : "",
      ordering: orderingParam(),
    };
  }
  function searchSignature() {
    const s = searchQueryState();
    return s ? JSON.stringify([s.q, s.inc, s.exc, s.match, s.year, s.ordering]) : "";
  }
  function searchPageUrl(s, page) {
    const p = new URLSearchParams();
    p.set("q", s.q);
    p.set("page", String(page));
    p.set("page_size", String(SEARCH_PAGE_SIZE));
    p.set("ordering", s.ordering);
    if (s.inc) p.set("inc", s.inc);
    if (s.exc) p.set("exc", s.exc);
    p.set("match", s.match);
    if (s.year) p.set("year", s.year);
    return "/api/doc-search?" + p.toString();
  }
  function searchCacheGet(key) {
    if (!state.searchCache.has(key)) return null;
    const v = state.searchCache.get(key);
    state.searchCache.delete(key);
    state.searchCache.set(key, v);
    return v;
  }
  function searchCacheSet(key, val) {
    if (state.searchCache.has(key)) state.searchCache.delete(key);
    state.searchCache.set(key, val);
    while (state.searchCache.size > SEARCH_CACHE_MAX) {
      state.searchCache.delete(state.searchCache.keys().next().value);
    }
  }
  function mergeSearchDocs(docs) {
    for (const d of docs) {
      if (!d || d.id == null) continue;
      const prev = state.docMap.get(d.id);
      if (prev) Object.assign(prev, d);
      else state.docMap.set(d.id, d);
    }
  }
  async function fetchSearchPage(sig, s, page, reqId, preloadOnly = false) {
    const key = sig + "|" + page;
    const cached = searchCacheGet(key);
    if (cached) return cached;
    const res = await fetch(searchPageUrl(s, page), { cache: "no-store" });
    if (res.status === 401) { location.href = "/login"; throw new Error("authentication required"); }
    if (!res.ok) {
      let msg = `${res.status}`;
      try { const t = await res.text(); msg = t.slice(0, 150) || msg; } catch (_) {}
      throw new Error(msg);
    }
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    const docs = Array.isArray(data.results) ? data.results : [];
    mergeSearchDocs(docs);
    const val = { ids: docs.map((d) => d.id), count: Number(data.count || 0), hasMore: !!data.has_more };
    searchCacheSet(key, val);
    // Preload exactly one page ahead so the next scroll is instant.
    if (val.hasMore && !preloadOnly) {
      const nextPage = page + 1;
      const nextKey = sig + "|" + nextPage;
      if (!state.searchCache.has(nextKey)) {
        setTimeout(() => {
          if (state.searchKey === sig) fetchSearchPage(sig, s, nextPage, reqId, true).catch(() => {});
        }, 150);
      }
    }
    return val;
  }
  function updateSentinel() {
    const el = $("#gridSentinel");
    if (!el) return;
    const show = state.searchMode && (state.searchLoading || state.searchHasMore);
    el.classList.toggle("hidden", !show);
    el.classList.toggle("loading", state.searchLoading);
    const txt = $("#gridSentinelText");
    if (txt) txt.textContent = state.searchLoading ? "Loading more…" : (state.searchHasMore ? "Scroll for more" : "");
  }
  async function startSearch(keepIfSame = false) {
    const s = searchQueryState();
    if (!s) {
      state.searchMode = false;
      state.searchIds = [];
      state.searchKey = "";
      state.searchLoading = false;
      state.searchHasMore = false;
      state.searchReqId += 1;
      renderAll();
      return;
    }
    const sig = searchSignature();
    if (keepIfSame && state.searchMode && sig === state.searchKey) { renderAll(); return; }
    state.searchMode = true;
    state.searchKey = sig;
    state.searchIds = [];
    state.searchTotal = 0;
    state.searchPage = 0;
    state.searchHasMore = false;
    const reqId = ++state.searchReqId;
    state.searchLoading = true;
    renderAll();
    try {
      const val = await fetchSearchPage(sig, s, 1, reqId);
      if (reqId !== state.searchReqId || state.searchKey !== sig) return;
      state.searchIds = val.ids.slice();
      state.searchTotal = val.count;
      state.searchPage = 1;
      state.searchHasMore = val.hasMore && val.ids.length > 0;
    } catch (e) {
      if (reqId !== state.searchReqId || String(e.message).includes("authentication")) return;
      toast("Search failed: " + e.message, "error");
    } finally {
      if (reqId === state.searchReqId) state.searchLoading = false;
    }
    renderAll();
    setTimeout(maybeAutoFillSearch, 40);
  }
  async function loadNextSearchPage() {
    if (!state.searchMode || state.searchLoading || !state.searchHasMore) return;
    const s = searchQueryState();
    if (!s) return;
    const sig = state.searchKey;
    const reqId = state.searchReqId;
    const nextPage = state.searchPage + 1;
    state.searchLoading = true;
    updateSentinel();
    try {
      const val = await fetchSearchPage(sig, s, nextPage, reqId);
      if (reqId !== state.searchReqId || sig !== state.searchKey) return;
      const seen = new Set(state.searchIds);
      for (const id of val.ids) if (!seen.has(id)) { state.searchIds.push(id); seen.add(id); }
      state.searchTotal = val.count;
      state.searchPage = nextPage;
      state.searchHasMore = val.hasMore && val.ids.length > 0;
    } catch (e) {
      if (reqId === state.searchReqId && !String(e.message).includes("authentication")) toast("Could not load more: " + e.message, "error");
    } finally {
      if (reqId === state.searchReqId) state.searchLoading = false;
    }
    renderAll();
    setTimeout(maybeAutoFillSearch, 40);
  }
  function maybeAutoFillSearch() {
    if (!state.searchMode || state.searchLoading || !state.searchHasMore) return;
    const sentinel = $("#gridSentinel");
    if (!sentinel) return;
    const r = sentinel.getBoundingClientRect();
    if (r.top < window.innerHeight + 500) loadNextSearchPage();
  }
  function applyFiltersChanged() {
    if (state.search.trim()) startSearch(true);
    else if (state.searchMode) {
      state.searchMode = false;
      state.searchIds = [];
      state.searchKey = "";
      state.searchLoading = false;
      state.searchHasMore = false;
      state.searchReqId += 1;
      renderAll();
    } else renderAll();
  }

  function canAutoRefresh() {
    if (document.visibilityState !== "visible") return false;
    if (state.cardPopDocId != null || tagMenuId != null) return false;
    for (const id of ["#confirmModal", "#trashPanel", "#tagDeleteModal", "#tagRenameModal"]) {
      const el = $(id);
      if (el && !el.classList.contains("hidden")) return false;
    }
    const ae = document.activeElement;
    const tag = ae && ae.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return false;
    return true;
  }

  function maybeAutoRefresh(minAgeMs = 12000) {
    if (state.loading || pendingMutations > 0) return;
    if (Date.now() - state.lastSync < minAgeMs) return;
    if (!canAutoRefresh()) return;
    loadData(false, true, true);
  }

  // ---------- Filtering ----------
  function tagCount(id) {
    let n = 0;
    for (const d of state.docs) if ((d.tags || []).includes(id)) n++;
    return n;
  }

  function visibleDocs() {
    if (state.searchMode) {
      const out = [];
      for (const id of state.searchIds) {
        const d = state.docMap.get(id);
        if (!d) continue;
        const tids = d.tags || [];
        if (state.needsTags && tids.length > 0) continue;
        const year = String(d.created || "").slice(0, 4);
        if (state.years.size && !state.years.has(year)) continue;
        out.push(d);
      }
      return out;
    }
    const terms = state.search.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const inc = [...state.includeTags];
    const exc = [...state.excludeTags];
    let out = state.docs.filter((d) => {
      const tids = d.tags || [];
      if (state.needsTags && tids.length > 0) return false;
      const year = String(d.created || "").slice(0, 4);
      if (state.years.size && !state.years.has(year)) return false;
      if (inc.length) {
        if (state.matchAll) {
          for (const t of inc) if (!tids.includes(t)) return false;
        } else if (!inc.some((t) => tids.includes(t))) return false;
      }
      for (const t of exc) if (tids.includes(t)) return false;
      if (terms.length) {
        const hay = [d.title || "", corrName(d), typeName(d), year, d.original_file_name || "", ...tids.map(tagName)].join(" ").toLowerCase();
        for (const term of terms) if (!hay.includes(term)) return false;
      }
      return true;
    });
    const s = state.sort;
    out.sort((a, b) => {
      if (s === "created-asc") return String(a.created).localeCompare(String(b.created));
      if (s === "added-desc") return String(b.added || "").localeCompare(String(a.added || ""));
      if (s === "title-asc") return String(a.title || "").localeCompare(String(b.title || ""), undefined, { sensitivity: "base" });
      if (s === "title-desc") return String(b.title || "").localeCompare(String(a.title || ""), undefined, { sensitivity: "base" });
      return String(b.created).localeCompare(String(a.created));
    });
    return out;
  }

  // ---------- Mutations ----------
  async function ensureTag(name) {
    const clean = String(name || "").trim().replace(/\s+/g, " ");
    if (!clean) return null;
    const existing = state.tags.find((t) => t.name.toLowerCase() === clean.toLowerCase());
    if (existing) return existing;
    const created = await api("/api/tags/", jsonReq("POST", { name: clean }));
    const t = { id: created.id, name: created.name || clean, color: created.color, document_count: 0 };
    state.tags.push(t);
    state.tagsMap.set(t.id, t);
    return t;
  }

  function mutateDocsTag(docIds, tagId, add) {
    const changes = [];
    for (const id of docIds) {
      const d = state.docMap.get(id);
      if (!d) continue;
      const cur = d.tags || [];
      const has = cur.includes(tagId);
      if (add === has) continue;
      d.tags = add ? [...cur, tagId] : cur.filter((t) => t !== tagId);
      changes.push(id);
    }
    if (!changes.length) return Promise.resolve(0);
    // Optimistic state is applied synchronously; the network request is serialized so
    // rapid toggles never race, and a stale bootstrap cannot overwrite the change.
    mutationEpoch += 1;
    pendingMutations += 1;
    renderAll();
    const t = tagObj(tagId);
    const label = t ? `“${t.name}”` : "tag";
    const method = add ? "add_tag" : "remove_tag";
    return enqueueMutation(async () => {
      try {
        const res = await api("/api/documents/bulk_edit/", jsonReq("POST", {
          documents: changes, method, parameters: { tag: tagId },
        }));
        const st = res && res.task_id ? await waitForTask(res.task_id) : { ok: true };
        if (!st.ok) throw new Error(st.error || "Paperless task failed");
        toast(`${add ? "Added" : "Removed"} ${label} ${add ? "to" : "from"} ${changes.length} document${changes.length > 1 ? "s" : ""}`);
        return changes.length;
      } catch (e) {
        toast("Tag update failed: " + e.message + " — refreshing from Paperless", "error");
        return 0;
      } finally {
        pendingMutations -= 1;
        mutationEpoch += 1;
        state.etag = null;
        state.searchCache.clear();
        // Reconcile with an authoritative bootstrap once the mutation queue is empty.
        if (pendingMutations === 0) loadData(true, true, true);
      }
    });
  }

  async function waitForTask(taskId, timeoutMs = 30000, intervalMs = 350) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      try {
        const res = await fetch(`/api/task-status?task_id=${encodeURIComponent(taskId)}`, { cache: "no-store" });
        if (res.status === 401) { location.href = "/login"; return { ok: false, error: "authentication required" }; }
        if (res.ok) {
          const d = await res.json();
          const st = String(d.status || "").toLowerCase();
          if (st === "success") return { ok: true, data: d };
          if (st === "failure") return { ok: false, error: d.result || "Paperless task failed" };
        }
      } catch (_) {}
      await new Promise((r) => setTimeout(r, intervalMs));
    }
    return { ok: false, error: "task timed out" };
  }

  function addTag(docIds, tagId) { return mutateDocsTag(docIds, tagId, true); }
  function removeTag(docIds, tagId) { return mutateDocsTag(docIds, tagId, false); }
  function toggleTagOnDoc(docId, tagId) {
    const d = state.docMap.get(docId);
    if (!d) return Promise.resolve(0);
    const has = (d.tags || []).includes(tagId);
    return mutateDocsTag([docId], tagId, !has);
  }

  // ---------- Sidebar ----------
  function renderSelectedTags() {
    const wrap = $("#selectedTagsWrap");
    const chips = [];
    for (const id of state.includeTags) {
      const t = tagObj(id); if (!t) continue;
      chips.push({ kind: "inc", t });
    }
    for (const id of state.excludeTags) {
      const t = tagObj(id); if (!t) continue;
      chips.push({ kind: "exc", t });
    }
    if (!chips.length) {
      wrap.classList.add("hidden");
      $("#selectedTagChips").innerHTML = "";
      return;
    }
    wrap.classList.remove("hidden");
    $("#selectedTagsCount").textContent = `${chips.length}`;
    $("#selectedTagChips").innerHTML = chips.map(({ kind, t }) => kind === "inc"
      ? `<span class="filter-chip tag-chip" role="button" tabindex="0" data-sel-rm-inc="${t.id}" style="--h:${tagHue(t)}" title="Remove filter">${esc(t.name)}</span>`
      : `<span class="filter-chip excluded" role="button" tabindex="0" data-sel-rm-exc="${t.id}" title="Remove filter">not ${esc(t.name)}</span>`
    ).join("");
  }

  function renderSidebarTags() {
    const q = state.tagSearch.trim().toLowerCase();
    const sorted = [...state.tags].sort((a, b) => {
      const ca = tagCount(a.id), cb = tagCount(b.id);
      if (cb !== ca) return cb - ca;
      return a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
    });
    const shown = sorted.filter((t) => !q || t.name.toLowerCase().includes(q));
    $("#tagTotal").textContent = `${state.tags.length}`;
    $("#allTagsList").innerHTML = sorted.map((t) => `<option value="${esc(t.name)}"></option>`).join("");
    if (!state.tags.length) {
      $("#tagList").innerHTML = `<div class="tag-empty">No tags yet — create one above.</div>`;
      return;
    }
    if (!shown.length) {
      $("#tagList").innerHTML = `<div class="tag-empty">No tag matches “${esc(state.tagSearch)}”. Press Enter to create it.</div>`;
      return;
    }
    $("#tagList").innerHTML = shown.map((t) => {
      const inc = state.includeTags.has(t.id), exc = state.excludeTags.has(t.id);
      return `<div class="tag-row ${inc ? "active" : ""} ${exc ? "excluded" : ""}" data-tag-id="${t.id}" draggable="true" title="${esc(t.name)} — click to include, shift-click to exclude, drag onto a card to tag it">
        <span class="tag-dot" style="--h:${tagHue(t)}"></span>
        <span class="tag-name">${esc(t.name)}</span>
        <span class="tag-count">${tagCount(t.id)}</span>
        <button class="tag-excl" data-excl="${t.id}" title="Exclude documents with this tag">⊘</button>
        <button class="tag-menu-btn" data-tag-menu="${t.id}" title="Tag actions" aria-label="Tag actions for ${esc(t.name)}">⋮</button>
      </div>`;
    }).join("");
  }

  function renderYears() {
    const counts = new Map();
    for (const d of state.docs) {
      const y = String(d.created || "").slice(0, 4);
      if (!y) continue;
      counts.set(y, (counts.get(y) || 0) + 1);
    }
    const years = [...counts.keys()].sort().reverse();
    $("#yearList").innerHTML = years.map((y) =>
      `<button class="year-chip ${state.years.has(y) ? "active" : ""}" data-year="${esc(y)}">${esc(y)} <span class="yc">${counts.get(y)}</span></button>`
    ).join("");
  }

  // ---------- Active filters ----------
  function renderActiveFilters() {
    const chips = [];
    for (const id of state.includeTags) {
      const t = tagObj(id); if (!t) continue;
      chips.push(`<span class="filter-chip tag-chip" style="--h:${tagHue(t)}">${esc(t.name)}<button data-rm-inc="${id}" title="Remove">✕</button></span>`);
    }
    for (const id of state.excludeTags) {
      const t = tagObj(id); if (!t) continue;
      chips.push(`<span class="filter-chip excluded">not ${esc(t.name)}<button data-rm-exc="${id}" title="Remove">✕</button></span>`);
    }
    for (const y of state.years) {
      chips.push(`<span class="filter-chip">year ${esc(y)}<button data-rm-year="${esc(y)}" title="Remove">✕</button></span>`);
    }
    if (state.needsTags) chips.push(`<span class="filter-chip">Untagged<button data-rm-untagged title="Remove">✕</button></span>`);
    if (state.search.trim()) chips.push(`<span class="filter-chip">search: ${esc(state.search.trim())}<button data-rm-search title="Remove">✕</button></span>`);
    if (!chips.length) { $("#activeFilters").innerHTML = `<span class="muted">Tip: click a tag to filter, shift-click to exclude, or use + on a card to tag it.</span>`; return; }
    $("#activeFilters").innerHTML = chips.join("") + (chips.length > 1 ? `<button class="link-btn" id="clearAllInline">Clear all</button>` : "");
  }

  // ---------- Grid ----------
  function cardTagsInner(d) {
    const tids = d.tags || [];
    const shownTags = tids.slice(0, 4);
    const more = tids.length - shownTags.length;
    return `<button class="tag-chip add-pill" data-add-tag-for="${d.id}" title="Quick add tag to this document">+</button>
      ${shownTags.map((id) => cardTagChip(id, d.id)).join("")}
      ${more > 0 ? `<span class="tag-chip more">+${more}</span>` : ""}
      ${!tids.length ? `<span class="tag-chip none">untagged</span>` : ""}`;
  }

  function updateCardEl(card, d) {
    const sel = state.selected.has(d.id);
    card.classList.toggle("selected", sel);
    const chk = card.querySelector("input[data-check]");
    if (chk) chk.checked = sel;
    const titleEl = card.querySelector(".card-title");
    if (titleEl) titleEl.textContent = d.title || "Untitled";
    const yr = String(d.created || "").slice(0, 10);
    const corr = corrName(d);
    const metaEl = card.querySelector(".card-meta");
    if (metaEl) metaEl.innerHTML = `<span>${esc(yr)}</span>${corr ? `<span class="sep">·</span><span>${esc(corr)}</span>` : ""}`;
    const tagsEl = card.querySelector(".card-tags");
    if (tagsEl) tagsEl.innerHTML = cardTagsInner(d);
  }

  function renderGrid() {
    const list = visibleDocs();
    const newIds = list.map((d) => d.id);
    const gridEl = $("#docGrid");
    const sameOrder = newIds.length > 0 && newIds.length === state.visibleIds.length &&
      newIds.every((id, i) => id === state.visibleIds[i]);
    state.visibleIds = newIds;
    if (state.searchMode) {
      const searching = state.searchLoading && !list.length;
      $("#resultMeta").innerHTML = searching
        ? `Searching OCR text…`
        : `<b>${list.length}</b>${state.searchTotal ? ` of ${state.searchTotal}` : ""} result${state.searchTotal === 1 ? "" : "s"}`;
    } else {
      const total = state.docs.length;
      $("#resultMeta").innerHTML = list.length === total
        ? `<b>${total}</b> documents`
        : `<b>${list.length}</b> of ${total} documents`;
    }
    $("#untaggedCount").textContent = state.docs.filter((d) => !(d.tags || []).length).length;
    $("#needsBtn").classList.toggle("active", state.needsTags);

    if (!list.length) {
      gridEl.innerHTML = "";
      $("#emptyState").classList.toggle("hidden", state.searchMode && state.searchLoading);
      updateSentinel();
      return;
    }
    $("#emptyState").classList.add("hidden");
    if (sameOrder && gridEl.children.length === list.length) {
      // Same cards in the same order: patch in place so thumbnails never reload/flash.
      for (const d of list) {
        const card = gridEl.querySelector(`.card[data-doc-id="${d.id}"]`);
        if (card) updateCardEl(card, d);
      }
      updateSentinel();
      return;
    }
    gridEl.innerHTML = list.map((d) => {
      const sel = state.selected.has(d.id);
      return `<article class="card ${sel ? "selected" : ""}" data-doc-id="${d.id}" draggable="true" tabindex="0">
        <label class="card-check" title="Select"><input type="checkbox" data-check="${d.id}" ${sel ? "checked" : ""}></label>
        <div class="card-thumb">
          <img loading="lazy" decoding="async" src="/api/documents/${d.id}/thumb/" alt="" data-thumb="${d.id}">
          ${d.page_count ? `<span class="page-badge">${d.page_count}p</span>` : ""}
        </div>
        <div class="card-body">
          <h3 class="card-title" data-title-for="${d.id}">${esc(d.title || "Untitled")}</h3>
          <div class="card-meta"></div>
          <div class="card-tags"></div>
        </div>
      </article>`;
    }).join("");
    // fill dynamic bits from the just-updated state
    for (const d of list) {
      const card = gridEl.querySelector(`.card[data-doc-id="${d.id}"]`);
      if (card) updateCardEl(card, d);
    }
    updateSentinel();
  }

  function renderBulkBar() {
    const n = state.selected.size;
    const bar = $("#bulkBar");
    if (!n) { bar.classList.add("hidden"); return; }
    bar.classList.remove("hidden");
    $("#bulkCount").textContent = `${n} selected`;
  }

  function renderAll() {
    renderSelectedTags();
    renderSidebarTags();
    renderYears();
    renderActiveFilters();
    renderGrid();
    renderBulkBar();
    if (state.drawerOpen) syncDrawer();
    if (state.triageOn) syncTriage();
    if (state.cardPopDocId != null) {
      if (!state.docMap.has(state.cardPopDocId)) closeCardPop();
      else { positionCardPop(); renderCardPopList(); }
    }
  }

  // ---------- Drawer title rename + quick add popover ----------
  function startDrawerTitleEdit() {
    const d = state.docMap.get(state.activeDocId);
    if (!d) return;
    const h2 = $("#docTitle");
    const input = $("#docTitleInput");
    if (!h2 || !input) return;
    if (!input.classList.contains("hidden")) { input.focus(); return; }
    input.value = d.title || "";
    h2.classList.add("hidden");
    input.classList.remove("hidden");
    input.focus();
    input.select();
    let finished = false;
    const finish = async (save) => {
      if (finished) return;
      finished = true;
      const val = input.value.trim();
      input.classList.add("hidden");
      h2.classList.remove("hidden");
      if (save && val && val !== (d.title || "")) {
        try {
          await api(`/api/documents/${d.id}/`, jsonReq("PATCH", { title: val }));
          d.title = val;
          toast(`Renamed to “${val.length > 60 ? val.slice(0, 57) + "…" : val}”`);
        } catch (e) {
          toast("Rename failed: " + e.message, "error");
        }
      }
      renderAll();
    };
    input.onkeydown = (e) => {
      e.stopPropagation();
      if (e.key === "Enter") { e.preventDefault(); finish(true); }
      else if (e.key === "Escape") { e.preventDefault(); finish(false); }
    };
    input.onblur = () => finish(true);
  }

  // ---------- Editable metadata (created, correspondent, document type) ----------
  async function patchDocFields(docId, fields) {
    const d = state.docMap.get(docId);
    if (!d) return false;
    mutationEpoch += 1;
    pendingMutations += 1;
    if ("title" in fields) d.title = fields.title;
    if ("created" in fields) d.created = fields.created;
    if ("correspondent" in fields) d.correspondent = fields.correspondent;
    if ("document_type" in fields) d.document_type = fields.document_type;
    renderAll();
    return enqueueMutation(async () => {
      try {
        const res = await api(`/api/documents/${docId}/`, jsonReq("PATCH", fields));
        if (res && typeof res === "object") {
          if ("title" in res) d.title = res.title;
          if ("created" in res) d.created = res.created;
          if ("correspondent" in res) d.correspondent = res.correspondent;
          if ("document_type" in res) d.document_type = res.document_type;
        }
        toast("Document updated");
        renderAll();
        return true;
      } catch (e) {
        toast("Update failed: " + e.message + " — refreshing from Paperless", "error");
        return false;
      } finally {
        pendingMutations -= 1;
        mutationEpoch += 1;
        state.etag = null;
        state.searchCache.clear();
        if (pendingMutations === 0) loadData(true, true, true);
      }
    });
  }

  const dp = { open: false, year: 0, month: 0 };
  const pad2 = (n) => String(n).padStart(2, "0");
  const fmtDate = (y, m, d) => `${y}-${pad2(m + 1)}-${pad2(d)}`;
  function openDatePicker() {
    const d = state.docMap.get(state.activeDocId);
    if (!d) return;
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(d.created || ""));
    const now = new Date();
    dp.year = m ? Number(m[1]) : now.getFullYear();
    dp.month = m ? Number(m[2]) - 1 : now.getMonth();
    dp.open = true;
    $("#datePicker").classList.remove("hidden");
    renderDatePicker();
  }
  function closeDatePicker() {
    dp.open = false;
    const el = $("#datePicker");
    if (el) el.classList.add("hidden");
  }
  function renderDatePicker() {
    const d = state.docMap.get(state.activeDocId);
    const sel = d ? String(d.created || "").slice(0, 10) : "";
    const first = new Date(dp.year, dp.month, 1);
    const startDow = (first.getDay() + 6) % 7; // Monday first
    const daysInMonth = new Date(dp.year, dp.month + 1, 0).getDate();
    const now = new Date();
    const todayStr = fmtDate(now.getFullYear(), now.getMonth(), now.getDate());
    const cells = [];
    let py = dp.year, pm = dp.month - 1;
    if (pm < 0) { pm = 11; py -= 1; }
    const prevDays = new Date(py, pm + 1, 0).getDate();
    for (let i = startDow - 1; i >= 0; i--) cells.push({ y: py, m: pm, d: prevDays - i, out: true });
    for (let day = 1; day <= daysInMonth; day++) cells.push({ y: dp.year, m: dp.month, d: day, out: false });
    while (cells.length < 42) {
      const last = cells[cells.length - 1];
      let ny = last.y, nm = last.m, nd = last.d + 1;
      if (nd > new Date(ny, nm + 1, 0).getDate()) { nd = 1; nm += 1; if (nm > 11) { nm = 0; ny += 1; } }
      cells.push({ y: ny, m: nm, d: nd, out: true });
    }
    $("#dpTitle").textContent = first.toLocaleDateString(undefined, { month: "long", year: "numeric" });
    $("#dpGrid").innerHTML = cells.map((c) => {
      const ds = fmtDate(c.y, c.m, c.d);
      const cls = ["dp-day", c.out ? "out" : "", ds === sel ? "selected" : "", ds === todayStr ? "today" : ""].filter(Boolean).join(" ");
      return `<button type="button" class="${cls}" data-dp-date="${ds}">${c.d}</button>`;
    }).join("");
  }
  function shiftDatePicker(delta) {
    dp.month += delta;
    if (dp.month < 0) { dp.month = 11; dp.year -= 1; }
    if (dp.month > 11) { dp.month = 0; dp.year += 1; }
    renderDatePicker();
  }

  let corrIdx = 0;
  function corrItems() {
    const q = ($("#corrInput").value || "").trim().toLowerCase();
    const all = [{ id: "", name: "None" }].concat(
      [...state.correspondents.entries()]
        .map(([id, name]) => ({ id: String(id), name }))
        .sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }))
    );
    return all.filter((c) => !q || c.name.toLowerCase().includes(q)).slice(0, 40);
  }
  function renderCorrList() {
    const items = corrItems();
    const box = $("#corrList");
    if (!items.length) { box.innerHTML = `<div class="suggest-item" style="cursor:default"><span class="si-name muted">No correspondent matches</span></div>`; }
    else {
      if (corrIdx >= items.length) corrIdx = 0;
      box.innerHTML = items.map((c, i) =>
        `<div class="suggest-item ${i === corrIdx ? "hl" : ""}" data-corr-id="${c.id}"><span class="si-name">${esc(c.name)}</span></div>`
      ).join("");
    }
    box.classList.remove("hidden");
  }
  function hideCorrList() {
    corrIdx = 0;
    const box = $("#corrList");
    if (box) box.classList.add("hidden");
  }
  function selectCorr(value) {
    const docId = state.activeDocId;
    const d = state.docMap.get(docId);
    if (!d) return;
    const items = [{ id: "", name: "None" }].concat([...state.correspondents.entries()].map(([id, name]) => ({ id: String(id), name })));
    const chosen = items.find((c) => c.id === String(value));
    const id = value === "" || value == null ? null : Number(value);
    const input = $("#corrInput");
    input.value = chosen && id != null ? chosen.name : "";
    input.blur();
    hideCorrList();
    if ((d.correspondent ?? null) === id) return;
    patchDocFields(docId, { correspondent: id });
  }
  function clearCorr() {
    const docId = state.activeDocId;
    if (!docId) return;
    $("#corrInput").value = "";
    hideCorrList();
    patchDocFields(docId, { correspondent: null });
  }
  function renderTypeOptions() {
    const sel = $("#typeSelect");
    if (!sel) return;
    if (document.activeElement === sel) return;
    const d = state.docMap.get(state.activeDocId);
    const cur = d && d.document_type != null ? String(d.document_type) : "";
    const opts = ['<option value="">— None —</option>'].concat(
      [...state.docTypes.entries()]
        .sort((a, b) => a[1].localeCompare(b[1], undefined, { sensitivity: "base" }))
        .map(([id, name]) => `<option value="${id}">${esc(name)}</option>`)
    );
    sel.innerHTML = opts.join("");
    sel.value = cur;
  }

  // ---------- Tag color picker ----------
  const TAG_PALETTE = ["#a6cee3", "#7c8cff", "#b2df8a", "#33a02c", "#fb9a99", "#e31a1c", "#fdbf6f", "#ff7f00", "#cab2d6", "#6a3d9a", "#c7b27a", "#8c8c8c"];
  let colorTagId = null;
  let pickedColor = "#7c8cff";
  function renderColorSwatches() {
    $("#tagColorSwatches").innerHTML = TAG_PALETTE.map((c) =>
      `<button type="button" class="color-swatch ${c.toLowerCase() === pickedColor ? "selected" : ""}" style="background:${c}" data-color="${c}" title="${c}" aria-label="Color ${c}"></button>`
    ).join("");
  }
  function openTagColor(id) {
    const t = tagObj(id);
    if (!t) return;
    colorTagId = id;
    pickedColor = /^#[0-9a-fA-F]{6}$/.test(t.color || "") ? t.color.toLowerCase() : "#7c8cff";
    $("#tagColorText").innerHTML = `Color for “<b>${esc(t.name)}</b>”. It applies everywhere the tag appears.`;
    renderColorSwatches();
    $("#tagColorCustom").value = pickedColor;
    $("#tagColorModal").classList.remove("hidden");
    setTimeout(() => $("#tagColorSave").focus(), 30);
  }
  function closeTagColor() {
    colorTagId = null;
    $("#tagColorModal").classList.add("hidden");
  }
  async function saveTagColor() {
    const id = colorTagId;
    const t = id != null ? tagObj(id) : null;
    const color = /^#[0-9a-fA-F]{6}$/.test(pickedColor) ? pickedColor.toLowerCase() : "";
    if (!t || !color) { closeTagColor(); return; }
    if ((t.color || "").toLowerCase() === color) { closeTagColor(); return; }
    try {
      await api(`/api/tags/${id}/`, jsonReq("PATCH", { color }));
      t.color = color;
      closeTagColor();
      toast(`Updated color for “${t.name}”`);
      renderAll();
    } catch (e) {
      toast("Color update failed: " + e.message, "error");
    }
  }

  function cardPopCard() { return state.cardPopDocId != null ? state.docMap.get(state.cardPopDocId) : null; }

  // ---------- Tag actions: menu, rename, delete ----------
  let tagMenuId = null;
  let renamingTagId = null;
  let deletingTagId = null;

  function openTagMenu(id, btn) {
    if (tagMenuId === id && !$("#tagMenu").classList.contains("hidden")) { closeTagMenu(); return; }
    closeTagMenu();
    tagMenuId = id;
    const menu = $("#tagMenu");
    menu.classList.remove("hidden");
    const r = btn.getBoundingClientRect();
    const w = 158;
    const left = Math.min(Math.max(8, r.right - w), window.innerWidth - w - 8);
    let top = r.bottom + 4;
    menu.style.left = left + "px";
    menu.style.top = top + "px";
    requestAnimationFrame(() => {
      const mh = menu.offsetHeight;
      let t = r.bottom + 4;
      if (t + mh > window.innerHeight - 8) t = r.top - mh - 4;
      t = Math.min(Math.max(8, t), Math.max(8, window.innerHeight - mh - 8));
      menu.style.top = t + "px";
    });
    btn.classList.add("open");
  }

  function closeTagMenu() {
    tagMenuId = null;
    $("#tagMenu").classList.add("hidden");
    document.querySelectorAll(".tag-menu-btn.open").forEach((b) => b.classList.remove("open"));
  }

  function openTagRename(id) {
    const t = tagObj(id);
    if (!t) return;
    renamingTagId = id;
    const input = $("#tagRenameInput");
    input.value = t.name;
    $("#tagRenameModal").classList.remove("hidden");
    setTimeout(() => { input.focus(); input.select(); }, 30);
  }

  function closeTagRename() {
    renamingTagId = null;
    $("#tagRenameModal").classList.add("hidden");
  }

  async function saveTagRename() {
    const t = renamingTagId != null ? tagObj(renamingTagId) : null;
    if (!t) { closeTagRename(); return; }
    const val = $("#tagRenameInput").value.trim().replace(/\s+/g, " ");
    if (!val) { toast("Tag name cannot be empty", "error"); return; }
    if (val === t.name) { closeTagRename(); return; }
    if (state.tags.some((x) => x.id !== t.id && x.name.toLowerCase() === val.toLowerCase())) {
      toast("A tag with that name already exists", "error");
      return;
    }
    try {
      await api(`/api/tags/${t.id}/`, jsonReq("PATCH", { name: val }));
      t.name = val;
      closeTagRename();
      toast(`Renamed tag to “${val}”`);
      renderAll();
    } catch (e) {
      toast("Rename failed: " + e.message, "error");
    }
  }

  function openTagDelete(id) {
    const t = tagObj(id);
    if (!t) return;
    deletingTagId = id;
    const n = tagCount(id);
    $("#tagDeleteText").innerHTML = `Delete the tag “<b>${esc(t.name)}</b>”?`;
    const warn = $("#tagDeleteWarn");
    if (n > 0) {
      warn.classList.remove("neutral");
      warn.innerHTML = `<b>In use:</b> this tag is on <b>${n}</b> document${n > 1 ? "s" : ""}. Deleting it removes it from ${n > 1 ? "those documents" : "that document"}. This cannot be undone.`;
    } else {
      warn.classList.add("neutral");
      warn.innerHTML = "This tag is not used on any document.";
    }
    warn.classList.remove("hidden");
    $("#tagDeleteModal").classList.remove("hidden");
    setTimeout(() => $("#tagDeleteOk").focus(), 30);
  }

  function closeTagDelete() {
    deletingTagId = null;
    $("#tagDeleteModal").classList.add("hidden");
  }

  async function confirmTagDelete() {
    const id = deletingTagId;
    closeTagDelete();
    const t = id != null ? tagObj(id) : null;
    if (!t) return;
    try {
      await api(`/api/tags/${id}/`, { method: "DELETE" });
      state.tags = state.tags.filter((x) => x.id !== id);
      state.tagsMap.delete(id);
      for (const d of state.docs) {
        if ((d.tags || []).includes(id)) d.tags = d.tags.filter((x) => x !== id);
      }
      state.includeTags.delete(id);
      state.excludeTags.delete(id);
      toast(`Deleted tag “${t.name}”`);
      renderAll();
    } catch (e) {
      toast("Delete tag failed: " + e.message, "error");
    }
  }

  // ---------- Move to trash (with typed confirmation modal) ----------
  let pendingTrashIds = [];

  function openTrashModal(ids) {
    ids = ids.filter((id) => state.docMap.has(id));
    if (!ids.length) return;
    pendingTrashIds = ids;
    $("#confirmText").textContent = ids.length === 1
      ? "This document will be moved to the Paperless trash."
      : `These ${ids.length} documents will be moved to the Paperless trash.`;
    const titles = ids.slice(0, 8).map((id) => state.docMap.get(id).title || "Untitled");
    $("#confirmList").innerHTML = titles.map((t) => `<li>${esc(t)}</li>`).join("") +
      (ids.length > 8 ? `<li class="more">… and ${ids.length - 8} more</li>` : "");
    $("#confirmModal").classList.remove("hidden");
    setTimeout(() => $("#confirmOkBtn").focus(), 30);
  }

  function closeTrashModal() {
    pendingTrashIds = [];
    $("#confirmModal").classList.add("hidden");
  }

  function confirmTrash() {
    const ids = pendingTrashIds.slice();
    closeTrashModal();
    if (!ids.length) return Promise.resolve();
    mutationEpoch += 1;
    pendingMutations += 1;
    for (const id of ids) {
      state.docMap.delete(id);
      state.selected.delete(id);
    }
    state.docs = state.docs.filter((d) => !ids.includes(d.id));
    if (ids.includes(state.activeDocId)) closeDoc();
    if (state.triageOn) {
      state.triageIds = state.triageIds.filter((id) => !ids.includes(id));
      if (!state.triageIds.length) closeTriage();
      else { state.triageIdx = Math.min(state.triageIdx, state.triageIds.length - 1); renderTriage(true); }
    }
    state.etag = null;
    renderAll();
    return enqueueMutation(async () => {
      try {
        const res = await api("/api/documents/bulk_edit/", jsonReq("POST", { documents: ids, method: "delete", parameters: {} }));
        const st = res && res.task_id ? await waitForTask(res.task_id) : { ok: true };
        if (!st.ok) throw new Error(st.error || "Paperless task failed");
        toast(`Moved ${ids.length} document${ids.length > 1 ? "s" : ""} to Paperless trash`, "", {
          label: "Undo", fn: () => restoreTrash(ids),
        });
      } catch (e) {
        toast("Trash failed: " + e.message + " — refreshing from Paperless", "error");
      } finally {
        pendingMutations -= 1;
        mutationEpoch += 1;
        state.etag = null;
        state.searchCache.clear();
        if (pendingMutations === 0) loadData(true, true, true);
      }
    });
  }

  function restoreTrash(ids) {
    ids = ids.map(Number).filter((n) => Number.isInteger(n) && n > 0);
    if (!ids.length) return Promise.resolve();
    mutationEpoch += 1;
    pendingMutations += 1;
    return enqueueMutation(async () => {
      try {
        await api("/api/trash/", jsonReq("POST", { action: "restore", documents: ids }));
        toast(`Restored ${ids.length} document${ids.length > 1 ? "s" : ""} from trash`);
      } catch (e) {
        toast("Restore failed: " + e.message, "error");
      } finally {
        pendingMutations -= 1;
        mutationEpoch += 1;
        state.etag = null;
        state.searchCache.clear();
        if (pendingMutations === 0) await loadData(true, true, true);
        if (state.trashOpen) loadTrashPanel();
      }
    });
  }

  // ---------- Trash panel (view / restore) ----------
  function openTrashPanel() {
    state.trashOpen = true;
    $("#trashPanel").classList.remove("hidden");
    loadTrashPanel();
  }
  function closeTrashPanel() {
    state.trashOpen = false;
    $("#trashPanel").classList.add("hidden");
  }
  async function loadTrashPanel() {
    const list = $("#trashList");
    list.innerHTML = `<div class="trash-loading">Loading trash…</div>`;
    try {
      const data = await api("/api/trash-list");
      const items = (data && data.results) || [];
      $("#trashCount").textContent = items.length ? `${items.length}` : "";
      if (!items.length) {
        list.innerHTML = `<div class="trash-empty">Trash is empty.</div>`;
        return;
      }
      list.innerHTML = items.map((d) => {
        const created = String(d.created || "").slice(0, 10);
        const deleted = String(d.deleted_at || "").slice(0, 10);
        return `<div class="trash-row" data-trash-id="${d.id}">
          <div class="trash-info">
            <div class="trash-title">${esc(d.title || "Untitled")}</div>
            <div class="trash-meta">${created ? `created ${esc(created)}` : ""}${deleted ? ` · deleted ${esc(deleted)}` : ""}</div>
          </div>
          <button class="ghost-btn small" data-restore-id="${d.id}">Restore</button>
        </div>`;
      }).join("");
    } catch (e) {
      list.innerHTML = `<div class="trash-empty">Could not load trash: ${esc(e.message)}</div>`;
    }
  }

  function cardPopOptions() {
    const d = cardPopCard();
    if (!d) return [];
    const cur = new Set(d.tags || []);
    const q = state.cardPopQuery.trim().toLowerCase();
    const matches = state.tags
      .filter((t) => !cur.has(t.id) && (!q || t.name.toLowerCase().includes(q)))
      .sort((a, b) => {
        const c = tagCount(b.id) - tagCount(a.id);
        return c !== 0 ? c : a.name.localeCompare(b.name, undefined, { sensitivity: "base" });
      });
    const items = matches.slice(0, 10).map((t) => ({ kind: "add", tag: t }));
    const exact = matches.find((t) => t.name.toLowerCase() === q);
    if (q && !exact) items.unshift({ kind: "create", name: state.cardPopQuery.trim() });
    return items;
  }

  function renderCardPopList() {
    const items = cardPopOptions();
    const box = $("#cardTagPopList");
    if (!items.length) {
      box.innerHTML = `<div class="suggest-item" style="cursor:default"><span class="si-name muted">No tags left to add</span></div>`;
      return;
    }
    if (state.cardPopIdx >= items.length) state.cardPopIdx = 0;
    box.innerHTML = items.map((it, i) => {
      const hl = i === state.cardPopIdx ? "hl" : "";
      if (it.kind === "create") {
        return `<div class="suggest-item create ${hl}" data-pop-i="${i}"><span class="si-name">Create “<b>${esc(it.name)}</b>”</span><span class="si-state">new tag</span></div>`;
      }
      const t = it.tag;
      return `<div class="suggest-item ${hl}" data-pop-i="${i}">
        <span class="tag-dot" style="--h:${tagHue(t)}"></span>
        <span class="si-name">${esc(t.name)}</span>
        <span class="si-state">+ add</span>
      </div>`;
    }).join("");
  }

  function positionCardPop() {
    if (state.cardPopDocId == null) return;
    const pop = $("#cardTagPopover");
    const anchor = document.querySelector(`[data-add-tag-for="${state.cardPopDocId}"]`);
    if (!anchor) { closeCardPop(); return; }
    const r = anchor.getBoundingClientRect();
    const w = 264;
    const left = Math.min(Math.max(8, r.left), window.innerWidth - w - 8);
    let top = r.bottom + 6;
    pop.style.left = left + "px";
    pop.style.top = top + "px";
    requestAnimationFrame(() => {
      if (state.cardPopDocId == null) return;
      const ph = pop.offsetHeight;
      if (top + ph > window.innerHeight - 8) {
        top = Math.max(8, r.top - ph - 6);
        pop.style.top = top + "px";
      }
    });
  }

  function openCardPop(docId) {
    if (state.cardPopDocId === docId) { closeCardPop(); return; }
    state.cardPopDocId = docId;
    state.cardPopQuery = "";
    state.cardPopIdx = 0;
    const inp = $("#cardTagPopInput");
    inp.value = "";
    $("#cardTagPopover").classList.remove("hidden");
    positionCardPop();
    renderCardPopList();
    inp.focus();
  }

  function closeCardPop() {
    state.cardPopDocId = null;
    state.cardPopQuery = "";
    $("#cardTagPopover").classList.add("hidden");
  }

  async function acceptCardPop(i) {
    const items = cardPopOptions();
    const it = items[i];
    if (!it) return;
    const docId = state.cardPopDocId;
    if (docId == null) return;
    try {
      const t = it.kind === "create" ? await ensureTag(it.name) : it.tag;
      if (!t) return;
      await addTag([docId], t.id);
      if (state.cardPopDocId === docId) {
        state.cardPopQuery = "";
        state.cardPopIdx = 0;
        $("#cardTagPopInput").value = "";
        positionCardPop();
        renderCardPopList();
        $("#cardTagPopInput").focus();
      }
    } catch (e) {
      toast("Could not add tag: " + e.message, "error");
    }
  }

  // ---------- Drawer ----------
  function openDoc(id) {
    const d = state.docMap.get(id);
    if (!d) return;
    state.activeDocId = id;
    state.drawerOpen = true;
    $("#drawer").classList.remove("hidden");
    $("#drawerBackdrop").classList.remove("hidden");
    $("#docTitleInput").classList.add("hidden");
    $("#docTitle").classList.remove("hidden");
    closeDatePicker();
    hideCorrList();
    syncDrawer(true);
    $("#docTagInput").value = "";
    hideSuggest();
  }

  function closeDoc() {
    state.drawerOpen = false;
    state.activeDocId = null;
    closeDatePicker();
    hideCorrList();
    $("#drawer").classList.add("hidden");
    $("#drawerBackdrop").classList.add("hidden");
    $("#docPreview").src = "about:blank";
    $("#docTitleInput").classList.add("hidden");
    $("#docTitle").classList.remove("hidden");
  }

  function syncDrawer(resetPreview = false) {
    const d = state.docMap.get(state.activeDocId);
    if (!d) { closeDoc(); return; }
    if (resetPreview || $("#docPreview").dataset.docId !== String(d.id)) {
      $("#docPreview").src = `/api/documents/${d.id}/preview/`;
      $("#docPreview").dataset.docId = d.id;
    }
    $("#docTitle").textContent = d.title || "Untitled";
    const meta = [];
    if (d.created) meta.push(`<span class="meta-pill">${esc(String(d.created).slice(0, 10))}</span>`);
    if (corrName(d)) meta.push(`<span class="meta-pill">${esc(corrName(d))}</span>`);
    if (typeName(d)) meta.push(`<span class="meta-pill">${esc(typeName(d))}</span>`);
    if (d.page_count) meta.push(`<span class="meta-pill">${d.page_count} page${d.page_count > 1 ? "s" : ""}</span>`);
    $("#docMeta").innerHTML = meta.join("");
    $("#editCreatedValue").textContent = String(d.created || "").slice(0, 10) || "—";
    const corrInput = $("#corrInput");
    if (corrInput && document.activeElement !== corrInput) corrInput.value = corrName(d);
    const corrClear = $("#corrClear");
    if (corrClear) corrClear.style.visibility = d.correspondent != null ? "visible" : "hidden";
    renderTypeOptions();
    const base = state.paperlessUrl || `${location.protocol}//${location.hostname}:8000`;
    $("#openInPaperless").href = `${base}/documents/${d.id}/details`;
    $("#downloadDoc").href = `/api/documents/${d.id}/download/`;
    renderDocTagChips();
    const list = state.visibleIds;
    const idx = list.indexOf(d.id);
    $("#prevDocBtn").disabled = idx <= 0;
    $("#nextDocBtn").disabled = idx < 0 || idx >= list.length - 1;
  }

  function renderDocTagChips() {
    const d = state.docMap.get(state.activeDocId);
    if (!d) return;
    const tids = d.tags || [];
    const container = $("#docTags");
    if (!tids.length) {
      container.innerHTML = `<span class="tag-chip none">No tags yet — add one below</span>`;
      return;
    }
    const sorted = [...tids].sort((a, b) => tagName(a).localeCompare(tagName(b), undefined, { sensitivity: "base" }));
    container.innerHTML = sorted.map((id) => {
      const t = tagObj(id);
      const name = t ? t.name : `#${id}`;
      return `<span class="tag-chip" style="--h:${tagHueById(id, name)}" data-chip-id="${id}">${esc(name)}<button class="chip-x" data-remove-tag="${id}" title="Remove tag">✕</button></span>`;
    }).join("");
  }

  function stepDoc(delta) {
    const list = state.visibleIds;
    const idx = list.indexOf(state.activeDocId);
    if (idx < 0) return;
    const next = list[idx + delta];
    if (next == null) return;
    openDoc(next);
  }

  // --- Drawer tag input suggestions ---
  function suggestList() {
    const d = state.docMap.get(state.activeDocId);
    if (!d) return [];
    const cur = new Set(d.tags || []);
    const q = $("#docTagInput").value.trim().toLowerCase();
    const matches = state.tags
      .filter((t) => !q || t.name.toLowerCase().includes(q))
      .sort((a, b) => {
        const aa = cur.has(a.id) ? 1 : 0, bb = cur.has(b.id) ? 1 : 0;
        if (aa !== bb) return aa - bb;
        const ca = tagCount(a.id), cb = tagCount(b.id);
        if (ca !== cb) return cb - ca;
        return a.name.localeCompare(b.name);
      });
    const items = matches.slice(0, 12).map((t) => ({ kind: cur.has(t.id) ? "remove" : "add", tag: t }));
    const exact = matches.find((t) => t.name.toLowerCase() === q);
    if (q && !exact) items.unshift({ kind: "create", name: $("#docTagInput").value.trim() });
    return items;
  }

  function renderSuggest() {
    const items = suggestList();
    const box = $("#docTagSuggest");
    if (!items.length) { hideSuggest(); return; }
    if (state.suggestIdx >= items.length) state.suggestIdx = 0;
    box.innerHTML = items.map((it, i) => {
      const hl = i === state.suggestIdx ? "hl" : "";
      if (it.kind === "create") {
        return `<div class="suggest-item create ${hl}" data-i="${i}"><span class="si-name">Create “<b>${esc(it.name)}</b>”</span><span class="si-state">new tag</span></div>`;
      }
      const t = it.tag;
      return `<div class="suggest-item ${hl}" data-i="${i}" data-sug-tag="${t.id}">
        <span class="tag-dot" style="--h:${tagHue(t)}"></span>
        <span class="si-name">${esc(t.name)}</span>
        <span class="si-state">${it.kind === "remove" ? "✕ remove" : "+ add"}</span>
      </div>`;
    }).join("");
    box.classList.remove("hidden");
  }
  function hideSuggest() {
    state.suggestIdx = 0;
    $("#docTagSuggest").classList.add("hidden");
  }

  async function acceptSuggest(index) {
    const items = suggestList();
    const it = items[index];
    if (!it) return;
    const docId = state.activeDocId;
    if (!docId) return;
    $("#docTagInput").value = "";
    hideSuggest();
    if (it.kind === "create") {
      try {
        const t = await ensureTag(it.name);
        if (t) await addTag([docId], t.id);
        renderAll();
      } catch (e) { toast("Could not create tag: " + e.message, "error"); }
    } else if (it.kind === "add") {
      await addTag([docId], it.tag.id);
    } else {
      await removeTag([docId], it.tag.id);
    }
    $("#docTagInput").focus();
  }

  // ---------- Triage ----------
  function openTriage(startId = null) {
    const ids = state.visibleIds.slice();
    let idx = 0;
    if (startId != null) {
      const i = ids.indexOf(startId);
      if (i >= 0) idx = i;
      else { ids.unshift(startId); idx = 0; }
    }
    if (!ids.length) { toast("Nothing to triage with current filters"); return; }
    state.triageIds = ids;
    state.triageIdx = Math.max(0, Math.min(idx, ids.length - 1));
    state.triageOn = true;
    state.triageFilter = "";
    state.triagePreviewDocId = null;
    $("#triageTagFilter").value = "";
    $("#triage").classList.remove("hidden");
    document.body.style.overflow = "hidden";
    renderTriage(true);
  }

  function closeTriage() {
    state.triageOn = false;
    $("#triage").classList.add("hidden");
    $("#triagePreview").src = "about:blank";
    state.triagePreviewDocId = null;
    document.body.style.overflow = "";
  }

  function triageDoc() { return state.docMap.get(state.triageIds[state.triageIdx]); }

  function moveTriage(delta) {
    const next = state.triageIdx + delta;
    if (next < 0 || next >= state.triageIds.length) return;
    state.triageIdx = next;
    state.triageFilter = "";
    $("#triageTagFilter").value = "";
    renderTriage(true);
  }

  function renderTriage(resetPreview = false) {
    const d = triageDoc();
    if (!d) { closeTriage(); return; }
    $("#triageCount").textContent = `${state.triageIdx + 1} / ${state.triageIds.length}`;
    if (resetPreview || state.triagePreviewDocId !== d.id) {
      $("#triagePreview").src = `/api/documents/${d.id}/preview/`;
      state.triagePreviewDocId = d.id;
    }
    $("#triageTitle").textContent = d.title || "Untitled";
    const meta = [];
    if (d.created) meta.push(`<span class="meta-pill">${esc(String(d.created).slice(0, 10))}</span>`);
    if (corrName(d)) meta.push(`<span class="meta-pill">${esc(corrName(d))}</span>`);
    if (typeName(d)) meta.push(`<span class="meta-pill">${esc(typeName(d))}</span>`);
    $("#triageMeta").innerHTML = meta.join("");
    $("#triagePrevBtn").disabled = state.triageIdx <= 0;
    $("#triageNextBtn").disabled = state.triageIdx >= state.triageIds.length - 1;
    renderTriageTags();
  }

  function syncTriage() {
    if (!state.triageOn) return;
    renderTriage(false);
  }

  function renderTriageTags() {
    const d = triageDoc();
    if (!d) return;
    const cur = new Set(d.tags || []);
    const q = state.triageFilter.trim().toLowerCase();
    const sorted = state.tags
      .filter((t) => !q || t.name.toLowerCase().includes(q))
      .sort((a, b) => {
        const aa = cur.has(a.id) ? 0 : 1, bb = cur.has(b.id) ? 0 : 1;
        if (aa !== bb) return aa - bb;
        const ca = tagCount(a.id), cb = tagCount(b.id);
        if (ca !== cb) return cb - ca;
        return a.name.localeCompare(b.name);
      });
    $("#triageTags").innerHTML = sorted.map((t) => {
      const on = cur.has(t.id);
      return `<button class="toggle-chip ${on ? "on" : ""}" data-ttag="${t.id}" style="--h:${tagHue(t)}">
        <span class="tg-dot"></span><span class="tg-name">${esc(t.name)}</span><span class="tg-check">✓</span>
      </button>`;
    }).join("") || `<span class="muted">No matching tag — press Enter to create it.</span>`;
  }

  // ---------- Event wiring ----------
  function bind() {
    // topbar
    let searchTimer = null;
    $("#searchInput").addEventListener("input", (e) => {
      state.search = e.target.value;
      renderActiveFilters();
      clearTimeout(searchTimer);
      if (!state.search.trim()) { applyFiltersChanged(); return; }
      renderGrid();
      searchTimer = setTimeout(() => startSearch(), 220);
    });
    $("#sortSelect").addEventListener("change", (e) => {
      state.sort = e.target.value;
      if (state.search.trim()) startSearch();
      else renderGrid();
    });
    $("#refreshBtn").addEventListener("click", () => { state.etag = null; loadData(true); });
    $("#retryBtn").addEventListener("click", () => { state.etag = null; loadData(true, true); });
    $("#trashPanelBtn").addEventListener("click", openTrashPanel);
    $("#trashCloseBtn").addEventListener("click", closeTrashPanel);
    $("#trashRefreshBtn").addEventListener("click", loadTrashPanel);
    $("#trashPanel").addEventListener("mousedown", (e) => { if (e.target === $("#trashPanel")) closeTrashPanel(); });
    $("#trashList").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-restore-id]");
      if (!btn) return;
      const id = Number(btn.dataset.restoreId);
      btn.disabled = true;
      btn.textContent = "Restoring…";
      await restoreTrash([id]);
    });
    $("#logoutBtn").addEventListener("click", async () => {
      try { await fetch("/auth/logout", { method: "POST" }); } catch (_) {}
      location.href = "/login";
    });
    $("#themeBtn").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme");
      const next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("pt-theme", next); } catch (_) {}
    });
    $("#menuBtn").addEventListener("click", () => {
      document.body.classList.toggle("sidebar-open");
      $("#sidebarBackdrop").classList.toggle("hidden", !document.body.classList.contains("sidebar-open"));
    });
    $("#sidebarBackdrop").addEventListener("click", () => {
      document.body.classList.remove("sidebar-open");
      $("#sidebarBackdrop").classList.add("hidden");
    });
    $("#needsBtn").addEventListener("click", () => { state.needsTags = !state.needsTags; applyFiltersChanged(); });
    $("#triageBtn").addEventListener("click", () => openTriage());

    // tag search + create
    $("#tagSearch").addEventListener("input", (e) => { state.tagSearch = e.target.value; renderSidebarTags(); });
    $("#tagSearch").addEventListener("keydown", async (e) => {
      if (e.key === "Escape") { e.target.value = ""; state.tagSearch = ""; renderSidebarTags(); }
      if (e.key === "Enter") {
        const name = e.target.value.trim();
        if (!name) return;
        const exact = state.tags.find((t) => t.name.toLowerCase() === name.toLowerCase());
        if (exact) { e.target.value = ""; state.tagSearch = ""; renderSidebarTags(); toggleInclude(exact.id); return; }
        try {
          const t = await ensureTag(name);
          if (t) { toast(`Created tag “${t.name}”`); e.target.value = ""; state.tagSearch = ""; renderAll(); }
        } catch (err) { toast("Could not create tag: " + err.message, "error"); }
      }
    });
    $("#newTagInput").addEventListener("keydown", async (e) => {
      if (e.key !== "Enter") return;
      const name = e.target.value.trim();
      if (!name) return;
      try {
        const t = await ensureTag(name);
        if (t) { e.target.value = ""; toast(`Tag “${t.name}” ready — drag a card onto it or add it from a document`); renderAll(); }
      } catch (err) { toast("Could not create tag: " + err.message, "error"); }
    });
    $("#matchModeBtn").addEventListener("click", () => {
      state.matchAll = !state.matchAll;
      $("#matchModeBtn").textContent = state.matchAll ? "Match all" : "Match any";
      applyFiltersChanged();
    });
    $("#clearFilters").addEventListener("click", clearFilters);
    $("#emptyClear").addEventListener("click", clearFilters);
    $("#selectAllBtn").addEventListener("click", () => {
      const allSelected = state.visibleIds.length > 0 && state.visibleIds.every((id) => state.selected.has(id));
      if (allSelected) state.visibleIds.forEach((id) => state.selected.delete(id));
      else state.visibleIds.forEach((id) => state.selected.add(id));
      renderGrid(); renderBulkBar();
    });

    // sidebar tag list interactions (click, exclude, drag/drop)
    const tagList = $("#tagList");
    tagList.addEventListener("click", (e) => {
      const menuBtn = e.target.closest("[data-tag-menu]");
      if (menuBtn) {
        e.stopPropagation();
        openTagMenu(Number(menuBtn.dataset.tagMenu), menuBtn);
        return;
      }
      const exclBtn = e.target.closest("[data-excl]");
      if (exclBtn) {
        e.stopPropagation();
        toggleExclude(Number(exclBtn.dataset.excl));
        return;
      }
      const row = e.target.closest(".tag-row");
      if (!row) return;
      const id = Number(row.dataset.tagId);
      if (e.shiftKey) toggleExclude(id);
      else toggleInclude(id);
      if (window.innerWidth <= 980) {
        document.body.classList.remove("sidebar-open");
        $("#sidebarBackdrop").classList.add("hidden");
      }
    });
    let dragDepth = 0;
    tagList.addEventListener("dragstart", (e) => {
      const row = e.target.closest(".tag-row");
      if (!row) return;
      e.dataTransfer.setData("application/x-pt-tag", row.dataset.tagId);
      e.dataTransfer.effectAllowed = "copy";
      row.classList.add("dragging");
    });
    tagList.addEventListener("dragend", (e) => {
      const row = e.target.closest(".tag-row");
      if (row) row.classList.remove("dragging");
      document.querySelectorAll(".card.drop-hover").forEach((c) => c.classList.remove("drop-hover"));
    });
    const isTagDrag = (e) => {
      try { return Array.from(e.dataTransfer.types || []).includes("application/x-pt-tag"); } catch (_) { return false; }
    };
    tagList.addEventListener("dragenter", (e) => {
      if (isTagDrag(e)) return;
      const row = e.target.closest(".tag-row");
      if (row) { e.preventDefault(); row.classList.add("drop-hover"); }
    });
    tagList.addEventListener("dragover", (e) => {
      if (isTagDrag(e)) return;
      const row = e.target.closest(".tag-row");
      if (row) { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; row.classList.add("drop-hover"); }
    });
    tagList.addEventListener("dragleave", (e) => {
      const row = e.target.closest(".tag-row");
      if (row) row.classList.remove("drop-hover");
    });
    tagList.addEventListener("drop", (e) => {
      if (isTagDrag(e)) return;
      const row = e.target.closest(".tag-row");
      if (!row) return;
      e.preventDefault();
      row.classList.remove("drop-hover");
      const raw = e.dataTransfer.getData("text/plain");
      let ids = [];
      try { ids = JSON.parse(raw); } catch (_) { ids = raw ? [Number(raw)] : []; }
      ids = ids.map(Number).filter((n) => state.docMap.has(n));
      if (ids.length) addTag(ids, Number(row.dataset.tagId));
    });

    // years
    $("#yearList").addEventListener("click", (e) => {
      const b = e.target.closest("[data-year]");
      if (!b) return;
      const y = b.dataset.year;
      if (state.years.has(y)) state.years.delete(y); else state.years.add(y);
      applyFiltersChanged();
    });

    $("#selectedTagChips").addEventListener("click", (e) => {
      const inc = e.target.closest("[data-sel-rm-inc]");
      if (inc) { state.includeTags.delete(Number(inc.dataset.selRmInc)); applyFiltersChanged(); return; }
      const exc = e.target.closest("[data-sel-rm-exc]");
      if (exc) { state.excludeTags.delete(Number(exc.dataset.selRmExc)); applyFiltersChanged(); }
    });
    $("#selectedTagChips").addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      const chip = e.target.closest(".filter-chip");
      if (!chip) return;
      e.preventDefault();
      chip.click();
    });

    // active filter chips
    $("#activeFilters").addEventListener("click", (e) => {
      if (e.target.closest("#clearAllInline")) { clearFilters(); return; }
      const inc = e.target.closest("[data-rm-inc]");
      if (inc) { state.includeTags.delete(Number(inc.dataset.rmInc)); applyFiltersChanged(); return; }
      const exc = e.target.closest("[data-rm-exc]");
      if (exc) { state.excludeTags.delete(Number(exc.dataset.rmExc)); applyFiltersChanged(); return; }
      const yr = e.target.closest("[data-rm-year]");
      if (yr) { state.years.delete(yr.dataset.rmYear); applyFiltersChanged(); return; }
      if (e.target.closest("[data-rm-untagged]")) { state.needsTags = false; applyFiltersChanged(); return; }
      if (e.target.closest("[data-rm-search]")) { state.search = ""; $("#searchInput").value = ""; applyFiltersChanged(); return; }
    });

    // doc grid: clicks, checkbox, tag chips, open, drag
    const grid = $("#docGrid");
    grid.addEventListener("click", (e) => {
      const rmX = e.target.closest(".card .chip-x[data-remove-doc-tag]");
      if (rmX) {
        e.stopPropagation();
        removeTag([Number(rmX.dataset.removeDocTag)], Number(rmX.dataset.rmTagId));
        return;
      }
      const addBtn = e.target.closest(".card .add-pill[data-add-tag-for]");
      if (addBtn) {
        e.stopPropagation();
        openCardPop(Number(addBtn.dataset.addTagFor));
        return;
      }
      const chip = e.target.closest(".card .tag-chip[data-tag-id]");
      if (chip) {
        e.stopPropagation();
        toggleInclude(Number(chip.dataset.tagId));
        return;
      }
      const chk = e.target.closest("input[data-check]");
      if (chk) {
        const id = Number(chk.dataset.check);
        if (chk.checked) state.selected.add(id); else state.selected.delete(id);
        const card = chk.closest(".card");
        if (card) card.classList.toggle("selected", chk.checked);
        renderBulkBar();
        return;
      }
      if (e.target.closest(".card-check")) return;
      const card = e.target.closest(".card");
      if (!card) return;
      openDoc(Number(card.dataset.docId));
    });
    grid.addEventListener("keydown", (e) => {
      const card = e.target.closest(".card");
      if (card && e.key === "Enter") openDoc(Number(card.dataset.docId));
    });
    grid.addEventListener("dragstart", (e) => {
      const card = e.target.closest(".card");
      if (!card) return;
      const id = Number(card.dataset.docId);
      const ids = state.selected.has(id) ? [...state.selected] : [id];
      e.dataTransfer.setData("text/plain", JSON.stringify(ids));
      e.dataTransfer.effectAllowed = "copy";
      if (state.selected.has(id)) {
        state.selected.forEach((sid) => {
          const c = grid.querySelector(`.card[data-doc-id="${sid}"]`);
          if (c) c.classList.add("dragging");
        });
      } else {
        card.classList.add("dragging");
      }
      if (ids.length > 1) {
        const ghost = document.createElement("div");
        ghost.className = "drag-ghost";
        ghost.textContent = `${ids.length} documents`;
        document.body.appendChild(ghost);
        e.dataTransfer.setDragImage(ghost, 14, 14);
        state.dragGhost = ghost;
      }
    });
    grid.addEventListener("dragend", (e) => {
      grid.querySelectorAll(".card.dragging").forEach((c) => c.classList.remove("dragging"));
      if (state.dragGhost) { state.dragGhost.remove(); state.dragGhost = null; }
    });
    // tag dragged from sidebar onto a card -> add tag to that document
    const isTagDragEvent = (e) => {
      try { return Array.from(e.dataTransfer.types || []).includes("application/x-pt-tag"); } catch (_) { return false; }
    };
    const tagDropTargets = (e) => {
      const hovered = e.target.closest(".card");
      if (!hovered) return [];
      if (state.selected.size) {
        return [...state.selected]
          .map((id) => grid.querySelector(`.card[data-doc-id="${id}"]`))
          .filter(Boolean);
      }
      return [hovered];
    };
    const clearCardDropHover = () => grid.querySelectorAll(".card.drop-hover").forEach((c) => c.classList.remove("drop-hover"));
    grid.addEventListener("dragenter", (e) => {
      if (!isTagDragEvent(e)) return;
      const targets = tagDropTargets(e);
      if (!targets.length) return;
      e.preventDefault();
      clearCardDropHover();
      targets.forEach((c) => c.classList.add("drop-hover"));
    });
    grid.addEventListener("dragover", (e) => {
      if (!isTagDragEvent(e)) return;
      const targets = tagDropTargets(e);
      if (!targets.length) { clearCardDropHover(); return; }
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      const want = new Set(targets);
      grid.querySelectorAll(".card.drop-hover").forEach((c) => { if (!want.has(c)) c.classList.remove("drop-hover"); });
      targets.forEach((c) => c.classList.add("drop-hover"));
    });
    grid.addEventListener("dragleave", (e) => {
      if (!isTagDragEvent(e)) return;
      const to = e.relatedTarget;
      if (!to || !grid.contains(to)) clearCardDropHover();
    });
    grid.addEventListener("drop", (e) => {
      if (!isTagDragEvent(e)) return;
      const targets = tagDropTargets(e);
      if (!targets.length) return;
      e.preventDefault();
      clearCardDropHover();
      const tagId = Number(e.dataTransfer.getData("application/x-pt-tag"));
      if (!tagId || !state.tagsMap.has(tagId)) return;
      const ids = state.selected.size ? [...state.selected] : [Number(targets[0].dataset.docId)];
      addTag(ids, tagId);
    });
    grid.addEventListener("error", (e) => {
      const img = e.target;
      if (img && img.tagName === "IMG" && img.dataset.thumb) {
        img.remove();
        if (img.parentElement && !img.parentElement.querySelector(".thumb-placeholder")) {
          const span = document.createElement("span");
          span.className = "thumb-placeholder";
          span.textContent = "No preview";
          img.parentElement.prepend(span);
        }
      }
    }, true);

    // tag actions menu + rename/delete modals
    tagList.addEventListener("scroll", closeTagMenu, { passive: true });
    window.addEventListener("resize", closeTagMenu);
    $("#tagMenu").addEventListener("click", (e) => {
      const item = e.target.closest("[data-tag-action]");
      if (!item || tagMenuId == null) return;
      const id = tagMenuId;
      const action = item.dataset.tagAction;
      closeTagMenu();
      if (action === "rename") openTagRename(id);
      else if (action === "color") openTagColor(id);
      else if (action === "delete") openTagDelete(id);
    });
    document.addEventListener("click", (e) => {
      if (tagMenuId == null) return;
      if (e.target.closest("#tagMenu") || e.target.closest(".tag-menu-btn")) return;
      closeTagMenu();
    });
    $("#tagRenameCancel").addEventListener("click", closeTagRename);
    $("#tagRenameSave").addEventListener("click", saveTagRename);
    $("#tagRenameModal").addEventListener("mousedown", (e) => { if (e.target === $("#tagRenameModal")) closeTagRename(); });
    $("#tagRenameInput").addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.stopPropagation(); closeTagRename(); return; }
      if (e.key === "Enter") { e.preventDefault(); saveTagRename(); }
    });
    $("#tagDeleteCancel").addEventListener("click", closeTagDelete);
    $("#tagDeleteOk").addEventListener("click", confirmTagDelete);
    $("#tagDeleteModal").addEventListener("mousedown", (e) => { if (e.target === $("#tagDeleteModal")) closeTagDelete(); });
    $("#tagColorCancel").addEventListener("click", closeTagColor);
    $("#tagColorSave").addEventListener("click", saveTagColor);
    $("#tagColorModal").addEventListener("mousedown", (e) => { if (e.target === $("#tagColorModal")) closeTagColor(); });
    $("#tagColorSwatches").addEventListener("click", (e) => {
      const b = e.target.closest("[data-color]");
      if (!b) return;
      pickedColor = b.dataset.color.toLowerCase();
      $("#tagColorCustom").value = pickedColor;
      renderColorSwatches();
    });
    $("#tagColorCustom").addEventListener("input", (e) => {
      pickedColor = e.target.value.toLowerCase();
      renderColorSwatches();
    });

    // bulk bar
    $("#bulkClearBtn").addEventListener("click", () => { state.selected.clear(); renderGrid(); renderBulkBar(); });
    $("#bulkDeleteBtn").addEventListener("click", () => openTrashModal([...state.selected]));
    $("#trashDocBtn").addEventListener("click", () => { if (state.activeDocId != null) openTrashModal([state.activeDocId]); });
    $("#confirmCancelBtn").addEventListener("click", closeTrashModal);
    $("#confirmModal").addEventListener("mousedown", (e) => { if (e.target === $("#confirmModal")) closeTrashModal(); });
    $("#confirmOkBtn").addEventListener("click", confirmTrash);
    const resolveBulkTag = async (create) => {
      const name = $("#bulkTagInput").value.trim();
      if (!name) { toast("Type a tag name first"); return null; }
      let t = state.tags.find((x) => x.name.toLowerCase() === name.toLowerCase());
      if (!t && create) {
        try { t = await ensureTag(name); } catch (err) { toast("Create failed: " + err.message, "error"); return null; }
      }
      if (!t) { toast(`No tag named “${name}”`, "error"); return null; }
      return t;
    };
    $("#bulkAddBtn").addEventListener("click", async () => {
      const t = await resolveBulkTag(true);
      if (!t) return;
      $("#bulkTagInput").value = "";
      await addTag([...state.selected], t.id);
    });
    $("#bulkRemoveBtn").addEventListener("click", async () => {
      const t = await resolveBulkTag(false);
      if (!t) return;
      $("#bulkTagInput").value = "";
      await removeTag([...state.selected], t.id);
    });
    $("#bulkTagInput").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#bulkAddBtn").click(); });

    // drawer
    $("#closeDrawerBtn").addEventListener("click", closeDoc);
    $("#renameDocBtn").addEventListener("click", startDrawerTitleEdit);
    $("#drawerBackdrop").addEventListener("click", closeDoc);
    // editable metadata
    $("#editCreatedBtn").addEventListener("click", () => { if (dp.open) closeDatePicker(); else openDatePicker(); });
    $("#dpPrev").addEventListener("click", () => shiftDatePicker(-1));
    $("#dpNext").addEventListener("click", () => shiftDatePicker(1));
    $("#dpCancel").addEventListener("click", closeDatePicker);
    $("#dpToday").addEventListener("click", () => {
      const now = new Date();
      const ds = fmtDate(now.getFullYear(), now.getMonth(), now.getDate());
      closeDatePicker();
      if (state.activeDocId != null) patchDocFields(state.activeDocId, { created: ds });
    });
    $("#dpGrid").addEventListener("click", (e) => {
      const b = e.target.closest("[data-dp-date]");
      if (!b || state.activeDocId == null) return;
      const ds = b.dataset.dpDate;
      closeDatePicker();
      const d = state.docMap.get(state.activeDocId);
      if (d && String(d.created || "").slice(0, 10) === ds) return;
      patchDocFields(state.activeDocId, { created: ds });
    });
    document.addEventListener("click", (e) => {
      if (dp.open && !e.target.closest("#datePicker") && !e.target.closest("#editCreatedBtn")) closeDatePicker();
    });
    const corrInput = $("#corrInput");
    corrInput.addEventListener("focus", () => { corrIdx = 0; renderCorrList(); });
    corrInput.addEventListener("input", () => { corrIdx = 0; renderCorrList(); });
    corrInput.addEventListener("blur", () => setTimeout(() => {
      hideCorrList();
      const d = state.docMap.get(state.activeDocId);
      if (d) corrInput.value = corrName(d);
    }, 140));
    corrInput.addEventListener("keydown", (e) => {
      const box = $("#corrList");
      const open = !box.classList.contains("hidden");
      const items = corrItems();
      const n = Math.max(1, items.length);
      if (e.key === "ArrowDown") { e.preventDefault(); if (!open) renderCorrList(); corrIdx = (corrIdx + 1) % n; renderCorrList(); return; }
      if (e.key === "ArrowUp") { e.preventDefault(); corrIdx = (corrIdx - 1 + n) % n; renderCorrList(); return; }
      if (e.key === "Enter") {
        e.preventDefault();
        const it = items[corrIdx] || items[0];
        if (it) selectCorr(it.id);
        return;
      }
      if (e.key === "Escape") { e.stopPropagation(); hideCorrList(); corrInput.blur(); return; }
    });
    $("#corrList").addEventListener("mousedown", (e) => {
      const it = e.target.closest("[data-corr-id]");
      if (!it) return;
      e.preventDefault();
      selectCorr(it.dataset.corrId);
    });
    $("#corrClear").addEventListener("click", clearCorr);
    $("#typeSelect").addEventListener("change", (e) => {
      if (state.activeDocId == null) return;
      const d = state.docMap.get(state.activeDocId);
      const id = e.target.value ? Number(e.target.value) : null;
      if (d && (d.document_type ?? null) === id) return;
      patchDocFields(state.activeDocId, { document_type: id });
    });
    $("#prevDocBtn").addEventListener("click", () => stepDoc(-1));
    $("#nextDocBtn").addEventListener("click", () => stepDoc(1));
    $("#triageFromDrawer").addEventListener("click", () => { const id = state.activeDocId; closeDoc(); openTriage(id); });
    $("#docTags").addEventListener("click", (e) => {
      if (!state.activeDocId) return;
      const b = e.target.closest("[data-remove-tag]");
      if (b) removeTag([state.activeDocId], Number(b.dataset.removeTag));
    });
    const docTagInput = $("#docTagInput");
    docTagInput.addEventListener("input", () => { state.suggestIdx = 0; renderSuggest(); });
    docTagInput.addEventListener("focus", () => renderSuggest());
    docTagInput.addEventListener("keydown", (e) => {
      const box = $("#docTagSuggest");
      const open = !box.classList.contains("hidden");
      if (e.key === "ArrowDown") { e.preventDefault(); const n = suggestList().length; if (n) { state.suggestIdx = (state.suggestIdx + 1) % n; renderSuggest(); } return; }
      if (e.key === "ArrowUp") { e.preventDefault(); const n = suggestList().length; if (n) { state.suggestIdx = (state.suggestIdx - 1 + n) % n; renderSuggest(); } return; }
      if (e.key === "Enter") {
        e.preventDefault();
        const items = suggestList();
        if (!items.length) return;
        if (!open) { acceptSuggest(0); return; }
        acceptSuggest(state.suggestIdx);
        return;
      }
      if (e.key === "Escape") {
        if (open) { e.stopPropagation(); hideSuggest(); docTagInput.blur(); }
        return;
      }
    });
    $("#docTagSuggest").addEventListener("mousedown", (e) => {
      const it = e.target.closest(".suggest-item");
      if (!it) return;
      e.preventDefault();
      acceptSuggest(Number(it.dataset.i));
    });
    docTagInput.addEventListener("blur", () => setTimeout(hideSuggest, 120));

    // triage
    $("#triageExitBtn").addEventListener("click", closeTriage);
    $("#triagePrevBtn").addEventListener("click", () => moveTriage(-1));
    $("#triageNextBtn").addEventListener("click", () => moveTriage(1));
    $("#triageTags").addEventListener("click", (e) => {
      const b = e.target.closest("[data-ttag]");
      if (!b) return;
      const d = triageDoc();
      if (!d) return;
      toggleTagOnDoc(d.id, Number(b.dataset.ttag));
    });
    const ttf = $("#triageTagFilter");
    ttf.addEventListener("input", () => { state.triageFilter = ttf.value; renderTriageTags(); });
    ttf.addEventListener("keydown", async (e) => {
      if (e.key !== "Enter") return;
      const name = ttf.value.trim();
      if (!name) return;
      const d = triageDoc();
      if (!d) return;
      const exact = state.tags.find((t) => t.name.toLowerCase() === name.toLowerCase());
      try {
        const t = exact || await ensureTag(name);
        ttf.value = "";
        state.triageFilter = "";
        if (t) await addTag([d.id], t.id);
        renderTriageTags();
      } catch (err) { toast("Could not add tag: " + err.message, "error"); }
    });

    // quick-add tag popover on cards
    const popInp = $("#cardTagPopInput");
    popInp.addEventListener("input", () => { state.cardPopQuery = popInp.value; state.cardPopIdx = 0; renderCardPopList(); });
    popInp.addEventListener("keydown", (e) => {
      e.stopPropagation();
      const items = cardPopOptions();
      if (e.key === "ArrowDown") { e.preventDefault(); if (items.length) { state.cardPopIdx = (state.cardPopIdx + 1) % items.length; renderCardPopList(); } }
      else if (e.key === "ArrowUp") { e.preventDefault(); if (items.length) { state.cardPopIdx = (state.cardPopIdx - 1 + items.length) % items.length; renderCardPopList(); } }
      else if (e.key === "Enter") { e.preventDefault(); acceptCardPop(state.cardPopIdx); }
      else if (e.key === "Escape") { e.preventDefault(); closeCardPop(); }
    });
    $("#cardTagPopList").addEventListener("mousedown", (e) => {
      const it = e.target.closest("[data-pop-i]");
      if (!it) return;
      e.preventDefault();
      acceptCardPop(Number(it.dataset.popI));
    });
    document.addEventListener("click", (e) => {
      if (state.cardPopDocId == null) return;
      if (e.target.closest("#cardTagPopover") || e.target.closest("[data-add-tag-for]")) return;
      closeCardPop();
    });

    // global keyboard
    document.addEventListener("keydown", (e) => {
      const tag = (e.target && e.target.tagName) || "";
      const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || e.target.isContentEditable;
      if (e.key === "Escape") {
        if (dp.open) { closeDatePicker(); return; }
        if (!$("#corrList").classList.contains("hidden")) { hideCorrList(); return; }
        if (!$("#trashPanel").classList.contains("hidden")) { closeTrashPanel(); return; }
        if (!$("#tagColorModal").classList.contains("hidden")) { closeTagColor(); return; }
        if (!$("#tagRenameModal").classList.contains("hidden")) { closeTagRename(); return; }
        if (!$("#tagDeleteModal").classList.contains("hidden")) { closeTagDelete(); return; }
        if (!$("#confirmModal").classList.contains("hidden")) { closeTrashModal(); return; }
        if (tagMenuId != null) { closeTagMenu(); return; }
        if (state.cardPopDocId != null && !state.triageOn) { closeCardPop(); return; }
        if (state.triageOn) { if (typing && e.target.id === "triageTagFilter" && ttf.value) { ttf.value = ""; state.triageFilter = ""; renderTriageTags(); return; } closeTriage(); return; }
        if (!typing && state.drawerOpen) { closeDoc(); return; }
        if (!typing && state.selected.size) { state.selected.clear(); renderGrid(); renderBulkBar(); return; }
        if (document.body.classList.contains("sidebar-open")) { document.body.classList.remove("sidebar-open"); $("#sidebarBackdrop").classList.add("hidden"); }
        return;
      }
      if (state.triageOn) {
        if (typing) return;
        if (e.key === "ArrowLeft") { e.preventDefault(); moveTriage(-1); }
        if (e.key === "ArrowRight") { e.preventDefault(); moveTriage(1); }
        return;
      }
      if (state.drawerOpen) {
        if (typing) return;
        if (e.key === "ArrowLeft") { e.preventDefault(); stepDoc(-1); }
        if (e.key === "ArrowRight") { e.preventDefault(); stepDoc(1); }
        return;
      }
      if (!typing && e.key === "/") { e.preventDefault(); $("#searchInput").focus(); }
    });
    // closing mobile sidebar when resizing back to desktop
    window.addEventListener("resize", () => {
      if (window.innerWidth > 980 && document.body.classList.contains("sidebar-open")) {
        document.body.classList.remove("sidebar-open");
        $("#sidebarBackdrop").classList.add("hidden");
      }
    });
  }

  function toggleInclude(id) {
    if (state.excludeTags.has(id)) state.excludeTags.delete(id);
    if (state.includeTags.has(id)) state.includeTags.delete(id); else state.includeTags.add(id);
    applyFiltersChanged();
  }
  function toggleExclude(id) {
    if (state.includeTags.has(id)) state.includeTags.delete(id);
    if (state.excludeTags.has(id)) state.excludeTags.delete(id); else state.excludeTags.add(id);
    applyFiltersChanged();
  }
  function clearFilters() {
    state.includeTags.clear();
    state.excludeTags.clear();
    state.years.clear();
    state.search = "";
    state.needsTags = false;
    $("#searchInput").value = "";
    applyFiltersChanged();
  }

  // ---------- Init ----------
  function init() {
    try {
      const saved = localStorage.getItem("pt-theme");
      if (saved === "light" || saved === "dark") document.documentElement.setAttribute("data-theme", saved);
    } catch (_) {}
    bind();
    loadData();
    if ("IntersectionObserver" in window) {
      const io = new IntersectionObserver((entries) => {
        for (const en of entries) if (en.isIntersecting) loadNextSearchPage();
      }, { rootMargin: "700px 0px" });
      const sentinel = $("#gridSentinel");
      if (sentinel) io.observe(sentinel);
    }
    if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
    setInterval(() => maybeAutoRefresh(15000), 20000);
    window.addEventListener("focus", () => maybeAutoRefresh(12000));
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") maybeAutoRefresh(12000);
    });
  }
  document.addEventListener("DOMContentLoaded", init);
})();
