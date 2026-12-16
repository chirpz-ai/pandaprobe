export type Interval = "hour" | "day" | "week";

export interface ChartScale {
  size: number;
  tick: (index: number) => string;
  label: (index: number) => string;
  tickWidth?: number;
  boundaries?: boolean;
}

// The API uses date_trunc in UTC, groups weeks from Monday and omits
// unobserved intervals. Keep those slots on the axis without creating rows.
export function timeScale(from: string, to: string, interval: Interval) {
  const hour = 3_600_000;
  const step = { hour, day: 24 * hour, week: 168 * hour }[interval];
  const origin = interval === "week" ? Date.UTC(1970, 0, 5) : 0;
  const start = origin + Math.floor((Date.parse(from) - origin) / step) * step;
  const size = Math.ceil((Date.parse(to) - start) / step);
  const hourly = interval === "hour";
  const short = new Intl.DateTimeFormat("en-US", {
    timeZone: "UTC",
    ...(!hourly || size > 24 ? { month: "short", day: "numeric" } : {}),
    ...(hourly ? { hour: "2-digit", minute: "2-digit", hourCycle: "h23" } : {}),
    ...(size * step > 365 * 24 * hour ? { year: "2-digit" } : {}),
  });
  const full = new Intl.DateTimeFormat("en-US", {
    timeZone: "UTC",
    month: "short",
    day: "numeric",
    year: "numeric",
    ...(hourly ? { hour: "2-digit", minute: "2-digit", hourCycle: "h23" } : {}),
  });
  return {
    size,
    index: (bucket: string) => Math.floor((Date.parse(bucket) - start) / step),
    tickWidth:
      hourly && size > 24 ? 116 : size * step > 365 * 24 * hour ? 94 : 68,
    tick: (index: number) => short.format(start + index * step),
    label: (index: number) =>
      (interval === "week" ? "Week of " : "") +
      full.format(start + index * step) +
      " UTC",
  };
}

export function tickIndices(scale: ChartScale, width: number) {
  const step = Math.ceil(((scale.tickWidth ?? 50) * scale.size) / width);
  const last = scale.boundaries ? scale.size : scale.size - 1;
  // Use a constant stride so rounding never places two labels too close.
  const stride = scale.boundaries
    ? ([1, 2, 5, 10].find((n) => n >= step && last % n === 0) ?? last)
    : step;
  return Array.from(
    { length: Math.floor(last / stride) + 1 },
    (_, i) => i * stride,
  );
}

export function valueScale(min: number, max: number, integer: boolean) {
  const raw = (max - min || 1) / 4;
  const power = 10 ** Math.floor(Math.log10(raw));
  const steps = integer && power <= 1 ? [1, 2, 3, 5, 10] : [1, 2, 2.5, 5, 10];
  const step = Math.max(
    integer ? 1 : 0,
    (steps.find((n) => n * power >= raw) ?? 10) * power,
  );
  const bottom = Math.floor(min / step);
  const top = Math.max(bottom + 1, Math.ceil(max / step));
  return {
    min: bottom * step,
    max: top * step,
    ticks: Array.from(
      { length: top - bottom + 1 },
      (_, i) => (bottom + i) * step,
    ),
  };
}
