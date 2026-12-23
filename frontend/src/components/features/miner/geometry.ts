/** Pure orthographic transforms shared by overlay labels, picking, lasso and tile requests. */
import type { Bounds, Metric, Point, Quality } from "@/lib/api/miner";
import { metricBits } from "../../../lib/constants/minerMetrics";

export const WORLD = 65536;
export const HOME = { x: WORLD / 2, y: WORLD / 2, zoom: 0 };
export type Camera = typeof HOME;
export type Size = { width: number; height: number };
export const clamp = (n: number, min: number, max: number) =>
  Math.max(min, Math.min(n, max));
export const quantize = (p: Point): Point => [
  clamp(Math.round(p[0]), 0, WORLD - 1),
  clamp(Math.round(p[1]), 0, WORLD - 1),
];
export function project(camera: Camera, { width, height }: Size) {
  const w = Math.max(1, width - 34),
    h = Math.max(1, height - 56);
  const xScale = (Math.min(w, h * 2.1) * 2 ** camera.zoom) / WORLD;
  const yScale = (Math.min(h, w * 1.1) * 2 ** camera.zoom) / WORLD;
  const pixel = ([x, y]: Point): Point => [
    width / 2 + (x - camera.x) * xScale,
    height / 2 + (y - camera.y) * yScale,
  ];
  const world = ([x, y]: Point): Point => [
    camera.x + (x - width / 2) / xScale,
    camera.y + (y - height / 2) / yScale,
  ];
  const low = world([0, 0]),
    high = world([width, height]);
  const bounds: Bounds = [
    clamp(Math.floor(low[0]), 0, WORLD - 1),
    clamp(Math.floor(low[1]), 0, WORLD - 1),
    clamp(Math.ceil(high[0]), 1, WORLD),
    clamp(Math.ceil(high[1]), 1, WORLD),
  ];
  return {
    pixel,
    world,
    xScale,
    yScale,
    bounds,
    viewState: {
      target: [camera.x, camera.y] as Point,
      zoomX: Math.log2(xScale),
      zoomY: Math.log2(yScale),
    },
  };
}
export function zoomAt(camera: Camera, anchor: Point, delta: number): Camera {
  const zoom = clamp(camera.zoom + delta, -0.4, 10);
  const ratio = 2 ** (camera.zoom - zoom);
  return {
    x: clamp(anchor[0] + (camera.x - anchor[0]) * ratio, 0, WORLD),
    y: clamp(anchor[1] + (camera.y - anchor[1]) * ratio, 0, WORLD),
    zoom,
  };
}
/** One pass over a lasso or every loaded member. Keep fit stable across aspect ratios. */
export function footprint(points: Iterable<Point>) {
  let left = Infinity,
    top = Infinity,
    right = -Infinity,
    bottom = -Infinity,
    count = 0;
  for (const [x, y] of points) {
    left = Math.min(left, x);
    top = Math.min(top, y);
    right = Math.max(right, x);
    bottom = Math.max(bottom, y);
    count++;
  }
  if (!count) return { camera: HOME, spacing: Infinity };
  const w = right - left,
    h = bottom - top;
  return {
    camera: {
      x: (left + right) / 2,
      y: (top + bottom) / 2,
      zoom: clamp(Math.log2((0.8 * WORLD) / Math.max(w, h, 1)), 0, 10),
    },
    spacing: count < 80 ? Infinity : Math.sqrt((w * h) / count),
  };
}
export function fitArea(points: Point[]): Camera {
  return footprint(points).camera;
}

/** Bound the dot radius by the projected area per member. Never subsample a dense issue. */
export function groupScale(
  ideal: number,
  spacing: number,
  xScale: number,
  yScale: number,
) {
  return clamp(0.18 * spacing * Math.sqrt(xScale * yScale), 0.245, ideal);
}
export function tilesFor(
  total: number,
  zoom: number,
  [x0, y0, x1, y1]: Bounds,
): string[] {
  if (total <= 50000 || zoom < 0.75) return ["0/0/0"];
  const z = clamp(Math.round(zoom), 1, 10);
  const size = WORLD >> z;
  const keys = [];
  for (let x = Math.floor(x0 / size); x <= Math.floor((x1 - 1) / size); x++) {
    for (let y = Math.floor(y0 / size); y <= Math.floor((y1 - 1) / size); y++)
      keys.push([z, x, y].join("/"));
  }
  return keys;
}
export type TileHeader = {
  format: number;
  layout: number;
  snapshot: string;
  aggregate: boolean;
  total: number;
  bounds: Bounds;
  groups: string[];
  secondary?: Record<string, number[]>;
  secondary_truncated?: boolean;
  status: Quality[];
  metrics: Partial<Record<Metric, number>>;
  records: number;
};
type Bin = { counts: Partial<Record<Quality, number>>; total: number };
export type Tile = {
  bins?: Bin[];
  key: string;
  header: TileHeader;
  positions: Float32Array;
  values: Float64Array;
  flags: Uint32Array;
  groups: Uint16Array;
  families: Metric[];
};
export type Hit = {
  bin?: Bin;
  x: number;
  y: number;
  value: number;
  aggregate: boolean;
  quality: Quality;
  metric?: Metric;
  mask: number;
  issue?: string;
  severe: boolean;
};
// Normalize both wire formats to a 32-bit word when decoding. Rendering
// and picking use identical family and severity bits at every zoom level.
export const SEVERE = 1 << 29;
export const primaryIndex = (word: number) => (word >>> 24) & 31;
export const failureMask = (word: number) => (word >>> 4) & 0xfffff;
export const paintKey = (word: number) => (word & 15) | ((word >>> 24) << 4);

