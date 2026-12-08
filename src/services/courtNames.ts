import courts from "../data/courts.json";

interface CourtEntry {
  full: string;
  short: string;
  jurisdiction: string;
}

// Court metadata from CourtListener (jurisdictions F, FD and FS). The stored
// court ids in the docketx databases are prefixed (`fed-appellate-ca8`,
// `fed-district-caed`, `us-scotus`), so normalize before looking them up.
const COURT_DATA = courts as Record<string, CourtEntry>;

const DISTRICT_PREFIX = "District Court, ";

const DISTRICT_ABBREVIATIONS: Record<string, string> = {
  "D.": "District",
  "E.D.": "Eastern District",
  "M.D.": "Middle District",
  "N.D.": "Northern District",
  "S.D.": "Southern District",
  "W.D.": "Western District",
  "C.D.": "Central District",
};

/** Turn CourtListener's compact district names into the full official name. */
function formatDistrict(full: string): string {
  if (!full.startsWith(DISTRICT_PREFIX)) return full;
  const rest = full.slice(DISTRICT_PREFIX.length).trim();
  if (!rest) return full;

  // "District Court, District of Columbia" is already in the right shape.
  if (rest.startsWith("District of ")) {
    return `United States District Court for the ${rest}`;
  }

  // "District Court, E.D. California" -> Eastern District of California.
  const [abbreviation, ...words] = rest.split(" ");
  const district = DISTRICT_ABBREVIATIONS[abbreviation];
  if (district && words.length > 0) {
    return `United States District Court for the ${district} of ${words.join(" ")}`;
  }

  if (rest === "Orleans") {
    return "United States District Court for the District of Orleans";
  }

  // Territories and other single-name districts.
  return `United States District Court for the ${rest}`;
}

function formatCourt(id: string, entry: CourtEntry): string {
  if (id === "scotus") return "Supreme Court of the United States";
  if (entry.jurisdiction === "F" && entry.full.startsWith("Court of Appeals")) {
    return `United States ${entry.full}`;
  }
  if (entry.jurisdiction === "FD") return formatDistrict(entry.full);
  return entry.full;
}

const COURT_NAMES: Record<string, string> = Object.fromEntries(
  Object.entries(COURT_DATA).map(([id, entry]) => [id, formatCourt(id, entry)])
);

function normalizeCourtId(raw: string): string {
  let id = raw.trim().toLowerCase();
  // docketx ids: fed-appellate-ca8, fed-district-caed, fed-special-...
  id = id.replace(/^fed-(?:appellate|district|special)-/, "");
  if (id === "us-scotus") return "scotus";
  // Other `us-` prefixed ids (e.g. us-ca9).
  id = id.replace(/^us-/, "");
  return id;
}

/** Full human-readable court name for a stored court id. */
export function courtDisplayName(raw: string | null | undefined): string {
  if (!raw) return "Federal Court";
  const id = normalizeCourtId(raw);
  return COURT_NAMES[id] ?? raw;
}
