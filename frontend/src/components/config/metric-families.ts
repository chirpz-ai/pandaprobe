import {
  BookOpen,
  ChartNoAxesCombined,
  Layers,
  ListChecks,
  MessageSquareText,
  MessagesSquare,
  ShieldCheck,
  Target,
  Wrench,
} from "lucide-react";
import type { MetricSummary } from "@/lib/api/types";

// Presentation order only. The API determines which metrics can be selected.
const families = [
  {
    label: "Task execution",
    icon: Target,
    color: "text-span-trace",
    names: ["task_completion", "step_efficiency", "confidence"],
  },
  {
    label: "Planning",
    icon: ListChecks,
    color: "text-span-llm",
    names: ["plan_quality", "plan_adherence"],
  },
  {
    label: "Tool use",
    icon: Wrench,
    color: "text-brand-yellow",
    names: ["tool_correctness", "argument_correctness"],
  },
  {
    label: "Answer quality",
    icon: MessageSquareText,
    color: "text-span-embedding",
    names: ["answer_relevancy", "coherence", "summarization"],
  },
  {
    label: "Retrieval & grounding",
    icon: BookOpen,
    color: "text-span-retriever",
    names: ["contextual_relevancy", "faithfulness"],
  },
  {
    label: "Safety & privacy",
    icon: ShieldCheck,
    color: "text-brand-green",
    names: ["bias", "toxicity", "pii_leakage"],
  },
  {
    label: "Conversation quality",
    icon: MessagesSquare,
    color: "text-span-trace",
    names: [
      "turn_relevancy",
      "knowledge_retention",
      "conversation_completeness",
    ],
  },
  {
    label: "Agent performance",
    icon: ChartNoAxesCombined,
    color: "text-span-llm",
    names: ["agent_reliability", "agent_consistency"],
  },
];

function normalize(text: string) {
  return text
    .toLowerCase()
    .replace(/[_\s-]+/g, " ")
    .trim();
}

export function groupMetrics(metrics: MetricSummary[], search: string) {
  const query = normalize(search);
  const remaining = new Map(metrics.map((metric) => [metric.name, metric]));
  const groups = families.map(({ names, ...family }) => {
    const items: MetricSummary[] = [];
    for (const name of names) {
      const metric = remaining.get(name);
      if (metric) {
        items.push(metric);
        remaining.delete(name);
      }
    }
    return { ...family, items };
  });
  groups.push({
    label: "Other",
    icon: Layers,
    color: "text-text-muted",
    items: [...remaining.values()],
  });

  for (const group of groups) {
    if (!query || normalize(group.label).includes(query)) continue;
    group.items = group.items.filter(
      (metric) =>
        normalize(metric.name).includes(query) ||
        normalize(metric.description ?? "").includes(query),
    );
  }
  return groups.filter((group) => group.items.length > 0);
}
