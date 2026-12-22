"""Issue scoped synthetic authorizations for non-HTTP repository and throughput tests.

Management HTTP tests always request the real preview. These helpers avoid
reading unrelated Redis balances while creating test projects.
"""

from __future__ import annotations

from app.core.miner.entities import Estimate, HistoryRequest
from app.core.miner.forecast import estimate_id
from app.core.miner.policy import POLICY_VERSION, PRICE_VERSION, Consent, Mutation, Policy
from app.infrastructure.db.repositories.miner_repo import subscription
from app.registry.settings import settings
from app.services.miner_service import MinerService


async def approved(svc: MinerService, policy: Policy, version: int = 0) -> Mutation:
    """Review an activation or settings change against the synthetic subscription."""
    sub, pricing = await subscription(svc.db, svc.project)
    policy = policy.with_default_rate(settings.miner_throughput(sub.org_id).requests_per_minute)
    return Mutation(
        expected_version=version,
        policy=policy,
        estimate_id=estimate_id(svc.project, policy, sub.plan, pricing, sub.current_period_end),
        consent=Consent(
            policy_version=POLICY_VERSION, price_version=PRICE_VERSION, allow_egress=True, accept_overage=True
        ),
    )


async def history(svc: MinerService, **window) -> HistoryRequest:
    """Bind the synthetic history authorization to the same active project and scope."""
    sub, pricing = await subscription(svc.db, svc.project)
    record = await svc.repo.policy()
    policy = Policy.model_validate(record.policy)
    request = Estimate(policy=policy, **window)
    return HistoryRequest(
        expected_version=record.version,
        accepted=True,
        **window,
        estimate_id=estimate_id(svc.project, policy, sub.plan, pricing, sub.current_period_end, request),
    )
