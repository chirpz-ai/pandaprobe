import { useId, useState } from "react";
import { useInfiniteQuery, useMutation, useQuery } from "@tanstack/react-query";
import {
  ArrowLeft,
  ArrowUpRight,
  Check,
  ChevronRight,
  Focus,
  GitMerge,
  Inbox as InboxIcon,
  TriangleAlert,
  UserRoundCheck,
  X,
} from "lucide-react";
import { queryKeys } from "@/lib/query/keys";
import { Button } from "@/components/ui/Button";
import { Skeleton } from "@/components/ui/Skeleton";
import { listMembers } from "@/lib/api/organizations";
import type {
  Issue,
  IssueDetail,
  InboxLane,
  MinerApi,
  Review,
  View,
} from "@/lib/api/miner";
import { ExplorerSelect } from "./ExploreControls";
import {
  colors,
  date,
  Failure,
  family,
  MetricIcon,
  Loading,
  num,
  percent,
  readable,
  stamp,
} from "./shared";

type Props = {
  api: MinerApi;
  view: View;
  issues: Issue[];
  flagged: number;
  lane: InboxLane;
  setLane: (value: InboxLane) => void;
  next?: () => void;
  loading: boolean;
  error: unknown;
  refresh: () => void;
  focus?: Issue;
  select: (item?: Issue) => void;
  hover: (id?: string) => void;
  inspect: (id: number) => void;
  isolate: (issue: Issue) => void;
};

function ReleaseComparison({ issue }: { issue: IssueDetail }) {
  const c = issue.comparison;
  const hours = (c.duration_seconds ?? 0) / 3600;
  const duration =
    hours >= 1 ? hours.toFixed(1) + " h" : Math.floor(hours * 60) + " min";
  return (
    <>
      <p>
        Scoring bundle {issue.comparison_spec.slice(0, 8)} · Policy{" "}
        {issue.comparison_policy_version}
      </p>
      {c.recurrence && c.recurrence !== "unknown" && (
        <p>
          <strong>
            {
              {
                awaiting_verification:
                  "Awaiting verification. The new release needs comparable traffic.",
                observed: "This issue recurred in the matched window.",
                none_observed:
                  "No recurrence observed in the matched window. Verify the fix independently.",
                new_signal: "New signal in the matched window.",
              }[c.recurrence]
            }
          </strong>
        </p>
      )}
      {c.status === "comparable" ? (
        <>
          <h4>At matching release age</h4>
          <p>
            {c.current} · {percent(c.current_rate)} vs {c.baseline} ·{" "}
            {percent(c.standardized_baseline_rate)}
            {c.dimensions.length ? " adjusted to current mix" : ""}
          </p>
          <p>
            <strong>{c.excess_flags?.toFixed(1)} estimated excess flags</strong>{" "}
            across {num(c.current_matched)} current and{" "}
            {num(c.baseline_matched)} earlier scans. Both windows span{" "}
            {duration} from{" "}
            {c.age_start_seconds
              ? (c.age_start_seconds / 3600).toFixed(1) + " h after"
              : ""}{" "}
            first observed traffic.
          </p>
          {!c.dimensions.length && <p>Language and segment mix unavailable.</p>}
        </>
      ) : (
        <p>
          {
            {
              missing_baseline:
                "Needs another tagged release with the same scoring policy.",
              insufficient_window:
                "Insufficient overlapping release age. Raw counts are shown above.",
              insufficient_support:
                "Too few comparable scans to estimate excess flags.",
              too_many_segments:
                "Too many traffic segments for a reliable comparison.",
            }[c.status]
          }
        </p>
      )}
      {c.mix_shift && (
        <p className="mn-row">
          <TriangleAlert size={13} /> Traffic mix changed across{" "}
          {c.dimensions.join(" and ")} groups.
        </p>
      )}
    </>
  );
}

