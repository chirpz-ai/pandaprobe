"use client";

import Link from "next/link";
import { useEffect, useMemo, useState, useSyncExternalStore } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Activity,
  ArrowLeft,
  CircleStop,
  ChartNoAxesColumn,
  LockKeyhole,
  Moon,
  Orbit,
  Pause,
  Play,
  Settings2,
  Sun,
} from "lucide-react";
import { FormDialog } from "@/components/common/FormDialog";
import { useToast } from "@/components/providers/ToastProvider";
import {
  minerApi,
  httpCode,
  minerError,
  type Action,
  type Command,
  type Scope,
} from "@/lib/api/miner";
import { queryKeys } from "@/lib/query/keys";
import { useOrgPath } from "@/hooks/useNavigation";
import { Loading, Failure, num, readable, date, stamp, usd } from "./shared";
import { Configuration } from "./Configuration";
import { Usage } from "./Usage";
import { Explorer } from "./Explorer";

const themeKey = "pp:miner:theme";
function subscribe(listener: () => void) {
  window.addEventListener("miner-theme", listener);
  window.addEventListener("storage", listener);
  return () => {
    window.removeEventListener("miner-theme", listener);
    window.removeEventListener("storage", listener);
  };
}
let transientTheme: boolean | undefined;
function storedTheme() {
  if (transientTheme !== undefined) return transientTheme;
  try {
    return localStorage.getItem(themeKey) === "light";
  } catch {
    return false;
  }
}
function switchTheme() {
  const light = !storedTheme();
  try {
    localStorage.setItem(themeKey, light ? "light" : "dark");
    transientTheme = undefined;
  } catch {
    // Storage can be denied or full. Keep the switch usable in this tab.
    transientTheme = light;
  }
  window.dispatchEvent(new Event("miner-theme"));
}

