import { useMemo } from "react";
import type { Issue, Metric, Point } from "@/lib/api/miner";
import { contours } from "./contours";
import { clamp, project, type Tile, type Camera, type Size } from "./geometry";
import { colors, compact, family, MetricIcon, num } from "./shared";

export type Label = {
  id: string;
  x: number;
  y: number;
  count: number;
  metric: Metric;
  issue?: Issue;
  text: string;
  preferredY: number;
};
type Props = {
  tiles: Tile[];
  size: Size;
  camera: Camera;
  issues: Issue[];
  onIssue: (item: Issue) => void;
  onFamily: (metric: Metric, point: Point) => void;
  hover: string | undefined;
  showLabels: boolean;
};

// Use actual projected footprints. Text may be suppressed when labels collide, points never are.
export function MapLabels({
  tiles,
  size,
  camera,
  issues,
  onIssue,
  onFamily,
  hover,
  showLabels,
}: Props) {
  const regions = useMemo(() => contours(tiles), [tiles]);
  const { pixel, xScale, yScale } = project(camera, size);
  const [x0, y0] = pixel([0, 0]);
  const detailed = camera.zoom > 1.02;
  const labels: Label[] = detailed
    ? [...issues]
        .sort((a, b) => Number(b.id === hover) - Number(a.id === hover))
        .map((issue) => ({
          id: issue.id,
          issue,
          x: (issue.focus_position ?? issue.anchor)[0],
          y: (issue.focus_position ?? issue.anchor)[1],
          count: issue.affected,
          metric: issue.family,
          text: issue.label,
          preferredY:
            pixel([
              (issue.focus_position ?? issue.anchor)[0],
              (issue.focus_position ?? issue.anchor)[1] -
                (issue.focus_position ? 600 : 3300),
            ])[1] - 12,
        }))
    : regions.map((r) => ({
        id: r.metric,
        metric: r.metric,
        x: r.x,
        y: r.y,
        count: r.count,
        text: family[r.metric].name,
        preferredY: pixel([r.x, r.top])[1] - 18,
      }));
  const placed: { x: number; y: number; w: number; anchor: Point }[] = [];
  return (
    <>
      <svg
        className="mn-contours"
        aria-hidden
        width={size.width}
        height={size.height}
      >
        <g transform={`matrix(${xScale} 0 0 ${yScale} ${x0} ${y0})`}>
          {regions.map((r) => (
            <g
              key={r.metric}
              className="mn-tone"
              style={colors(r.metric)}
              opacity={
                hover && issues.find((i) => i.id === hover)?.family !== r.metric
                  ? 0.35
                  : 1
              }
            >
              {r.paths.map((path, i) => (
                <path
                  key={i}
                  d={path}
                  vectorEffect="non-scaling-stroke"
                  fillRule="evenodd"
                  fill="currentColor"
                  fillOpacity={i === 0 ? 0.048 : 0.033}
                  stroke="currentColor"
                  strokeWidth={0.75}
                  strokeOpacity={[0.28, 0.24, 0.2, 0.16][i]}
                />
              ))}
            </g>
          ))}
        </g>
      </svg>
      {showLabels &&
        labels.map((label) => {
          const [x, y] = pixel([label.x, label.y]);
          if (x < 0 || y < 0 || x > size.width || y > size.height) return null;
          // A trace can be the representative for several metrics. Keep one
          // label over a tight cluster, preferring the selected issue. The
          // other memberships remain in the inbox and trace drawer.
          if (
            detailed &&
            placed.some(
              ({ anchor: [px, py] }) =>
                Math.abs(px - x) < 64 && Math.abs(py - y) < 48,
            )
          )
            return null;
          const short = size.width < 520;
          const text =
            short && !label.issue
              ? label.text
                  .replace(" Correctness", "")
                  .replace(" Relevancy", "")
                  .replace(" Completeness", "")
                  .replace(" Completion", "")
              : label.text;
          const w = Math.min(
            Math.max(100, size.width - 24),
            detailed ? (label.id === hover ? 428 : 236) : 225,
            Math.round(text.length * 6.5) +
              62 +
              compact(label.count).length * 6,
          );
          const left = clamp(x, w / 2 + 5, size.width - w / 2 - 5);
          const ideal = detailed
            ? clamp(label.preferredY - 10, y - 124, y - 32)
            : label.preferredY;
          const first = clamp(ideal, 45, size.height - 45);
          const top = [first, first - 32, y + 34, y - 32, first + 32].find(
            (v) =>
              v >= 42 &&
              v <= size.height - 42 &&
              Math.abs(y - v) >= 24 &&
              // Reserve space for the zoom controls and keep earlier
              // labels and their picked traces clear of later buttons.
              (left + w / 2 < size.width - 50 || v < size.height - 190) &&
              !placed.some(
                (p) =>
                  (Math.abs(p.x - left) < (p.w + w) / 2 + 6 &&
                    Math.abs(v - p.y) < 32) ||
                  (Math.abs(p.anchor[0] - left) < w / 2 + 12 &&
                    Math.abs(v - p.anchor[1]) < 26),
              ),
          );
          if (top === undefined) return null;
          placed.push({ x: left, y: top, w, anchor: [x, y] });
          const title =
            label.text +
            " · " +
            num(label.count) +
            (label.issue ? " affected" : " primary flags in loaded tiles");
          return (
            <button
              key={label.id}
              title={title}
              aria-label={title}
              className={
                "mn-map-label" +
                (label.id === hover ? " mn-map-focus" : "") +
                (label.issue?.status === "new" ? " mn-new" : "")
              }
              style={{ ...colors(label.metric), top, left, maxWidth: w }}
              onClick={() =>
                label.issue
                  ? onIssue(label.issue)
                  : onFamily(label.metric, [label.x, label.y])
              }
            >
              <MetricIcon metric={label.metric} size={13} />
              <span>{text}</span>
              <b>{compact(label.count)}</b>
            </button>
          );
        })}
    </>
  );
}
