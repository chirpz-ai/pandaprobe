/** Canvas fallback for browsers without hardware WebGL. It consumes the same
 * point buffers, tile indices and ordered paths as the deck.gl surface.
 */
import type { Point } from "@/lib/api/miner";
import { project, type Camera, type Size, type Tile } from "./geometry";
import type { attributes, Segment } from "./layers";

type Batch = {
  tile: Tile;
  data: ReturnType<typeof attributes>;
  radiusScale: number;
};
export type Scene = {
  points: Batch[];
  paths: Segment[];
  focus: boolean;
  dim: boolean;
  light: boolean;
  rings: { positions: Point[]; radius: number; id: string; accent?: string }[];
};
type Projection = ReturnType<typeof project>;
type Locator = { tile: Tile; index: number } | { edge: Segment } | undefined;

let accelerated: boolean | undefined;
export function hardwareWebGL() {
  if (accelerated !== undefined) return accelerated;
  const probe = document.createElement("canvas");
  const gl = probe.getContext("webgl2", { failIfMajorPerformanceCaveat: true });
  if (!gl) return (accelerated = false);
  try {
    // Use this locally for capability selection only. Never persist or send
    // device identifiers. Some ANGLE backends ignore the caveat flag.
    const ext = gl.getExtension("WEBGL_debug_renderer_info");
    const name = ext
      ? String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL))
      : "";
    accelerated =
      !/swiftshader|llvmpipe|software rasterizer|softpipe|swrast/i.test(name);
    return accelerated;
  } finally {
    gl.getExtension("WEBGL_lose_context")?.loseContext();
  }
}

function distanceSquared([x, y]: Point, [ax, ay]: Point, [bx, by]: Point) {
  const dx = bx - ax,
    dy = by - ay;
  const t = Math.max(
    0,
    Math.min(1, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy || 1)),
  );
  return (x - ax - dx * t) ** 2 + (y - ay - dy * t) ** 2;
}

export function nearest(
  scene: Scene,
  projection: Projection,
  point: Point,
): Locator {
  const [x, y] = projection.world(point);
  let best = Infinity;
  let result: Locator;
  for (const { tile, data, radiusScale } of scene.points) {
    const radii = data.attributes.getRadius.value;
    for (let i = 0; i < data.length; i++) {
      const dx = (x - tile.positions[2 * i]) * projection.xScale;
      const tolerance = radii[i] * radiusScale + 4;
      if (Math.abs(dx) > tolerance) continue;
      const dy = (y - tile.positions[2 * i + 1]) * projection.yScale;
      const distance = dx * dx + dy * dy;
      if (distance <= best && distance <= tolerance * tolerance) {
        best = distance;
        result = { tile, index: i };
      }
    }
  }
  if (result) return result;
  for (const edge of scene.paths) {
    const distance = distanceSquared(
      point,
      projection.pixel(edge.a),
      projection.pixel(edge.b),
    );
    if (distance < best && distance <= 16) {
      best = distance;
      result = { edge };
    }
  }
  return result;
}

function context(canvas: HTMLCanvasElement) {
  const result = canvas.getContext("2d", { alpha: true });
  if (!result) throw new Error("Canvas unavailable");
  return result;
}
function rgba(c: Uint8Array, i: number) {
  const at = 4 * i;
  return (
    "rgba(" +
    c[at] +
    "," +
    c[at + 1] +
    "," +
    c[at + 2] +
    "," +
    c[at + 3] / 255 +
    ")"
  );
}

// Reuse the small set of antialiased glyphs instead of stroking 50k arcs.
function paintPoints(
  ctx: CanvasRenderingContext2D,
  batches: Batch[],
  center: Camera,
  p: Projection,
  ratio: number,
) {
  const { width, height } = ctx.canvas;
  for (const { tile, data, radiusScale } of batches) {
    const glyphs = new Map<number, HTMLCanvasElement>();
    const style = data.attributes;
    for (let i = 0; i < data.length; i++) {
      const x =
        width / 2 + (tile.positions[i * 2] - center.x) * p.xScale * ratio;
      const y =
        height / 2 + (tile.positions[i * 2 + 1] - center.y) * p.yScale * ratio;
      const radius = style.getRadius.value[i] * radiusScale * ratio;
      if (
        x + radius + 2 < 0 ||
        x - radius - 2 > width ||
        y + radius + 2 < 0 ||
        y - radius - 2 > height
      )
        continue;
      const key = (tile.flags[i] & 0x3c0f) * 1024 + Math.round(radius * 8);
      let glyph = glyphs.get(key);
      if (!glyph) {
        glyph = document.createElement("canvas");
        glyph.width = glyph.height = Math.ceil(radius + 2 * ratio) * 2;
        const brush = context(glyph);
        brush.beginPath();
        brush.arc(glyph.width / 2, glyph.height / 2, radius, 0, 2 * Math.PI);
        brush.fillStyle = rgba(style.getFillColor.value, i);
        brush.fill();
        const width =
          style.getLineWidth.value[i] * Math.min(2, radiusScale) * ratio;
        if (width > 0) {
          brush.strokeStyle = rgba(style.getLineColor.value, i);
          brush.lineWidth = width;
          brush.stroke();
        }
        glyphs.set(key, glyph);
      }
      ctx.drawImage(
        glyph,
        Math.round(x) - glyph.width / 2,
        Math.round(y) - glyph.height / 2,
      );
    }
  }
}

