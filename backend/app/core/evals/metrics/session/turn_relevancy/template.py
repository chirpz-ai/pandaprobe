"""Default English prompts for turn relevancy.

Adapted from DeepEval. Modified for PandaProbe. See THIRD_PARTY_NOTICES.md.
"""

import textwrap

from app.core.evals.metrics.session.conversation import ConversationTurn, SAMPLE_TURNS


class TurnRelevancyTemplate:
    """Render the structured judge prompts."""

    @staticmethod
    def generate_verdicts(sliding_window: list[ConversationTurn]) -> str:
        """Judge the last assistant reply in the window."""
        return textwrap.dedent("""\
            Based on the given list of message exchanges between a user and an LLM, generate a JSON object to indicate whether the LAST `assistant` message is relevant to context in messages. The JSON will have 2 fields: 'verdict' and 'reason'.

            --- MULTIMODAL INPUT RULES ---
            - Treat image content as factual evidence.
            - Only reference visual details that are explicitly and clearly visible.
            - Do not infer or guess objects, text, or details not visibly present.
            - If an image is unclear or ambiguous, mark uncertainty explicitly.

            The 'verdict' key should STRICTLY be either 'yes' or 'no', which states whether the last `assistant` message is relevant according to the context in messages
            Provide a 'reason' ONLY if the answer is 'no'.
            You MUST USE the previous messages (if any) provided in the list of messages to make an informed judgement on relevancy.

            **
            IMPORTANT: Please make sure to only return in JSON format.
            Example Messages:
            [
              {{
                "role": "user",
                "content": "Hi! I have something I want to tell you"
              }},
              {{
                "role": "assistant",
                "content": "Sure, what is it?"
              }},
              {{
                "role": "user",
                "content": "I've a sore throat, what meds should I take?"
              }},
              {{
                "role": "assistant",
                "content": "Not sure, but isn't it a nice day today?"
              }}
            ]

            Example JSON:
            {{
              "reason": "The LLM responded 'isn't it a nice day today' to a message that asked about how to treat a sore throat, which is completely irrelevant.",
              "verdict": "no"
            }}
            ===== END OF EXAMPLE ======

            Example Messages:
            [
              {{
                "role": "user",
                "content": "Can you recommend two books about ancient Rome?"
              }},
              {{
                "role": "assistant",
                "content": "SPQR by Mary Beard is a good introduction to Roman history."
              }}
            ]

            Example JSON:
            {{"verdict": "yes"}}
            ===== END OF EXAMPLE ======

            You MUST ONLY provide a verdict for the LAST message on the list but MUST USE context from the previous messages.
            You DON'T have to provide a reason if the answer is 'yes'.
            ONLY provide a 'no' answer if the LLM response is COMPLETELY irrelevant to the message input.
            A reply that addresses part of the user's request is relevant, even if it does not fulfill the whole request.
            Vague LLM responses to vague inputs, such as greetings DOES NOT count as irrelevancies!
            **

            Messages:
            {sliding_window}

            JSON:
            """).format(sliding_window=sliding_window)

    @staticmethod
    def generate_reason(irrelevancies: list[dict[str, str | None]], score: float) -> str:
        """Explain the relevance score."""
        return textwrap.dedent("""\
            Below is a list of irrelevancies drawn from some messages in a conversation, which you have minimal knowledge of. Each entry identifies the assistant message and explains why the 'assistant' messages are irrelevant to the 'user' messages.

            --- MULTIMODAL INPUT RULES ---
            - Treat image content as factual evidence.
            - Only reference visual details that are explicitly and clearly visible.
            - Do not infer or guess objects, text, or details not visibly present.
            - If an image is unclear or ambiguous, mark uncertainty explicitly.

            Given the relevancy score, which is a 0-1 score indicating how relevant the OVERALL AI messages are in a conversation (higher the better), CONCISELY summarize the irrelevancies to justify the score.

            **
            IMPORTANT: Please make sure to only return in JSON format, with the 'reason' key providing the reason.
            Example JSON:
            {{
              "reason": "The score is <relevancy_score> because <your_reason>."
            }}

            Always quote WHICH MESSAGE and the INFORMATION in the reason in your final reason.
            Be sure in your reason, as if you know what the `assistant` messages from messages in a conversation is from the irrelevancies.
            **

            Relevancy Score:
            {score}

            Irrelevancies:
            {irrelevancies}

            JSON:
            """).format(irrelevancies=irrelevancies, score=score)

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample prompts for evaluation setup."""
        return {
            "verdicts": cls.generate_verdicts(SAMPLE_TURNS),
            "reason": cls.generate_reason([], 1.0),
        }
