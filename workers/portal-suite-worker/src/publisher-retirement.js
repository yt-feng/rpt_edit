import ids from "./retired-report-ids.json" with { type: "json" };

// Published URLs remain retired even with an unavailable or replaced catalog.
const historical = new Set(ids);
export function knownRetiredReport(id) {
  return typeof id === "string" && historical.has(id.toLowerCase());
}
