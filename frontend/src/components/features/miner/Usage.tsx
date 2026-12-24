import { useState, type ReactNode } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { parseISO, subDays } from "date-fns";
import { CalendarRange, History, Square } from "lucide-react";
import { DateTimePicker } from "@/components/common/DateTimePicker";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/Select";
import { Skeleton } from "@/components/ui/Skeleton";
import { Tooltip } from "@/components/ui/Tooltip";
import type {
  HistoryInput,
  Kind,
  MinerApi,
  MinerUsage,
  Origin,
  Status,
} from "@/lib/api/miner";
import { queryKeys } from "@/lib/query/keys";
import { Quote } from "./Configuration";
import {
  Failure,
  Segments,
  compact,
  date,
  num,
  percent,
  readable,
  stamp,
  usd,
  useEstimate,
} from "./shared";

type Props = {
  api: MinerApi;
  status: Status;
  usage: MinerUsage;
  controls: ReactNode;
  refresh: () => void;
};

const isoDay = (value: Date) => value.toISOString().slice(0, 10);
const day = 86400000;

function UsageChart({ usage }: { usage: MinerUsage }) {
  const start = Date.parse(usage.period_start.slice(0, 10));
  const end = Date.parse(usage.period_end);
  const series = Array.from(
    { length: Math.max(1, Math.min(366, Math.ceil((end - start) / day))) },
    (_, i) => {
      const at = isoDay(new Date(start + i * day));
      return (
        usage.daily.find((v) => v.date === at) ?? {
          date: at,
          trace: 0,
          session: 0,
        }
      );
    },
  );
  const peak = Math.max(1, ...series.map((v) => v.trace + v.session));
  return (
    <div
      className="mn-bars"
      role="list"
      aria-label="Settled events per day in UTC"
    >
      {series.map((v) => (
        <div
          key={v.date}
          role="listitem"
          tabIndex={0}
          aria-label={
            date(v.date) +
            ", " +
            num(v.trace) +
            " trace scans, " +
            num(v.session) +
            " session scans"
          }
        >
          <i style={{ height: (100 * v.session) / peak + "%" }} />
          <i style={{ height: (100 * v.trace) / peak + "%" }} />
          <span>
            {date(v.date)} · {num(v.trace)} traces · {num(v.session)} sessions
          </span>
        </div>
      ))}
    </div>
  );
}

export function Usage(props: Props) {
  const { api, status, usage: u, controls } = props;
  const [origin, setOrigin] = useState<Origin | "all">("all");
  const byOrigin = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "usage", { origin }),
    enabled: origin !== "all",
    queryFn: ({ signal }) =>
      api.usage(origin === "all" ? undefined : origin, signal),
    refetchInterval: 60000,
  });
  const selected = origin === "all" ? u : byOrigin.data;
  const count =
    origin === "all" ? u.total_events : (selected ?? u).origins[origin];
  const unit = count === 1 ? "event" : "events";
  return (
    <div className="mn-usage">
      <div className="mn-usage-main">
        <div className="mn-options">
          <section>
            <div className="mn-between mn-usage-period">
              <div>
                <h2>Published events</h2>
                <p className="mt-1">
                  {stamp(u.period_start)} – {stamp(u.period_end)} · This project
                </p>
              </div>
              <span className="mn-hint">Resets {date(u.period_end)} UTC</span>
            </div>
            <div className="mn-period">
              <strong>{num(u.total_events)}</strong> /{" "}
              {u.cap ? num(u.cap) + " events" : "Uncapped"}
            </div>
            {u.cap !== null && (
              <meter
                min={0}
                max={u.cap}
                value={Math.min(u.total_events + u.reserved, u.cap)}
                aria-label="Project cap committed"
              />
            )}
            <p>
              {num(u.today)} today · {num(u.reserved)} reserved ·{" "}
              {u.remaining === null
                ? "No project cap"
                : num(u.remaining) + " remaining"}{" "}
              · {percent(u.share)} of organization events
            </p>
          </section>
          <section>
            <div className="mn-between mn-daily-head">
              <div className="mn-row">
                <h2>Daily usage</h2>
                <Tooltip
                  content={`${num(count)} ${unit}`}
                  className="mn-count-tooltip"
                >
                  <span
                    className="mn-hint font-mono"
                    tabIndex={count >= 1000 ? 0 : undefined}
                    aria-live="polite"
                  >
                    <span aria-hidden="true">
                      {compact(count, 1_000)} {unit}
                    </span>
                    <span className="sr-only">
                      {num(count)} {unit}
                    </span>
                  </span>
                </Tooltip>
              </div>
              <Segments<Origin | "all">
                name="Usage origin"
                value={origin}
                onChange={setOrigin}
                choices={[
                  ["all", "All"],
                  ["live", "Live"],
                  ["catch_up", "Catch-up"],
                  ["backfill", "Backfill"],
                ]}
              />
            </div>
            {selected ? (
              <UsageChart usage={selected} />
            ) : byOrigin.error ? (
              <Failure error={byOrigin.error} />
            ) : (
              <Skeleton className="h-[180px] motion-reduce:animate-none" />
            )}
            <div className="mn-between mn-hint">
              <span>{date(u.period_start)}</span>
              <span className="mn-row">
                <i className="mn-trace-key" /> Trace scans{" "}
                <i className="mn-session-key" /> Session scans
              </span>
              <span>{date(u.period_end)}</span>
            </div>
          </section>
          <section>
            <h2>Processing activity</h2>
            <p>Only published scans count toward usage.</p>
            <dl className="mn-facts">
              <dt>Unavailable or stale targets</dt>
              <dd>{num(u.skipped)}</dd>
              <dt>Deferred or waiting</dt>
              <dd>{num(u.deferred)}</dd>
              <dt>Failed attempts</dt>
              <dd>{num(u.failed)}</dd>
              <dt>Retries</dt>
              <dd>{num(u.retried)}</dd>
              <dt>Free corrections</dt>
              <dd>{num(u.corrected)}</dd>
            </dl>
          </section>
        </div>
        <div className="mn-preview">
          <div className="mn-preview-label">
            <h2>
              <CalendarRange size={16} />
              Forecast through {date(u.period_end)}
            </h2>
            {controls}
          </div>
          <Quote estimate={u.forecast} />
          {!u.forecast.example && status.state !== "RUNNING" && (
            <p className="mn-warning">
              This estimate assumes new scanning resumes now, within the
              approved cap.
            </p>
          )}
        </div>
      </div>
      <HistoryPanel {...props} />
    </div>
  );
}

