"use client";

import { useState } from "react";
import { cn } from "@/lib/utils/cn";
import { formatNumber } from "@/lib/utils/format";

const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const hour = 3_600_000;
const hourText = (h: number) => String(h).padStart(2, "0") + ":00";
const colors = [
  "bg-divider",
  "bg-brand-blue/25",
  "bg-brand-blue/45",
  "bg-brand-blue/65",
  "bg-brand-blue/80",
  "bg-brand-blue",
];

type Observation =
  | { bucket: string; count: number }
  | { hour_of_week: number; count: number };

function position(timestamp: number) {
  const utc = new Date(timestamp);
  return ((utc.getUTCDay() + 6) % 7) * 24 + utc.getUTCHours();
}

// The API omits empty hours. A slot outside the requested window is different
// from a covered slot that had zero activity, especially on the 24h preset.
export function weekCells(from: string, to: string, rows: Observation[]) {
  const cells = Array<number | null>(168).fill(null);
  const start = Math.floor(Date.parse(from) / hour) * hour;
  const end = Date.parse(to);
  for (let i = 0; i < 168 && start + i * hour < end; i++) {
    cells[position(start + i * hour)] = 0;
  }
  for (const row of rows) {
    if ("hour_of_week" in row) {
      cells[row.hour_of_week] = row.count;
      continue;
    }
    const t = Date.parse(row.bucket);
    if (!(t >= start && t < end)) continue;
    const slot = position(t);
    cells[slot] = (cells[slot] ?? 0) + row.count;
  }
  return cells;
}

export function WeekHeatmap({
  cells,
  unit,
}: {
  cells: (number | null)[];
  unit: string;
}) {
  const [active, setActive] = useState<number | null>(null);
  const max = Math.max(...cells.map((c) => c ?? 0));
  const peak = cells.indexOf(max);
  const index = active ?? Math.max(peak, 0);
  const label = (i: number) => {
    const count = cells[i];
    const text =
      count == null
        ? "Outside range"
        : formatNumber(count) + " " + unit + (count === 1 ? "" : "s");
    return (
      days[Math.floor(i / 24)] + " · " + hourText(i % 24) + " UTC · " + text
    );
  };
  return (
    <div className="flex min-w-0 flex-1 flex-col justify-between gap-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-caption text-text-dim">
        <span>
          {active == null ? "Peak · " : ""}
          {label(index)}
        </span>
        <span
          className="inline-flex items-center gap-1 text-text-muted"
          aria-hidden="true"
        >
          Less
          {colors.map((c) => (
            <span key={c} className={cn("size-2.5 rounded-control", c)} />
          ))}
          More
        </span>
      </div>
      <div className="overflow-x-auto py-0.5">
        <div
          role="slider"
          tabIndex={0}
          aria-label="Activity by weekday and hour UTC"
          aria-valuemin={0}
          aria-valuemax={167}
          aria-valuenow={index}
          aria-valuetext={label(index)}
          className="grid min-w-[22rem] grid-cols-[2rem_repeat(24,minmax(0,1fr))] gap-0.5 outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-border-hi"
          onBlur={() => setActive(null)}
          onPointerLeave={(e) => {
            if (e.pointerType !== "touch") setActive(null);
          }}
          onKeyDown={(e) => {
            const move: Record<string, number> = {
              ArrowLeft: index - 1,
              ArrowRight: index + 1,
              ArrowUp: index - 24,
              ArrowDown: index + 24,
              Home: 0,
              End: 167,
            };
            if (e.key === "Escape") setActive(null);
            if (Object.hasOwn(move, e.key)) {
              e.preventDefault();
              setActive(Math.min(167, Math.max(0, move[e.key])));
            }
          }}
        >
          {days.map((day, d) => (
            <div className="contents" key={day} aria-hidden="true">
              <span className="self-center text-caption text-text-muted">
                {day}
              </span>
              {cells.slice(d * 24, d * 24 + 24).map((v, h) => {
                const i = d * 24 + h;
                const level = v ? Math.ceil(5 * Math.sqrt(v / max)) : 0;
                return (
                  <span
                    key={h}
                    title={label(i)}
                    onPointerEnter={() => setActive(i)}
                    onPointerDown={() => setActive(i)}
                    className={cn(
                      "h-4 cursor-crosshair rounded-control",
                      v == null ? "border border-divider" : colors[level],
                      (active === i || (active == null && peak === i)) &&
                        "ring-1 ring-inset ring-text",
                    )}
                  />
                );
              })}
            </div>
          ))}
          <div
            aria-hidden="true"
            className="col-start-2 col-end-[-1] mt-1 grid grid-cols-6 text-caption text-text-muted"
          >
            {[0, 4, 8, 12, 16, 20].map((h) => (
              <span key={h}>{hourText(h)}</span>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
