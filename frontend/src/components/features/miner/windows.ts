/** UTC cohort boundaries. The final instant belongs to the next cohort. */
import type { Filter } from "@/lib/api/miner";

const DAY = 86400000;
export const ranges = {
  "24h": "Last 24 hours",
  "7d": "Last 7 days",
  "30d": "Last 30 days",
  all: "All time",
  custom: "Custom range",
};
export type Range = keyof typeof ranges;

const intervals = { "24h": DAY, "7d": DAY * 7, "30d": DAY * 30 };

export function since(range: Range, now = Date.now()) {
  if (range === "all" || range === "custom") return undefined;
  // Browsers entering the same minute share the immutable cohort and tile cache.
  return new Date(
    Math.floor(now / 60000) * 60000 - intervals[range],
  ).toISOString();
}

export function previousPeriod(filter: Filter, range: Range) {
  if (!filter.start || range === "all") return null;
  const start = Date.parse(filter.start);
  const end =
    range === "custom"
      ? Date.parse(filter.end ?? "")
      : start + intervals[range];
  const previous = start - (end - start);
  if (!(end > start) || previous < Date.parse("0001-01-01T00:00:00Z"))
    return null;
  return {
    earlier: {
      ...filter,
      start: new Date(previous).toISOString(),
      end: filter.start,
    },
    current: { ...filter, end: new Date(end).toISOString() },
  };
}

export function throughDay(filter: Filter, day: string) {
  const next = new Date(Date.parse(day) + DAY).toISOString();
  return {
    ...filter,
    end: filter.end && filter.end < next ? filter.end : next,
  };
}

export function utcInput(value: string) {
  if (!/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(value) || value.startsWith("0000-"))
    return;
  const instant = new Date(value + "Z");
  if (
    Number.isNaN(instant.valueOf()) ||
    instant.toISOString().slice(0, 16) !== value
  )
    return;
  return instant.toISOString();
}
