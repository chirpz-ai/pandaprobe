import { useState } from "react";
import * as Popover from "@radix-ui/react-popover";
import {
  CalendarDays,
  Check,
  ChevronDown,
  Filter as FilterIcon,
  GitBranch,
  Layers3,
  Network,
  Pause,
  Play,
  RotateCcw,
  X,
} from "lucide-react";
import type {
  Filter,
  Metric,
  Overview,
  Quality,
  Trend,
  Scorer,
} from "@/lib/api/miner";
import { MetricIcon, labels, num, date, metrics, family } from "./shared";

import { ranges, since, utcInput, type Range } from "./windows";

export function scorerFilter(s?: Scorer): Partial<Filter> {
  return {
    spec: s?.spec,
    policy_version: s?.policy_version,
    adapter: s?.adapter,
    provider_revision: s ? (s.provider_revision ?? "") : undefined,
  };
}

type Props = {
  filter: Filter;
  overview?: Overview;
  range: Range;
  comparingReleases: boolean;
  links: boolean;
  setLinks: (on: boolean) => void;
  change: (input: Partial<Filter>, range?: Range) => void;
  reset: () => void;
};
function TimeWindow({
  filter,
  range,
  change,
}: Pick<Props, "filter" | "range" | "change">) {
  const [open, setOpen] = useState(false);
  const [left, setLeft] = useState("");
  const [right, setRight] = useState("");
  const start = utcInput(left);
  const end = utcInput(right);
  const ordered = !!(start && end && start < end);
  return (
    <Popover.Root
      open={open}
      onOpenChange={(next) => {
        if (next) {
          setLeft((filter.start ?? since("7d")!).slice(0, 16));
          setRight((filter.end ?? new Date().toISOString()).slice(0, 16));
        }
        setOpen(next);
      }}
    >
      <Popover.Trigger
        className="mn-btn"
        aria-label={"Time range · " + ranges[range]}
      >
        <CalendarDays size={13} /> {ranges[range]} <ChevronDown size={12} />
      </Popover.Trigger>
      <Popover.Content
        className="mn-filters"
        align="start"
        sideOffset={6}
        aria-label="Time range"
      >
        <div className="mn-between">
          <h3>Time range</h3>
          <Popover.Close aria-label="Close time range">
            <X size={14} />
          </Popover.Close>
        </div>
        <div className="mn-period-options">
          {(["24h", "7d", "30d", "all"] as const).map((key) => (
            <button
              className="mn-btn"
              key={key}
              aria-pressed={key === range}
              onClick={() => {
                change({ start: since(key), end: undefined }, key);
                setOpen(false);
              }}
            >
              {ranges[key]}
            </button>
          ))}
        </div>
        <form
          className="mn-window"
          onSubmit={(event) => {
            event.preventDefault();
            if (!ordered) return;
            change({ start, end }, "custom");
            setOpen(false);
          }}
        >
          <label className="mn-field">
            From (UTC)
            <input
              type="datetime-local"
              required
              value={left}
              onChange={(event) => setLeft(event.target.value)}
            />
          </label>
          <label className="mn-field">
            Until (UTC)
            <input
              type="datetime-local"
              required
              value={right}
              onChange={(event) => setRight(event.target.value)}
            />
          </label>
          <span className="mn-hint" role="status">
            {ordered
              ? "Use execution time. The end is exclusive."
              : "Choose a start before the end."}
          </span>
          <button className="mn-btn mn-primary" disabled={!ordered}>
            Apply range
          </button>
        </form>
      </Popover.Content>
    </Popover.Root>
  );
}

