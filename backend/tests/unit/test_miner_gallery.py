"""The offline browser rehearsal should exercise actual checks and linked evidence."""

from collections import Counter
from datetime import UTC, datetime
from uuid import uuid4

from app.core.evals.decisions.scoring import score_bundle
from app.core.evals.metrics.system_one.metric import AUTOMATIC_METRICS
from app.core.miner.entities import assess_quality
from app.core.miner.evidence import project_evidence
from app.core.miner.grouping import observations
from app.core.miner.policy import Policy
from app.registry.settings import settings
from tests.benchmarks.gallery import TravelSimulator, journey


async def test_five_turn_gallery_exercises_all_supported_families_and_singletons():
    simulation = TravelSimulator(0, 0)
    policy = Policy(uncapped=True, trust_session_close=True)
    project = uuid4()
    epoch = datetime.now(UTC)
    outcomes = Counter()
    flags = Counter()
    rejected = Counter()
    size = 1500
    for visit in range(0, size, 5):
        tasks = [journey(project, index, size, epoch) for index in range(visit, visit + 5)]
        assert len({(t.environment, t.session_id) for t in tasks}) == 1
        assert tasks[-1].metadata["miner.session_closed"]
        for kind, sources in [("trace", [t]) for t in tasks] + [("session", tasks)]:
            example = project_evidence(sources, kind, policy, model=settings.EVAL_DECISION_MODEL, secret="s" * 32)
            p = example.projection
            assert "input budget exceeded" not in p.skipped.values()
            if not p.bundle:
                outcomes["unavailable"] += 1
                continue
            result = await simulation(p.state, p.bundle)
            scores = score_bundle(p.bundle, result.answers, policy.thresholds, tool_match=p.tool_match)
            outcomes[assess_quality(scores, example).value] += 1
            latest = sources[-1]
            for sig, _, handles in observations(example, scores, latest.name, latest.environment):
                flags[sig.family, sig.error] += 1
                assert handles and set(handles) <= {entry["handle"] for entry in example.manifest}
                if sig.error == "inventory_rejected":
                    rejected[latest.release] += 1
    assert {family for family, _ in flags} == set(AUTOMATIC_METRICS)
    assert flags["task_completion", "access_denied"] == 1
    assert rejected["3.4.0"] > rejected["3.3.2"] > 0
    assert set(outcomes) == {"passed", "flagged", "uncertain", "unavailable"}
    assert sum(outcomes.values()) == 1800 and simulation.calls == 1800 - outcomes["unavailable"]
