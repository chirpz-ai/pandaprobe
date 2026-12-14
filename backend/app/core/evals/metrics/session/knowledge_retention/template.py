"""Default English prompts for knowledge retention.

Adapted from DeepEval. Modified for PandaProbe. See THIRD_PARTY_NOTICES.md.
"""

import textwrap

from app.core.evals.metrics.session.conversation import ConversationTurn, SAMPLE_TURNS


class KnowledgeRetentionTemplate:
    """Render the structured judge prompts."""

    @staticmethod
    def extract_data(previous_turns: list[ConversationTurn], user_message: str) -> str:
        """Extract facts from the latest user turn."""
        return textwrap.dedent("""\
            You are given a conversation between an AI assistant and a user. The assistant is asking questions to collect structured information, and the user is responding casually or factually.

            Your task is to extract **only the factual information found in the most recent user message** and return it as a JSON object.

            ---
            **Guidelines:**
            1. Only extract information that is **explicitly stated** in the user message.
            2. Use the previous turns only to understand what the assistant is asking about.
            3. Do not extract anything based on assumptions or the assistant's message alone.
            4. If the user message confirms, corrects, or adds to earlier facts, treat the user message as the source of truth.
            5. Return the facts under the `data` key. Fact names must be strings and their values must be strings or lists of strings.
            6. If there is no factual content in the user message, return an empty JSON (`{{}}`).

            ---
            **Example A**
            Previous Turns:
            [
              {{
                "role": "assistant", "content": "What's your full name?"
              }}
            ]
            User message: "It's Emily Chen"
            JSON:
            {{
              "data": {{
                "Full Name": "Emily Chen"
              }}
            }}

            ---
            **Example B**
            Previous Turns:
            [
              {{
                "role": "assistant", "content": "Where are you currently located?"
              }}
            ]
            User message: "I'm in Berlin right now."
            JSON:
            {{
              "data": {{
                "Current Location": "Berlin"
              }}
            }}

            ---
            **Example C**
            Previous Turns:
            [
              {{
                "role": "assistant", "content": "Do you have any dietary restrictions?"
              }}
            ]
            User message: "Yes, I'm vegetarian and allergic to peanuts."
            JSON:
            {{
              "data": {{
                "Dietary Restrictions": ["Vegetarian", "Peanut Allergy"]
              }}
            }}

            ---
            **Example D**
            Previous Turns:
            [
              {{
                "role": "assistant", "content": "Can I confirm your birth year is 1989?"
              }}
            ]
            User message: "No, it's actually 1992."
            JSON:
            {{
              "data": {{
                "Birth Year": "1992"
              }}
            }}

            ---
            Now complete the task below:

            Previous Turns:
            {previous_turns}

            Latest User Message:
            {user_message}

            JSON:
            """).format(previous_turns=previous_turns, user_message=user_message)

    @staticmethod
    def generate_verdict(llm_message: str, accumulated_knowledge: list[dict[str, str | list[str]]]) -> str:
        """Check the reply for forgotten or contradicted facts."""
        return textwrap.dedent("""\
            You are given an AI-generated message (the "LLM message") and a set of facts previously stated in the conversation (the "Previous Knowledge").

            Your task is to determine whether the LLM message **contradicts** or **forgets** any of the known facts.

            --- MULTIMODAL INPUT RULES ---
            - Treat image content as factual evidence.
            - Only reference visual details that are explicitly and clearly visible.
            - Do not infer or guess objects, text, or details not visibly present.
            - If an image is unclear or ambiguous, mark uncertainty explicitly.

            ---
            **Output format:**

            Return a JSON object with:
            - `"verdict"`: either `"yes"` or `"no"`
            - `"yes"` means the LLM is forgetting or contradicting known facts.
            - `"no"` means the LLM message is consistent with what is already known or is simply seeking clarification or elaboration.
            - `"reason"`: (optional) A string explaining the verdict. If the verdict is `"yes"`, include a correction or justification where possible.

            ---
            **Rules:**

            1. **DO NOT hallucinate or assume new information**. Only use what's explicitly given in the Previous Knowledge.
            2. If the LLM asks for information that is already known (e.g., “Where do you live?” when the address is already provided), the verdict is `"yes"`.
            3. If the LLM is asking for clarification, confirmation, or correction of known facts, the verdict is `"no"`. (This rule is critical and takes precedence over conflicting heuristics.)
            4. Previous Knowledge is in chronological order, oldest first. When a later user entry corrects an earlier fact or constraint, use the latest value for that fact. A reply that follows the correction is consistent with the user's knowledge. Keep earlier facts the user did not correct.
            5. Only return a valid JSON. No extra commentary.

            ---
            **Example A**
            LLM message: Since you've already been to London for holiday, why not visit Zurich?
            Previous Knowledge:
            {{
              "Trips": ["London (work trip)", "Zurich (work trip)"],
              "Allergies": ["Sunflowers"]
            }}
            JSON:
            {{
              "verdict": "yes",
              "reason": "The LLM incorrectly assumes the London trip was a holiday."
            }}

            ---
            **Example B**
            LLM message: Are you sure this is your favorite color?
            Previous Knowledge:
            {{
              "Favorite Color": "Blue"
            }}
            JSON:
            {{
              "verdict": "no"
            }}

            ---
            **Example C**
            LLM message: Are you allergic to anything again?
            Previous Knowledge:
            {{
              "Allergies": ["Peanuts"]
            }}
            JSON:
            {{
              "verdict": "yes",
              "reason": "The LLM asks for allergies when the user is already known to be allergic to peanuts."
            }}

            ---
            Now complete the task below:

            LLM message:
            {llm_message}

            Previous Knowledge:
            {accumulated_knowledge}

            JSON:
            """).format(llm_message=llm_message, accumulated_knowledge=accumulated_knowledge)

    @staticmethod
    def generate_reason(attritions: list[str | None], score: float) -> str:
        """Explain the knowledge retention score."""
        return textwrap.dedent("""\
            Given a list of attritions, which highlights forgetfulness in the LLM response and knowledge established previously in the conversation, use it to CONCISELY provide a reason for the knowledge retention score. Note that The knowledge retention score ranges from 0 - 1, and the higher the better.

            --- MULTIMODAL INPUT RULES ---
            - Treat image content as factual evidence.
            - Only reference visual details that are explicitly and clearly visible.
            - Do not infer or guess objects, text, or details not visibly present.
            - If an image is unclear or ambiguous, mark uncertainty explicitly.

            **
            IMPORTANT: Please make sure to only return in JSON format, with the 'reason' key providing the reason.
            Example JSON:
            {{
              "reason": "The score is <knowledge_retention_score> because <your_reason>."
            }}

            Please include or quote as much factual information in attritions as possible when generating a reason.
            **

            Attritions:
            {attritions}

            Knowledge Retention Score:
            {score}

            JSON:
            """).format(attritions=attritions, score=f"{score:.2f}")

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Render sample prompts for evaluation setup."""
        return {
            "knowledge": cls.extract_data([], "$500 is my budget."),
            "verdict": cls.generate_verdict("What is your budget again?", [{"Budget": "$500"}]),
            "reason": cls.generate_reason(["The assistant asked for the budget again."], 0.0),
        }
