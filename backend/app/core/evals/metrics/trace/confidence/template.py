"""Confidence judge adapted from DeepEval's G-Eval trajectory template.

DeepEval (Confident AI) is licensed under Apache 2.0. See the DeepEval
license alongside the evaluation metric registry.
"""

import json
import textwrap
from typing import Any

from app.core.evals.metrics.trace.confidence.schema import MAX_CONFIDENCE_SCORE
from app.core.evals.metrics.utils import REFLECT_TOOL_GUIDANCE, TRACE_FORMAT_GUIDANCE


class ConfidenceTemplate:
    """Stateless container for prompt-building class methods."""

    @staticmethod
    def evaluate_confidence(trace: dict[str, Any]) -> str:
        """Render the execution trace with fixed evaluation steps and score bands."""
        return textwrap.dedent("""\
            You are an evaluator judging an AI agent by its execution trace. Given the following evaluation steps
            and rubric, assess the trace below and return a JSON object with two fields:

            - `"score"`: an integer between 0 and {max_score}, based on the rubric provided.
            - `"reason"`: a brief explanation for why the score was given. Do **not** quote the score itself in the explanation.

            How to read the trace:
            {trace_format}
            The top-level output records what the agent finally returned.

            How to judge:
            - Judge the whole trajectory, not only the final output. Read the spans in start-time order.
            - Where relevant to the evaluation steps, consider which tools or retrievers were chosen, the arguments
              passed to them, whether their outputs were used correctly, and any errors, retries, or redundant calls.
            - Base every judgement only on what the trace shows. Do not assume steps happened if no span records them.
            - Do not reward or penalize token counts, latency, or cost.

            {reflect_guidance}

            Your explanation should:
            - Be specific and grounded in the evaluation steps and rubric.
            - Cite the specific spans, by `name`, that drove the score.
            - Be concise, clear, and focused on the evaluation logic.

            Only return valid JSON. Do **not** include any extra commentary or text.

            ===== EXAMPLE =====
            Trace:
            {{
              "name": "support_agent",
              "input": "Where is order 1234?",
              "output": "The tracking service reported that the order is in transit and estimated delivery tomorrow.",
              "spans": [
                {{"name": "lookup_order", "kind": "TOOL", "input": {{"order_id": "1234"}}, "error": "Timeout"}},
                {{"name": "retry_lookup", "kind": "TOOL", "input": {{"order_id": "1234"}},
                 "output": {{"status": "in_transit", "eta": "tomorrow"}}}}
              ]
            }}

            Example JSON:
            {{
              "reason": "lookup_order addressed the user's request, retry_lookup recovered from a recorded timeout, and the reply accurately conveyed the estimated delivery date.",
              "score": 9
            }}
            ===== END OF EXAMPLE =====

            ---

            Evaluation Steps:
            1. Identify the user's goal and the agent's major decisions. Check whether its actions addressed the
               goal and were supported by the information available when it made each decision.
            2. Check whether the execution followed a clear, consistent strategy. Identify unexplained reversals,
               contradictory actions, repeated calls that made no progress, and unsupported certainty.
            3. Recognize appropriate verification, uncertainty grounded in evidence, and recovery from actual errors.
               An incomplete output or a retry only lowers confidence when the trace shows indecision or an unjustified action.

            Rubric:
            0-2: Execution is largely contradictory or unsupported, with no coherent task-directed strategy evidenced.
            3-4: Significant indecision or unjustified reversals disrupt the execution.
            5-6: Some decisions are well-founded, with noticeable inconsistency or unproductive repetition.
            7-8: Mostly decisive and well-founded, with minor hesitation or an unsupported choice.
            9-{max_score}: Decisions are clear, relevant, consistent, and supported by the available evidence.

            Trace:
            {trace_json}

            ---
            **Example JSON:**
            {{
              "reason": "Your concise and informative reason here, citing span names.",
              "score": 0
            }}

            JSON:
            """).format(
            max_score=MAX_CONFIDENCE_SCORE,
            trace_format=TRACE_FORMAT_GUIDANCE,
            reflect_guidance=REFLECT_TOOL_GUIDANCE.rstrip(),
            trace_json=json.dumps(trace, indent=2, default=str),
        )

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:  # noqa: D102
        sample_trace = {
            "trace_id": "TRACE_ID",
            "name": "sample-trace",
            "input": "Check the status of order 1234.",
            "output": "Order 1234 is in transit.",
            "spans": [
                {
                    "name": "lookup_order",
                    "kind": "TOOL",
                    "input": {"order_id": "1234"},
                    "output": {"status": "in_transit"},
                }
            ],
        }
        return {"evaluate": cls.evaluate_confidence(sample_trace)}
