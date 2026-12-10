"""Default English prompts for answer relevancy.

Adapted from DeepEval (Confident AI), licensed under Apache 2.0.
See the DeepEval license alongside the evaluation metric registry.
"""

import textwrap


class AnswerRelevancyTemplate:
    """Render the prompts used by each judge stage."""

    @staticmethod
    def generate_statements(actual_output: str) -> str:
        """Ask the judge to break the answer into statements."""
        return textwrap.dedent("""\
            Given the text, breakdown and generate a list of statements presented. Ambiguous statements and single words can be considered as statements, but only if outside of a coherent statement.

            Example:
            Example text:
            Our new laptop model features a high-resolution Retina display for crystal-clear visuals. It also includes a fast-charging battery, giving you up to 12 hours of usage on a single charge. For security, we’ve added fingerprint authentication and an encrypted SSD. Plus, every purchase comes with a one-year warranty and 24/7 customer support.



            {{
              "statements": [
                "The new laptop model has a high-resolution Retina display.",
                "It includes a fast-charging battery with up to 12 hours of usage.",
                "Security features include fingerprint authentication and an encrypted SSD.",
                "Every purchase comes with a one-year warranty.",
                "24/7 customer support is included."
              ]
            }}
            ===== END OF EXAMPLE ======

            **
            IMPORTANT: Please make sure to only return in valid and parseable JSON format, with the "statements" key mapping to a list of strings. No words or explanation are needed. Ensure all strings are closed appropriately. Repair any invalid JSON before you output it.
            **

            Text:
            {actual_output}

            JSON:
            """).format(actual_output=actual_output)

    @staticmethod
    def generate_verdicts(user_input: str, statements: list[str]) -> str:
        """Ask for a relevance verdict per statement."""
        return textwrap.dedent("""\
            For the provided list of statements, determine whether each statement is relevant to address the input.
            Generate JSON objects with 'verdict' and 'reason' fields.
            The 'verdict' should be 'yes' (relevant), 'no' (irrelevant), or 'borderline' (ambiguous/supporting information).
            Provide 'reason' ONLY for 'no' or 'borderline' verdicts.
            The statements are from an AI's actual output.



            **
            IMPORTANT: Please make sure to only return in valid and parseable JSON format, with the 'verdicts' key mapping to a list of JSON objects. Ensure all strings are closed appropriately. Repair any invalid JSON before you output it.

            Expected JSON format:
            {{
              "verdicts": [
                {{
                  "verdict": "yes"
                }},
                {{
                  "reason": "<explanation_for_irrelevance>",
                  "verdict": "no"
                }},
                {{
                  "reason": "<explanation_for_ambiguity>",
                  "verdict": "borderline"
                }}
              ]
            }}

            Generate ONE verdict per statement - number of 'verdicts' MUST equal number of statements.
            'verdict' must be STRICTLY 'yes', 'no', or 'borderline':
            - 'yes': statement is relevant to addressing the input
            - 'no': statement is irrelevant to the input
            - 'borderline': statement is ambiguous (not directly relevant but could be supporting information)
            Provide 'reason' ONLY for 'no' or 'borderline' verdicts.
            **

            Input:
            {input}

            Statements:
            {statements}

            JSON:
            """).format(input=user_input, statements=statements)

    @staticmethod
    def generate_reason(user_input: str, irrelevant_statements: list[str | None], score: float) -> str:
        """Ask for a concise reason for the relevancy score."""
        return textwrap.dedent("""\
            Given the answer relevancy score, the list of reasons of irrelevant statements made in the actual output, and the input, provide a CONCISE reason for the score. Explain why it is not higher, but also why it is at its current score.
            The irrelevant statements represent things in the actual output that is irrelevant to addressing whatever is asked/talked about in the input.
            If there is nothing irrelevant, just say something positive with an upbeat encouraging tone (but don't overdo it otherwise it gets annoying).



            **
            IMPORTANT: Please make sure to only return in JSON format, with the 'reason' key providing the reason. Ensure all strings are closed appropriately. Repair any invalid JSON before you output it.

            Example:
            Example JSON:
            {{
              "reason": "The score is <answer_relevancy_score> because <your_reason>."
            }}
            ===== END OF EXAMPLE ======
            **


            Answer Relevancy Score:
            {score}

            Reasons why the score can't be higher based on irrelevant statements in the actual output:
            {irrelevant_statements}

            Input:
            {input}

            JSON:
            """).format(score=f"{score:.2f}", irrelevant_statements=irrelevant_statements, input=user_input)

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render example prompts for the three judge stages."""
        user_input = "When does the store close?"
        statements = ["The store closes at 7 p.m.", "The owner's cat is orange."]
        return {
            "statements": cls.generate_statements(" ".join(statements)),
            "verdicts": cls.generate_verdicts(user_input, statements),
            "reason": cls.generate_reason(user_input, ["The cat is unrelated to store hours."], 0.5),
        }