export function decodeTile(
  data: ArrayBuffer,
  snapshot: string,
  key: string,
): Tile {
  const bad = new Error("Invalid or stale Miner tile. Refresh the map.");
  if (data.byteLength < 4) throw bad;
  const buf = new DataView(data);
  const offset = buf.getUint32(0, true) + 4;
  if (offset > data.byteLength || offset > 4_000_000) throw bad;
  const header = JSON.parse(
    new TextDecoder().decode(new Uint8Array(data, 4, offset - 4)),
  ) as TileHeader;
  const count = header.records;
  const wide = header.format === 2;
  const stride = wide ? 18 : 16;
  const [z, x, y] = key.split("/").map(Number);
  const size = WORLD >> z;
  const bounds = [x * size, y * size, (x + 1) * size, (y + 1) * size];
  const states = new Set([
    "waiting",
    "passed",
    "flagged",
    "uncertain",
    "unavailable",
    "stale",
  ]);
  if (
    (!wide && header.format !== 1) ||
    header.layout !== 1 ||
    snapshot !== header.snapshot ||
    !Number.isSafeInteger(count) ||
    count < 0 ||
    count > (header.aggregate ? 500000 : 50000) ||
    count * stride + offset !== data.byteLength ||
    !Array.isArray(header.status) ||
    !Array.isArray(header.groups) ||
    typeof header.aggregate !== "boolean" ||
    !Number.isSafeInteger(header.total) ||
    !header.status.every((s) => states.has(s)) ||
    !Array.isArray(header.bounds) ||
    header.bounds.length !== 4 ||
    !bounds.every((n, i) => n === header.bounds[i]) ||
    !header.metrics ||
    typeof header.metrics !== "object" ||
    Array.isArray(header.metrics)
  )
    throw bad;
  if (header.secondary !== undefined) {
    if (
      !header.secondary ||
      typeof header.secondary !== "object" ||
      Array.isArray(header.secondary)
    )
      throw bad;
    let links = 0;
    for (const [key, indices] of Object.entries(header.secondary)) {
      if (
        !/^[a-f0-9-]{36}$/i.test(key) ||
        !Array.isArray(indices) ||
        header.aggregate ||
        indices.some(
          (idx, i) =>
            !Number.isSafeInteger(idx) ||
            idx < 0 ||
            idx >= count ||
            (i > 0 && idx <= indices[i - 1]),
        )
      )
        throw bad;
      links += indices.length;
      if (links > 32768) throw bad;
    }
  }
  const positions = new Float32Array(count * 2),
    values = new Float64Array(count),
    flags = new Uint32Array(count),
    groups = new Uint16Array(count);
  const families: Metric[] = [];
  let supported = 0;
  for (const [metric, bit] of Object.entries(header.metrics)) {
    if (
      !Object.hasOwn(metricBits, metric) ||
      metricBits[metric as Metric] !== bit ||
      (!wide && bit > 32) ||
      bit >= 1 << 20 ||
      supported & bit
    )
      throw bad;
    families[1 + Math.log2(bit)] = metric as Metric;
    supported |= bit;
  }
  let total = 0;
  for (let i = 0; i < count; i++) {
    const p = offset + stride * i;
    positions[i * 2] = buf.getUint16(p, true);
    positions[i * 2 + 1] = buf.getUint16(p + 2, true);
    // Read a uint64 without allocating a bigint per instance. Reject unsafe JS handles.
    const value =
      buf.getUint32(p + 4, true) + 4294967296 * buf.getUint32(p + 8, true);
    const raw = wide
      ? buf.getUint32(p + 12, true)
      : buf.getUint16(p + 12, true);
    if (wide ? raw >>> 30 : raw >>> 14) throw bad;
    const word = wide
      ? raw
      : (raw & 0x3ff) | (((raw >>> 10) & 7) << 24) | (raw & 8192 ? SEVERE : 0);
    const group = buf.getUint16(p + stride - 2, true);
    const primary = primaryIndex(word);
    if (
      !value ||
      !Number.isSafeInteger(value) ||
      !header.status[word & 15] ||
      group > header.groups.length ||
      (failureMask(word) & ~supported) !== 0 ||
      (primary && !families[primary]) ||
      positions[i * 2] < bounds[0] ||
      positions[i * 2] >= bounds[2] ||
      positions[i * 2 + 1] < bounds[1] ||
      positions[i * 2 + 1] >= bounds[3]
    )
      throw bad;
    values[i] = value;
    flags[i] = word;
    groups[i] = group;
    total += header.aggregate ? value : 1;
  }
  if (total !== header.total) throw bad;
  return { key, header, positions, values, flags, groups, families };
}
export function hit(tile: Tile, i: number): Hit {
  const word = tile.flags[i];
  return {
    bin: tile.bins?.[i],
    x: tile.positions[i * 2],
    y: tile.positions[i * 2 + 1],
    value: tile.values[i],
    aggregate: tile.header.aggregate,
    quality: tile.header.status[word & 15],
    metric: tile.families[primaryIndex(word)],
    mask: failureMask(word),
    issue: tile.header.groups[tile.groups[i] - 1],
    severe: !!(word & SEVERE),
  };
}
export function issuePoints(tiles: Tile[], issue: string): Point[] {
  const points: Point[] = [];
  for (const tile of tiles) {
    if (tile.header.aggregate) continue;
    const group = tile.header.groups.indexOf(issue) + 1;
    function include(i: number) {
      points.push([tile.positions[i * 2], tile.positions[i * 2 + 1]]);
    }
    if (group)
      for (let i = 0; i < tile.groups.length; i++)
        if (tile.groups[i] === group) include(i);
    const extra = tile.header.secondary?.[issue];
    if (Array.isArray(extra))
      for (const i of extra) if (!group || tile.groups[i] !== group) include(i);
  }
  return points;
}

