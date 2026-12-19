/** Render compact node attributes independently from the camera, path and interaction overlays. */
import {
  CompositeLayer,
  COORDINATE_SYSTEM,
  type Color,
  type LayersList,
} from "@deck.gl/core";
import { LineLayer, ScatterplotLayer } from "@deck.gl/layers";
import type { Edge, Point } from "@/lib/api/miner";
import { family, metrics } from "./shared";
import type { Tile } from "./geometry";

export function rgb(hex: string): [number, number, number] {
  const c = Number.parseInt(hex.slice(1), 16);
  return [c >> 16, (c >> 8) & 255, c & 255];
}

export function attributes(
  tile: Tile,
  light: boolean,
  total = tile.header.total,
) {
  const n = tile.header.records;
  const palette = Object.fromEntries(
    metrics.map((m) => [m, rgb(light ? family[m].light : family[m].color)]),
  );
  const sparse = total < 1500 && !tile.header.aggregate;
  // The passing field supplies context. As screen density grows, keep
  // its optical weight below even a small group of flagged executions.
  const passAlpha = tile.header.aggregate
    ? light
      ? 79
      : 64
    : sparse
      ? 180
      : Math.round(96 - 44 * Math.min(1, Math.max(0, (total - 12000) / 38000)));
  const pass = rgb(
    light ? (sparse ? "#52657b" : "#748396") : sparse ? "#a6b7cd" : "#8a9bb2",
  );
  const missing = rgb(light ? "#555f70" : "#bdc8d3");
  const warning = rgb(light ? "#916209" : "#fac76e");
  const colors = new Uint8Array(n * 4),
    outlines = new Uint8Array(n * 4);
  const radii = new Float32Array(n),
    widths = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    const flags = tile.flags[i],
      status = tile.header.status[flags & 15],
      metric = tile.families[(flags >> 10) & 7];
    const failed = status === "flagged",
      passed = status === "passed",
      severe = !!(flags & 8192);
    const count = tile.header.aggregate ? tile.values[i] : 1;
    const color =
      palette[metric] ??
      (passed ? pass : status === "uncertain" ? warning : missing);
    const alpha = failed
      ? tile.header.aggregate
        ? 195
        : 224
      : passed
        ? passAlpha
        : 0;
    radii[i] = tile.header.aggregate
      ? Math.min(
          11,
          (passed ? 1.18 : failed ? 2.42 : 1.6) +
            Math.log2(count + 1) * (passed ? 0.49 : 0.67),
        )
      : failed
        ? severe
          ? 2.26
          : 1.94
        : passed
          ? 1.12
          : 1.72;
    widths[i] = failed ? (severe ? 0.52 : 0) : passed ? 0 : 0.82;
    for (let k = 0; k < 3; k++) {
      colors[i * 4 + k] = color[k];
      outlines[i * 4 + k] = severe ? (light ? 50 : 255) : color[k];
    }
    colors[i * 4 + 3] = alpha;
    outlines[i * 4 + 3] = severe ? 108 : 170;
  }
  return {
    length: n,
    attributes: {
      getPosition: { value: tile.positions, size: 2 },
      getFillColor: { value: colors, size: 4, normalized: true },
      getRadius: { value: radii, size: 1 },
      getLineColor: { value: outlines, size: 4, normalized: true },
      getLineWidth: { value: widths, size: 1 },
    },
  };
}

type Props = {
  buffers: ReturnType<typeof attributes>;
  radiusScale: number;
  dim: boolean;
};
const parameters = {
  depthWriteEnabled: false,
  depthCompare: "always" as const,
};
export class PopulationLayer extends CompositeLayer<Props> {
  static layerName = "MinerPopulationLayer";
  renderLayers(): LayersList {
    const { buffers, radiusScale, dim } = this.props;
    return [
      new ScatterplotLayer(
        this.getSubLayerProps({
          id: "points",
          data: buffers,
          coordinateSystem: COORDINATE_SYSTEM.CARTESIAN,
          positionFormat: "XY",
          radiusUnits: "pixels",
          lineWidthUnits: "pixels",
          stroked: true,
          filled: true,
          radiusScale,
          opacity: dim ? 0.19 : 1,
          lineWidthScale: Math.min(2, radiusScale),
          pickable: true,
          parameters,
        }),
      ),
    ];
  }
}
export function selectedLayer(
  positions: Point[],
  size: number,
  light: boolean,
  id = "selected",
  accent?: string,
) {
  return new ScatterplotLayer<Point>({
    id,
    data: positions,
    coordinateSystem: COORDINATE_SYSTEM.CARTESIAN,
    positionFormat: "XY",
    getPosition: (p) => p,
    radiusUnits: "pixels",
    getRadius: size,
    stroked: !accent || size >= 1.5,
    filled: !!accent,
    getFillColor: accent ? [...rgb(accent), 218] : [0, 0, 0, 0],
    lineWidthUnits: "pixels",
    getLineWidth: accent ? 0.7 : 1.4,
    getLineColor: light
      ? [26, 44, 61, accent ? 130 : 245]
      : [242, 249, 255, accent ? 164 : 255],
    pickable: false,
    parameters,
  });
}
export type Segment = { a: Point; b: Point; edge: Edge };
export function sessionLayer(data: Segment[], focus: boolean, light: boolean) {
  const color: Color = focus
    ? light
      ? [22, 81, 131, 220]
      : [220, 238, 255, 225]
    : light
      ? [58, 96, 131, 50]
      : [149, 194, 233, 49];
  return new LineLayer<Segment>({
    id: focus ? "focus" : "paths",
    data,
    coordinateSystem: COORDINATE_SYSTEM.CARTESIAN,
    positionFormat: "XY",
    getSourcePosition: (p) => p.a,
    getTargetPosition: (p) => p.b,
    widthUnits: "pixels",
    getWidth: focus ? 1.6 : 0.8,
    getColor: color,
    pickable: true,
    parameters,
  });
}
