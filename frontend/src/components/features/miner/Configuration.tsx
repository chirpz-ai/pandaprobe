import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  ArrowRight,
  Check,
  ChevronDown,
  CircleHelp,
  Database,
  LockKeyhole,
  Orbit,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";
import { queryKeys } from "@/lib/query/keys";
import type {
  Command,
  Metric,
  MetricDefinition,
  MinerApi,
  Policy,
  Status,
  Estimate,
} from "@/lib/api/miner";
import {
  family,
  metrics,
  defaultPolicy,
  MetricIcon,
  useEstimate,
  Failure,
  Loading,
  num,
  usd,
  date,
  readable,
} from "./shared";

type Props = {
  api: MinerApi;
  status: Status;
  busy: boolean;
  error: unknown;
  onSave: (command: Command) => void;
};

export function Configuration(props: Props) {
  const { api, status } = props;
  const definitions = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "metrics"),
    queryFn: ({ signal }) => api.metrics(signal),
    staleTime: 300000,
  });
  const defaults = {
    ...defaultPolicy,
    requests_per_minute: status.organization_throughput.requests_per_minute,
  };
  const first = useEstimate(api, { policy: defaults }, !status.policy);
  if (definitions.isError || (!status.policy && first.isError))
    return (
      <Failure
        error={definitions.error ?? first.error}
        retry={() => {
          void definitions.refetch();
          if (!status.policy) void first.refetch();
        }}
      />
    );
  if (!definitions.data || (!status.policy && !first.data))
    return <Loading>Checking local activity…</Loading>;
  return (
    <PolicyEditor
      {...props}
      initial={
        status.policy ?? {
          ...defaults,
          cap: Math.min(2000000000, first.data!.recommended_cap),
        }
      }
      definitions={definitions.data.items}
    />
  );
}

function CheckField({
  title,
  description,
  checked,
  onChange,
  disabled,
}: {
  title: ReactNode;
  description?: string;
  checked: boolean;
  onChange: (on: boolean) => void;
  disabled?: boolean;
}) {
  return (
    <label className="mn-check">
      <input
        type="checkbox"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span>
        {title}
        {description && <small>{description}</small>}
      </span>
    </label>
  );
}

function ListField({
  label,
  values,
  onChange,
}: {
  label: string;
  values: string[];
  onChange: (next: string[]) => void;
}) {
  return (
    <label className="mn-field">
      {label}
      <input
        defaultValue={values.join(", ")}
        placeholder="Comma separated"
        maxLength={2048}
        onChange={(e) =>
          onChange([
            ...new Set(
              e.target.value
                .split(",")
                .map((x) => x.trim())
                .filter(Boolean),
            ),
          ])
        }
      />
    </label>
  );
}

function available(policy: Policy, metric: Metric) {
  if (metric === "faithfulness" && !policy.share_retrieval)
    return "Requires retrieval sharing";
  if (
    ["tool_correctness", "argument_correctness"].includes(metric) &&
    !policy.share_tools
  )
    return "Requires tool sharing";
  return null;
}

function normalized(policy: Policy): Policy {
  if (policy.mode === "automatic") {
    return {
      ...defaultPolicy,
      requests_per_minute: policy.requests_per_minute,
      uncapped: policy.uncapped,
      cap: policy.cap,
      session_enabled: policy.session_enabled,
      excluded_tags: policy.excluded_tags,
      excluded_tools: policy.excluded_tools,
      excluded_fields: policy.excluded_fields ?? [],
      share_tools: policy.share_tools,
      share_retrieval: policy.share_retrieval,
    };
  }
  const active = metrics.filter(
    (m) => policy.metrics.includes(m) && !available(policy, m),
  );
  return {
    ...policy,
    trace_enabled: active.some((m) => m !== "conversation_completeness"),
    session_enabled: active.includes("conversation_completeness"),
    metrics: active,
    thresholds: Object.fromEntries(
      active
        .filter((m) => policy.thresholds[m] !== undefined)
        .map((m) => [m, policy.thresholds[m]]),
    ),
  };
}

