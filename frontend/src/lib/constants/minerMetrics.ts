/** Stable database and tile slots. Append in the same order as System One METRIC_BITS. */
export const metricBits = {
  answer_relevancy: 1,
  task_completion: 2,
  argument_correctness: 4,
  faithfulness: 8,
  tool_correctness: 16,
  conversation_completeness: 32,
  step_efficiency: 64,
  contextual_relevancy: 128,
  plan_quality: 256,
  plan_adherence: 512,
  bias: 1024,
  toxicity: 2048,
  pii_leakage: 4096,
  summarization: 8192,
  confidence: 16384,
  knowledge_retention: 32768,
  turn_relevancy: 65536,
} as const;

export type Metric = keyof typeof metricBits;

export function metricScope(metric: Metric) {
  return metric === "conversation_completeness" ||
    metric === "knowledge_retention" ||
    metric === "turn_relevancy"
    ? "session"
    : "trace";
}
