import { useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  ArrowRight,
  Check,
  ChevronDown,
  ListChecks,
  ChartNoAxesColumn,
  Gauge,
  Clock3,
  Database,
  Info,
  LockKeyhole,
  Save,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";
import { Button } from "@/components/ui/Button";
import { CustomChecks, blocked } from "./CustomChecks";
import { queryKeys } from "@/lib/query/keys";
import type {
  Command,
  MetricDefinition,
  MinerApi,
  Policy,
  Status,
  Estimate,
} from "@/lib/api/miner";
import {
  family,
  defaultPolicy,
  MetricIcon,
  useEstimate,
  Failure,
  Loading,
  num,
  usd,
  date,
} from "./shared";

type Props = {
  api: MinerApi;
  status: Status;
  busy: boolean;
  pause?: ReactNode;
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

function Option({
  icon: Icon,
  title,
  children,
  initiallyOpen,
}: {
  icon: typeof Gauge;
  title: string;
  children: ReactNode;
  initiallyOpen?: boolean;
}) {
  return (
    <details className="mn-option" open={initiallyOpen}>
      <summary>
        <Icon size={16} />
        <span>{title}</span>
        <ChevronDown size={15} />
      </summary>
      <div className="mn-option-body">{children}</div>
    </details>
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

function normalized(policy: Policy, definitions: MetricDefinition[]): Policy {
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
  const enabled = definitions.filter(
    (d) => policy.metrics.includes(d.metric_name) && !blocked(policy, d),
  );
  const active = enabled.map((d) => d.metric_name);
  return {
    ...policy,
    trace_enabled: enabled.some((d) => d.scope === "trace"),
    session_enabled: enabled.some((d) => d.scope === "session"),
    metrics: active,
    thresholds: Object.fromEntries(
      active
        .filter((m) => policy.thresholds[m] !== undefined)
        .map((m) => [m, policy.thresholds[m]]),
    ),
  };
}

// Live samples end at midnight UTC on the server.
function periodEnded(e: Estimate) {
  return Date.parse(e.period_end) <= Date.parse(e.sample_end);
}

export function Quote({
  estimate: e,
  compact = false,
}: {
  estimate: Estimate;
  compact?: boolean;
}) {
  if (periodEnded(e))
    return (
      <p className="mn-warning" role="status">
        The billing period ended on {date(e.period_end)}. A new estimate will be
        available when the period renews.
      </p>
    );
  if (e.example)
    return (
      <p role="status" className="text-pretty">
        No estimate yet. No activity matched your settings in the last 7 days.
      </p>
    );
  return (
    <>
      {compact ? (
        <p>
          Projected usage through {date(e.period_end)} UTC · {pricing(e)}
        </p>
      ) : (
        <div className="mn-quote-head">
          <h3>Projected activity</h3>
          <p>
            {num(e.sample)} tasks observed · {date(e.sample_start)} –{" "}
            {date(e.sample_end)} UTC
          </p>
        </div>
      )}
      <dl className="mn-facts">
        <dt>Trace scans</dt>
        <dd>{num(e.trace_scans)}</dd>
        <dt>Settled session scans</dt>
        <dd>{num(e.session_scans)}</dd>
        <dt>Additional events after limits</dt>
        <dd>{num(e.additional_events)}</dd>
        {compact ? (
          <>
            <dt>Estimated additional overage</dt>
            <dd>{usd(e.incremental_overage)}</dd>
          </>
        ) : (
          <>
            <dt>Shared allowance</dt>
            <dd>{e.allowance === null ? "Unlimited" : num(e.allowance)}</dd>
            <dt>Projected baseline</dt>
            <dd>{num(e.baseline)}</dd>
            <dt>Overage without these scans</dt>
            <dd>{usd(e.overage_without)}</dd>
            <dt>Overage with these scans</dt>
            <dd>{usd(e.overage_with)}</dd>
          </>
        )}
      </dl>
      {!compact && (
        <>
          <div className="mn-price">
            <span>Estimated additional overage</span>
            <strong>+{usd(e.incremental_overage)}</strong>
          </div>
          <p className="mn-hint">{pricing(e)}</p>
        </>
      )}
    </>
  );
}

function pricing(e: Estimate) {
  if (e.plan === "DEVELOPMENT")
    return "Local Development uses your own provider key. PandaProbe does not invoice you.";
  if (e.plan === "ENTERPRISE")
    return "Your organization’s contract terms apply.";
  return usd(e.unit_price) + " per event above the shared allowance.";
}

function approvalText(plan: string | undefined, policy: Policy) {
  const sharing = "I approve sharing selected data with Gemini and accept ";
  if (!plan) return sharing + "the applicable charges.";
  if (plan === "DEVELOPMENT")
    return (
      sharing +
      (policy.uncapped
        ? "uncapped provider charges."
        : "charges on my provider account.")
    );
  if (policy.uncapped)
    return (
      sharing +
      (plan === "ENTERPRISE"
        ? "contract charges without a project cap."
        : "uncapped pay-as-you-go charges.")
    );
  const cap = policy.cap ? num(policy.cap) + "-event " : "";
  return `I approve sharing data with Gemini and accept overages up to the ${cap}project cap.`;
}

// Wrapped consent and pending-scan notices change how much of the form is covered.
function observeApprovalBar(bar: HTMLDivElement | null) {
  if (!bar || typeof ResizeObserver === "undefined") return;
  const form = bar.closest("form");
  const observer = new ResizeObserver(() => {
    form?.style.setProperty("--approval-height", `${bar.offsetHeight}px`);
  });
  observer.observe(bar);
  return () => observer.disconnect();
}

function PolicyEditor({
  api,
  initial,
  definitions,
  status,
  busy,
  error,
  onSave,
  pause,
}: Props & { initial: Policy; definitions: MetricDefinition[] }) {
  const [draft, setDraft] = useState(initial);
  const [cap, setCap] = useState(initial.cap ?? defaultPolicy.cap);
  const [accepted, setAccepted] = useState("");
  const policy = normalized(draft, definitions);
  const selected = definitions.filter((d) =>
    policy.metrics.includes(d.metric_name),
  );
  const needsPlan = selected.some((d) => d.requires.includes("plan"));
  const needsSteps = selected.some((d) => d.requires.includes("steps"));
  const automatic = policy.mode === "automatic";
  const enabled = policy.trace_enabled || policy.session_enabled;
  const valid =
    enabled &&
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
  const quote = useEstimate(api, { policy }, valid);
  const e = quote.data;
  const expired = !!e && periodEnded(e);
  const fingerprint = JSON.stringify([
    policy,
    status.version,
    status.required_consent,
    status.requires_approval,
    e?.estimate_id,
  ]);
  const update = (values: Partial<Policy>) =>
    setDraft((prev) => ({ ...prev, ...values }));
  function choose(mode: Policy["mode"]) {
    if (draft.mode === mode) return;
    update({
      mode,
      metrics:
        mode === "custom" && !draft.metrics.length
          ? definitions
              .filter(
                (d) =>
                  d.automatic && (d.scope === "trace" || draft.session_enabled),
              )
              .map((d) => d.metric_name)
          : draft.metrics,
    });
  }
  const first = !status.activated_at;
  const ready =
    status.can_manage &&
    !busy &&
    status.pending === 0 &&
    quote.ready &&
    !expired &&
    accepted === fingerprint;
  return (
    <div className="mn-setup">
      <form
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
            <h2 className="mn-mode-heading">Check mode</h2>
            <div
              className="mn-mode-picker"
              role="group"
              aria-label="Check mode"
            >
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
                        <Sparkles size={16} /> Default{" "}
                        <small>Recommended</small>
                      </>
                    ) : (
                      <>
                        <SlidersHorizontal size={16} /> Custom
                        <small className="mn-mode-count">
                          {definitions.length} checks
                        </small>
                      </>
                    )}
                    {policy.mode === mode && <Check size={14} />}
                  </strong>
                  <span>
                    {mode === "automatic"
                      ? "Run up to six core checks."
                      : `Choose from ${definitions.length} checks.`}
                  </span>
                </button>
              ))}
            </div>
            {!automatic && (
              <CustomChecks
                definitions={definitions}
                draft={draft}
                policy={policy}
                update={update}
              />
            )}
          </section>
          {automatic && (
            <Option icon={ListChecks} title="Default checks">
              <CheckField
                title="Check settled sessions"
                description="Each session scan uses one event. Session paths are always free."
                checked={draft.session_enabled}
                onChange={(session_enabled) => update({ session_enabled })}
              />
              {definitions
                .filter((d) => d.automatic)
                .map((d) => (
                  <div className="mn-check-info" key={d.metric_name}>
                    <MetricIcon metric={d.metric_name} />
                    <div>
                      {family[d.metric_name].name}
                      <p>
                        {blocked(policy, d) ??
                          (d.scope === "session" && !policy.session_enabled
                            ? "Session checks disabled"
                            : d.guidance)}
                      </p>
                    </div>
                  </div>
                ))}
            </Option>
          )}
          {!automatic && (
            <Option icon={Clock3} title="Traffic and timing">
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
            </Option>
          )}
          <Option icon={ShieldCheck} title="Evidence and privacy">
            <p>
              Miner uses user requests and visible replies. Remove sensitive
              free text at the source.
            </p>
            {(needsPlan || needsSteps) && (
              <p>
                {needsPlan &&
                  "Miner shares the recorded public plan when available. "}
                {needsSteps &&
                  "Miner also shares ordered step types, statuses and links between steps. It skips execution checks if a required step is withheld."}
              </p>
            )}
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
                    ...(needsPlan
                      ? { plan: ["Check availability", "Reserve a room"] }
                      : {}),
                    ...(needsSteps
                      ? { steps: [{ kind: "LLM", status: "OK", handle: "E1" }] }
                      : {}),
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
                This example uses synthetic data. PandaProbe stores scores,
                probabilities and references to your traces.
              </p>
            </details>
          </Option>
          <Option
            icon={Gauge}
            title="Project event cap"
            initiallyOpen={status.reason === "project_cap"}
          >
            <p>
              Each completed trace or session scan uses one event across all
              checks. Ingestion and manual evaluations count separately.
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
                description="Continue scanning at your plan’s rate."
                checked={draft.uncapped}
                onChange={(uncapped) =>
                  update({ uncapped, cap: uncapped ? null : cap })
                }
              />
            </div>
            {e?.example && !expired && <p>{pricing(e)}</p>}
            {e && !expired && !draft.uncapped && cap !== e.recommended_cap && (
              <button
                type="button"
                className="mn-link"
                onClick={() => {
                  setCap(e.recommended_cap);
                  update({ cap: e.recommended_cap });
                }}
              >
                Use {e.example ? "default" : "recommended"} cap of{" "}
                {num(e.recommended_cap)}
              </button>
            )}
          </Option>
          {quote.isError ? (
            <Failure error={quote.error} retry={() => quote.refetch()} />
          ) : expired ? (
            <Option
              icon={ChartNoAxesColumn}
              title="Usage estimate"
              initiallyOpen
            >
              <div className="mn-period-ended" role="status">
                <span>
                  {e.plan === "DEVELOPMENT"
                    ? "The local Development period"
                    : "The billing period"}{" "}
                  ended on {date(e.period_end)}.{" "}
                  {first ? "Activation" : "Saving changes"} requires a current
                  period.
                </span>
                <button
                  type="button"
                  className="mn-btn"
                  disabled={quote.isFetching}
                  onClick={() => quote.refetch()}
                >
                  Refresh
                </button>
              </div>
            </Option>
          ) : (
            <Option icon={ChartNoAxesColumn} title="Usage estimate">
              {!valid ? (
                <p className="mn-warning">
                  Review the selected checks and limits.
                </p>
              ) : !e ? (
                <Loading>Estimating usage…</Loading>
              ) : (
                <Quote estimate={e} compact />
              )}
            </Option>
          )}
        </fieldset>
        <div className="mn-approval" ref={observeApprovalBar}>
          {status.can_manage ? (
            <>
              {status.pending > 0 && (
                <p className="mn-warning" role="status">
                  <span>
                    {pause ? "Pause Miner and let" : "Wait for"}{" "}
                    {num(status.pending)} authorized{" "}
                    {status.pending === 1 ? "scan" : "scans"}{" "}
                    {pause ? "finish" : "to finish"} before saving changes.
                  </span>
                  {pause}
                </p>
              )}
              {!!error && <Failure error={error} />}
              <div>
                <CheckField
                  title={approvalText(e?.plan, policy)}
                  checked={accepted === fingerprint}
                  onChange={(on) => setAccepted(on ? fingerprint : "")}
                  disabled={!quote.ready || expired || busy}
                />
                {!first && (
                  <p className="mn-settings-note">
                    <Info size={14} />
                    Scope changes cancel queued scans.
                    {(!automatic || initial.mode === "custom") &&
                      " New thresholds apply to saved results for free."}
                  </p>
                )}
              </div>
              <Button type="submit" disabled={!ready}>
                {!first && <Save size={15} />}
                {busy ? "Saving…" : first ? "Activate Miner" : "Save settings"}
                {first && <ArrowRight size={15} />}
              </Button>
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
