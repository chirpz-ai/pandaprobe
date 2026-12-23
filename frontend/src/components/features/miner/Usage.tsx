import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import {
  CalendarRange,
  ChevronDown,
  History,
  Settings2,
  Square,
} from "lucide-react";
import type {
  HistoryInput,
  Kind,
  MinerApi,
  MinerUsage,
  Origin,
  Status,
} from "@/lib/api/miner";
import { queryKeys } from "@/lib/query/keys";
import { MinerSubtotal } from "./MinerSubtotal";
import { Quote } from "./Configuration";
import {
  Failure,
  Loading,
  Segments,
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
  onSettings: () => void;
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
    <>
      <div className="mn-bars" aria-label="Settled events per day in UTC">
        {series.map((v) => (
          <div
            key={v.date}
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
      <div className="mn-between mn-hint">
        <span>{date(usage.period_start)}</span>
        <span className="mn-row">
          <i className="mn-trace-key" /> Trace scans{" "}
          <i className="mn-session-key" /> Session scans
        </span>
        <span>{date(usage.period_end)}</span>
      </div>
    </>
  );
}

export function Usage(props: Props) {
  const { api, status, usage: u, onSettings } = props;
  const [origin, setOrigin] = useState<Origin | "all">("all");
  const byOrigin = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "usage", { origin }),
    enabled: origin !== "all",
    queryFn: ({ signal }) =>
      api.usage(origin === "all" ? undefined : origin, signal),
    refetchInterval: 60000,
  });
  const selected = origin === "all" ? u : byOrigin.data;
  return (
    <div className="mn-settings">
      <h2>Miner usage</h2>
      <div className="mn-between">
        <p className="mn-subtitle">
          {stamp(u.period_start)} – {stamp(u.period_end)} · This project
        </p>
        {status.can_manage && status.reason !== "project_cap" && (
          <button className="mn-btn" onClick={onSettings}>
            <Settings2 size={14} />
            Change cap
          </button>
        )}
      </div>
      <div className="mn-config">
        <div className="mn-options">
          <section>
            <div className="mn-between">
              <h3>Published events</h3>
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
            <MinerSubtotal
              traces={u.decision_trace_evals}
              sessions={u.decision_session_evals}
              total={u.total_events}
            />
          </section>
          <section>
            <div className="mn-between">
              <h3>Daily usage</h3>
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
            {origin !== "all" && (
              <p>
                {num(u.origins[origin])} events from {readable(origin)}
              </p>
            )}
            {selected ? (
              <UsageChart usage={selected} />
            ) : byOrigin.error ? (
              <Failure error={byOrigin.error} />
            ) : (
              <Loading />
            )}
          </section>
          <section>
            <h3>Processing activity</h3>
            <p>
              These counts describe work in this period. Only published scans
              contribute to the subtotal.
            </p>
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
          <HistoryPanel {...props} />
        </div>
        <div className="mn-preview">
          <div className="mn-preview-label">
            <CalendarRange size={16} />
            Forecast through {date(u.period_end)}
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
    </div>
  );
}

function HistoryPanel(props: Props) {
  const { api, status, refresh } = props;
  const [open, setOpen] = useState(false);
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
    <section>
      <h3>
        <History size={15} /> Historical scans
      </h3>
      <p>
        Resuming covers new activity. To scan missed traffic, choose a time
        range and approve a separate limit. Both types of history work use the
        project cap.
      </p>
      {status.gap_start && (
        <p>
          Last gap started {stamp(status.gap_start)}
          {status.since && status.since > status.gap_start
            ? " and ended " + stamp(status.since)
            : ""}
          .
        </p>
      )}
      {status.can_manage && (
        <button
          className="mn-btn"
          onClick={() => setOpen(!open)}
          aria-expanded={open}
        >
          Estimate a history scan <ChevronDown size={13} />
        </button>
      )}
      {open && <HistoryForm {...props} close={() => setOpen(false)} />}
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

function HistoryForm({
  api,
  status,
  refresh,
  close,
}: Props & { close: () => void }) {
  const policy = status.policy!;
  const gap = !!(
    status.gap_start &&
    status.since &&
    Date.parse(status.since) > Date.parse(status.gap_start)
  );
  const [origin, setOrigin] = useState<HistoryInput["origin"]>(
    gap ? "catch_up" : "backfill",
  );
  const [kind, setKind] = useState<Kind>(
    policy.trace_enabled ? "trace" : "session",
  );
  const [limit, setLimit] = useState(1000);
  const [from, setFrom] = useState(() =>
    isoDay(new Date(Date.now() - day * 7)),
  );
  const [until, setUntil] = useState(() => isoDay(new Date()));
  const [fresh, setFresh] = useState(false);
  const [accepted, setAccepted] = useState("");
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
  const quote = useEstimate(
    api,
    request,
    limit > 0 && limit <= 10000000 && Date.parse(start) < Date.parse(end),
  );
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
      refresh();
      close();
    },
  });
  return (
    <div className="mn-history-form">
      {gap && (
        <Segments<HistoryInput["origin"]>
          name="History operation"
          value={origin}
          onChange={setOrigin}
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
              <input
                type="date"
                value={from}
                max={until}
                onChange={(ev) => setFrom(ev.target.value)}
              />
            </label>
            <label className="mn-field">
              End UTC (exclusive)
              <input
                type="date"
                value={until}
                max={isoDay(new Date())}
                onChange={(ev) => setUntil(ev.target.value)}
              />
            </label>
          </>
        )}
        <label className="mn-field">
          Scope
          <select
            value={kind}
            onChange={(ev) => setKind(ev.target.value as Kind)}
          >
            {policy.trace_enabled && <option value="trace">Traces</option>}
            {policy.session_enabled && (
              <option value="session">Sessions</option>
            )}
          </select>
        </label>
        <label className="mn-field">
          Event limit
          <input
            type="number"
            min={1}
            max={10000000}
            value={limit || ""}
            onChange={(ev) => setLimit(Number(ev.target.value))}
          />
        </label>
      </div>
      <label className="mn-check">
        <input
          type="checkbox"
          checked={fresh}
          onChange={(ev) => setFresh(ev.target.checked)}
        />
        Fresh analysis. Previously covered targets may consume another event.
      </label>
      {quote.error ? (
        <Failure error={quote.error} />
      ) : quote.data ? (
        <p>
          Estimated {num(quote.data.additional_events)} events ·{" "}
          {usd(quote.data.incremental_overage)} incremental overage. The limit
          covers the first {num(limit)} targets in arrival order, including
          duplicates.
        </p>
      ) : (
        <p>Choose a valid window and limit for an estimate.</p>
      )}
      {status.state !== "RUNNING" ? (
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
            Approve up to {num(limit)} events at the current rate under this
            project’s evidence policy.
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
            Start history scan
          </button>
        </>
      )}
      {submit.isError && <Failure error={submit.error} />}
    </div>
  );
}