function links(ctx: CanvasRenderingContext2D, scene: Scene, p: Projection) {
  if (!scene.paths.length) return;
  ctx.lineWidth = scene.focus ? 1.6 : 0.8;
  ctx.strokeStyle = scene.focus
    ? scene.light
      ? "#165183dc"
      : "#dceeffe1"
    : scene.light
      ? "#3a608332"
      : "#95c2e931";
  ctx.beginPath();
  for (const { a, b } of scene.paths) {
    ctx.moveTo(...p.pixel(a));
    ctx.lineTo(...p.pixel(b));
  }
  ctx.stroke();
}

type Cache = {
  center: Camera;
  xScale: number;
  yScale: number;
  ratio: number;
  points: Batch[];
};

/** Rasterize only on a new tile, scale, palette or when we pan past the overscan. */
export class CanvasSurface {
  private readonly ctx: CanvasRenderingContext2D;
  private readonly image = document.createElement("canvas");
  private cache?: Cache;
  private scene?: Scene;
  private projection?: Projection;
  constructor(canvas: HTMLCanvasElement) {
    this.ctx = context(canvas);
    canvas.dataset.renderer = "canvas2d";
  }
  paint(camera: Camera, size: Size, scene: Scene) {
    if (size.width <= 1 || size.height <= 1) return;
    const p = project(camera, size);
    this.projection = p;
    this.scene = scene;
    const ctx = this.ctx;
    const padX = Math.min(300, Math.ceil(size.width * 0.4));
    const padY = Math.min(240, Math.ceil(size.height * 0.4));
    const area = (size.width + 2 * padX) * (size.height + 2 * padY);
    const ratio = Math.min(
      window.devicePixelRatio || 1,
      1.5,
      Math.sqrt(5_000_000 / area),
    );
    const width = Math.ceil(size.width * ratio),
      height = Math.ceil(size.height * ratio);
    const image = this.image;
    const cache = this.cache;
    if (
      !cache ||
      cache.ratio !== ratio ||
      cache.xScale !== p.xScale ||
      cache.yScale !== p.yScale ||
      ctx.canvas.width !== width ||
      ctx.canvas.height !== height ||
      cache.points.length !== scene.points.length ||
      cache.points.some(
        (b, i) =>
          b.data !== scene.points[i].data ||
          b.radiusScale !== scene.points[i].radiusScale,
      ) ||
      Math.abs(camera.x - cache.center.x) * p.xScale > padX ||
      Math.abs(camera.y - cache.center.y) * p.yScale > padY
    ) {
      image.width = width + Math.ceil(padX * ratio) * 2;
      image.height = height + Math.ceil(padY * ratio) * 2;
      paintPoints(context(image), scene.points, camera, p, ratio);
      this.cache = {
        center: camera,
        xScale: p.xScale,
        yScale: p.yScale,
        ratio,
        points: scene.points,
      };
    }
    if (ctx.canvas.width !== width) ctx.canvas.width = width;
    if (ctx.canvas.height !== height) ctx.canvas.height = height;
    ctx.resetTransform();
    ctx.clearRect(0, 0, width, height);
    ctx.scale(ratio, ratio);
    links(ctx, scene, p);
    ctx.resetTransform();
    ctx.globalAlpha = scene.dim ? 0.25 : 1;
    const center = this.cache!.center;
    ctx.drawImage(
      image,
      Math.round(
        (width - image.width) / 2 + (center.x - camera.x) * p.xScale * ratio,
      ),
      Math.round(
        (height - image.height) / 2 + (center.y - camera.y) * p.yScale * ratio,
      ),
    );
    ctx.globalAlpha = 1;
    ctx.scale(ratio, ratio);
    ctx.strokeStyle = scene.light ? "#1a2c3d" : "#f2f9ff";
    for (const { positions, radius, accent } of scene.rings) {
      ctx.lineWidth = accent ? 0.7 : 1.4;
      ctx.beginPath();
      for (const pos of positions) {
        const [x, y] = p.pixel(pos);
        ctx.moveTo(x + radius, y);
        ctx.arc(x, y, radius, 0, Math.PI * 2);
      }
      if (accent) {
        ctx.fillStyle = accent;
        ctx.globalAlpha = 0.86;
        ctx.fill();
        ctx.globalAlpha = 0.62;
      }
      if (!accent || radius >= 1.5) ctx.stroke();
      ctx.globalAlpha = 1;
    }
    ctx.canvas.dataset.ready = "true";
  }
  pick(point: Point): Locator {
    return this.scene && this.projection
      ? nearest(this.scene, this.projection, point)
      : undefined;
  }
  close() {
    this.cache = this.scene = this.projection = undefined;
    this.image.width = this.image.height = 0;
  }
}