export function Quote({
  estimate: e,
  editable = false,
}: {
  estimate: Estimate;
  editable?: boolean;
}) {
  return (
    <>
      <div className="mn-quote-head">
        <h3>{e.example ? "Example volume" : "Projected activity"}</h3>
        <p>
          {e.example
            ? "No eligible activity from " +
              date(e.sample_start) +
              " to " +
              date(e.sample_end) +
              " UTC. " +
              (editable
                ? "Adjust the full-period example below."
                : "This example uses illustrative volumes until a complete day of activity is available.")
            : num(e.sample) +
              " tasks observed · " +
              date(e.sample_start) +
              " – " +
              date(e.sample_end) +
              " UTC"}
        </p>
      </div>
      <dl className="mn-facts">
        <dt>Trace scans</dt>
        <dd>{num(e.trace_scans)}</dd>
        <dt>Settled sessions</dt>
        <dd>{num(e.session_scans)}</dd>
        <dt>Additional events after cap</dt>
        <dd>{num(e.additional_events)}</dd>
        <dt>Shared allowance</dt>
        <dd>{e.allowance === null ? "Unlimited" : num(e.allowance)}</dd>
        <dt>Projected baseline</dt>
        <dd>{num(e.baseline)}</dd>
        <dt>Overage without these scans</dt>
        <dd>{usd(e.overage_without)}</dd>
        <dt>Overage with these scans</dt>
        <dd>{usd(e.overage_with)}</dd>
      </dl>
      <div className="mn-price">
        <span>Estimated additional overage</span>
        <strong>+{usd(e.incremental_overage)}</strong>
      </div>
      <details className="mn-projection">
        <summary>How we estimated usage</summary>
        <dl className="mn-facts">
          <dt>Full period before limits</dt>
          <dd>{num(e.full_period_events)}</dd>
          {!e.example && (
            <>
              <dt>Days with activity</dt>
              <dd>{e.observed_days} of 7</dd>
              <dt>Eligible traces in sample</dt>
              <dd>{num(e.sample_eligible_traces ?? 0)}</dd>
              <dt>Settled sessions in sample</dt>
              <dd>{num(e.sample_eligible_sessions ?? 0)}</dd>
              <dt>Likely reopens in sample</dt>
              <dd>{num(e.sample_reopens ?? 0)}</dd>
            </>
          )}
        </dl>
        {e.daily_volume_scenarios && (
          <p>
            Repeating the quietest or busiest day through the reset would add
            about {num(e.daily_volume_scenarios[0])}–
            {num(e.daily_volume_scenarios[1])} events after limits. Actual usage
            can fall outside this range.
          </p>
        )}
        {!e.example && e.observed_days < 4 && (
          <p className="mn-warning">
            Only a few days of activity are available. Check your cap as traffic
            grows.
          </p>
        )}
        <p>
          The baseline includes the organization’s existing activity,
          reservations for this project and expected other usage. Both forecasts
          use the same shared allowance.
        </p>
      </details>
      <p className="mn-hint">
        {e.plan === "DEVELOPMENT"
          ? "Local Development uses your own provider key."
          : e.plan === "ENTERPRISE"
            ? "Your organization’s contract terms apply."
            : usd(e.unit_price) + " per event above the shared allowance."}{" "}
        {e.assumptions}
      </p>
    </>
  );
}

