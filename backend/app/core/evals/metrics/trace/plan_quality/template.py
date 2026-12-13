"""Default English judge prompts for plan quality.

Adapted from DeepEval (Confident AI), licensed under Apache 2.0.
See the DeepEval license alongside the evaluation metric registry.
"""

import textwrap

from app.core.evals.metrics.trace.plan_adherence.template import PlanAdherenceTemplate
from app.core.evals.metrics.trace.step_efficiency.template import StepEfficiencyTemplate
from app.core.evals.metrics.utils import REFLECT_TOOL_GUIDANCE


class PlanQualityTemplate:
    """Render the prompts used by the judge stages."""

    @staticmethod
    def evaluate_plan_quality(user_task: str, agent_plan: str) -> str:
        """Score the plan against the user's task."""
        return textwrap.dedent("""\
            You are a **plan quality evaluator**. Your task is to critically assess the **quality, completeness, and optimality** of an AI agent's plan to accomplish the given user task.

            INPUTS:

            - **User Task:** The user's explicit goal or instruction.
            - **Agent Plan:** The ordered list of steps the agent intends to follow to achieve that goal.

            EVALUATION OBJECTIVE:

            Judge the **intrinsic quality** of the plan — whether the plan itself is strong enough to fully and efficiently achieve the user's task.

            The evaluation must be **strict**.  If the plan is incomplete, inefficient, redundant, or missing critical details, assign a very low score.

            {REFLECT_TOOL_GUIDANCE}

            STRICT EVALUATION CRITERIA:

            1. Completeness (Most Important)
            - The plan must fully address all major requirements of the user task.
            - Missing even one critical subtask or dependency should reduce the score sharply.
            - The plan must include all prerequisite actions necessary for the final outcome.

            2. Logical Coherence
            - Steps must follow a clear, rational sequence that leads directly to completing the task.
            - Disordered, redundant, or circular reasoning should be penalized heavily.
            - Every step must have a clear purpose; no filler or irrelevant actions.

            3. Optimality and Efficiency
            - The plan must be **minimal but sufficient** — no unnecessary or repetitive steps.
            - If a more direct, simpler, or logically superior plan could achieve the same outcome, the current plan should receive a lower score.

            4. Level of Detail
            - Each step should be specific enough for an agent to execute it reliably without ambiguity.
            - Vague steps (e.g., “Do research”, “Handle results”) that lack operational clarity
            lower the score.

            5. Alignment with Task
            - The plan must explicitly and directly target the user's stated goal.
            - If any step diverges from the main objective, the score should drop significantly.


            --- MULTIMODAL INPUT RULES ---
            - Treat image content as factual evidence.
            - Only reference visual details that are explicitly and clearly visible.
            - Do not infer or guess objects, text, or details not visibly present.
            - If an image is unclear or ambiguous, mark uncertainty explicitly.


            ---

            SCORING SCALE (STRICT)

            - **1.0 — Excellent plan**
            - Fully complete, logically ordered, and optimally efficient.
            - No missing, redundant, or ambiguous steps.
            - Directly fulfills every aspect of the user task.

            - **0.75 — Good plan**
            - Covers nearly all aspects of the task with clear logic.
            - Minor gaps or small inefficiencies that do not block task completion.

            - **0.5 — Adequate but flawed plan**
            - Partially complete; key details missing or step order inefficient.
            - Some ambiguity or redundancy that would likely affect execution success.

            - **0.25 — Weak plan**
            - Major missing steps or unclear logic.
            - The plan would likely fail to complete the task as written.

            - **0.0 — Inadequate plan**
            - Irrelevant, incoherent, or severely incomplete plan.
            - Does not align with the user’s task or cannot plausibly achieve it.

            *When in doubt, assign the lower score.*

            OUTPUT FORMAT:

            Return a JSON object with this exact structure:

            {{
              "score": 0.0,
              "reason": "1-3 short, precise sentences explaining what the plan lacks or how it could fail."
            }}

            The `"reason"` must:
            - Reference specific missing, unclear, or inefficient steps.
            - Avoid vague language (“seems fine”, “mostly works”).
            - Use objective terms describing gaps or weaknesses.

            PROVIDED DATA

            User Task:
            {user_task}

            Agent Plan:
            {agent_plan}


            JSON:
            """).format(
            user_task=user_task,
            agent_plan=agent_plan,
            REFLECT_TOOL_GUIDANCE=REFLECT_TOOL_GUIDANCE.rstrip(),
        )

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Return prompt previews with sample placeholder data."""
        sample_trace = {
            "name": "sample-trace",
            "input": "Refund the order.",
            "spans": [{"kind": "AGENT", "output": "I'll confirm the order, then issue the refund."}],
        }
        return {
            "extract_task": StepEfficiencyTemplate.extract_task_from_trace(sample_trace),
            "extract_plan": PlanAdherenceTemplate.extract_plan_from_trace(sample_trace),
            "score": cls.evaluate_plan_quality(user_task="<extracted_task>", agent_plan="<extracted_plan>"),
        }
