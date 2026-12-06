import { SearchResponse } from "../types";

// Result cache so going into a case and pressing Back shows the last results
// instantly instead of re-running the search. Kept in memory for SPA navigation
// and mirrored into sessionStorage so a full reload also restores the page.
const MEM = new Map<string, { data: SearchResponse; ts: number }>();
const SS_KEY = "casefind.searchCache.v1";
const SCROLL_PREFIX = "casefind.scroll.";
const MAX_ENTRIES = 12;

let hydrated = false;

function hydrate() {
  if (hydrated || typeof window === "undefined") return;
  hydrated = true;
  try {
    const raw = window.sessionStorage.getItem(SS_KEY);
    if (!raw) return;
    const arr = JSON.parse(raw) as [string, { data: SearchResponse; ts: number }][];
    if (Array.isArray(arr)) {
      for (const [k, v] of arr) {
        if (k && v && v.data) MEM.set(k, v);
      }
    }
  } catch {
    // Corrupt cache - start fresh.
  }
}

function persist() {
  try {
    const arr = [...MEM.entries()]
      .sort((a, b) => b[1].ts - a[1].ts)
      .slice(0, MAX_ENTRIES);
    window.sessionStorage.setItem(SS_KEY, JSON.stringify(arr));
  } catch {
    // Storage full or unavailable - memory cache still works.
  }
}

export interface SearchCacheKeyParams {
  q?: string;
  scope?: string;
  court_type?: string;
  year_from?: string | number;
  year_to?: string | number;
  page?: string | number;
}

/** Stable key for one search result set (mode prefix: k = keyword, c = concept). */
export function makeSearchKey(p: SearchCacheKeyParams, isConcept: boolean): string {
  return [
    isConcept ? "c" : "k",
    p.q ?? "",
    p.scope ?? "",
    p.court_type ?? "",
    p.year_from ?? "",
    p.year_to ?? "",
    p.page ?? "1",
  ].join("|");
}

export function getCachedSearch(key: string): SearchResponse | null {
  hydrate();
  const hit = MEM.get(key);
  if (!hit) return null;
  hit.ts = Date.now();
  return hit.data;
}

export function putSearchCache(key: string, data: SearchResponse): void {
  hydrate();
  MEM.set(key, { data, ts: Date.now() });
  if (MEM.size > MAX_ENTRIES + 4) {
    const oldest = [...MEM.entries()]
      .sort((a, b) => a[1].ts - b[1].ts)
      .slice(0, MEM.size - MAX_ENTRIES);
    for (const [k] of oldest) MEM.delete(k);
  }
  persist();
}

/** Remember where the user was scrolled when they left the results page. */
export function saveScrollPos(key: string): void {
  try {
    window.sessionStorage.setItem(SCROLL_PREFIX + key, String(Math.round(window.scrollY)));
  } catch {
    // Ignore.
  }
}

/** Restore the saved scroll position after cached results render. */
export function restoreScrollPos(key: string): void {
  try {
    const v = window.sessionStorage.getItem(SCROLL_PREFIX + key);
    if (v) {
      const top = parseInt(v, 10) || 0;
      requestAnimationFrame(() => window.scrollTo({ top, behavior: "auto" }));
    }
  } catch {
    // Ignore.
  }
}
