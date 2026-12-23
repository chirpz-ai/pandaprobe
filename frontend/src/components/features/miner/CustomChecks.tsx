import { useState } from "react";
import type { Kind, Metric, MetricDefinition, Policy } from "@/lib/api/miner";
import { family, MetricIcon, Segments } from "./shared";

const sections = [
  [
    "Response quality",
    ["answer_relevancy", "task_completion", "summarization"],
  ],
  [
    "Tools and execution",
    [
      "tool_correctness",
      "argument_correctness",
      "step_efficiency",
      "confidence",
    ],
  ],
  ["Retrieval", ["faithfulness", "contextual_relevancy"]],
  ["Planning", ["plan_quality", "plan_adherence"]],
  ["Safety", ["bias", "toxicity", "pii_leakage"]],
  [
    "Conversation quality",
    ["conversation_completeness", "turn_relevancy", "knowledge_retention"],
  ],
] as const satisfies readonly (readonly [string, readonly Metric[]])[];

export function blocked(policy: Policy, definition: MetricDefinition) {
  if (
    !policy.share_retrieval &&
    definition.requires.includes("retrieval_context")
  )
    return "Enable retrieved passages in Evidence and privacy.";
  if (!policy.share_tools && definition.requires.includes("tools_called"))
    return "Enable tool calls and results in Evidence and privacy.";
  return null;
}

export function CustomChecks({
  definitions,
  draft,
  policy,
  update,
}: {
  definitions: MetricDefinition[];
  draft: Policy;
  policy: Policy;
  update: (patch: Partial<Policy>) => void;
}) {
  const [scope, setScope] = useState<Kind>(
    policy.session_enabled && !policy.trace_enabled ? "session" : "trace",
  );
  const choices = definitions.filter((d) => d.scope === scope);
  const available = choices
    .filter((d) => !blocked(policy, d))
    .map((d) => d.metric_name);
  const count = (kind: Kind) => {
    const all = definitions.filter((d) => d.scope === kind);
    const selected = all.filter((d) => policy.metrics.includes(d.metric_name));
    return (
      <span className="mn-count">
        {selected.length}/{all.length}
      </span>
    );
  };
  const select = (names: Metric[], enabled: boolean) => {
    update({
      metrics: enabled
        ? Array.from(new Set([...draft.metrics, ...names]))
        : draft.metrics.filter((m) => !names.includes(m)),
    });
  };
  const allSelected = available.every((name) => policy.metrics.includes(name));
  return (
    <div className="mn-check-list">
      <div className="mn-between mn-scope-picker">
        <Segments<Kind>
          name="Check scope"
          value={scope}
          onChange={setScope}
          choices={[
            ["trace", <>Traces {count("trace")}</>],
            ["session", <>Sessions {count("session")}</>],
          ]}
        />
        <div className="mn-row">
          <button
            className="mn-link"
            type="button"
            disabled={allSelected}
            onClick={() => select(available, true)}
          >
            Select all
          </button>
          <button
            className="mn-link"
            type="button"
            disabled={
              !choices.some((d) => draft.metrics.includes(d.metric_name))
            }
            onClick={() =>
              select(
                choices.map((d) => d.metric_name),
                false,
              )
            }
          >
            Clear
          </button>
        </div>
      </div>
      <p>
        One event per published{" "}
        {scope === "trace" ? "trace" : "settled session"} scan. Scores below the
        threshold are flagged. Miner skips checks when evidence is missing or
        exceeds the input limit.
      </p>
      {sections.map(([title, names]) => {
        const items = names.flatMap((m) =>
          choices.filter((d) => d.metric_name === m),
        );
        if (!items.length) return null;
        return (
          <fieldset key={title} className="mn-check-group">
            <legend>
              {title}
              <span aria-hidden="true">Threshold</span>
            </legend>
            {title === "Planning" && (
              <p>
                Record the agent’s public plan in <code>miner.plan</code>{" "}
                metadata, <code>output.plan</code> or a reply beginning with{" "}
                <code>Plan:</code>.
              </p>
            )}
            {items.map((d) => {
              const m = d.metric_name;
              const reason = blocked(policy, d);
              const checked = policy.metrics.includes(m);
              return (
                <div className="mn-check-item" key={m}>
                  <label className="mn-check">
                    <input
                      type="checkbox"
                      disabled={!!reason}
                      checked={checked}
                      aria-label={family[m].name}
                      aria-describedby={"check-" + m}
                      onChange={(e) => select([m], e.target.checked)}
                    />
                    <span>
                      <span className="mn-row">
                        <MetricIcon metric={m} />
                        {family[m].name}
                      </span>
                      <small id={"check-" + m}>{reason ?? d.guidance}</small>
                    </span>
                  </label>
                  <label className="mn-field">
                    <input
                      type="number"
                      aria-label={family[m].name + " threshold"}
                      min={0}
                      max={1}
                      step={0.01}
                      required
                      disabled={!checked}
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
          </fieldset>
        );
      })}
      {!policy.metrics.length && (
        <p role="alert" className="mn-warning">
          Select at least one available check.
        </p>
      )}
    </div>
  );
}
