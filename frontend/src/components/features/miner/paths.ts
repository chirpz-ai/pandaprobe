import type { Edge, Point } from "@/lib/api/miner";
import type { Segment } from "./layers";

export function segments(edges: Edge[], index: Map<number, Point>): Segment[] {
  return edges.flatMap((edge) => {
    const a = index.get(edge[0]),
      b = index.get(edge[1]);
    return a && b ? [{ a, b, edge }] : [];
  });
}

// Follow only real, connected segments. A gap in the viewport is a hard break.
export function pathFor(id: number | undefined, lines: Segment[]) {
  if (!id) return [];
  const next = new Map(lines.map((line) => [line.edge[0], line]));
  const prev = new Map(lines.map((line) => [line.edge[1], line]));
  const result: Segment[] = [];
  const seen = new Set<number>();
  let current = id;
  while (prev.has(current) && !seen.has(current)) {
    seen.add(current);
    current = prev.get(current)!.edge[0];
  }
  seen.clear();
  while (next.has(current) && !seen.has(current)) {
    seen.add(current);
    const line = next.get(current)!;
    result.push(line);
    current = line.edge[1];
  }
  return result;
}

// Bound screen coverage as well as network traffic. A few hundred long paths
// can hide a small canvas. Only background paths are suppressed, never points.
export function backgroundPaths(
  lines: Segment[],
  width: number,
  height: number,
  xScale: number,
  yScale: number,
) {
  const budget = Math.max(10000, width * height * 0.13);
  let length = 0;
  for (let i = 0; i < lines.length; i++) {
    const { a, b } = lines[i];
    length += Math.hypot((a[0] - b[0]) * xScale, (a[1] - b[1]) * yScale);
    if (length > budget && i > 0) return lines.slice(0, i);
  }
  return lines;
}
