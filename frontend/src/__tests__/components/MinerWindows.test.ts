import {
  previousPeriod,
  since,
  throughDay,
  utcInput,
} from "@/components/features/miner/windows";
import type { Filter } from "@/lib/api/miner";

const minute = Date.parse("2026-03-08T10:30:00.000Z");

describe("Miner UTC time cohorts", () => {
  it.each([
    ["24h", 1],
    ["7d", 7],
    ["30d", 30],
  ] as const)(
    "compares contiguous %s periods with all filters intact",
    (range, days) => {
      const filter: Filter = {
        kind: "trace",
        workflow: "booking",
        environment: "production",
        metric: "task_completion",
        release: "3.3.2",
        start: since(range, minute + 47981),
      };
      const { earlier, current } = previousPeriod(filter, range)!;
      expect(current).toEqual({
        ...filter,
        end: new Date(minute).toISOString(),
      });
      expect(earlier).toEqual({
        ...filter,
        start: new Date(minute - days * 2 * 86400000).toISOString(),
        end: filter.start,
      });
    },
  );
  it("interprets calendar input as UTC regardless of browser time zone", () => {
    expect(utcInput("2024-02-29T17:30")).toBe("2024-02-29T17:30:00.000Z");
    expect(utcInput("2026-02-29T17:30")).toBeUndefined();
    expect(utcInput("2026-02-28T17:30+05:00")).toBeUndefined();
    expect(utcInput("")).toBeUndefined();
  });
  it("clips playback to the selected range and never overlaps the previous cohort", () => {
    const selected: Filter = {
      kind: "session",
      start: utcInput("2026-02-13T18:30"),
      end: utcInput("2026-02-14T01:30"),
    };
    const periods = previousPeriod(selected, "custom")!;
    expect(periods.earlier).toEqual({
      ...selected,
      start: utcInput("2026-02-13T11:30"),
      end: selected.start,
    });
    expect(throughDay(selected, "2026-02-14")).toEqual(selected);
    expect(throughDay(selected, "2026-02-13").end).toBe(
      utcInput("2026-02-14T00:00"),
    );
  });
  it("avoids undefined and reversed intervals", () => {
    expect(previousPeriod({ kind: "trace" }, "all")).toBeNull();
    expect(
      previousPeriod({ kind: "trace", start: since("7d") }, "custom"),
    ).toBeNull();
    expect(
      previousPeriod(
        {
          kind: "trace",
          start: since("24h", minute),
          end: since("7d", minute),
        },
        "custom",
      ),
    ).toBeNull();
  });
});
