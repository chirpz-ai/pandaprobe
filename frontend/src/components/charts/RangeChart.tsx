import { useLayoutEffect, useRef } from "react";
import { cn } from "@/lib/utils/cn";

interface Range {
  name: string;
  min: number | null;
  max: number | null;
  average: number | null;
}

interface RangeChartProps {
  rows: Range[];
  domain: [number, number];
  selected: string;
  controls?: string;
  onSelect: (name: string) => void;
  format: (value: number | null) => string;
}

const grid =
  "grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)_3.5rem] items-center gap-4 px-4";

export function RangeChart({
  rows,
  domain,
  selected,
  controls,
  onSelect,
  format,
}: RangeChartProps) {
  const [low, high] = domain;
  const position = (n: number) => ((n - low) / (high - low)) * 100 + "%";
  const ticks = [0, 0.25, 0.5, 0.75, 1];
  const viewport = useRef<HTMLDivElement>(null);
  const header = useRef<HTMLDivElement>(null);
  const activeRow = useRef<HTMLButtonElement>(null);
  const selectedIndex = rows.findIndex((row) => row.name === selected);

  // Clearing a filter can move the selected row. Scroll only the list.
  useLayoutEffect(() => {
    const list = viewport.current;
    const row = activeRow.current;
    if (!list || !row || !header.current) return;
    const top = row.offsetTop - header.current.offsetHeight;
    const bottom = row.offsetTop + row.offsetHeight;
    if (top < list.scrollTop) list.scrollTop = top;
    else if (bottom > list.scrollTop + list.clientHeight)
      list.scrollTop = bottom - list.clientHeight;
  }, [selected, selectedIndex]);

  return (
    <div
      ref={viewport}
      className="@container relative max-h-70 overflow-y-auto xl:max-h-none"
    >
      <div
        ref={header}
        className={cn(
          grid,
          "sticky top-0 z-10 bg-surface pb-2 text-caption text-text-muted",
        )}
        aria-hidden="true"
      >
        <span>Select a metric</span>
        <div className="relative h-4">
          {ticks.map((t) => (
            <span
              key={t}
              style={{ left: t * 100 + "%" }}
              className={cn(
                "absolute -translate-x-1/2",
                (t === 0.25 || t === 0.75) && "hidden @md:inline",
              )}
            >
              {+(low + (high - low) * t).toFixed(2)}
            </span>
          ))}
        </div>
        <span className="text-right">Avg</span>
      </div>
      <div>
        {rows.map(({ name, min, max, average }) => (
          <button
            type="button"
            key={name}
            ref={selected === name ? activeRow : undefined}
            onClick={() => onSelect(name)}
            aria-controls={controls}
            aria-pressed={selected === name}
            title={`View details for ${name}`}
            className={cn(
              grid,
              "relative w-full scroll-mt-6 py-1.5 text-left text-xs text-text-dim hover:bg-surface-hi hover:text-primary focus-visible:outline-offset-[-2px]",
              selected === name &&
                "bg-brand-blue/10 text-primary before:absolute before:inset-y-0 before:w-0.5 before:bg-brand-blue hover:bg-brand-blue/15",
            )}
          >
            <span className="truncate">{name}</span>
            <span className="sr-only">
              Min {format(min)}, Max {format(max)}, Average
            </span>
            <span aria-hidden="true" className="relative h-4">
              {ticks.map((t) => (
                <span
                  key={t}
                  style={{ left: t * 100 + "%" }}
                  className={cn(
                    "absolute -inset-y-1.5 w-px bg-divider",
                    (t === 0.25 || t === 0.75) && "hidden @md:inline",
                  )}
                />
              ))}
              {min != null && max != null && (
                <span
                  className="absolute top-1/2 h-1 -translate-y-1/2 bg-brand-blue"
                  style={{
                    left: position(min),
                    width: ((max - min) / (high - low)) * 100 + "%",
                  }}
                />
              )}
              {average != null && (
                <span
                  className="absolute top-1/2 size-2 -translate-1/2 rounded-[50%] bg-brand-yellow ring-2 ring-surface"
                  style={{ left: position(average) }}
                />
              )}
            </span>
            <span className="text-right text-text">{format(average)}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
