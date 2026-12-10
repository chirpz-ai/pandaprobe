"""Default English prompts for contextual relevancy.

Adapted from DeepEval (Confident AI), licensed under Apache 2.0.
See the DeepEval license alongside the evaluation metric registry.
"""

import textwrap


class ContextualRelevancyTemplate:
    """Render the prompts used by each judge stage."""

    @staticmethod
    def generate_verdicts(user_input: str, context: str) -> str:
        """Ask for statements and verdicts from an individual chunk."""
        return textwrap.dedent("""\
            Based on the input and context, please generate a JSON object to indicate whether each statement found in the context is relevant to the provided input. The JSON will be a list of 'verdicts', with 2 mandatory fields: 'verdict' and 'statement', and 1 optional field: 'reason'.
            You should first extract statements found in the context, which are high level information found in the context, before deciding on a verdict and optionally a reason for each statement.
            The 'verdict' key should STRICTLY be either 'yes' or 'no', and states whether the statement is relevant to the input.
            Provide a 'reason' ONLY IF verdict is no. You MUST quote the irrelevant parts of the statement to back up your reason.
            If provided context contains no actual content or statements then: give "no" as a "verdict",
            put context into "statement", and "No statements found in provided context." into "reason".
            **
            IMPORTANT: Please make sure to only return in JSON format.
            Example Context: "Einstein won the Nobel Prize for his discovery of the photoelectric effect. He won the Nobel Prize in 1968. There was a cat."
            Example Input: "What were some of Einstein's achievements?"

            Example:
            {{
              "verdicts": [
                {{
                  "statement": "Einstein won the Nobel Prize for his discovery of the photoelectric effect in 1968",
                  "verdict": "yes"
                }},
                {{
                  "statement": "There was a cat.",
                  "reason": "The retrieval context contained the information 'There was a cat' when it has nothing to do with Einstein's achievements.",
                  "verdict": "no"
                }}
              ]
            }}
            **

            Input:
            {input}

            Context:
            {context}

            JSON:
            """).format(input=user_input, context=context)

    @staticmethod
    def generate_reason(
        user_input: str, irrelevant_statements: list[str | None], relevant_statements: list[str], score: float
    ) -> str:
        """Ask for a reason grounded in both relevant and irrelevant evidence."""
        return textwrap.dedent("""\
            Based on the given input, reasons for why the retrieval context is irrelevant to the input, the statements in the retrieval context that is actually relevant to the retrieval context, and the contextual relevancy score (the closer to 1 the better), please generate a CONCISE reason for the score.
            In your reason, you should quote data provided in the reasons for irrelevancy and relevant statements to support your point.

            **
            IMPORTANT: Please make sure to only return in JSON format, with the 'reason' key providing the reason.
            Example JSON:
            {{
              "reason": "The score is <contextual_relevancy_score> because <your_reason>."
            }}

            If the score is 1, keep it short and say something positive with an upbeat encouraging tone (but don't overdo it otherwise it gets annoying).
            **


            Contextual Relevancy Score:
            {score}

            Input:
            {input}

            Reasons for why the retrieval context is irrelevant to the input:
            {irrelevant_statements}

            Statement in the retrieval context that is relevant to the input:
            {relevant_statements}

            JSON:
            """).format(
            score=f"{score:.2f}",
            input=user_input,
            irrelevant_statements=irrelevant_statements,
            relevant_statements=relevant_statements,
        )

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render example prompts for the two judge stages."""
        user_input = "How long is the return window?"
        relevant = "Items can be returned within 30 days."
        return {
            "verdicts": cls.generate_verdicts(user_input, f"{relevant} The store sells hats."),
            "reason": cls.generate_reason(user_input, ["Hats are unrelated to returns."], [relevant], 0.5),
        }
