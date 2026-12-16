"use client";

import { useEffect, useMemo, useRef, useState, type PointerEvent } from "react";
import { formatNumber } from "@/lib/utils/format";
import { type ChartScale, tickIndices, valueScale } from "./scales";

export interface Series {
  name: string;
  color: string;
}

export interface ChartPoint {
  index: number;
  values: (number | null)[];
  detail?: string;
}

interface SeriesChartProps {
  title: string;
  scale: ChartScale;
  data: ChartPoint[];
  series: Series[];
  variant: "columns" | "line";
  format?: (value: number) => string;
  tickFormat?: (value: number) => string;
  integer?: boolean;
  domain?: [number, number];
  height?: number;
}

const compact = new Intl.NumberFormat("en-US", {
  notation: "compact",
  maximumFractionDigits: 2,
});
const tickNumber = (n: number) =>
  Math.abs(n) < 1 && n !== 0 ? String(+n.toPrecision(3)) : compact.format(n);

export function Legend({ series }: { series: Series[] }) {
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-caption text-text-dim">
      {series.map((s) => (
        <span key={s.name} className="inline-flex items-center gap-1.5">
          <span
            className={`size-2 shrink-0 rounded-control bg-current ${s.color}`}
          />
          <span className="wrap-anywhere">{s.name}</span>
        </span>
      ))}
    </div>
  );
}

// Build the static chart once per data or size change. Hovering only needs
// a lookup, a highlight and a tooltip for the interval under the cursor.
function buildPlot(
  {
    scale,
    data,
    series,
    variant,
    tickFormat = tickNumber,
    integer = false,
    domain = [0, 0],
  }: SeriesChartProps,
  width: number,
  height: number,
) {
  const columns = variant === "columns";
  let [low, high] = domain;
  const points = new Map<number, ChartPoint>();
  for (const point of data) {
    points.set(point.index, point);
    let sum = 0;
    for (const value of point.values) {
      if (value == null) continue;
      sum += value;
      low = Math.min(low, value);
      high = Math.max(high, columns ? sum : value);
    }
  }

  const axis = valueScale(low, high, integer);
  const left =
    Math.max(...axis.ticks.map((v) => tickFormat(v).length)) * 7 + 12;
  const bottom = height - 26;
  const plot = Math.max(width - left - 10, 1);
  const slot = plot / scale.size;
  const x = (index: number) => left + (index + 0.5) * slot;
  const y = (n: number) =>
    bottom - ((n - axis.min) / (axis.max - axis.min)) * (bottom - 10);
  const barWidth = scale.boundaries ? slot * 0.92 : Math.min(slot * 0.74, 48);

  const axes = (
    <>
      {axis.ticks.map((v) => (
        <g key={v}>
          <text
            x={left - 10}
            y={y(v)}
            textAnchor="end"
            dy=".35em"
            fill="currentColor"
          >
            {tickFormat(v)}
          </text>
          <line
            x1={left}
            x2={left + plot}
            y1={y(v)}
            y2={y(v)}
            strokeDasharray={v === 0 ? undefined : "3 4"}
            className={v === 0 ? "stroke-border-hi" : "stroke-border"}
          />
        </g>
      ))}
      {tickIndices(scale, plot).map((pos) => {
        const label = scale.tick(pos);
        const half = label.length * 3.5;
        const center = x(pos) - (scale.boundaries ? slot / 2 : 0);
        return (
          <text
            key={pos}
            x={Math.max(half, Math.min(width - half, center))}
            y={height - 5}
            fill="currentColor"
            textAnchor="middle"
          >
            {label}
          </text>
        );
      })}
    </>
  );
  function column(p: ChartPoint) {
    let total = 0;
    return p.values.map((value, i) => {
      if (!value) return null;
      const base = y(total);
      total += value;
      return (
        <rect
          key={p.index + "-" + i}
          x={x(p.index) - barWidth / 2}
          width={barWidth}
          y={y(total)}
          height={base - y(total)}
          rx={Math.min(2, barWidth / 5)}
          className={series[i].color}
          fill="currentColor"
        />
      );
    });
  }

  function bars() {
    if (slot >= 3) return data.map(column);
    // Batch thin bars by color. Each segment keeps its exact interval
    // and stack boundaries, even if multiple bars share a pixel.
    const paths = series.map(() => "");
    for (const p of data) {
      let total = 0;
      for (const [i, value] of p.values.entries()) {
        if (!value) continue;
        paths[i] += "M" + x(p.index) + " " + y(total) + "V" + y(total + value);
        total += value;
      }
    }
    return paths.map((path, i) => (
      <path
        key={series[i].name}
        className={series[i].color}
        d={path}
        stroke="currentColor"
        strokeWidth={barWidth}
        fill="none"
      />
    ));
  }
  const marks = columns
    ? bars()
    : series.map((s, i) => {
        let path = "";
        const dots = data.map((p) => {
          const value = p.values[i];
          if (value == null) return null;
          const previous = points.get(p.index - 1)?.values[i];
          path += (previous == null ? "M" : "L") + x(p.index) + " " + y(value);
          if (
            slot < 12 &&
            (previous != null || points.get(p.index + 1)?.values[i] != null)
          )
            return null;
          return (
            <circle
              key={p.index}
              cx={x(p.index)}
              cy={y(value)}
              r={3.2}
              className="stroke-surface"
              strokeWidth={1.2}
              fill="currentColor"
            />
          );
        });
        return (
          <g key={s.name} className={s.color}>
            <path
              d={path}
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinejoin="round"
            />
            {dots}
          </g>
        );
      });
  return {
    points,
    left,
    plot,
    slot,
    bottom,
    x,
    y,
    axes,
    marks: <g>{marks}</g>,
    column,
  };
}