export function Inbox(props: Props) {
  const { focus, issues, loading, error, next, refresh, hover, select } = props;
  const helpId = useId();
  const countHelp = `Affected / eligible for this check. A ${props.view.kind} can appear in multiple issues.`;
  return (
    <section className="mn-inbox" aria-label="Issue inbox">
      {focus ? (
        <IssueView key={focus.id} {...props} focus={focus} />
      ) : (
        <>
          <div className="mn-inbox-head mn-between">
            <h3>
              <InboxIcon size={15} />
              Issue inbox{" "}
              {!loading && (
                <span>
                  {issues.length}
                  {next ? "+" : ""}
                </span>
              )}
            </h3>
            <ExplorerSelect<InboxLane>
              name="Issue inbox filter"
              title="Sorted by affected targets, severity and review status"
              value={props.lane}
              onChange={props.setLane}
              choices={[
                ["active", "By impact"],
                ["severe", "High severity"],
                ["singletons", "Rare severe"],
                ["unclassified", "Unclassified"],
                ["reviewing", "Under review"],
                ["quiet", "Set aside"],
                ["all", "All issues"],
              ]}
            />
          </div>
          {error ? (
            <Failure error={error} retry={refresh} />
          ) : loading ? (
            <div className="mn-inbox-list" role="status">
              <span className="sr-only">Loading issues…</span>
              {Array.from({ length: 4 }, (_, i) => (
                <div key={i} className="space-y-3 p-4">
                  <Skeleton className="h-2 w-1/3 motion-reduce:animate-none" />
                  <Skeleton className="h-3 w-3/4 motion-reduce:animate-none" />
                  <Skeleton className="h-2 w-1/2 motion-reduce:animate-none" />
                </div>
              ))}
            </div>
          ) : !issues.length ? (
            <div className="mn-blank">
              <Check size={22} />
              <strong>
                {!props.flagged || props.lane === "all"
                  ? "No flags in this view"
                  : "No matching issues"}
              </strong>
              <p>
                {!props.flagged || props.lane === "all"
                  ? "Check coverage to see which executions were assessed."
                  : "Check coverage or include issues that were set aside."}
              </p>
              {!!props.flagged && props.lane !== "all" && (
                <button className="mn-btn" onClick={() => props.setLane("all")}>
                  Show all issues
                </button>
              )}
            </div>
          ) : (
            <div className="mn-inbox-list">
              <span id={helpId} hidden>
                {countHelp}
              </span>
              {issues.map((item) => (
                <button
                  key={item.id}
                  className="mn-issue-row"
                  aria-describedby={helpId}
                  style={colors(item.family)}
                  onPointerEnter={() => hover(item.id)}
                  onPointerLeave={() => hover()}
                  onFocus={() => hover(item.id)}
                  onBlur={() => hover()}
                  onClick={() => {
                    hover();
                    select(item);
                  }}
                >
                  <span className="mn-issue-rubric">
                    <MetricIcon metric={item.family} size={13} />
                    {family[item.family].name}
                    {item.assignee_membership_id && (
                      <UserRoundCheck size={13} aria-label="Assigned" />
                    )}
                    {item.severity === 3 && (
                      <TriangleAlert aria-label="High severity" size={12} />
                    )}
                    <span>
                      {item.high_impact_singleton
                        ? "Severe · 1 case"
                        : readable(item.status)}
                    </span>
                  </span>
                  <strong>{item.label}</strong>
                  <span className="mn-issue-meta">
                    <span
                      className="mn-issue-scope"
                      title={
                        item.workflow + " · " + (item.environment ?? "Untagged")
                      }
                    >
                      <span>{item.workflow}</span>
                      <span>{item.environment ?? "Untagged"}</span>
                    </span>
                    <span title={countHelp}>
                      {num(item.affected)} / {num(item.eligible)}
                    </span>
                    <b>{percent(item.rate)}</b>
                  </span>
                  <span className="mn-share">
                    <i style={{ width: percent(item.rate, 3) }} />
                  </span>
                </button>
              ))}
              {next && (
                <button className="mn-btn mn-more" onClick={next}>
                  Load more issues
                </button>
              )}
            </div>
          )}
          {props.lane === "quiet" && (
            <p className="mn-footnote">Muted, dismissed and resolved issues.</p>
          )}
          {props.lane === "singletons" && (
            <p className="mn-footnote">
              High severity with one affected target in this view.
            </p>
          )}
        </>
      )}
    </section>
  );
}

function useTeam(api: MinerApi, enabled: boolean) {
  const org = api.scope.org;
  return useQuery({
    queryKey: queryKeys.members.list(org),
    queryFn: ({ signal }) => listMembers(org, signal),
    enabled,
    staleTime: 30000,
    retry: false,
    select: (members) => members.filter((m) => m.org_id === org),
  });
}

