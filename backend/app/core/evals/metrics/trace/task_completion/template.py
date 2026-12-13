"""Default English judge prompts for task completion.

Adapted from DeepEval (Confident AI), licensed under Apache 2.0.
See the DeepEval license alongside the evaluation metric registry.
"""

import json
import textwrap
from typing import Any

from app.core.evals.metrics.utils import REFLECT_TOOL_GUIDANCE, TRACE_FORMAT_GUIDANCE


class TaskCompletionTemplate:
    """Render the prompts used by the judge stages."""

    @staticmethod
    def extract_task_and_outcome(trace: dict[str, Any]) -> str:
        """Extract the task and factual outcome from the trace."""
        return textwrap.dedent("""\
            Given a nested workflow trace whose spans may be of type `agent`, `tool`, `llm`, `retriever`, or `custom`, identify:

            1. **task** – the task or objective expressed by the user in the root agent’s input.
            2. **outcome** – a strictly factual description of what the system did, based only on the trace.

            The task outcome should be solely factual, derived strictly from the trace.
            Do **not** include subjective language such as “successfully”, “efficiently”, or “well”.
            Enumerate each relevant action or output the trace shows, in plain language.

            {REFLECT_TOOL_GUIDANCE}
            Report Reflect rule and memory operations separately from task actions.
            Preserve failed task attempts and factual effects.

            Example:
            Example trace:
            {{
              "name": "trip_planner",
              "type": "agent",
              "input": {{
                "input": "Can you help me plan a business trip to Chicago next week?"
              }},
              "output": {{
                "summary": "Trip planning initiated."
              }},
              "available_tools": ["flight_tool", "hotel_tool"],
              "agent_handoffs": [],
              "children": [
                {{
                  "name": "flight_tool",
                  "type": "tool",
                  "input": {{
                    "inputParameters": {{
                      "destination": "Chicago",
                      "date": "2024-07-10"
                    }}
                  }},
                  "output": {{
                    "flights": ["Flight 101", "Flight 202"]
                  }},
                  "description": "Search for flights to a destination",
                  "children": []
                }},
                {{
                  "name": "hotel_tool",
                  "type": "tool",
                  "input": {{
                    "inputParameters": {{
                      "location": "Chicago",
                      "check_in": "2024-07-10",
                      "check_out": "2024-07-12"
                    }}
                  }},
                  "output": {{
                    "hotels": ["The Grand Chicago", "Lakeview Inn"]
                  }},
                  "description": "Find hotels for specified dates",
                  "children": []
                }},
                {{
                  "name": "agenda_llm",
                  "type": "llm",
                  "input": {{
                    "prompt": "Draft a meeting agenda",
                    "input": [
                      {{
                        "role": "system",
                        "content": "You are an executive assistant."
                      }},
                      {{
                        "role": "user",
                        "content": "Create an agenda for a client strategy meeting."
                      }}
                    ]
                  }},
                  "output": "1. Q2 review\\n2. Client feedback\\n3. Strategy planning",
                  "model": "gpt-4",
                  "inputTokenCount": 38,
                  "outputTokenCount": 21,
                  "children": []
                }},
                {{
                  "name": "slide_retriever",
                  "type": "retriever",
                  "input": {{
                    "embeddingInput": "presentation.pptx"
                  }},
                  "output": {{
                    "retrievalContext": ["Slide 1: Revenue", "Slide 2: Client Feedback"]
                  }},
                  "topK": 3,
                  "chunkSize": 512,
                  "children": []
                }},
                {{
                  "name": "client_embedder",
                  "type": "custom",
                  "input": {{
                    "text": "Concerns from enterprise clients"
                  }},
                  "output": [0.1, 0.32, 0.85],
                  "children": []
                }}
              ]
            }}
            Example JSON:
            {{
              "task": "Plan a business trip to Chicago next week.",
              "outcome": "The system invoked a tool to retrieve two flight options and another tool to find two hotels for the specified dates. An LLM with model 'gpt-4' generated a three-topic meeting agenda from a system/user prompt. A retriever extracted two slides using the embedding input 'presentation.pptx' with topK=3 and chunk size 512. A custom component generated vector embeddings for a client-related input string."
            }}
            ===== END OF EXAMPLE =====

            **
            IMPORTANT – return only valid JSON with two keys: `task` and `outcome`.
            **

            trace:
            {TRACE_FORMAT_GUIDANCE}

            {trace_json}

            JSON:
            """).format(
            trace_json=json.dumps(trace, indent=2, default=str),
            TRACE_FORMAT_GUIDANCE=TRACE_FORMAT_GUIDANCE.rstrip(),
            REFLECT_TOOL_GUIDANCE=REFLECT_TOOL_GUIDANCE.rstrip(),
        )

    @staticmethod
    def generate_verdict(task: str, actual_outcome: str) -> str:
        """Score how well the outcome fulfills the task."""
        return textwrap.dedent("""\
            Given the task (desired outcome) and the actual achieved outcome, compare how well the actual outcome aligns with the desired task.

            Please return a JSON with two keys: `verdict` and `reason`.
            - The `verdict` should be a score from 0 to 1, where 1 indicates the actual outcome perfectly achieves the desired task, and 0 indicates it does not achieve the task at all.
            - The `reason` should explain why the given verdict was assigned.

            Reflect rule and memory operations alone show no task progress. A proposed rule is not proof that a task failure was corrected.

            **
            IMPORTANT: Please make sure to only return in JSON format, with `verdict` as a float between 0 and 1.
            Example:
            Task: Have the system plan a weekend trip to New York, including travel, accommodation, and sightseeing.
            Actual outcome: The system provided suggested flights departing on Saturday and returning on Sunday, identified hotels with check-in on Saturday and check-out on Sunday, and generated a list of sightseeing destinations in New York City.
            Example JSON:
            {{
              "verdict": 0.85,
              "reason": "The system suggested flights, accommodation, and sightseeing options but did not fully plan the trip as expected."
            }}
            **

            Task:
            {task}

            Actual outcome:
            {actual_outcome}

            JSON:
            """).format(
            task=task,
            actual_outcome=actual_outcome,
        )

    @classmethod
    def get_prompt_preview(cls) -> dict[str, str]:
        """Return prompt previews with sample placeholder data."""
        sample_trace = {
            "trace_id": "TRACE_ID",
            "name": "sample-trace",
            "spans": [
                {
                    "name": "agent",
                    "kind": "AGENT",
                    "input": {"task": "USER_TASK"},
                    "output": {"result": "AGENT_OUTPUT"},
                }
            ],
        }
        return {
            "extract": cls.extract_task_and_outcome(sample_trace),
            "score": cls.generate_verdict(task="<extracted_task>", actual_outcome="<extracted_outcome>"),
        }
