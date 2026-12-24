"""Simulated direct provider receipts for the synthetic decision canary tests."""

from app.core.evals.decisions.schema import Choice, Noul, Score


def receipts(frames):
    """Return deterministic top-credit responses with intentionally reordered probabilities."""
    raw = {}
    for f in frames:
        answers = {}
        for key, q in f.bundle.questions.items():
            if isinstance(q, Noul):
                answers[key] = dict(type="noul", noul=1, confidence=1)
            elif isinstance(q, Choice):
                best = next(label for label, credit in q.options.items() if credit == 1)
                answers[key] = dict(
                    type="choice",
                    probabilities={k: int(k == best) for k in reversed(q.order)},
                    choice=best,
                    confidence=1,
                )
            else:
                assert isinstance(q, Score)
                answers[key] = dict(
                    type="score",
                    legend={str(i): v for i, v in enumerate(q.levels)},
                    probabilities={str(i): int(i == len(q.levels) - 1) for i in range(len(q.levels))},
                    score=len(q.levels) - 1,
                    confidence=1,
                )
        raw[f.key] = dict(answers=answers, usage={"total_input_tokens": 121, "total_output_tokens": 0})
    return raw