export function indexPoints(tiles: Tile[]) {
  const points = new Map<number, Point>();
  for (const tile of tiles) {
    if (tile.header.aggregate) continue;
    for (let i = 0; i < tile.header.records; i++)
      points.set(tile.values[i], [
        tile.positions[i * 2],
        tile.positions[i * 2 + 1],
      ]);
  }
  return points;
}
export function inside([x, y]: Point, polygon: Point[]) {
  let yes = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const [a, b] = polygon[i],
      [c, d] = polygon[j];
    if (b > y !== d > y && x < ((c - a) * (y - b)) / (d - b) + a) yes = !yes;
  }
  return yes;
}

// Aggregate records share a location across status, mask and primary family.
// Keep all counts for picking. Show severe incidents above dense passing regions.
export function densityLayer(tile: Tile): Tile {
  if (!tile.header.aggregate) return tile;
  const byCell = new Map<number, number>();
  const bins: Bin[] = [],
    choice: number[] = [],
    priority: number[] = [];
  for (let i = 0; i < tile.flags.length; i++) {
    const cell = tile.positions[2 * i] + WORLD * tile.positions[2 * i + 1];
    let k = byCell.get(cell);
    if (k === undefined) {
      k = bins.length;
      byCell.set(cell, k);
      bins.push({ total: 0, counts: {} });
    }
    const bin = bins[k],
      status = tile.header.status[tile.flags[i] & 15],
      n = tile.values[i];
    bin.counts[status] = (bin.counts[status] ?? 0) + n;
    bin.total += n;
    const rank =
      tile.flags[i] & SEVERE
        ? 4
        : status === "flagged"
          ? 3
          : status === "uncertain"
            ? 2
            : status === "passed"
              ? 0
              : 1;
    const old = choice[k];
    if (
      old === undefined ||
      priority[k] < rank ||
      (priority[k] === rank &&
        (n > tile.values[old] ||
          (n === tile.values[old] && tile.flags[i] < tile.flags[old])))
    ) {
      choice[k] = i;
      priority[k] = rank;
    }
  }
  const length = bins.length;
  const positions = new Float32Array(length * 2),
    values = new Float64Array(length),
    flags = new Uint32Array(length);
  for (let j = 0; j < length; j++) {
    const i = choice[j];
    positions[2 * j] = tile.positions[2 * i];
    positions[2 * j + 1] = tile.positions[2 * i + 1];
    values[j] = bins[j].counts[tile.header.status[tile.flags[i] & 15]]!;
    flags[j] = tile.flags[i];
  }
  return {
    ...tile,
    header: { ...tile.header, records: length },
    bins,
    positions,
    values,
    flags,
    groups: new Uint16Array(length),
  };
}