// One slot per interval or category. Columns stack additive series, while
// independent lines break at missing observations and nullable measurements.
export function SeriesChart(props: SeriesChartProps) {
  const {
    title,
    data,
    scale,
    series,
    variant,
    format = formatNumber,
    height: preferredHeight = 190,
  } = props;
  const container = useRef<HTMLDivElement>(null);
  const [{ width, height }, setSize] = useState({
    width: 500,
    height: preferredHeight,
  });
  const [cursor, setCursor] = useState<number | null>(null);
  useEffect(() => {
    const node = container.current!;
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      setSize({ width, height });
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  const columns = variant === "columns";
  const { points, left, plot, slot, bottom, x, y, axes, marks, column } =
    useMemo(() => buildPlot(props, width, height), [props, width, height]);
  const active = cursor == null ? null : Math.min(scale.size - 1, cursor);
  const index = active ?? data.at(-1)?.index ?? 0;
  const point = points.get(index);
  const readings = series.map((s, i) => {
    const value = point?.values[i];
    return { ...s, value: value == null ? "—" : format(value) };
  });
  function inspect(e: PointerEvent<HTMLDivElement>) {
    const offset =
      e.clientX - e.currentTarget.getBoundingClientRect().left - left;
    setCursor(offset < 0 || offset > plot ? null : Math.floor(offset / slot));
  }

  return (
    <div
      ref={container}
      tabIndex={0}
      role="slider"
      aria-label={title}
      aria-valuemin={0}
      aria-valuemax={scale.size - 1}
      aria-valuenow={index}
      aria-valuetext={[
        scale.label(index),
        ...(point
          ? readings.map((r) => r.name + " " + r.value)
          : ["No observations"]),
        point?.detail,
      ]
        .filter(Boolean)
        .join(", ")}
      style={{ height: preferredHeight }}
      className="relative min-h-28 min-w-0 flex-auto cursor-crosshair outline-none focus-visible:ring-1 focus-visible:ring-border-hi"
      onPointerDown={inspect}
      onPointerMove={inspect}
      onPointerLeave={(e) => {
        if (e.pointerType !== "touch") setCursor(null);
      }}
      onFocus={(e) => {
        if (e.currentTarget.matches(":focus-visible")) setCursor(index);
      }}
      onBlur={() => setCursor(null)}
      onKeyDown={(e) => {
        const next: Record<string, number> = {
          ArrowLeft: index - 1,
          ArrowDown: index - 1,
          ArrowRight: index + 1,
          ArrowUp: index + 1,
          Home: 0,
          End: scale.size - 1,
        };
        if (e.key === "Escape") setCursor(null);
        if (e.key in next) {
          e.preventDefault();
          setCursor(Math.max(0, Math.min(scale.size - 1, next[e.key])));
        }
      }}
    >
      <svg
        aria-hidden="true"
        width="100%"
        height="100%"
        className="block overflow-visible text-caption text-text-muted"
      >
        {axes}
        {active != null && (
          <line
            x1={x(active)}
            x2={x(active)}
            y1={8}
            y2={bottom}
            className="stroke-text-muted"
            strokeDasharray="3 3"
          />
        )}
        <g opacity={columns && active != null ? 0.75 : 1}>{marks}</g>
        {active != null &&
          point &&
          (columns
            ? column(point)
            : point.values.map((value, i) =>
                value == null ? null : (
                  <circle
                    key={series[i].name}
                    cx={x(active)}
                    cy={y(value)}
                    r={4.5}
                    className={`stroke-surface ${series[i].color}`}
                    strokeWidth={1.2}
                    fill="currentColor"
                  />
                ),
              ))}
      </svg>
      {active != null && (
        <div
          aria-hidden="true"
          className="pointer-events-none absolute top-0 z-10 w-max max-w-full space-y-1.5 border border-border-hi bg-surface-hi px-3 py-2 text-caption shadow-md"
          style={
            width < 380
              ? { left: 0, top: "auto", bottom: "100%" }
              : x(active) > width / 2
                ? { right: width - x(active) + 10, maxWidth: x(active) - 10 }
                : { left: x(active) + 10, maxWidth: width - x(active) - 10 }
          }
        >
          <div className="text-text-dim">{scale.label(active)}</div>
          {point ? (
            readings.map((r) => (
              <div key={r.name} className="flex items-center gap-2 text-text">
                <span className={`size-2 shrink-0 bg-current ${r.color}`} />
                <span className="wrap-anywhere">{r.name}</span>
                <span className="ml-auto shrink-0 pl-2 text-primary">
                  {r.value}
                </span>
              </div>
            ))
          ) : (
            <div className="text-text-muted">No observations</div>
          )}
          {point?.detail && (
            <div className="wrap-anywhere text-text-dim">{point.detail}</div>
          )}
        </div>
      )}
    </div>
  );
}