function IssueView(props: Props & { focus: Issue }) {
  const { api, view, focus, refresh, select, isolate, inspect } = props;
  const [reviewing, setReviewing] = useState(false);
  const detail = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "issue", {
      ...view,
      id: focus.id,
    }),
    queryFn: ({ signal }) => api.issue(view, focus.id, signal),
    staleTime: 12000,
    retry: false,
  });
  const issue = detail.data;
  const team = useTeam(
    api,
    !!(
      issue?.assignee_membership_id ||
      issue?.reviews.some((r) => r.assignee_membership_id)
    ),
  );
  function memberLabel(id: string) {
    const person = team.data?.find((m) => m.id === id);
    return person
      ? person.display_name || person.email
      : team.isError
        ? "Member unavailable"
        : team.isPending
          ? "Loading member…"
          : "Former member";
  }
  const members = useInfiniteQuery({
    queryKey: queryKeys.miner.view(api.scope, "members", {
      ...view,
      id: focus.id,
    }),
    initialPageParam: undefined as string | undefined,
    queryFn: ({ signal, pageParam }) =>
      api.nodes(view, pageParam, signal, focus.id),
    getNextPageParam: (page) => page.cursor ?? undefined,
    staleTime: 12000,
    retry: false,
  });
  const cases = members.data?.pages.flatMap((page) => page.items) ?? [];
  const features = issue?.features;
  return (
    <>
      <div className="mn-inbox-head mn-between">
        <Button
          variant="back"
          size="sm"
          className="px-2"
          onClick={() => select()}
        >
          <ArrowLeft size={13} />
          All issues
        </Button>
        <button className="mn-btn" onClick={() => isolate(focus)}>
          <Focus size={13} />
          {view.issue === focus.id ? "Clear isolation" : "Isolate"}
        </button>
      </div>
      {detail.isError ? (
        <Failure error={detail.error} retry={refresh} />
      ) : !issue ? (
        <Loading />
      ) : (
        <div className="mn-issue-detail" style={colors(issue.family)}>
          <div>
            <div className="mn-issue-rubric">
              <MetricIcon metric={issue.family} />
              {family[issue.family].name}
              <span>{readable(issue.status)}</span>
            </div>
            <h3>{issue.label}</h3>
            {issue.assignee_membership_id && (
              <p className="mn-assignee">
                <UserRoundCheck size={13} aria-hidden="true" />
                <span>
                  Assigned to {memberLabel(issue.assignee_membership_id)}
                </span>
              </p>
            )}
            <p>
              {issue.workflow} · {issue.environment ?? "Untagged"} ·{" "}
              {date(issue.first_seen)} – {date(issue.last_seen)}
            </p>
          </div>
          <div>
            <div className="mn-between">
              <b>
                {num(issue.affected)} / {num(issue.eligible)} eligible
              </b>
              <strong>{percent(issue.rate)}</strong>
            </div>
            <span className="mn-share">
              <i style={{ width: percent(issue.rate, 3) }} />
            </span>
            <p>
              {issue.interval &&
                "95% interval " +
                  percent(issue.interval[0]) +
                  " – " +
                  percent(issue.interval[1]) +
                  " · "}
              {percent(
                issue.population ? issue.eligible / issue.population : null,
              )}{" "}
              coverage
            </p>
          </div>
          {issue.trend.excess !== null && (
            <div>
              <h4>Recent change</h4>
              <p>
                Two {issue.trend.hours}-hour windows ending{" "}
                {stamp(issue.trend.end)}
              </p>
              <div className="mn-between">
                <span>
                  Prior · {num(issue.trend.prior_affected)} /{" "}
                  {num(issue.trend.prior_eligible)}
                </span>
                <b>
                  {percent(
                    issue.trend.prior_affected / issue.trend.prior_eligible,
                  )}
                </b>
              </div>
              <div className="mn-between">
                <span>
                  Recent · {num(issue.trend.recent_affected)} /{" "}
                  {num(issue.trend.recent_eligible)}
                </span>
                <b>
                  {percent(
                    issue.trend.recent_affected / issue.trend.recent_eligible,
                  )}
                </b>
              </div>
              <p>
                {issue.trend.excess > 0
                  ? "About " +
                    num(Math.round(issue.trend.excess)) +
                    " excess flags at recent volume"
                  : "No increase at recent volume"}{" "}
                · same policy
              </p>
            </div>
          )}
          <div>
            <h4>Why grouped</h4>
            {features?.path.length ? (
              <div className="mn-path">
                {features.path.slice(0, 12).map((op, i) => (
                  <span key={i}>{op}</span>
                ))}
              </div>
            ) : null}
            <p>
              {features?.error
                ? readable(features.error)
                : features?.operation
                  ? "Matching tool behavior"
                  : "Same workflow and failed check. More evidence is needed to classify this issue."}
              {features?.parameter && " · " + features.parameter}
              {features?.success_claim && " · followed by a success claim"}
            </p>
            <p>
              {num(issue.localized)} of {num(issue.affected)} flagged targets
              have a matching operation or error with evidence. Cause unverified
              · grouping v{issue.group_version}
            </p>
          </div>
          <div>
            <h4>Examples</h4>
            {Object.entries(issue.representatives).map(([key, id]) => (
              <button
                className="mn-example"
                key={key}
                onClick={() => inspect(id)}
              >
                {
                  (
                    {
                      central: "Representative",
                      severe: "Highest impact",
                      outlier: "Outlying example",
                    } as Record<string, string>
                  )[key]
                }
                <span>
                  #{id} <ArrowUpRight size={13} />
                </span>
              </button>
            ))}
            {issue.controls.map((id) => (
              <button
                className="mn-example"
                key={id}
                onClick={() => inspect(id)}
              >
                Matched pass
                <span>
                  #{id} <ArrowUpRight size={13} />
                </span>
              </button>
            ))}
            {!issue.controls.length && <p>No comparable passes available.</p>}
          </div>
          <div>
            <h4>Release recurrence</h4>
            {issue.releases.map((r) => (
              <div className="mn-release" key={r.release ?? "-"}>
                <div className="mn-between">
                  <span>{r.release ?? "Untagged"}</span>
                  <span>
                    {num(r.affected)} / {num(r.eligible)} · {percent(r.rate)}
                  </span>
                </div>
                <span className="mn-share">
                  <i style={{ width: percent(r.rate, 3) }} />
                </span>
                <p>
                  95% interval {percent(r.interval[0])} –{" "}
                  {percent(r.interval[1])}
                </p>
              </div>
            ))}
            <ReleaseComparison issue={issue} />
          </div>
          <div>
            <div className="mn-between">
              <h4>Review</h4>
              <button
                className="mn-btn"
                onClick={() => setReviewing((v) => !v)}
              >
                {reviewing ? (
                  <>
                    <X size={12} /> Close
                  </>
                ) : (
                  <>
                    <GitMerge size={13} /> Review issue
                  </>
                )}
              </button>
            </div>
            {reviewing && (
              <ReviewForm
                issue={issue}
                choices={props.issues}
                targets={cases.map((row) => row.id)}
                api={api}
                done={async (merged) => {
                  setReviewing(false);
                  if (merged) select();
                  await refresh();
                }}
              />
            )}
            {issue.reviews.map((r) => (
              <p key={r.revision}>
                <strong>
                  {r.assignee_membership_id
                    ? "Assigned to " + memberLabel(r.assignee_membership_id)
                    : readable(r.action)}
                </strong>{" "}
                · {stamp(r.at)}
                <br />
                {r.reason}
              </p>
            ))}
          </div>
          <div>
            <h4>Affected {view.kind === "trace" ? "traces" : "sessions"}</h4>
            {members.error && <Failure error={members.error} retry={refresh} />}
            {cases.map((row) => (
              <button
                className="mn-example"
                key={row.id}
                onClick={() => inspect(row.id)}
              >
                #{row.id} · {date(row.source_at)}
                <span>
                  {row.release}
                  <ChevronRight size={13} />
                </span>
              </button>
            ))}
            {members.hasNextPage && (
              <button
                className="mn-link"
                onClick={() => members.fetchNextPage()}
              >
                Load more
              </button>
            )}
          </div>
        </div>
      )}
    </>
  );
}

