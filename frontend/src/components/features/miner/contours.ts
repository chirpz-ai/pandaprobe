/** Bounded density contours over individual records or weighted server bins. */
import type { Metric, Point } from "@/lib/api/miner";
import { WORLD, primaryIndex, type Tile } from "./geometry";

const cols = 100,
  rows = 80,
  pad = 6,
  w = cols + pad * 2,
  h = rows + pad * 2;
const at = (x: number, y: number) => x + w * y;

// Two separable box passes give a smooth approximation without dependence on point count.
function blur(grid: Float32Array, r: number) {
  const tmp = new Float32Array(grid.length);
  for (let y = 0; y < h; y++) {
    let sum = 0;
    for (let x = -r; x < w; x++) {
      if (x + r < w) sum += grid[at(x + r, y)];
      if (x - r > 0) sum -= grid[at(x - r - 1, y)];
      if (x >= 0) tmp[at(x, y)] = sum;
    }
  }
  for (let x = 0; x < w; x++) {
    let sum = 0;
    for (let y = -r; y < h; y++) {
      if (y + r < h) sum += tmp[at(x, y + r)];
      if (y - r > 0) sum -= tmp[at(x, y - r - 1)];
      if (y >= 0) grid[at(x, y)] = sum / (2 * r + 1) ** 2;
    }
  }
}

// March unit grid cells and join crossings using shared edge IDs, never floating point equality.
function contour(grid: Float32Array, level: number) {
  const links = new Map<number, number[]>();
  const coords = new Map<number, Point>();
  function join(a: number, b: number) {
    links.set(a, [...(links.get(a) ?? []), b]);
    links.set(b, [...(links.get(b) ?? []), a]);
  }
  for (let y = 0; y < h - 1; y++)
    for (let x = 0; x < w - 1; x++) {
      const a = grid[at(x, y)],
        b = grid[at(x + 1, y)],
        c = grid[at(x + 1, y + 1)],
        d = grid[at(x, y + 1)];
      if (Math.min(a, b, c, d) >= level || Math.max(a, b, c, d) < level)
        continue;
      const edges: number[] = [];
      function cross(
        x: number,
        y: number,
        z: number,
        t: number,
        vertical: boolean,
      ) {
        if (z >= level === t >= level) return;
        const id = 2 * at(x, y) + Number(vertical);
        edges.push(id);
        if (!coords.has(id)) {
          const fraction = (level - z) / (t - z);
          coords.set(id, [
            Math.round(((x - pad + (vertical ? 0 : fraction)) * WORLD) / cols),
            Math.round(((y - pad + (vertical ? fraction : 0)) * WORLD) / rows),
          ]);
        }
      }
      cross(x, y, a, b, false);
      cross(x + 1, y, b, c, true);
      cross(x, y + 1, d, c, false);
      cross(x, y, a, d, true);
      if (edges.length === 4 && a >= level !== (a + b + c + d) / 4 >= level)
        edges.push(edges.shift()!);
      join(edges[0], edges[1]);
      if (edges.length === 4) join(edges[2], edges[3]);
    }
  let path = "";
  for (const start of links.keys()) {
    const ring: Point[] = [];
    let active: number | undefined = start;
    while (active !== undefined && links.has(active)) {
      ring.push(coords.get(active)!);
      const options: number[] = links.get(active)!;
      links.delete(active);
      active = options.find((x) => links.has(x));
    }
    if (ring.length < 3) continue;
    const mid = (i: number, j: number) =>
      Math.round((ring[i][0] + ring[j][0]) / 2) +
      " " +
      Math.round((ring[i][1] + ring[j][1]) / 2);
    path += "M" + mid(ring.length - 1, 0);
    for (let k = 0; k < ring.length; k++)
      path += "Q" + ring[k].join(" ") + " " + mid(k, (k + 1) % ring.length);
    path += "Z";
  }
  return path;
}

export function contours(tiles: Tile[]) {
  const grids = new Map<
    Metric,
    {
      grid: Float32Array;
      count: number;
      sumX: number;
      sumY: number;
      top: number;
      bottom: number;
    }
  >();
  for (const tile of tiles) {
    for (let i = 0; i < tile.flags.length; i++) {
      const f = tile.families[primaryIndex(tile.flags[i])];
      if (!f) continue;
      if (!grids.has(f))
        grids.set(f, {
          grid: new Float32Array(w * h),
          count: 0,
          sumX: 0,
          sumY: 0,
          top: WORLD,
          bottom: 0,
        });
      const entry = grids.get(f)!;
      const n = tile.header.aggregate ? tile.values[i] : 1,
        x = tile.positions[2 * i],
        y = tile.positions[2 * i + 1];
      entry.grid[
        at(
          pad + Math.round((x * cols) / WORLD),
          pad + Math.round((y * rows) / WORLD),
        )
      ] += n;
      entry.count += n;
      entry.sumX += x * n;
      entry.sumY += y * n;
      entry.top = Math.min(y, entry.top);
      entry.bottom = Math.max(y, entry.bottom);
    }
  }
  return Array.from(grids, ([metric, g]) => {
    // Compress density before smoothing to keep small neighboring groups visible.
    for (let i = 0; i < g.grid.length; i++) g.grid[i] = Math.log1p(g.grid[i]);
    blur(g.grid, 3);
    blur(g.grid, 2);
    const max = g.grid.reduce((a, v) => Math.max(a, v), 0);
    const paths =
      g.count < 4
        ? []
        : [0.025, 0.12, 0.37, 0.66]
            .map((n) => contour(g.grid, n * max))
            .filter(Boolean);
    return {
      metric,
      count: g.count,
      paths,
      x: g.sumX / g.count,
      y: g.sumY / g.count,
      top: g.top,
      bottom: g.bottom,
    };
  }).sort((a, b) => b.count - a.count);
}