function PolicyEditor({
  api,
  initial,
  definitions,
  status,
  busy,
  error,
  onSave,
}: Props & { initial: Policy; definitions: MetricDefinition[] }) {
  const [draft, setDraft] = useState(initial);
  const [cap, setCap] = useState(initial.cap ?? 10000);
  const [exampleTraces, setExampleTraces] = useState("10000");
  const [exampleSessions, setExampleSessions] = useState("1000");
  const [accepted, setAccepted] = useState("");
  const policy = normalized(draft);
  const automatic = policy.mode === "automatic";
  const enabled = policy.trace_enabled || policy.session_enabled;
  const volumes = [
    policy.trace_enabled ? exampleTraces : "0",
    policy.session_enabled ? exampleSessions : "0",
  ];
  const validVolumes = volumes.every(
    (v) =>
      v !== "" &&
      Number.isInteger(Number(v)) &&
      Number(v) >= 0 &&
      Number(v) <= 1e9,
  );
  const valid =
    enabled &&
    validVolumes &&
    (policy.uncapped ||
      (Number.isInteger(policy.cap) &&
        Number(policy.cap) > 0 &&
        Number(policy.cap) <= 2e9)) &&
    Number.isInteger(policy.requests_per_minute) &&
    policy.requests_per_minute > 0 &&
    policy.requests_per_minute <=
      status.organization_throughput.requests_per_minute &&
    policy.trace_quiet_seconds >= 1 &&
    policy.trace_quiet_seconds <= 300 &&
    policy.session_quiet_seconds >= 60 &&
    policy.session_quiet_seconds <= 86400;
  const quote = useEstimate(
    api,
    {
      policy,
      example_traces: Number(volumes[0]),
      example_sessions: Number(volumes[1]),
    },
    valid,
  );
  const e = quote.data;
  const fingerprint = JSON.stringify([
    policy,
    status.version,
    status.required_consent,
    status.requires_approval,
    e?.estimate_id,
    exampleTraces,
    exampleSessions,
  ]);
  const update = (values: Partial<Policy>) =>
    setDraft((prev) => ({ ...prev, ...values }));
  function choose(mode: Policy["mode"]) {
    if (draft.mode === mode) return;
    update({
      mode,
      metrics:
        mode === "custom" && !draft.metrics.length
          ? metrics.filter(
              (m) => m !== "conversation_completeness" || draft.session_enabled,
            )
          : draft.metrics,
    });
  }
  const first = !status.activated_at;
  const ready =
    status.can_manage &&
    status.enabled &&
    !busy &&
    status.pending === 0 &&
    quote.ready &&
    accepted === fingerprint;
  return (
    <div className="mn-settings">
      <div>
        <h2>
          {first
            ? "Find recurring failures as traces arrive"
            : "Miner settings"}
        </h2>
        <p className="mn-subtitle">
          {first
            ? "Miner checks finished traces and settled conversations in the background. Each flag links to the original execution so you can investigate it."
            : "New settings apply to future work in this project. Threshold changes also update retained scores at no charge."}
        </p>
      </div>
      <form
        className="mn-config"
        onSubmit={(ev) => {
          ev.preventDefault();
          if (ready && e)
            onSave({
              estimate_id: e.estimate_id,
              action: first ? "start" : "configure",
              policy,
              expected_version: status.version,
              consent: {
                ...status.required_consent,
                allow_egress: true,
                accept_overage: true,
              },
            });
        }}
      >
        <fieldset disabled={!status.can_manage || busy} className="mn-options">
          <section>
            <h3>How should Miner check this project?</h3>
            <div className="mn-mode-picker">
              {(["automatic", "custom"] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  aria-pressed={mode === policy.mode}
                  onClick={() => choose(mode)}
                >
                  <strong>
                    {mode === "automatic" ? (
                      <>
                        <Sparkles size={16} /> Automatic{" "}
                        <small>Recommended</small>
                      </>
                    ) : (
                      <>
                        <SlidersHorizontal size={16} /> Custom
                      </>
                    )}
                    {policy.mode === mode && <Check size={14} />}
                  </strong>
                  <span>
                    {mode === "automatic"
                      ? "Choose checks from the evidence in each execution."
                      : "Pick checks, thresholds, traffic and processing limits."}
                  </span>
                </button>
              ))}
            </div>
            {automatic ? (
              <>
                <CheckField
                  title="Check settled sessions"
                  description="One additional event per completed session scan. Session connections are free with or without this option."
                  checked={draft.session_enabled}
                  onChange={(session_enabled) => update({ session_enabled })}
                />
                <details>
                  <summary>
                    <CircleHelp size={14} /> Which checks can run?{" "}
                    <ChevronDown size={13} />
                  </summary>
                  {definitions.map((d) => (
                    <div className="mn-check-info" key={d.metric_name}>
                      <MetricIcon metric={d.metric_name} />
                      <div>
                        {family[d.metric_name].name}
                        <p>
                          {available(policy, d.metric_name) ??
                            (d.scope === "session" && !policy.session_enabled
                              ? "Session checks disabled"
                              : "Requires " + readable(d.requires.join(", ")))}
                        </p>
                      </div>
                    </div>
                  ))}
                </details>
              </>
            ) : (
              <div className="mn-check-list">
                {definitions.map((d) => {
                  const m = d.metric_name;
                  const reason = available(policy, m);
                  return (
                    <div className="mn-check-item" key={m}>
                      <CheckField
                        disabled={!!reason}
                        checked={policy.metrics.includes(m)}
                        title={
                          <span className="mn-row">
                            <MetricIcon metric={m} />
                            {family[m].name}
                          </span>
                        }
                        description={
                          reason ??
                          (d.scope === "trace" ? "Trace" : "Session") +
                            " · " +
                            readable(d.requires.join(", "))
                        }
                        onChange={(yes) =>
                          update({
                            metrics: yes
                              ? [...draft.metrics, m]
                              : draft.metrics.filter((x) => x !== m),
                          })
                        }
                      />
                      <label className="mn-field">
                        Threshold
                        <input
                          type="number"
                          aria-label={family[m].name + " threshold"}
                          min={0}
                          max={1}
                          step={0.01}
                          disabled={!policy.metrics.includes(m)}
                          value={policy.thresholds[m] ?? d.threshold}
                          onChange={(ev) =>
                            update({
                              thresholds: {
                                ...draft.thresholds,
                                [m]: Number(ev.target.value),
                              },
                            })
                          }
                        />
                      </label>
                    </div>
                  );
                })}
                {!enabled && (
                  <p className="mn-warning">
                    Select at least one available check.
                  </p>
                )}
              </div>
            )}
          </section>
          {!automatic && (
            <section>
              <h3>Traffic and timing</h3>
              <p className="mn-hint">
                Projects share up to{" "}
                {num(status.organization_throughput.requests_per_minute)}{" "}
                requests and{" "}
                {num(status.organization_throughput.input_tokens_per_minute)}{" "}
                input tokens per minute across this organization.
              </p>
              <div className="mn-fields">
                <ListField
                  label="Environments"
                  values={draft.environments}
                  onChange={(environments) => update({ environments })}
                />
                <ListField
                  label="Required tags"
                  values={draft.tags}
                  onChange={(tags) => update({ tags })}
                />
                {(
                  [
                    ["Trace quiet time (s)", "trace_quiet_seconds", 1, 300],
                    [
                      "Session quiet time (s)",
                      "session_quiet_seconds",
                      60,
                      86400,
                    ],
                    [
                      "Requests per minute",
                      "requests_per_minute",
                      1,
                      status.organization_throughput.requests_per_minute,
                    ],
                    ["Session reopens", "max_reopens", 0, 20],
                  ] as const
                ).map(([label, key, min, max]) => (
                  <label key={key} className="mn-field">
                    {label}
                    <input
                      type="number"
                      min={min}
                      max={max}
                      required
                      value={draft[key]}
                      onChange={(ev) =>
                        update({ [key]: Number(ev.target.value) })
                      }
                    />
                  </label>
                ))}
              </div>
              {policy.session_enabled && (
                <CheckField
                  title="Trust explicit session closure"
                  description="Use only if your app sets miner.session_closed to true on the final turn. Otherwise Miner waits for inactivity."
                  checked={draft.trust_session_close}
                  onChange={(trust_session_close) =>
                    update({ trust_session_close })
                  }
                />
              )}
            </section>
          )}
          <section>
            <h3>
              <ShieldCheck size={15} /> Evidence and privacy
            </h3>
            <p>
              Selected user requests and visible replies go to the paid Gemini
              Decision 2 API. PandaProbe keeps probabilities, checks and
              references to your original traces. Sensitive fields are filtered
              before dispatch. Exclude sensitive workflows explicitly.
            </p>
            <div className="mn-fields">
              <CheckField
                title="Tool calls and results"
                checked={draft.share_tools}
                onChange={(share_tools) => update({ share_tools })}
              />
              <CheckField
                title="Retrieved passages"
                checked={draft.share_retrieval}
                onChange={(share_retrieval) => update({ share_retrieval })}
              />
              <ListField
                label="Excluded tags"
                values={draft.excluded_tags}
                onChange={(excluded_tags) => update({ excluded_tags })}
              />
              <ListField
                label="Excluded tools"
                values={draft.excluded_tools}
                onChange={(excluded_tools) => update({ excluded_tools })}
              />
              <ListField
                label="Excluded JSON fields"
                values={draft.excluded_fields ?? []}
                onChange={(excluded_fields) => update({ excluded_fields })}
              />
              <p>
                Field exclusions apply at any depth. Free text may still contain
                private information. Exclude sensitive traces at the source.
              </p>
            </div>
            <details>
              <summary>
                <Database size={14} /> Example of shared evidence{" "}
                <ChevronDown size={13} />
              </summary>
              <pre>
                {JSON.stringify(
                  {
                    input: "Reserve a room for [redacted]",
                    ...(draft.share_tools
                      ? {
                          tools_called: [
                            {
                              name: "reserve_hotel",
                              output: { status: "rejected" },
                            },
                          ],
                        }
                      : {}),
                    actual_output: "Your booking is confirmed.",
                  },
                  null,
                  2,
                )}
              </pre>
              <p>
                This synthetic trace illustrates selected fields. The preview
                uses local metadata and sends no traces to Gemini.
              </p>
            </details>
          </section>
          <section>
            <h3>Project event cap</h3>
            <p>
              The cap covers both types of Miner scans through{" "}
              {e ? date(e.period_end) : "the end of this period"}. Ingestion and
              manual evaluations are billed separately.
            </p>
            <div className="mn-fields">
              <label className="mn-field">
                Events per billing period
                <input
                  type="number"
                  required
                  min="1"
                  max="2000000000"
                  disabled={draft.uncapped}
                  value={cap || ""}
                  onChange={(ev) => {
                    const next = Number(ev.target.value);
                    setCap(next);
                    update({ cap: next });
                  }}
                />
              </label>
              <CheckField
                title="No project cap"
                description="Continue at the agreed overage rate."
                checked={draft.uncapped}
                onChange={(uncapped) =>
                  update({ uncapped, cap: uncapped ? null : cap })
                }
              />
            </div>
            {e && !draft.uncapped && (
              <button
                type="button"
                className="mn-link"
                onClick={() => {
                  setCap(e.recommended_cap);
                  update({ cap: e.recommended_cap });
                }}
              >
                Use recommended cap of {num(e.recommended_cap)}
              </button>
            )}
          </section>
        </fieldset>
        <div className="mn-preview">
          <div className="mn-preview-label">
            <Orbit size={16} /> Usage preview{" "}
            {e && <span>Through {date(e.period_end)}</span>}
          </div>
          {!validVolumes ? (
            <p className="mn-warning" role="alert">
              Enter whole example volumes between 0 and 1,000,000,000.
            </p>
          ) : !valid ? (
            <p className="mn-warning">Review the selected checks and limits.</p>
          ) : quote.isError ? (
            <Failure error={quote.error} retry={() => quote.refetch()} />
          ) : !e || quote.isPlaceholderData ? (
            <Loading>Estimating usage…</Loading>
          ) : (
            <Quote estimate={e} editable />
          )}
          {e?.example && (
            <div className="mn-fields">
              <label className="mn-field">
                Example traces
                <input
                  type="number"
                  min={0}
                  max={1e9}
                  value={volumes[0]}
                  disabled={!policy.trace_enabled}
                  onChange={(ev) => setExampleTraces(ev.target.value)}
                />
              </label>
              <label className="mn-field">
                Example sessions
                <input
                  type="number"
                  min={0}
                  max={1e9}
                  value={volumes[1]}
                  disabled={!policy.session_enabled}
                  onChange={(ev) => setExampleSessions(ev.target.value)}
                />
              </label>
            </div>
          )}
          <p className="mn-hint">
            On Startup, 95,000 other events plus 10,000 Miner scans exceed the
            100,000 shared events by 5,000. At $0.004 per extra event, that adds
            $20.
          </p>
          {status.can_manage ? (
            <>
              <CheckField
                title={
                  "I approve sharing this evidence with Gemini and accept " +
                  (policy.uncapped
                    ? "uncapped pay-as-you-go usage."
                    : `overage charges up to the project cap of ${num(cap)} Miner events each billing period.`)
                }
                checked={accepted === fingerprint}
                onChange={(on) => setAccepted(on ? fingerprint : "")}
                disabled={!quote.ready || busy}
              />
              {status.pending > 0 && (
                <p className="mn-warning" role="status">
                  Pause Miner and let {num(status.pending)} authorized{" "}
                  {status.pending === 1 ? "scan finish" : "scans finish"} before
                  saving changes.
                </p>
              )}
              {!!error && <Failure error={error} />}
              <button
                type="submit"
                disabled={!ready}
                className="mn-btn mn-primary"
              >
                {busy ? "Saving…" : first ? "Activate Miner" : "Save settings"}{" "}
                <ArrowRight size={15} />
              </button>
              <p className="mn-hint">
                {first
                  ? "Only new activity will be scanned. You can pause at any time."
                  : "Scope changes cancel unstarted work. Existing history requires a separate approval."}
              </p>
            </>
          ) : (
            <p className="mn-warning">
              <LockKeyhole size={15} />
              An organization admin or owner can activate Miner.
            </p>
          )}
        </div>
      </form>
    </div>
  );
}
