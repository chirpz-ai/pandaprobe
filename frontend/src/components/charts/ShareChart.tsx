"use client";

import { useState } from "react";
import { formatNumber, formatPercent } from "@/lib/utils/format";

const colors = [
  "text-brand-green",
  "text-brand-blue",
  "text-brand-yellow",
  "text-brand-red",
  "text-text-dim",
  "text-brand-green/65",
  "text-brand-blue/65",
  "text-brand-yellow/65",
  "text-brand-red/65",
  "text-accent",
];

interface ShareChartProps {
  label: string;
  items: { name: string; value: number }[];
  format?: (n: number) => string;
}

export function ShareChart({
  label,
  items,
  format = formatNumber,
}: ShareChartProps) {
  const [hovered, setHovered] = useState<number | null>(null);
  // Assign colors before ranking so switching measures preserves each color.
  const segments = items
    .map((item, i) => ({ ...item, color: colors[i % colors.length] }))
    .sort((a, b) => b.value - a.value);
  const total = items.reduce((sum, item) => sum + item.value, 0);
  const selected = hovered == null ? undefined : segments[hovered];
  let offset = 0;
  return (
    <div className="@container flex flex-1 flex-col justify-center">
      <div className="flex flex-col items-center gap-5 @xs:flex-row">
        <div className="relative size-36 shrink-0 @lg:size-40">
          <svg
            viewBox="0 0 100 100"
            className="-rotate-90"
            aria-hidden="true"
            fill="none"
            strokeWidth="9"
          >
            <circle cx="50" cy="50" r="44" className="stroke-divider" />
            {total > 0 &&
              segments.map(({ name, value, color }, i) => {
                const percent = (value / total) * 100;
                const start = offset;
                offset += percent;
                return (
                  <circle
                    key={name}
                    cx="50"
                    cy="50"
                    r="44"
                    pathLength={100}
                    stroke="currentColor"
                    className={color}
                    strokeDasharray={`${percent} ${100 - percent}`}
                    strokeDashoffset={-start}
                    opacity={selected && i !== hovered ? 0.25 : 1}
                    onPointerEnter={() => setHovered(i)}
                    onPointerLeave={() => setHovered(null)}
                  />
                );
              })}
          </svg>
          <div className="pointer-events-none absolute inset-4 flex flex-col items-center justify-center text-center">
            <div className="max-w-full truncate text-lg text-primary">
              {selected && total
                ? formatPercent(selected.value / total)
                : format(total)}
            </div>
            <div className="mt-0.5 w-full truncate text-caption text-text-muted">
              {selected?.name ?? label}
            </div>
          </div>
        </div>
        <ul
          aria-label={label}
          className="max-h-40 w-full min-w-0 space-y-1 overflow-y-auto"
        >
          {segments.map(({ name, value, color }, i) => (
            <li
              key={name}
              tabIndex={0}
              title={name}
              onPointerEnter={() => setHovered(i)}
              onPointerLeave={() => setHovered(null)}
              onFocus={() => setHovered(i)}
              onBlur={() => setHovered(null)}
              className={`flex items-center gap-2 p-1 text-xs focus-visible:outline-offset-[-1px] ${hovered === i ? "bg-surface-hi text-primary" : "text-text-dim"}`}
            >
              <span className={`size-2 shrink-0 bg-current ${color}`} />
              <span className="truncate">{name}</span>
              <span className="ml-auto text-text">{format(value)}</span>
              {total > 0 && (
                <span className="sr-only">{formatPercent(value / total)}</span>
              )}
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}