export function ExploreControls({
  filter: f,
  overview: o,
  range,
  comparingReleases,
  links,
  setLinks,
  change,
  reset,
}: Props) {
  const chosen = (f.metric?.split(",") ?? []) as Metric[];
  const keys = metrics.filter((m) =>
    f.kind === "session"
      ? m === "conversation_completeness"
      : m !== "conversation_completeness",
  );
  const count =
    chosen.length +
    Number(!!f.quality) +
    Number(!!f.spec) +
    Number(!!f.workflow);
  const versions = o?.scorers ?? [];
  const index = versions.findIndex(
    (s) =>
      s.spec === f.spec &&
      s.policy_version === f.policy_version &&
      s.adapter === f.adapter &&
      (s.provider_revision ?? "") === f.provider_revision,
  );
  const selected = versions[index];
  return (
    <div className="mn-controlset">
      <TimeWindow range={range} filter={f} change={change} />
      <label className="mn-select">
        <Layers3 size={13} />
        <span>{f.environment ?? "All environments"}</span>
        <ChevronDown size={12} />
        <select
          aria-label="Environment"
          value={f.environment ?? ""}
          onChange={(e) => change({ environment: e.target.value || undefined })}
        >
          <option value="">All environments</option>
          {(o?.environments ?? (f.environment ? [f.environment] : [])).map(
            (env) => (
              <option key={env} value={env}>
                {env}
              </option>
            ),
          )}
        </select>
      </label>
      {!comparingReleases && (
        <label className="mn-select">
          <GitBranch size={13} />
          <span>{f.release ?? "All releases"}</span>
          <ChevronDown size={12} />
          <select
            aria-label="Release"
            value={f.release ?? ""}
            onChange={(e) => change({ release: e.target.value || undefined })}
          >
            <option value="">All releases</option>
            {(o?.releases ?? (f.release ? [f.release] : [])).map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </label>
      )}
      <Popover.Root>
        <Popover.Trigger className="mn-btn">
          <FilterIcon size={13} />
          Filters {count > 0 && <b>{count}</b>}
          <ChevronDown size={12} />
        </Popover.Trigger>
        <Popover.Content className="mn-filters" align="end" sideOffset={6}>
          <div className="mn-between">
            <h3>Failed checks</h3>
            <Popover.Close aria-label="Close filters">
              <X size={14} />
            </Popover.Close>
          </div>
          <p>Match all selected checks</p>
          {keys.map((m) => (
            <label className="mn-check" key={m}>
              <input
                type="checkbox"
                checked={chosen.includes(m)}
                onChange={(e) =>
                  change({
                    metric:
                      (e.target.checked
                        ? [...chosen, m]
                        : chosen.filter((i) => i !== m)
                      )
                        .sort()
                        .join(",") || undefined,
                  })
                }
              />
              <MetricIcon metric={m} />
              {family[m].name}
            </label>
          ))}
          <label className="mn-field">
            Result
            <select
              value={f.quality ?? ""}
              onChange={(e) =>
                change({
                  quality: (e.target.value || undefined) as Quality | undefined,
                })
              }
            >
              <option value="">Any result</option>
              {Object.entries(labels).map(([key, text]) => (
                <option key={key} value={key}>
                  {text}
                </option>
              ))}
            </select>
          </label>
          <form
            key={f.workflow ?? ""}
            onSubmit={(e) => {
              e.preventDefault();
              const workflow = String(
                new FormData(e.currentTarget).get("workflow") ?? "",
              );
              change({ workflow: workflow || undefined });
            }}
          >
            <div className="mn-field">
              Workflow
              <span className="mn-row">
                <input
                  maxLength={512}
                  aria-label="Workflow"
                  name="workflow"
                  defaultValue={f.workflow}
                  placeholder="Exact name"
                />
                <button type="submit" className="mn-btn">
                  Apply
                </button>
              </span>
            </div>
          </form>
          <label className="mn-field">
            Scoring version
            <select
              aria-label="Scoring version"
              value={f.spec ? String(index) : ""}
              onChange={(event) =>
                change(
                  scorerFilter(
                    event.target.value === ""
                      ? undefined
                      : versions[Number(event.target.value)],
                  ),
                )
              }
            >
              <option value="">All scoring versions</option>
              {f.spec && index < 0 && (
                <option value="-1">Selected · {f.spec.slice(0, 8)}</option>
              )}
              {versions.map((v, i) => (
                <option key={i} value={i}>
                  Policy {v.policy_version} · {v.spec.slice(0, 8)} ·{" "}
                  {num(v.assessed)} scans
                  {v.provider_revision ? " · " + v.provider_revision : ""}
                </option>
              ))}
            </select>
            {selected && (
              <span className="mn-hint">
                {selected.epoch} · {selected.extractor}
                <br />
                {selected.metrics.map((m) => family[m]?.name ?? m).join(", ")}
              </span>
            )}
            {o?.scorers_truncated && (
              <span className="mn-hint">
                Showing the most recent versions. Narrow the time range for
                more.
              </span>
            )}
          </label>
          <div className="mn-between">
            <button className="mn-link" onClick={reset}>
              <RotateCcw size={12} /> Reset
            </button>
            <Popover.Close className="mn-btn">
              Done <Check size={12} />
            </Popover.Close>
          </div>
        </Popover.Content>
      </Popover.Root>
      {f.kind === "trace" && (
        <button
          className="mn-btn mn-connections"
          role="switch"
          aria-label="Show session connections"
          aria-checked={links}
          title="Show session connections · No events consumed"
          onClick={() => setLinks(!links)}
        >
          <Network size={14} />
          Session connections{" "}
          <span>
            <i />
          </span>
        </button>
      )}
    </div>
  );
}
export function Timeline({
  steps,
  scorers,
  step,
  play,
  seek,
  toggle,
}: {
  steps: Trend[];
  scorers: Scorer[];
  step: number | null;
  play: boolean;
  seek: (n: number | null) => void;
  toggle: () => void;
}) {
  const [hover, setHover] = useState<number>();
  const peak = Math.max(1, ...steps.map((d) => d.total));
  const policySummary = steps.map((d) => {
    const seen = d.versions.map((i) => scorers[i]).filter(Boolean);
    const policies = Array.from(
      new Set(seen.map((s) => s.policy_version)),
    ).sort((a, b) => a - b);
    const engines = Array.from(
      new Set(
        seen.map((s) => [s.epoch, s.provider_revision, s.adapter].join("/")),
      ),
    ).sort();
    return {
      key: JSON.stringify([policies, engines]),
      caption: policies.length
        ? " · Policy " +
          policies.join(", ") +
          " · " +
          num(seen.length) +
          (seen.length === 1 ? " bundle" : " bundles")
        : "",
    };
  });
  const boundary = (i: number) =>
    !!(
      i &&
      steps[i].versions.length &&
      steps[i - 1].versions.length &&
      policySummary[i].key !== policySummary[i - 1].key
    );
  const active = hover ?? step;
  const bucket = active !== null ? steps[active] : undefined;
  if (!steps.length) return null;
  return (
    <div className="mn-playback">
      <button
        disabled={steps.length < 2}
        aria-label={play ? "Pause playback" : "Play timeline"}
        onClick={toggle}
        className="mn-ghost"
      >
        {play ? <Pause size={14} /> : <Play size={14} />}
      </button>
      <span>{date(steps[0].date)}</span>
      <div className="mn-ticks" onPointerLeave={() => setHover(undefined)}>
        {steps.map((d, i) => (
          <button
            key={d.date}
            aria-pressed={i === step}
            data-past={step === null || i <= step}
            data-revision={boundary(i)}
            onPointerEnter={() => setHover(i)}
            onFocus={() => setHover(i)}
            onBlur={() => setHover(undefined)}
            onClick={() => seek(i === step ? null : i)}
            aria-label={
              date(d.date) +
              " UTC, " +
              num(d.flagged) +
              " flagged out of " +
              num(d.total) +
              policySummary[i].caption +
              (boundary(i) ? " · Scoring changed" : "")
            }
          >
            <i style={{ height: Math.max(2, (100 * d.total) / peak) + "%" }}>
              <i
                style={{
                  height: (100 * d.flagged) / Math.max(1, d.total) + "%",
                }}
              />
            </i>
          </button>
        ))}
        {bucket && (
          <div className="mn-time-tip">
            {date(bucket.date)} UTC · {num(bucket.flagged)} flagged /{" "}
            {num(bucket.total)}
            {active !== null && (
              <div>
                {boundary(active) && "Scoring changed"}
                {policySummary[active].caption}
              </div>
            )}
          </div>
        )}
      </div>
      {step !== null ? (
        <button className="mn-link" onClick={() => seek(null)}>
          Reset time
        </button>
      ) : (
        <span>{date(steps.at(-1)!.date)} UTC</span>
      )}
    </div>
  );
}