export function Miner({ org, project, name }: Scope & { name: string }) {
  const api = useMemo(() => minerApi({ org, project }), [org, project]);
  const qc = useQueryClient();
  const { toast } = useToast();
  const light = useSyncExternalStore(subscribe, storedTheme, () => false);
  const [section, setSection] = useState<"explore" | "configure" | "usage">(
    "explore",
  );
  const [stopping, setStopping] = useState(false);
  const plans = useOrgPath("/settings/plans");
  const all = queryKeys.miner.all(org, project);
  const status = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "status"),
    queryFn: ({ signal }) => api.status(signal),
    retry: false,
    refetchInterval: 15000,
    staleTime: 0,
    gcTime: 0,
  });
  // Query keeps the last successful payload on a failed background refresh.
  // Hide it immediately on loss of access, including header and modal data.
  const state = status.isError ? undefined : status.data;
  useEffect(() => {
    const root = queryKeys.miner.all(org, project);
    if (status.isError) {
      const privateData = {
        queryKey: root,
        predicate: ({ queryKey }: { queryKey: readonly unknown[] }) =>
          queryKey[3] !== "status",
      };
      void qc.cancelQueries(privateData);
      qc.removeQueries(privateData);
      return;
    }
    // Recheck the project's gate immediately if any protected resource
    // refuses access instead of leaving the rest of the map until polling.
    return qc.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.action.type !== "error") return;
      const key = event.query.queryKey;
      if (key[3] === "status" || !root.every((value, i) => key[i] === value))
        return;
      const code = httpCode(event.action.error);
      if (code === 401 || code === 403)
        void qc.invalidateQueries({
          queryKey: queryKeys.miner.view(api.scope, "status"),
        });
    });
  }, [api, org, project, qc, status.isError]);
  const usage = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "usage"),
    queryFn: ({ signal }) => api.usage(undefined, signal),
    enabled: !!state?.activated_at && !status.isError,
    retry: false,
    refetchInterval: 60000,
  });
  // A mutation advances the project watermark. Refetch the roots first.
  // Snapshot-bound queries follow the resulting new cache keys automatically.
  const refresh = () =>
    qc.invalidateQueries({
      queryKey: all,
      predicate: ({ queryKey }) => {
        const params = queryKey[4];
        return (
          queryKey[3] !== "changes" &&
          !(params && typeof params === "object" && "snapshot" in params)
        );
      },
    });
  const mutation = useMutation({
    mutationFn: (body: Command) => api.command(body),
    onSuccess: async (_, request) => {
      await Promise.all([
        refresh(),
        qc.invalidateQueries({ queryKey: queryKeys.subscriptions.usage(org) }),
        qc.invalidateQueries({
          queryKey: queryKeys.subscriptions.billing(org),
        }),
      ]);
      if (request.action === "start" || request.action === "configure")
        setSection("explore");
      toast({
        title:
          request.action === "configure"
            ? "Miner settings saved"
            : "Miner " +
              (
                {
                  start: "started",
                  resume: "resumed",
                  pause: "pause requested",
                  stop: "stop requested",
                } as const
              )[request.action],
        variant: "success",
      });
    },
    onError: (error) => {
      if (httpCode(error) === 409) void refresh();
      toast({ title: minerError(error), variant: "error" });
    },
  });
  useEffect(
    () => () => {
      const key = queryKeys.miner.all(org, project);
      void qc.cancelQueries({ queryKey: key });
      qc.removeQueries({ queryKey: key });
    },
    [org, project, qc],
  );
  const command = (action: Action) => {
    if (state) mutation.mutate({ action, expected_version: state.version });
  };
  const live = state?.state === "RUNNING";
  const blocked = state?.state === "LIMITED";
  const capped = blocked && state.reason === "project_cap";
  const activated = !!state?.activated_at;
  const configuring = section === "configure" || !activated;
  const meter = state && !usage.isError ? usage.data : undefined;
  const busy = mutation.isPending || state?.state === "DRAINING";
  const controls = state?.can_manage && activated && (
    <button
      type="button"
      className="mn-btn mn-action"
      disabled={
        busy ||
        ((!state.enabled || state.requires_approval) && !live && !blocked)
      }
      onClick={() =>
        command(
          live || blocked
            ? "pause"
            : state.state === "DISABLED"
              ? "start"
              : "resume",
        )
      }
    >
      {live || blocked ? <Pause size={13} /> : <Play size={13} />}
      {live || blocked
        ? "Pause"
        : state.state === "DISABLED"
          ? "Start"
          : state.state === "DRAINING"
            ? "Draining"
            : "Resume"}
    </button>
  );

  return (
    <section
      className="miner ph-no-capture"
      aria-label="Miner"
      data-theme={light ? "light" : "dark"}
    >
      <div className="mn-titlebar">
        <div className="mn-row">
          {section !== "explore" && activated && (
            <button
              className="mn-ghost"
              aria-label="Back to Miner"
              onClick={() => setSection("explore")}
            >
              <ArrowLeft size={16} />
            </button>
          )}
          <h1>Miner</h1>
          {activated && state && (
            <span className={"mn-state mn-state-" + state.state}>
              <i />
              {state.state[0] + state.state.slice(1).toLowerCase()}
            </span>
          )}
          <span className="mn-project" title={name}>
            {name}
          </span>
          {activated && <span className="mn-mode">{state?.policy?.mode}</span>}
        </div>
        <div className="mn-actions">
          {activated && section !== "usage" && (
            <button
              className="mn-btn mn-meter"
              onClick={() => setSection("usage")}
              aria-label="Miner usage"
            >
              <ChartNoAxesColumn size={14} />
              {meter ? (
                <>
                  <b>{num(meter.total_events)}</b>
                  <span>
                    / {meter.cap === null ? "Uncapped" : num(meter.cap)} events
                  </span>
                  <span>
                    +{usd(meter.forecast.incremental_overage)}{" "}
                    {meter.forecast.example ? "example" : "est."}
                  </span>
                </>
              ) : (
                "Usage"
              )}
            </button>
          )}
          <button
            className="mn-ghost"
            onClick={switchTheme}
            title="Switch Miner theme"
            aria-label={light ? "Use dark mode" : "Use light mode"}
          >
            {light ? <Moon size={15} /> : <Sun size={15} />}
          </button>
          {state?.can_manage && activated && !configuring && (
            <button
              className="mn-btn"
              disabled={busy}
              onClick={() => setSection("configure")}
              aria-label="Miner settings"
            >
              <Settings2 size={15} /> Settings
            </button>
          )}
          {controls}
        </div>
      </div>
      {status.isPending ? (
        <Loading />
      ) : status.isError || !state ? (
        httpCode(status.error) === 403 ? (
          <div className="mn-empty">
            <LockKeyhole size={30} />
            <h2>Unlock Miner</h2>
            <p>
              Continuous failure discovery is available on Startup and
              Enterprise. Check your subscription to get access.
            </p>
            <Link className="mn-btn mn-primary" href={plans}>
              View plans
            </Link>
          </div>
        ) : (
          <Failure error={status.error} retry={refresh} />
        )
      ) : (
        <>
          {!state.enabled && (
            <div className="mn-warning" role="status">
              <Orbit size={15} />
              Miner is disabled on this deployment. Ask an operator to enable
              capture and start the worker.
            </div>
          )}
          {state.enabled &&
            state.dispatch &&
            state.dispatch !== "ready" &&
            (live || !activated || blocked) && (
              <div className="mn-warning" role="status">
                <Activity size={15} />
                <span>
                  {
                    {
                      egress_disabled:
                        "Provider requests are disabled on this deployment. Scans will wait until an operator enables them.",
                      configuration_error:
                        "The Miner worker needs configuration. Contact your operator to restore scanning.",
                      worker_offline:
                        "No Miner worker has reported in the last 90 seconds. Scans may be delayed.",
                      unknown:
                        "Worker status is unavailable. Check again shortly.",
                    }[state.dispatch]
                  }
                </span>
              </div>
            )}
          {state.recomputing && (
            <div className="mn-warning" role="status">
              Recalculating scores from stored probabilities. This uses no
              additional events.
            </div>
          )}
          {meter && meter.warning !== null && !blocked && (
            <div className="mn-warning" role="status">
              {meter.warning}% of this project’s cap is committed, including
              reservations. {num(meter.remaining ?? 0)} events remain.
            </div>
          )}
          {activated && usage.isError && (
            <Failure error={usage.error} retry={refresh} />
          )}
          {activated && state.requires_approval && (
            <div className="mn-warning" role="status">
              <Activity size={15} />
              <span>
                The project’s data sharing or billing terms changed. An admin
                needs to review the new terms before scanning can continue.
              </span>
              {state.can_manage && !configuring && (
                <button
                  type="button"
                  className="mn-btn"
                  onClick={() => setSection("configure")}
                >
                  Review terms
                </button>
              )}
            </div>
          )}
          {activated &&
            state.state !== "RUNNING" &&
            (!state.requires_approval || state.state === "DRAINING") && (
              <div className="mn-warning" role="status">
                <Activity size={15} />
                <span>
                  {capped
                    ? "Project cap reached."
                    : blocked
                      ? "Scans are delayed. Miner retries automatically."
                      : state.state === "PAUSED"
                        ? "Miner is paused. Resume to scan new activity."
                        : state.state === "DRAINING"
                          ? "Finishing authorized scans."
                          : state.state === "DISABLED"
                            ? "Miner is stopped. Historical results remain available."
                            : "Miner needs attention."}
                  {state.reason && state.reason !== "project_cap"
                    ? " " + readable(state.reason) + "."
                    : ""}
                  {state.deferred > 0 &&
                    " " +
                      num(state.deferred) +
                      " deferred" +
                      (state.oldest_deferred_at
                        ? " since " + stamp(state.oldest_deferred_at)
                        : "") +
                      "."}
                  {state.retry_at &&
                    (capped
                      ? " Next reset " + date(state.retry_at) + " UTC."
                      : " Next retry " + stamp(state.retry_at) + ".")}
                  {state.pending > 0 &&
                    " " +
                      num(state.pending) +
                      " authorized scans may still consume events."}
                </span>
                {capped && state.can_manage && (
                  <button
                    className="mn-btn"
                    onClick={() => setSection("configure")}
                  >
                    Change cap
                  </button>
                )}
                {state.gap_start && section !== "usage" && (
                  <button
                    className="mn-btn"
                    onClick={() => setSection("usage")}
                  >
                    Review gap
                  </button>
                )}
              </div>
            )}
          {configuring ? (
            <Configuration
              key={state.policy_version}
              api={api}
              status={state}
              onSave={mutation.mutate}
              busy={busy}
              error={mutation.error}
            />
          ) : section === "usage" ? (
            meter ? (
              <Usage
                api={api}
                status={state}
                usage={meter}
                onSettings={() => setSection("configure")}
                refresh={refresh}
              />
            ) : (
              !usage.isError && <Loading />
            )
          ) : (
            <Explorer
              api={api}
              light={light}
              status={state}
              refresh={refresh}
            />
          )}
          {configuring &&
            activated &&
            state.can_manage &&
            state.state !== "DISABLED" && (
              <div className="mn-stop">
                <p>
                  Stop scanning and keep historical results. A restart covers
                  new traffic only.
                </p>
                <button
                  className="mn-btn"
                  disabled={busy}
                  onClick={() => setStopping(true)}
                >
                  <CircleStop size={14} /> Stop Miner
                </button>
              </div>
            )}
          <FormDialog
            open={stopping && state.can_manage}
            onOpenChange={setStopping}
            title="Stop Miner for this project?"
            variant="destructive"
            submitLabel="Stop Miner"
            onSubmit={async () => {
              await mutation.mutateAsync({
                action: "stop",
                expected_version: state.version,
              });
              setSection("explore");
            }}
          >
            <p className="text-sm text-text-dim">
              Queued work will be cancelled. Authorized requests may finish and
              count toward usage. Existing results remain available.
            </p>
          </FormDialog>
        </>
      )}
    </section>
  );
}