function ReviewForm({
  api,
  issue,
  targets,
  choices,
  done,
}: {
  api: MinerApi;
  issue: IssueDetail;
  targets: number[];
  choices: Issue[];
  done: (merged: boolean) => void;
}) {
  const [action, setAction] = useState<Review["action"]>("confirm");
  const [revision] = useState(issue.revision);
  const [owner, setOwner] = useState("");
  const team = useTeam(api, action === "assign");
  const [reason, setReason] = useState("");
  const [target, setTarget] = useState("");
  const [selected, setSelected] = useState<number[]>([]);
  const change = useMutation({
    mutationFn: (data: Review) => api.review(issue.id, data),
    onSuccess: () => done(action === "merge"),
  });
  const others = choices.filter(
    (i) =>
      i.id !== issue.id &&
      i.family === issue.family &&
      i.workflow === issue.workflow &&
      i.environment === issue.environment,
  );
  const valid =
    revision === issue.revision &&
    (action !== "assign" ||
      (!team.isError &&
        team.data?.some(
          (member) =>
            member.id === owner && owner !== issue.assignee_membership_id,
        ))) &&
    (action !== "unassign" || issue.assignee_membership_id) &&
    reason.trim() &&
    (action !== "merge" || target) &&
    (action !== "split" ||
      (selected.length > 0 && selected.length < issue.affected));
  return (
    <form
      className="mn-review"
      onSubmit={(e) => {
        e.preventDefault();
        if (valid)
          change.mutate({
            action,
            reason,
            expected_revision: revision,
            assignee_membership_id: action === "assign" ? owner : undefined,
            destination: action === "merge" ? target : undefined,
            targets: action === "split" ? selected : undefined,
          });
      }}
    >
      <label className="mn-field">
        Decision
        <select
          value={action}
          onChange={(e) => setAction(e.target.value as Review["action"])}
        >
          {[
            "confirm",
            "dismiss",
            "mute",
            "investigating",
            "assign",
            ...(issue.assignee_membership_id ? ["unassign"] : []),
            "mitigated",
            "awaiting_verification",
            "resolved",
            "reopen",
            "merge",
            "split",
          ].map((a) => (
            <option key={a} value={a}>
              {a === "resolved" ? "Verified resolved" : readable(a)}
            </option>
          ))}
        </select>
      </label>
      {action === "assign" && (
        <label className="mn-field">
          Assignee
          <select
            disabled={team.isPending || team.isError}
            value={owner}
            onChange={(e) => setOwner(e.target.value)}
          >
            <option value="">
              {team.isPending
                ? "Loading members…"
                : "Choose an organization member"}
            </option>
            {team.data?.map((member) => (
              <option
                key={member.id}
                value={member.id}
                disabled={member.id === issue.assignee_membership_id}
              >
                {member.display_name ? member.display_name + " · " : ""}
                {member.email}
              </option>
            ))}
          </select>
        </label>
      )}
      {action === "assign" && team.error && (
        <Failure error={team.error} retry={() => void team.refetch()} />
      )}
      {action === "merge" && (
        <label className="mn-field">
          Merge into
          <select value={target} onChange={(e) => setTarget(e.target.value)}>
            <option value="">
              {others.length
                ? "Choose compatible issue"
                : "No compatible issues loaded"}
            </option>
            {others.map((o) => (
              <option key={o.id} value={o.id}>
                {o.label}
              </option>
            ))}
          </select>
        </label>
      )}
      {action === "split" && (
        <fieldset>
          <legend>Members to separate (up to 200)</legend>
          {targets.map((id) => (
            <label key={id} className="mn-check">
              <input
                type="checkbox"
                disabled={!selected.includes(id) && selected.length >= 200}
                checked={selected.includes(id)}
                onChange={(e) =>
                  setSelected(
                    e.target.checked
                      ? [...selected, id]
                      : selected.filter((i) => i !== id),
                  )
                }
              />
              #{id}
            </label>
          ))}
        </fieldset>
      )}
      <label className="mn-field">
        {action === "resolved" ? "How did you verify the fix?" : "Reason"}
        <textarea
          required
          maxLength={500}
          rows={3}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="Describe the evidence. Omit sensitive details."
        />
      </label>
      <p>
        This review is recorded with your identity and the current issue
        revision.
      </p>
      {revision !== issue.revision && (
        <p role="alert">
          This issue changed. Close and reopen the review to use the latest
          revision.
        </p>
      )}
      {change.error && <Failure error={change.error} />}
      <button
        className="mn-btn mn-primary"
        disabled={!valid || change.isPending}
      >
        Save review
      </button>
    </form>
  );
}
