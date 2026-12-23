import { useState } from "react";
import * as Popover from "@radix-ui/react-popover";
import {
  CalendarDays,
  Check,
  ChevronDown,
  Filter as FilterIcon,
  GitBranch,
  Layers3,
  type LucideIcon,
  Network,
  Pause,
  Play,
  RotateCcw,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/Button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/Select";
import type {
  Filter,
  Metric,
  Overview,
  Quality,
  Trend,
  Scorer,
} from "@/lib/api/miner";
import { metricScope } from "@/lib/constants/minerMetrics";
import { MetricIcon, labels, num, date, metrics, family } from "./shared";

import { ranges, since, utcInput, type Range } from "./windows";

export function scorerFilter(s?: Scorer): Partial<Filter> {
  return {
    spec: s?.spec,
    policy_version: s?.policy_version,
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

export function ResetButton({
  reset,
  disabled,
}: {
  reset: () => void;
  disabled?: boolean;
}) {
  return (
    <Button
      variant="secondary"
      size="sm"
      className="mn-reset h-[30px] gap-1.5 border-warning/30 px-2 text-warning hover:border-warning/60"
      onClick={reset}
      disabled={disabled}
      aria-label="Reset"
      title="Reset filters and selection"
    >
      <RotateCcw size={13} />
      <span>Reset</span>
    </Button>
  );
}

export function ExplorerSelect<T extends string>({
  name,
  icon: Icon,
  title,
  value,
  choices,
  onChange,
}: {
  name: string;
  icon?: LucideIcon;
  title?: string;
  value: T;
  choices: readonly (readonly [T, string])[];
  onChange: (value: T) => void;
}) {
  // Radix reserves the empty string. Keep "all" distinct from any real value.
  const index = choices.findIndex(([key]) => key === value);
  return (
    <Select
      value={String(index)}
      onValueChange={(i) => onChange(choices[Number(i)][0])}
    >
      <SelectTrigger
        aria-label={name}
        title={title}
        className="mn-explorer-select h-[30px] w-auto min-w-0 gap-2 px-2 text-xs [&>span]:truncate"
      >
        {Icon && (
          <Icon size={13} aria-hidden="true" className="text-text-dim" />
        )}
        <SelectValue />
      </SelectTrigger>
      <SelectContent
        className="ph-no-capture max-h-[min(24rem,var(--radix-select-content-available-height))] max-w-[min(24rem,calc(100vw-1rem))] [overflow-wrap:anywhere]"
        collisionPadding={8}
      >
        {choices.map(([key, label], i) => (
          <SelectItem key={key} value={String(i)}>
            {label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function filterChoices(
  all: string,
  values?: string[],
  selected?: string,
): [string, string][] {
  const choices: [string, string][] = [["", all]];
  const available = new Set(values);
  if (selected) available.add(selected);
  for (const value of available) {
    if (value) choices.push([value, value]);
  }
  return choices;
}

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
        collisionPadding={12}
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
  const keys = metrics.filter((m) => metricScope(m) === f.kind);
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
      (s.provider_revision ?? "") === f.provider_revision,
  );
  const selected = versions[index];
  const versionChoices: [string, string][] = [["", "All scoring versions"]];
  if (f.spec && !selected)
    versionChoices.push(["-1", "Selected · " + f.spec.slice(0, 8)]);
  versions.forEach((v, i) => {
    const label = `Policy ${v.policy_version} · ${v.spec.slice(0, 8)} · ${num(v.assessed)} scans`;
    versionChoices.push([
      String(i),
      v.provider_revision ? label + " · " + v.provider_revision : label,
    ]);
  });
  return (
    <>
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
          <span className="mn-connections-label first-letter:uppercase">
            <span className="mn-session-label">Session </span>connections
          </span>
          <span className="mn-switch-track">
            <i />
          </span>
        </button>
      )}
      <TimeWindow range={range} filter={f} change={change} />
      <ExplorerSelect
        name="Environment"
        icon={Layers3}
        value={f.environment ?? ""}
        choices={filterChoices(
          "All environments",
          o?.environments,
          f.environment,
        )}
        onChange={(environment) =>
          change({ environment: environment || undefined })
        }
      />
      {!comparingReleases && (
        <ExplorerSelect
          name="Release"
          icon={GitBranch}
          value={f.release ?? ""}
          choices={filterChoices("All releases", o?.releases, f.release)}
          onChange={(release) => change({ release: release || undefined })}
        />
      )}
      <Popover.Root>
        <Popover.Trigger className="mn-btn">
          <FilterIcon size={13} />
          Filters {count > 0 && <b>{count}</b>}
          <ChevronDown size={12} />
        </Popover.Trigger>
        <Popover.Content
          className="mn-filters"
          aria-label="Filters"
          align="start"
          sideOffset={6}
          collisionPadding={12}
        >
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
          <div className="mn-field">
            Result
            <ExplorerSelect
              name="Result"
              value={f.quality ?? ""}
              choices={[["", "Any result"], ...Object.entries(labels)]}
              onChange={(quality) =>
                change({ quality: (quality as Quality) || undefined })
              }
            />
          </div>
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
          <div className="mn-field">
            Scoring version
            <ExplorerSelect
              name="Scoring version"
              value={f.spec ? String(index) : ""}
              onChange={(version) =>
                change(
                  scorerFilter(
                    version === "" ? undefined : versions[Number(version)],
                  ),
                )
              }
              choices={versionChoices}
            />
            {selected && (
              <span className="mn-hint">
                {[selected.model, selected.extractor]
                  .filter(Boolean)
                  .join(" · ")}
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
          </div>
          <div className="mn-between mn-filter-actions">
            <ResetButton reset={reset} />
            <Popover.Close className="mn-btn">
              Done <Check size={12} />
            </Popover.Close>
          </div>
        </Popover.Content>
      </Popover.Root>
    </>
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
      new Set(seen.map((s) => JSON.stringify([s.model, s.provider_revision]))),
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