function HistoryPanel(props: Props) {
  const { api, status, refresh } = props;
  const jobs = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "backfills"),
    queryFn: ({ signal }) => api.jobs(signal),
    refetchInterval: (q) =>
      q.state.data?.some((j) => j.status === "active" || j.status === "queued")
        ? 5000
        : false,
  });
  const cancel = useMutation({ mutationFn: api.cancel, onSuccess: refresh });
  return (
    <section className="mn-history">
      <h2>
        <History size={15} /> Historical scans
      </h2>
      {status.gap_start && (
        <p>
          Last gap started {stamp(status.gap_start)}
          {status.since && status.since > status.gap_start
            ? " and ended " + stamp(status.since)
            : ""}
          .
        </p>
      )}
      {status.can_manage && status.policy && (
        <HistoryForm key={status.version} {...props} />
      )}
      {!status.can_manage &&
        !jobs.data?.length &&
        !jobs.isPending &&
        !jobs.isError && <p>No historical scans yet.</p>}
      {jobs.isError && (
        <Failure error={jobs.error} retry={() => jobs.refetch()} />
      )}
      {cancel.isError && <Failure error={cancel.error} />}
      {jobs.data?.map((j) => (
        <div key={j.id} className="mn-job mn-between">
          <div>
            <strong>
              {readable(j.origin)} · {j.kind} · {j.status}
            </strong>
            <p>
              {date(j.start)} – {date(j.end)} · {num(j.completed)} /{" "}
              {num(j.enqueued)} targets processed · {num(j.limit)} event limit
            </p>
          </div>
          {status.can_manage &&
            (j.status === "queued" || j.status === "active") && (
              <button
                className="mn-btn"
                disabled={cancel.isPending}
                onClick={() => cancel.mutate(j.id)}
              >
                <Square size={12} />
                Cancel
              </button>
            )}
        </div>
      ))}
    </section>
  );
}

