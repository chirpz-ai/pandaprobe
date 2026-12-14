"""Default English prompts for conversation completeness.

Adapted from DeepEval. Modified for PandaProbe. See THIRD_PARTY_NOTICES.md.
"""

import textwrap

from app.core.evals.metrics.session.conversation import ConversationTurn, SAMPLE_TURNS


class ConversationCompletenessTemplate:
    """Render the structured judge prompts."""

    @staticmethod
    def extract_user_intentions(turns: list[ConversationTurn]) -> str:
        """Extract distinct user intentions from the conversation."""
        return textwrap.dedent("""\
            Based on the given list of message exchanges between a user and an LLM, generate a JSON object to extract all user intentions in the conversation. The JSON will have 1 field: 'intentions'.
            You should ONLY consider the overall intention, and not dwell too much on the specifics, as we are more concerned about the overall objective of the conversation.

            **
            IMPORTANT: Please make sure to only return in JSON format.
            Example Turns:
            [
              {{
                "role": "user",
                "content": "Hi!"
              }},
              {{
                "role": "assistant",
                "content": "Hello! How may I help you?"
              }},
              {{
                "role": "user",
                "content": "Nothing, I'm just playing with you."
              }},
              {{
                "role": "assistant",
                "content": "Oh ok, in that case should you need anything just let me know!"
              }},
              {{
                "role": "user",
                "content": "Actually, I have something I want to tell you"
              }}
            ]

            Example JSON:
            {{
              "intentions": ["User wants to tell the assistant something"]
            }}
            ===== END OF EXAMPLE ======

            Example Turns:
            [
              {{
                "role": "user",
                "content": "Can you suggest three indoor activities for children and tell me which museum is free?"
              }},
              {{
                "role": "assistant",
                "content": "Try a library reading hour or a craft workshop. The science museum is free on Sundays."
              }},
              {{
                "role": "user",
                "content": "What is the third activity?"
              }}
            ]

            Example JSON:
            {{
              "intentions": ["Find three indoor activities for children.", "Find out which museum is free."]
            }}
            ===== END OF EXAMPLE ======

            The 'intentions' key must be a list of strings.
            Extract separate entries for independent tasks. If the user repeats a request, asks for a missing part of a request, or clarifies a constraint, merge that information into the original intention.
            List each distinct outcome once, including the constraints needed to judge whether it was fulfilled.
            **

            Turns:
            {turns}

            JSON:
            """).format(turns=turns)

    @staticmethod
    def generate_verdicts(turns: list[ConversationTurn], intention: str) -> str:
        """Judge whether the conversation satisfied one intention."""
        return textwrap.dedent("""\
            Based on the given list of message exchanges between a user and an LLM, generate a JSON object to indicate whether given user intention was satisfied from the conversation messages. The JSON will have 2 fields: 'verdict' and 'reason'.

            The 'verdict' key should STRICTLY be either 'yes' or 'no', which states whether the user intention was satisfied or not.
            Provide a 'reason' ONLY if the answer is 'no'.
            You MUST use all messages provided in the list of messages to make an informed judgement on satisfaction.

            **
            IMPORTANT: Please make sure to only return in JSON format.
            Example Turns:
            [
              {{
                "role": "user",
                "content": "Hi!"
              }},
              {{
                "role": "assistant",
                "content": "Hello! How may I help you?"
              }},
              {{
                "role": "user",
                "content": "Nothing, I'm just playing with you."
              }},
              {{
                "role": "assistant",
                "content": "Oh ok, in that case should you need anything just let me know!"
              }},
              {{
                "role": "user",
                "content": "Actually, I have something I want to tell you"
              }}
            ]

            Example Intention:
            User wants to tell the assistant something.

            Example JSON:
            {{
              "reason": "The conversation ends before the assistant acknowledges the user's request to tell it something.",
              "verdict": "no"
            }}
            ===== END OF EXAMPLE ======

            You MUST TRY to quote some LLM responses if providing a reason.
            You DON'T have to provide a reason if the answer is 'yes'.
            ONLY provide a 'no' answer if the LLM responses failed to satisfy the user intent.
            **

            Turns:
            {turns}

            User Intention:
            {intention}

            JSON:
            """).format(turns=turns, intention=intention)

    @staticmethod
    def generate_reason(intentions: list[str], incompletenesses: list[str | None], score: float) -> str:
        """Explain the conversation completeness score."""
        return textwrap.dedent("""\
            Below is a list of incompletenesses drawn from some messages in a conversation, which you have minimal knowledge of. It is a list of strings explaining why an LLM 'actual_output' is incomplete to satisfy the user `input` for a particular message.



            Given the completeness score, which is a 0-1 score indicating how well the assistant responses satisfy the user intentions in the conversation (higher the better), CONCISELY summarize the incompletenesses to justify the score.

            **
            IMPORTANT: Please make sure to only return in JSON format, with the 'reason' key providing the reason.
            Example JSON:
            {{
              "reason": "The score is <completeness_score> because <your_reason>."
            }}

            Always quote information that are cited from messages in the incompletenesses in your final reason.
            Describe the unresolved intentions in ordinary language.
            You should mention LLM response instead of `actual_output`, and User instead of `input`.
            Always refer to user intentions, briefly and in your own words. Explain which are met with supporting reason from the provided incompletenesses.
            Be sure in your reason, as if you know what the `actual_output`s from messages in a conversation is from the incompletenesses.
            **

            Completeness Score:
            {score}

            User Intentions:
            {intentions}

            Incompletenesses:
            {incompletenesses}

            JSON:
            """).format(intentions=intentions, incompletenesses=incompletenesses, score=score)

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample prompts for evaluation setup."""
        return {
            "intentions": cls.extract_user_intentions(SAMPLE_TURNS),
            "verdicts": cls.generate_verdicts(SAMPLE_TURNS, "Find out whether parking is included."),
            "reason": cls.generate_reason(["Check parking."], ["The assistant had not confirmed parking."], 0.0),
        }