function HistoryForm({ api, status, refresh }: Props) {
  const policy = status.policy!;
  const gap = !!(
    status.gap_start &&
    status.since &&
    Date.parse(status.since) > Date.parse(status.gap_start)
  );
  const today = isoDay(new Date());
  const [fields, setFields] = useState(() => ({
    origin: (gap ? "catch_up" : "backfill") as HistoryInput["origin"],
    kind: (policy.trace_enabled ? "trace" : "session") as Kind,
    limit: 1000,
    from: isoDay(new Date(Date.parse(today) - day * 7)),
    until: today,
    fresh: false,
  }));
  const { origin, kind, limit, from, until, fresh } = fields;
  const [accepted, setAccepted] = useState("");
  function update(changes: Partial<typeof fields>) {
    setAccepted("");
    setFields({ ...fields, ...changes });
  }
  const start = origin === "catch_up" ? status.gap_start! : from + "T00:00:00Z";
  const end = origin === "catch_up" ? status.since! : until + "T00:00:00Z";
  const request = {
    policy,
    origin,
    kind,
    start,
    end,
    event_limit: limit,
    fresh,
  };
  const duration = Date.parse(end) - Date.parse(start);
  const invalid =
    !Number.isInteger(limit) || limit < 1 || limit > 10_000_000
      ? "Enter a whole number from 1 to 10,000,000."
      : duration <= 0 || duration > 366 * day
        ? "Choose a date range of 1 to 366 days."
        : null;
  const quote = useEstimate(api, request, !invalid);
  const fingerprint = JSON.stringify([
    request,
    status.version,
    quote.data?.estimate_id,
  ]);
  const submit = useMutation({
    mutationFn: api.history,
    onError: () => {
      setAccepted("");
      void quote.refetch();
    },
    onSuccess: () => {
      update({ fresh: false });
      refresh();
    },
  });
  return (
    <fieldset
      disabled={submit.isPending}
      className="mn-history-form"
      aria-label="Historical scan settings"
    >
      <p>Backfill past activity using this project’s scan settings.</p>
      {gap && (
        <Segments<HistoryInput["origin"]>
          name="History operation"
          value={origin}
          onChange={(origin) => update({ origin })}
          choices={[
            ["catch_up", "Last gap"],
            ["backfill", "Custom window"],
          ]}
        />
      )}
      <div className="mn-fields">
        {origin === "backfill" && (
          <>
            <label className="mn-field">
              Start UTC
              <DateTimePicker
                dateOnly
                value={from}
                disabledDays={{ after: subDays(parseISO(today), 1) }}
                onChange={(from) => update({ from })}
              />
            </label>
            <label className="mn-field">
              End UTC (exclusive)
              <DateTimePicker
                dateOnly
                value={until}
                disabledDays={{ after: parseISO(today) }}
                onChange={(until) => update({ until })}
              />
            </label>
          </>
        )}
        <div className="mn-field">
          Scope
          <Select
            value={kind}
            onValueChange={(value) => update({ kind: value as Kind })}
          >
            <SelectTrigger aria-label="Scope">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {policy.trace_enabled && (
                <SelectItem value="trace">Traces</SelectItem>
              )}
              {policy.session_enabled && (
                <SelectItem value="session">Sessions</SelectItem>
              )}
            </SelectContent>
          </Select>
        </div>
        <label className="mn-field">
          Event limit
          <input
            type="number"
            min={1}
            max={10000000}
            value={limit || ""}
            title="Counts the first targets in arrival order, including those already covered."
            onChange={(ev) => update({ limit: Number(ev.target.value) })}
          />
        </label>
      </div>
      <Segments
        name="Scan mode"
        value={fresh ? "fresh" : "default"}
        onChange={(mode) => update({ fresh: mode === "fresh" })}
        choices={[
          ["default", "Skip rescans"],
          ["fresh", "Include rescans"],
        ]}
      />
      {invalid ? (
        <p role="status">{invalid}</p>
      ) : quote.error ? (
        <Failure error={quote.error} retry={() => quote.refetch()} />
      ) : quote.ready && quote.data ? (
        <p role="status">
          Estimated {num(quote.data.additional_events)}{" "}
          {quote.data.additional_events === 1 ? "event" : "events"} ·{" "}
          {usd(quote.data.incremental_overage)} additional overage
        </p>
      ) : (
        <p role="status">Estimating usage…</p>
      )}
      {status.requires_approval ? (
        <p role="status">Review the current terms before starting a scan.</p>
      ) : status.state !== "RUNNING" ? (
        <p role="status">Resume Miner before authorizing history.</p>
      ) : (
        <>
          <label className="mn-check">
            <input
              type="checkbox"
              checked={accepted === fingerprint}
              disabled={!quote.ready}
              onChange={(ev) =>
                setAccepted(ev.target.checked ? fingerprint : "")
              }
            />
            <span>
              Approve up to {num(limit)} {limit === 1 ? "event" : "events"}
              {fresh ? ". Rescans count." : " at the current rate."}
            </span>
          </label>
          <button
            className="mn-btn mn-primary"
            disabled={
              submit.isPending || !quote.ready || accepted !== fingerprint
            }
            onClick={() =>
              quote.data &&
              submit.mutate({
                estimate_id: quote.data.estimate_id,
                kind,
                origin,
                start,
                end,
                fresh,
                event_limit: limit,
                accepted: true,
                expected_version: status.version,
              })
            }
          >
            {submit.isPending
              ? "Starting…"
              : origin === "catch_up"
                ? "Start catch-up"
                : "Start backfill"}
          </button>
          {submit.isError && <Failure error={submit.error} />}
        </>
      )}
    </fieldset>
  );
}
