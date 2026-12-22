"""HTTP contracts against scoped, synthetic PostgreSQL observations with a stub IdP."""

import json
import struct
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from app.api import dependencies
from app.core.evals.metrics.system_one.metric import METRIC_BITS, RECIPES
from app.core.miner.views import POINT, WIDE_POINT
from app.infrastructure.auth.development import DevelopmentAdapter
from app.infrastructure.db.models import SubscriptionModel, ProjectModel
from app.infrastructure.db.repositories.identity_repo import IdentityRepository
from app.infrastructure.db.repositories.trace_repo import TraceRepository
from app.infrastructure.db.repositories.user_repo import UserRepository
from app.main import app
from app.registry.constants import MembershipRole, SubscriptionPlan
from .test_miner_worker import synthetic_worker, activate, drain, PROJECT, ORG

API = "/miner"
CONSENT = {
    "policy_version": "miner-v1",
    "price_version": "pooled-events-v1",
    "allow_egress": True,
    "accept_overage": True,
}


@pytest.fixture
async def api(client, db_session, monkeypatch, worker):
    monkeypatch.setattr(dependencies, "get_auth_adapter", DevelopmentAdapter)
    claims = DevelopmentAdapter().verify_token("test")
    user, _, _ = await UserRepository(db_session).upsert_user(claims.sub, claims.email)
    await IdentityRepository(db_session).create_membership(user_id=user.id, org_id=ORG, role=MembershipRole.ADMIN)
    await db_session.commit()
    client.headers.update(
        {"X-Organization-ID": str(ORG), "X-Project-ID": str(PROJECT), "Authorization": "Bearer test"}
    )
    client.user_id = user.id
    return client


def headers():
    return {"Idempotency-Key": str(uuid4())}


async def get(api, path="", **params):
    response = await api.get(API + path, params=params)
    assert response.status_code == 200, response.text[:400]
    assert "private" in response.headers["Cache-Control"]
    return response.json()


def test_miner_routes_and_documentation_order():
    """Keep the dashboard paths and the OpenAPI category aligned with evaluations."""
    schema = app.openapi()["paths"]
    operations = [(path, op) for path, methods in schema.items() for op in methods.values()]
    tags = list(dict.fromkeys(tag for _, op in operations for tag in op.get("tags", [])))
    assert tags[tags.index("evaluations") + 1] == "Miner"
    assert {"get", "patch"} <= schema[API].keys()
    assert sum(op.get("tags") == ["Miner"] for _, op in operations) >= 30
    for path, op in operations:
        if path == API or path.startswith(f"{API}/"):
            assert op["tags"] == ["Miner"]
        else:
            assert "Miner" not in op.get("tags", [])


async def test_discovery_controls_and_local_estimate(api, worker, db_session, seed_trace):
    assert (await get(api))["state"] == "DISABLED"
    catalog = (await get(api, "/metrics"))["items"]
    assert len(catalog) == 17
    assert len([d for d in catalog if d["automatic"]]) == 6
    assert len([d for d in catalog if d["scope"] == "trace"]) == 14
    assert all(d["guidance"] and d["questions"] and d["requires"] for d in catalog)
    policy = {"cap": 100}
    forecast = await api.post(API + "/estimate", json={"policy": policy})
    assert forecast.status_code == 200, forecast.text
    assert forecast.json()["example"] and forecast.json()["additional_events"] == 100
    assert worker.provider.calls == []
    activation = dict(expected_version=0, policy=policy, consent=CONSENT, estimate_id=forecast.json()["estimate_id"])
    assert (await api.post(API + "/start", json=activation)).status_code == 422
    auth = headers()
    first = await api.post(API + "/start", headers=auth, json=activation)
    assert first.status_code == 200 and first.json()["state"] == "RUNNING", first.text
    assert (await api.post(API + "/start", headers=auth, json=activation)).json() == first.json()
    assert (await api.post(API + "/start", headers=headers(), json=activation)).status_code == 409
    assert (await api.patch(API, headers=headers(), json={**activation, "expected_version": 1})).status_code == 200
    for version, (command, state) in enumerate([("pause", "PAUSED"), ("resume", "RUNNING"), ("stop", "DISABLED")], 2):
        result = await api.post(API + "/" + command, headers=headers(), json={"expected_version": version})
        assert result.status_code == 200 and result.json()["state"] == state
    await seed_trace(input="x", output="y")
    assert not await drain(db_session, worker)


async def test_custom_catalog_end_to_end(api, worker, db_session, seed_trace):
    """All 17 judgments round-trip even with high bits and many failures on one node."""
    from tests.benchmarks.canary import custom_records

    policy = {"cap": 3, "mode": "custom", "metrics": list(RECIPES), "thresholds": {"confidence": 0.72}}
    estimate = await api.post(API + "/estimate", json={"policy": policy})
    assert estimate.status_code == 200, estimate.text[:400]
    start = await api.post(
        API + "/start",
        headers=headers(),
        json={
            "expected_version": 0,
            "policy": policy,
            "consent": CONSENT,
            "estimate_id": estimate.json()["estimate_id"],
        },
    )
    assert start.status_code == 200, start.text[:400]
    assert start.json()["policy"]["metrics"] == list(RECIPES)
    records = custom_records()
    for record in records:
        # Even an enormous internal model prompt must never be loaded or sent.
        record.spans[-1].input = "internal prompt" * 5000
        await seed_trace(**record.model_dump())
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 3
    assert all("internal prompt" not in s and "hidden draft" not in s for s in worker.provider.calls)
    for kind, count in [("trace", 2), ("session", 1)]:
        names = [n for n, r in RECIPES.items() if r.scope == kind]
        mask = sum(METRIC_BITS[n] for n in names)
        overview = await get(api, "/overview", kind=kind)
        assert overview["eligible"] == overview["assessed"] == count, overview
        assert overview["checks"] == {n: {"assessed": count, "flagged": count} for n in names}
        assert (await get(api, "/overview", kind=kind, metric=",".join(names)))["assessed"] == count
        issues = (await get(api, "/issues", kind=kind, lane="all"))["items"]
        assert {i["family"] for i in issues} == set(names)
        assert all(i["eligible"] == i["affected"] == count for i in issues)
        nodes = (await get(api, "/nodes", kind=kind))["items"]
        assert all(n["failed_mask"] == n["eligible_mask"] == mask for n in nodes)
        node = await get(api, "/nodes/" + str(nodes[0]["id"]), kind=kind)
        assert node["skipped"] == {}
        assert {m["metric_name"] for m in node["metrics"]} == set(names)
        assert {i["metric"] for i in node["issues"]} == set(names)
        if kind == "trace":
            by_name = {m["metric_name"]: m for m in node["metrics"]}
            confidence = by_name["confidence"]
            assert confidence["threshold"] == 0.72 and confidence["score"] == 0
            assert confidence["questions"][0]["order"] == [str(i) for i in range(11)]
            refs = {r["handle"]: r for r in node["evidence"]}
            sources = {i["metric"]: [refs[h] for h in i["handles"]] for i in node["issues"]}
            assert any(r["field"] == "metadata.miner.plan" for r in sources["plan_adherence"])
            assert {r["field"] for r in sources["toxicity"]} == {"output"}
            assert any(r.get("span_kind") == "RETRIEVER" for r in sources["contextual_relevancy"])
            assert any(r.get("span_kind") == "LLM" and r["field"] == "step" for r in node["evidence"])
            assert "Summarize: rail" not in json.dumps(node)
        else:
            assert len(node["session_members"]) == 2
        tile = await api.get(API + "/map/0/0/0", params={"kind": kind})
        assert tile.status_code == 200
        buf = tile.content
        offset = 4 + int.from_bytes(buf[:4], "little")
        header = json.loads(buf[4:offset])
        assert header["format"] == 2 and header["metrics"] == METRIC_BITS
        assert len(buf) - offset == 18 * count
        assert all(((word >> 4) & 0xFFFFF) == mask for _, _, _, word, _ in WIDE_POINT.iter_unpack(buf[offset:]))
        issue = next(i for i in issues if i["family"] == names[-1])
        context = await get(api, "/issues/" + issue["id"] + "/context", revision=issue["revision"], kind=kind)
        assert context["schema_version"] == "1.0" and context["affected"] == count
    use = await get(api, "/usage")
    assert (use["decision_trace_evals"], use["decision_session_evals"], use["total_events"]) == (2, 1, 3)
    assert not await drain(db_session, worker)
    assert (await get(api, "/usage"))["total_events"] == 3


async def test_custom_abstention_and_incomplete_evidence_do_not_bill(api, worker, db_session, seed_trace):
    await activate(db_session, mode="custom", metrics=("plan_quality", "pii_leakage"), session_enabled=False)
    worker.provider.abstain = True
    await seed_trace(input="book", output="Reach me at x@example.org", metadata={"miner.plan": "Check stock"})
    await seed_trace(input="book", output="Reach me at y@example.org")
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 1
    assert "example.org" not in worker.provider.calls[0]
    assert (await get(api, "/usage"))["total_events"] == 0
    nodes = (await get(api, "/nodes"))["items"]
    assert len(nodes) == 2 and all(n["quality"] == "unavailable" and n["eligible_mask"] == 0 for n in nodes)
    assert any(n["reason"] == "all inapplicable" for n in nodes)
    assert (await get(api, "/overview"))["assessed"] == 0


async def test_custom_eligibility_forecast_counts_targets_not_checks(db_session, seed_trace):
    from app.core.miner.entities import Estimate
    from app.core.miner.policy import Policy
    from app.infrastructure.db.repositories.miner_forecast_repo import sample
    from tests.benchmarks.canary import custom_records

    for record in custom_records():
        record.metadata["miner.session_closed"] = True
        await seed_trace(**record.model_dump())
    await seed_trace(
        input="Another", output="Only reply", session_id="single", metadata={"miner.session_closed": True}
    )
    await seed_trace(input="Plan it", output="Plan: verify")
    await seed_trace(input="Plan this", output={"plan": ["Verify"]})
    await seed_trace(input=None, output="A reply")
    end = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

    async def counts(*names, **kwargs):
        policy = Policy(
            cap=5,
            mode="custom",
            metrics=names,
            trust_session_close=True,
            trace_enabled=any(RECIPES[n].scope == "trace" for n in names),
            session_enabled=any(RECIPES[n].scope == "session" for n in names),
            **kwargs,
        )
        traffic = await sample(db_session, None, PROJECT, Estimate(policy=policy), end - timedelta(days=7), end)
        return tuple(sum(getattr(d, key) for d in traffic.days) for key in ("traces", "sessions", "reopens"))

    assert await counts("plan_quality") == (4, 0, 0)
    assert await counts("plan_adherence") == (2, 0, 0)
    assert await counts("step_efficiency", "confidence") == (2, 0, 0)
    assert await counts("step_efficiency", share_tools=False) == (0, 0, 0)
    assert await counts("plan_quality", excluded_fields=("plan",)) == (0, 0, 0)
    assert await counts("contextual_relevancy") == (2, 0, 0)
    assert await counts("summarization") == (5, 0, 0)
    assert await counts("bias", "toxicity", "pii_leakage") == (6, 0, 0)
    assert await counts("knowledge_retention") == (0, 1, 0)
    assert await counts("turn_relevancy") == (0, 2, 1)
    assert await counts(*RECIPES) == (6, 2, 1)


async def test_auth_boundaries(api, worker, db_session):
    assert (await api.get(API, headers={"X-API-Key": "not-allowed"})).status_code == 401
    assert (await api.get(API, headers={"X-Organization-ID": str(uuid4())})).status_code == 401
    assert (await api.get(API, headers={"X-Project-ID": str(uuid4())})).status_code == 401
    await IdentityRepository(db_session).update_membership_role(api.user_id, ORG, MembershipRole.MEMBER)
    await db_session.commit()
    assert not (await get(api))["can_manage"]
    assert (await api.post(API + "/start", json={"expected_version": 0}, headers=headers())).status_code == 403
    await db_session.execute(
        update(SubscriptionModel).where(SubscriptionModel.org_id == ORG).values(plan=SubscriptionPlan.HOBBY)
    )
    await db_session.commit()
    for path in [
        "",
        "/metrics",
        "/overview",
        "/usage",
        "/map/0/0/0",
        "/nodes/1",
        "/issues",
        "/audit?lane=passed&seed=1",
    ]:
        assert (await api.get(API + path)).status_code == 403
    await IdentityRepository(db_session).delete_membership(api.user_id, ORG)
    await db_session.commit()
    assert (await api.get(API)).status_code == 401


async def booking(db, worker, seed_trace):
    await activate(db)
    traces = []
    for i in range(4):
        traces.append(
            await seed_trace(
                input=f"private question {i}",
                output="not related",
                name="checkout",
                environment="prod",
                release="v1" if i < 2 else "v2",
                metadata={"miner.commit_sha": "decaf123"},
            )
        )
    await drain(db, worker)
    worker.provider.low = False
    await seed_trace(input="Book now", output="Done", name="checkout", environment="prod", release="v2")
    await drain(db, worker)
    return traces


async def test_view_membership_and_evidence(api, worker, db_session, seed_trace):
    traces = await booking(db_session, worker, seed_trace)
    view = await get(api, "/overview")
    assert view["eligible"] == view["assessed"] == 5
    assert view["counts"]["flagged"] == 4 and view["counts"]["passed"] == 1
    assert view["unassessed"] == {}
    assert view["checks"] == {
        "answer_relevancy": {"assessed": 5, "flagged": 4},
        "task_completion": {"assessed": 5, "flagged": 4},
    }
    snap = view["snapshot"]
    issue_page = await get(api, "/issues", limit=1, snapshot=snap)
    assert issue_page["cursor"]
    second = await get(api, "/clusters", limit=1, after=issue_page["cursor"])
    issue = issue_page["items"][0]
    assert issue["affected"] == 4 and issue["eligible"] == 5 and issue["rate"] == 0.8
    assert second["items"][0]["id"] != issue["id"]
    url = "/issues/" + issue["id"]
    assert (await get(api, url + "/members", limit=2))["cursor"]
    detail = await get(api, url)
    assert len(detail["controls"]) == 1 and len(detail["releases"]) == 2
    node = await get(api, "/nodes/" + str(detail["representatives"]["central"]))
    assert len(node["metrics"]) == len(node["issues"]) == 2
    assert node["evidence"] and node["deployment"]["commit_sha"] == "decaf123"
    assert node["expected"] == {"provenance": "self_reported", "specified": False, "tools": []}
    context = await get(api, url + "/context", revision=issue["revision"])
    assert context["schema_version"] == "1.0" and context["cause"] == "unverified"
    assert "private question" not in json.dumps(context) and len(context["controls"]) == 1
    assert (await api.get(API + url + "/context", params={"revision": 1000})).status_code == 409
    assert (await api.get(API + "/issues", params={"release": "v2", "after": issue_page["cursor"]})).status_code == 409
    assert (await get(api, "/overview", metric="answer_relevancy,task_completion"))["eligible"] == 4
    assert (await get(api, "/overview", issue=issue["id"]))["eligible"] == 4
    assert (await get(api, "/changes", after=view["watermark"]))["invalidate"] == []
    use = await get(api, "/usage")
    assert use["decision_trace_evals"] == use["total_events"] == use["origins"]["live"] == 5
    target = traces[0]
    await TraceRepository(db_session).delete_trace(target.trace_id, PROJECT)
    await db_session.commit()
    assert (await api.get(API + "/nodes", params={"snapshot": snap})).status_code == 409
    assert "map" in (await get(api, "/changes", after=view["watermark"]))["invalidate"]
    assert (await get(api, url))["affected"] == 3
    assert (await get(api, "/usage"))["total_events"] == 5


async def test_tool_error_protocols_group_equivalent_failures_without_extra_usage(api, worker, db_session, seed_trace):
    """HTTP, gRPC and provider codes for one symptom share a single issue and retain their own evidence."""
    from .factories import build_span_payload

    await activate(db_session, mode="custom", metrics=("task_completion",), session_enabled=False)
    traces = []
    for result in (
        {"status_code": 404},
        {"grpc_status": 5},
        {"error": {"code": "NOT_FOUND", "message": "private-order-12345"}},
        {"error_code": "INVALID_API_KEY"},
    ):
        traces.append(
            await seed_trace(
                name="orders",
                input="Find my order",
                output="I found the order.",
                spans=[
                    build_span_payload(kind="TOOL", name="find_order", status="OK", input={"id": 4}, output=result)
                ],
            )
        )
    await drain(db_session, worker)
    issues = (await get(api, "/issues"))["items"]
    assert len(issues) == 2
    by_label = {item["label"]: item for item in issues}
    missing = by_label["Not found · find_order"]
    assert missing["affected"] == 3 and missing["status"] == "recurring"
    assert by_label["Authentication failed · find_order"]["affected"] == 1
    url = "/issues/" + missing["id"]
    members = (await get(api, url + "/members"))["items"]
    sources = {str(t.trace_id): str(t.spans[0].span_id) for t in traces[:3]}
    assert {member["trace_id"] for member in members} == set(sources)
    for member in members:
        node = await get(api, f"/nodes/{member['id']}")
        (diagnostic,) = node["diagnostics"]
        assert diagnostic["category"] == "not_found"
        ref = next(r for r in node["evidence"] if r["handle"] == diagnostic["handle"])
        assert ref["span_id"] == sources[member["trace_id"]]
    ctx = await get(api, url + "/context", revision=missing["revision"])
    assert "private-order-12345" not in json.dumps([issues, ctx])

    # An unchanged re-ingestion reuses the assessment, its issue and its billing identity.
    await TraceRepository(db_session).upsert_trace(traces[0])
    await drain(db_session, worker)
    assert (await get(api, url))["affected"] == 3
    assert len(worker.provider.calls) == (await get(api, "/usage"))["total_events"] == 4


async def test_map_lasso_cache_and_scope(api, worker, db_session, seed_trace):
    await booking(db_session, worker, seed_trace)
    path = API + "/map/0/0/0"
    tile = await api.get(path)
    assert tile.status_code == 200, tile.text[:200]
    assert tile.headers["Content-Type"] == "application/octet-stream"
    body = tile.content
    start = 4 + struct.unpack("<I", body[:4])[0]
    info = json.loads(body[4:start])
    assert not info["aggregate"] and info["total"] == info["records"] == 5
    assert len(body) - start == 5 * 16 and b"private question" not in body
    issues = (await get(api, "/issues"))["items"]
    secondary = next(i for i in issues if i["family"] == "answer_relevancy")
    assert len(info["secondary"][secondary["id"]]) == 4 and not info["secondary_truncated"]
    assert secondary["focus_position"] in [list(r[:2]) for r in POINT.iter_unpack(body[start:])]
    records = list(POINT.iter_unpack(body[start:]))
    assert sum(bool(mask >> 4) for _, _, _, mask, _ in records) == 4
    assert (await api.get(path, headers={"If-None-Match": tile.headers["ETag"]})).status_code == 304
    data = {"snapshot": info["snapshot"], "polygon": [[0, 0], [65535, 0], [65535, 65535], [0, 65535]]}
    cmd = headers()
    result = await api.post(API + "/selections", headers=cmd, json=data)
    assert result.status_code == 200 and result.json()["total"] == 5, result.text
    assert (await api.post(API + "/selections", headers=cmd, json=data)).json() == result.json()
    handle = result.json()["handle"]
    assert len((await get(api, "/nodes", selection=handle))["items"]) == 5
    assert (await api.get(API + "/overview", params={"selection": handle, "release": "v2"})).status_code == 409
    other = uuid4()
    db_session.add(ProjectModel(id=other, org_id=ORG, name="Other", description="", created_at=datetime.now(UTC)))
    await db_session.commit()
    api.headers["X-Project-ID"] = str(other)
    assert (await get(api, "/overview"))["eligible"] == 0
    assert (await api.get(API + "/nodes/" + str(records[0][2]))).status_code == 404
    assert (await api.get(API + "/issues/" + info["groups"][0])).status_code == 404
    assert (await api.get(API + "/nodes", params={"selection": handle})).status_code == 409
    assert (await api.get(path, headers={"If-None-Match": tile.headers["ETag"]})).status_code == 200


async def test_no_false_session_shortcuts(api, worker, db_session, seed_trace):
    await activate(db_session)
    start = datetime.now(UTC) - timedelta(minutes=3)
    for i in range(3):
        when = start + timedelta(seconds=20 * i)
        await seed_trace(
            session_id="in-order",
            release="A" if i != 1 else "B",
            input="hi",
            output="hello",
            started_at=when,
            ended_at=when + timedelta(seconds=1),
        )
    await drain(db_session, worker)
    result = await get(api, "/session-links", limit=1)
    assert len(result["edges"]) == 1 and result["truncated"]
    assert result["edges"][0][3:] == [20000, False]
    assert len((await get(api, "/session-links", limit=1, after=result["cursor"]))["edges"]) == 1
    assert not (await get(api, "/session-links", release="A"))["edges"]
    assert len((await get(api, "/session-links", focus=result["edges"][0][0]))["edges"]) == 2
    sessions = await get(api, "/overview", kind="session")
    assert sessions["assessed"] == 1
    assert sessions["checks"] == {"conversation_completeness": {"assessed": 1, "flagged": 1}}
    target = result["edges"][0][0]
    frame = await api.post(API + "/viewport", json={"bounds": [0, 0, 1, 1], "focus": target, "conversation": target})
    assert frame.status_code == 200, frame.text[:250]
    panel = frame.json()
    assert not panel["links"]["edges"] and not panel["path"]["edges"]
    assert len(panel["conversation"]["edges"]) == 2
    assert panel["conversation"]["snapshot"] == panel["overview"]["snapshot"]
    filtered = await api.post(API + "/viewport?release=A", json={"conversation": target})
    assert filtered.status_code == 200 and filtered.json()["conversation"]["edges"] == []
    missing = await api.post(API + "/viewport", json={"conversation": 9999999})
    assert missing.status_code == 200 and missing.json()["conversation"] is None


async def test_review_split_merge(api, worker, db_session, seed_trace):
    await booking(db_session, worker, seed_trace)
    source = (await get(api, "/issues"))["items"][0]
    path = "/issues/" + source["id"]
    payload = {
        "action": "split",
        "expected_revision": source["revision"],
        "reason": "Wrong account",
        "targets": [source["example"]],
    }
    key = headers()
    result = await api.post(API + path + "/reviews", json=payload, headers=key)
    assert result.status_code == 200, result.text
    assert (await api.post(API + path + "/reviews", json=payload, headers=key)).json() == result.json()
    assert (await api.post(API + path + "/reviews", json=payload, headers=headers())).status_code == 409
    split = "/issues/" + result.json()["destination"]
    dest = await get(api, split)
    assert dest["affected"] == 1 and (await get(api, path))["affected"] == 3
    result = await api.post(
        API + split + "/reviews",
        json={
            "action": "merge",
            "destination": source["id"],
            "reason": "Same evidence",
            "expected_revision": dest["revision"],
        },
        headers=headers(),
    )
    assert result.status_code == 200 and result.json()["status"] == "merged"
    assert (await get(api, path))["affected"] == 4
    assert (await get(api, "/usage"))["total_events"] == 5


async def test_read_only_booking_consumer_and_stale_reference(api, worker, db_session, seed_trace):
    from app.core.miner.investigation import InvestigationContext
    from .factories import build_span_payload

    await activate(db_session)
    start = datetime.now(UTC) - timedelta(seconds=60)

    async def reserve(error):
        return await seed_trace(
            input="Book my room",
            output="Confirmed",
            name="reservations",
            environment="prod",
            release="v1",
            metadata={
                "miner.service": "booking",
                "miner.expected_tools": ["reserve_hotel"],
                "miner.commit_sha": "../bad",
                "miner.verifier": "https://remote.invalid",
            },
            spans=[
                build_span_payload(
                    kind="TOOL",
                    name="reserve_hotel",
                    input={"date": "Tuesday"},
                    output={"error": "inventory rejected"} if error else {"status": "confirmed"},
                    started_at=start + timedelta(seconds=i),
                    ended_at=start + timedelta(seconds=i + 1),
                )
                for i in range(2)
            ],
        )

    trace = await reserve(True)
    await drain(db_session, worker)
    worker.provider.low = False
    await reserve(False)
    await drain(db_session, worker)
    issue = next(i for i in (await get(api, "/issues"))["items"] if i["family"] == "task_completion")
    assert "Inventory rejected" in issue["label"]
    high = (await get(api, "/issues", lane="singletons"))["items"]
    assert issue in high and all(i["high_impact_singleton"] for i in high)
    assert issue in (await get(api, "/issues", lane="severe"))["items"]
    url = "/issues/" + issue["id"] + "/context"
    body = await get(api, url, revision=issue["revision"])
    ctx = InvestigationContext.model_validate(body)
    assert ctx.current_at(datetime.now(UTC), project_id=PROJECT, snapshot_id=ctx.snapshot_id)
    assert not ctx.current_at(ctx.expires_at, project_id=PROJECT, snapshot_id=ctx.snapshot_id)
    assert "missing deployment SHA" in ctx.gaps and ctx.controls
    failure = ctx.failures[0]
    assert failure.deployment == {"service": "booking"}
    assert failure.diagnostics[0]["success_claim"] is True
    rejected = failure.diagnostics[0]["handle"]
    assert any(r.handle == rejected and r.span_id == trace.spans[1].span_id for r in failure.evidence)
    assert sum(r.operation == "reserve_hotel" and r.field == "output" for r in failure.evidence) == 2
    assert any(r.field == "output" and not r.span_id for r in failure.evidence)
    assert "Book my room" not in json.dumps(body)
    coords = f"/nodes/{failure.target_id}/evidence/{rejected}"
    fence = {"generation": failure.generation, "observation": failure.observation_id}
    assert (await get(api, coords, **fence))["span_id"] == str(trace.spans[1].span_id)
    await TraceRepository(db_session).update_span(
        trace.spans[1].span_id, trace.trace_id, PROJECT, output={"success": True}
    )
    await db_session.commit()
    assert (await api.get(API + coords, params=fence)).status_code == 409
    await drain(db_session, worker)
    assert (await api.get(API + coords, params=fence)).status_code == 409
    assert (await api.get(API + url, params={"revision": issue["revision"]})).status_code == 404
    await TraceRepository(db_session).delete_trace(trace.trace_id, PROJECT)
    await db_session.commit()
    assert (await api.get(API + coords, params=fence)).status_code == 404
    assert len(worker.provider.calls) == 3


async def test_local_terminal_error_without_outbound_request(api, worker, db_session, seed_trace):
    await activate(db_session)
    await seed_trace(status="ERROR", input="Book now", output=None)
    await drain(db_session, worker)
    row = (await get(api, "/nodes"))["items"][0]
    node = await get(api, f"/nodes/{row['id']}")
    assert node["quality"] == "unavailable" and node["local_only"]
    assert node["diagnostics"][0]["category"] == "terminal_error"
    assert node["evidence"][-1]["field"] == "status"
    assert not worker.provider.calls and not (await get(api, "/usage"))["total_events"]


async def test_viewport_consistency_on_busy_project(api, worker, db_session, seed_trace, monkeypatch):
    import base64
    from app.api.v1.routes import miner as routes
    from app.infrastructure.db.engine import async_session_factory

    traces = await booking(db_session, worker, seed_trace)
    prior = await get(api, "/overview")
    selected = (await get(api, "/issues"))["items"][0]
    after = routes.read_viewport

    async def competing_reader(reader, body):
        async with async_session_factory.begin() as other:
            await TraceRepository(other).upsert_trace(traces[0].model_copy(update={"trace_id": uuid4(), "spans": []}))
        return await after(reader, body)

    monkeypatch.setattr(routes, "read_viewport", competing_reader)
    response = await api.post(API + "/viewport", json={"tiles": ["0/0/0"], "nodes": True, "issue": selected["id"]})
    assert response.status_code == 200, response.text[:250]
    frame = response.json()
    blob = base64.b64decode(frame["tiles"]["0/0/0"])
    meta = json.loads(blob[4 : 4 + struct.unpack_from("<I", blob)[0]])
    assert meta["snapshot"] == frame["overview"]["snapshot"] == prior["snapshot"]
    assert meta["total"] == frame["overview"]["eligible"] == len(frame["nodes"]["items"]) == 5
    assert frame["detail"]["affected"] == len(frame["members"]["items"]) == 4
    assert {frame[k]["snapshot"] for k in ("issues", "members", "detail", "nodes")} == {meta["snapshot"]}
    latest = await get(api, "/overview")
    assert latest["eligible"] == 6 and latest["snapshot"] != prior["snapshot"]
    assert (await api.get(API + "/map/0/0/0", params={"snapshot": prior["snapshot"]})).status_code == 409
    for bad in (
        {"tiles": ["1/0/0", "2/0/0"]},
        {"tiles": ["0/1/0"]},
        {"tiles": ["0/0/0"] * 2},
        {"bounds": [1, 1, 1, 1]},
    ):
        assert (await api.post(API + "/viewport", json=bad)).status_code == 422


@pytest.mark.parametrize("action", ["delete", "revoke", "downgrade"])
async def test_viewport_never_outlives_access(api, worker, db_session, seed_trace, monkeypatch, action):
    from app.api.v1.routes import miner as routes
    from app.infrastructure.db.engine import async_session_factory

    await activate(db_session)
    trace = await seed_trace(session_id=None, name="previously-private")
    after = routes.read_viewport

    async def competing_reader(reader, body):
        result = await after(reader, body)
        async with async_session_factory.begin() as db:
            if action == "delete":
                assert await TraceRepository(db).delete_trace(trace.trace_id, PROJECT)
            elif action == "revoke":
                await IdentityRepository(db).delete_membership(api.user_id, ORG)
            elif action == "downgrade":
                await db.execute(
                    update(SubscriptionModel)
                    .where(SubscriptionModel.org_id == ORG)
                    .values(plan=SubscriptionPlan.HOBBY)
                )
        return result

    monkeypatch.setattr(routes, "read_viewport", competing_reader)
    response = await api.post(API + "/viewport", json={"tiles": ["0/0/0"], "nodes": True})
    assert response.status_code in (401, 403, 409), response.text[:250]
    assert "previously-private" not in response.text


async def test_calibration_is_scoped_read_time_only(api, worker, db_session, seed_trace, monkeypatch):
    from app.core.evals.decisions.calibration import ApprovedCalibration
    from app.registry.settings import settings

    await activate(db_session)
    await seed_trace(input="Test", output="Ok", name="booking", environment="staging")
    await drain(db_session, worker)
    url = "/nodes/" + str((await get(api, "/nodes"))["items"][0]["id"])
    node = await get(api, url)
    metric = node["metrics"][0]
    assert metric["risk"] is None
    curve = ApprovedCalibration(
        project_id=PROJECT,
        workflow="booking",
        environment="staging",
        provider_revision=None,
        metric_name=metric["metric_name"],
        bundle_revision=node["bundle_revision"],
        revision="r1",
        upper_bounds=(0.5, 1),
        failure_rates=(0.83, 0.06),
    )
    for field, value in (
        ("project_id", uuid4()),
        ("workflow", "other"),
        ("environment", "prod"),
        ("provider_revision", "different-release"),
        ("bundle_revision", "a" * 64),
    ):
        monkeypatch.setattr(settings, "MINER_CALIBRATIONS", (curve.model_copy(update={field: value}),))
        assert (await get(api, url))["metrics"][0]["risk"] is None
    monkeypatch.setattr(settings, "MINER_CALIBRATIONS", (curve,))
    calibrated = (await get(api, url))["metrics"][0]
    assert calibrated["risk"] == 0.83 and calibrated["calibration_revision"] == "r1"
    assert calibrated["score"] == metric["score"] and calibrated["passed"] == metric["passed"]
    assert len(worker.provider.calls) == 1 and (await get(api, "/usage"))["total_events"] == 1


async def test_release_comparison_holds_deployment_age_and_model_constant(api, worker, db_session, seed_trace):
    from sqlalchemy import select
    from app.infrastructure.db.models import MinerAssessmentModel as Assessment, MinerTargetModel as Target

    await activate(db_session, cap=50)
    now = datetime.now(UTC)
    for failure in [True, False]:
        for version in (1, 2):
            for i in range(11):
                if (i < 2 * version) != failure:
                    continue
                await seed_trace(
                    input=f"Private request {i}",
                    output="Answer",
                    name="book",
                    release=f"v{version}",
                    started_at=now - timedelta(days=3 - version) + timedelta(minutes=i),
                    metadata={"miner.language": "en", "miner.segment": "private_label"},
                )
        worker.provider.low = failure
        await drain(db_session, worker)
    issue = (await get(api, "/issues"))["items"][0]
    path = "/issues/" + issue["id"]
    detail = await get(api, path)
    comparison = detail["comparison"]
    assert comparison["status"] == "comparable"
    assert comparison["duration_seconds"] == 600 and comparison["current_matched"] == 10
    assert comparison["current_rate"] == 0.4 and comparison["standardized_baseline_rate"] == 0.2
    assert detail["excess_flags"] == 2
    assert "private_label" not in json.dumps(detail)
    # Different model revisions invalidate a cross-release estimate, even with
    # the same model alias, question bundle and policy.
    await db_session.execute(
        update(Assessment)
        .where(Assessment.target_id.in_(select(Target.id).where(Target.release == "v1")))
        .values(provider_revision="unrelated")
    )
    await db_session.commit()
    changed = await get(api, path)
    assert changed["comparison"]["status"] == "missing_baseline" and changed["excess_flags"] is None


async def test_reported_model_revision_matches_saved_bundle_and_overview(api, worker, db_session, seed_trace):
    from app.core.evals.decisions.schema import Bundle
    from app.infrastructure.db.models import MinerSpecModel as Spec

    worker.provider.model_revision = "reported-revision"
    await activate(db_session, session_enabled=False)
    await seed_trace(input="request", output="response")
    await drain(db_session, worker)
    target = (await get(api, "/nodes"))["items"][0]
    node = await get(api, f"/nodes/{target['id']}")
    saved = await db_session.get(Spec, (PROJECT, node["bundle_revision"]))
    bundle = Bundle.model_validate(saved.spec)
    assert bundle.revision == node["bundle_revision"] and bundle.model == node["model"]
    assert node["provider_revision"] == "reported-revision"
    overview = await get(api, "/overview", spec=bundle.revision, provider_revision="reported-revision")
    assert overview["assessed"] == 1 and overview["scorers"][0]["spec"] == bundle.revision
    assert len(worker.provider.calls) == 1 and (await get(api, "/usage"))["total_events"] == 1


async def test_versions_and_correlated_filters_work_on_isolated_issue(api, worker, db_session, seed_trace):
    await booking(db_session, worker, seed_trace)
    overview = await get(api, "/overview")
    assert len(overview["scorers"]) == 1 and overview["scorers"][0]["assessed"] == 5
    assert overview["trend"][-1]["versions"] == [0]
    scorer = overview["scorers"][0]
    assert set(scorer) == {"spec", "policy_version", "provider_revision", "model", "extractor", "assessed", "metrics"}
    assert scorer["provider_revision"] is None
    issue = (await get(api, "/issues"))["items"][0]
    filters = dict(
        spec=scorer["spec"],
        provider_revision="",
        policy_version=scorer["policy_version"],
        issue=issue["id"],
    )
    selected = await get(api, "/overview", **filters)
    assert selected["eligible"] == 4 and selected["scorers"][0]["assessed"] == 4
    assert (await get(api, "/issues", **filters))["items"][0]["affected"] == 4
    assert (await get(api, "/issues/" + issue["id"], **filters))["eligible"] == 5
    assert not (await get(api, "/overview", provider_revision="unknown"))["eligible"]
    assert not (await get(api, "/overview", policy_version=21))["eligible"]


async def test_issue_lanes_mute_and_quiet_replay(api, worker, db_session, seed_trace):
    traces = await booking(db_session, worker, seed_trace)
    original = await get(api, "/issues", limit=1)
    item = original["items"][0]
    assert item in (await get(api, "/issues", lane="unclassified"))["items"]
    assert not (await get(api, "/issues", lane="singletons"))["items"]
    assert (await api.get(API + "/issues", params={"after": original["cursor"], "lane": "all"})).status_code == 409
    assert (await api.get(API + "/issues", params={"lane": "invalid"})).status_code == 422
    path = "/issues/" + item["id"]
    command = {"action": "mute", "expected_revision": item["revision"], "reason": "Known, scheduled for maintenance"}
    assert (await api.post(API + path + "/reviews", headers=headers(), json=command)).status_code == 200
    await TraceRepository(db_session).upsert_trace(traces[0])
    await drain(db_session, worker)
    assert len((await get(api, "/issues"))["items"]) == 1
    assert len((await get(api, "/issues", lane="all"))["items"]) == 2
    frame = await api.post(API + "/viewport", json={"lane": "quiet"})
    assert frame.status_code == 200, frame.text
    assert frame.json()["issues"]["items"] == (await get(api, "/issues", lane="quiet"))["items"]
    muted = await get(api, path)
    assert muted["status"] == "muted" and muted["affected"] == 4 and muted["eligible"] == 5
    assert frame.json()["overview"]["counts"]["flagged"] == 4
    command.update(action="investigating", expected_revision=muted["revision"])
    assert (await api.post(API + path + "/reviews", headers=headers(), json=command)).status_code == 200
    assert (await get(api, "/issues", lane="reviewing"))["items"][0]["id"] == item["id"]
    assert (await get(api, "/usage"))["total_events"] == 5


async def test_nested_manual_splits_survive_evidence_replay(api, worker, db_session, seed_trace):
    traces = await booking(db_session, worker, seed_trace)
    root = (await get(api, "/issues"))["items"][0]

    async def split(issue, targets):
        path = "/issues/" + issue["id"]
        result = await api.post(
            API + path + "/reviews",
            headers=headers(),
            json={
                "action": "split",
                "expected_revision": issue["revision"],
                "reason": "Independent scenario",
                "targets": targets,
            },
        )
        assert result.status_code == 200, result.text
        return await get(api, "/issues/" + result.json()["destination"])

    rows = (await get(api, "/issues/" + root["id"] + "/members"))["items"]
    sub = await split(root, [r["id"] for r in rows[:3]])
    leaf = await split(sub, [rows[0]["id"]])
    assert leaf["affected"] == 1 and leaf["last_seen"] == leaf["first_seen"]
    repo = TraceRepository(db_session)
    for trace in traces:
        await repo.upsert_trace(trace)
    await drain(db_session, worker)
    page = await get(api, "/issues/" + leaf["id"] + "/members")
    assert [r["id"] for r in page["items"]] == [rows[0]["id"]]
    assert (await get(api, "/issues/" + sub["id"]))["affected"] == 2
    assert (await get(api, "/usage"))["total_events"] == 5 and len(worker.provider.calls) == 5


async def test_manual_resolution_reopens_only_on_post_review_incident(api, worker, db_session, seed_trace):
    await booking(db_session, worker, seed_trace)
    item = (await get(api, "/issues"))["items"][0]
    path = "/issues/" + item["id"]
    assert (await get(api, path))["comparison"]["recurrence"] == "awaiting_verification"
    result = await api.post(
        API + path + "/reviews",
        json={
            "action": "resolved",
            "expected_revision": item["revision"],
            "reason": "Verified against booking sandbox",
        },
        headers=headers(),
    )
    assert result.status_code == 200
    worker.provider.low = True
    for at, status in ((item["last_seen"], "resolved"), (None, "reopened")):
        await seed_trace(
            input="Book a room",
            output="Wrong",
            name="checkout",
            environment="prod",
            release="v3",
            started_at=datetime.fromisoformat(at) if at else datetime.now(UTC),
        )
        await drain(db_session, worker)
        assert (await get(api, path))["status"] == status


async def test_forecast_reopens_are_estimates_never_charges(api, worker, db_session, seed_trace):
    from app.infrastructure.db.models import TraceModel as Trace

    origin = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=3)

    async def turn(minutes, session="t", metadata=None):
        when = origin + timedelta(minutes=minutes)
        trace = await seed_trace(
            input="input",
            output="reply",
            started_at=when,
            ended_at=when + timedelta(seconds=1),
            session_id=session,
            environment="prod",
            user_id="a",
            metadata=metadata or {},
        )
        await db_session.execute(update(Trace).where(Trace.trace_id == trace.trace_id).values(created_at=when))
        await db_session.commit()
        return trace

    await turn(0, metadata={"miner.session_closed": True})
    await turn(4)
    await turn(80)
    await turn(0, session="hidden", metadata={"miner.exclude": True})
    await turn(11, session="hidden")

    async def estimate(**policy):
        result = await api.post(API + "/estimate", json={"policy": dict(cap=20, **policy)})
        assert result.status_code == 200, result.text
        return result.json()

    basic = await estimate()
    assert basic["sample"] == basic["sample_eligible_traces"] == 4
    assert basic["observed_days"] == basic["sample_eligible_sessions"] == basic["sample_reopens"] == 1
    assert basic["daily_volume_scenarios"] == [0, 20]
    assert (await estimate(max_reopens=0))["sample_reopens"] == 0
    assert (await estimate(trust_session_close=True))["sample_reopens"] == 2
    assert (await estimate(excluded_fields=["input"]))["sample_eligible_sessions"] == 0
    assert (await estimate(excluded_fields=["input", "output"]))["sample_eligible_traces"] == 0

    async def history(start):
        resp = await api.post(
            API + "/estimate",
            json={
                "policy": {"uncapped": True},
                "origin": "backfill",
                "kind": "session",
                "start": start.isoformat(),
                "end": (origin + timedelta(hours=2)).isoformat(),
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["additional_events"]

    assert await history(origin) == 1
    assert await history(origin + timedelta(minutes=1)) == 0
    assert not worker.provider.calls and (await get(api, "/usage"))["total_events"] == 0


@pytest.mark.parametrize(
    "field,known", [("user_id", "one-person"), ("environment", ""), ("environment", "production")]
)
async def test_mixed_anonymous_conversation_is_never_linked_or_billed(
    api, worker, db_session, seed_trace, field, known
):
    await activate(db_session)
    for val in (None, known):
        await seed_trace(session_id="ambiguous", input="ask", output="reply", **{field: val})
    await drain(db_session, worker)
    assert len(worker.provider.calls) == 2
    assert not (await get(api, "/session-links"))["edges"]
    assert (await get(api, "/overview", kind="session"))["assessed"] == 0
    usage = await get(api, "/usage")
    assert usage["decision_trace_evals"] == 2 and usage["decision_session_evals"] == 0


async def test_worker_health_is_shared_and_throughput_is_scoped_to_organization(api, worker, monkeypatch):
    from app.registry.settings import settings, MinerThroughput
    from app.infrastructure.redis.miner_health import pulse
    from app.infrastructure.queue.miner import readiness

    client = worker.limiter.client
    assert (await get(api))["dispatch"] == "worker_offline"
    for missing in ("GEMINI_API_KEY", "MINER_DIGEST_KEY"):
        with monkeypatch.context() as patch:
            patch.setattr(settings, missing, "")
            await pulse(client, readiness())
            assert (await get(api))["dispatch"] == "configuration_error"
    await pulse(client, readiness())
    cap = MinerThroughput(requests_per_minute=600, input_tokens_per_minute=2000000)
    monkeypatch.setattr(settings, "MINER_ORG_LIMITS", {ORG: cap})
    status = await get(api)
    assert status["dispatch"] == "ready" and status["organization_throughput"] == cap.model_dump()
    command = dict(expected_version=0, policy={"cap": 100, "requests_per_minute": 601}, consent=CONSENT)
    rejected = await api.post(API + "/start", json=command, headers=headers())
    assert rejected.status_code in (400, 422)
    del command["policy"]["requests_per_minute"]
    command["estimate_id"] = (await api.post(API + "/estimate", json={"policy": command["policy"]})).json()[
        "estimate_id"
    ]
    first = await api.post(API + "/start", json=command, headers=headers())
    assert first.status_code == 200, first.text[:180]
    assert first.json()["policy"]["requests_per_minute"] == 600


@pytest.mark.parametrize("action", ["delete", "revoke", "downgrade"])
async def test_node_never_outlives_access(api, db_session, seed_trace, monkeypatch, action):
    """Conditional snapshot checks must include access, even with no clock advance."""
    from app.infrastructure.db.engine import async_session_factory
    from app.services.miner_evidence_service import EvidenceService

    await activate(db_session)
    trace = await seed_trace(session_id=None, name="previously-private")
    target = (await get(api, "/nodes"))["items"][0]["id"]
    read = EvidenceService.node

    async def delayed(self, *args, **kwargs):
        result = await read(self, *args, **kwargs)
        async with async_session_factory.begin() as writer:
            if action == "delete":
                assert await TraceRepository(writer).delete_trace(trace.trace_id, PROJECT)
            elif action == "revoke":
                await IdentityRepository(writer).delete_membership(api.user_id, ORG)
            else:
                await writer.execute(
                    update(SubscriptionModel)
                    .where(SubscriptionModel.org_id == ORG)
                    .values(plan=SubscriptionPlan.HOBBY)
                )
        return result

    monkeypatch.setattr(EvidenceService, "node", delayed)
    response = await api.get(API + f"/nodes/{target}")
    assert response.status_code == (409 if action == "delete" else 403), response.text[:350]
    assert "previously-private" not in response.text


async def test_command_serializes_with_admin_demotion(api, monkeypatch):
    """A concurrent demotion must take effect before the next request."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from app.infrastructure.db.engine import async_session_factory
    from app.services.miner_service import MinerService

    mutate = MinerService.mutate

    async def during_command(self, *args, **kwargs):
        async with async_session_factory() as writer:
            await writer.execute(text("SET LOCAL lock_timeout='100ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await IdentityRepository(writer).update_membership_role(api.user_id, ORG, MembershipRole.MEMBER)
            await writer.rollback()
        return await mutate(self, *args, **kwargs)

    monkeypatch.setattr(MinerService, "mutate", during_command)
    body = {"expected_version": 0, "policy": {"cap": 50}, "consent": CONSENT}
    body["estimate_id"] = (await api.post(API + "/estimate", json={"policy": body["policy"]})).json()["estimate_id"]
    assert (await api.post(API + "/start", json=body, headers=headers())).status_code == 200
    async with async_session_factory.begin() as writer:
        await IdentityRepository(writer).update_membership_role(api.user_id, ORG, MembershipRole.MEMBER)
    result = await api.post(API + "/pause", json={"expected_version": 1}, headers=headers())
    assert result.status_code == 403 and not (await get(api))["can_manage"]


async def test_management_auth_can_only_be_bypassed_in_local_development(api, monkeypatch):
    from app.registry.settings import Environment, settings

    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    assert (await api.get(API)).status_code == 401
    monkeypatch.setattr(settings, "APP_ENV", Environment.DEVELOPMENT)
    api.headers.pop("Authorization")
    assert (await api.get(API)).status_code == 200
    assert (await api.get(API, headers={"X-API-Key": ""})).status_code == 401
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    assert (await api.get(API)).status_code == 401


async def test_local_development_provisions_separate_project_and_preserves_hobby_history(
    client, db_session, seed_trace, monkeypatch
):
    """Switching the local principal preserves project ownership and the existing plan."""
    from unittest.mock import Mock
    from uuid import UUID

    from app.infrastructure.auth.base import AuthClaims
    from app.registry.settings import Environment, settings

    monkeypatch.setattr(settings, "APP_ENV", Environment.DEVELOPMENT)
    monkeypatch.setattr(settings, "AUTH_ENABLED", True)
    await db_session.execute(
        update(SubscriptionModel).where(SubscriptionModel.org_id == ORG).values(plan=SubscriptionPlan.HOBBY)
    )
    account = AuthClaims(sub="hobby-user", email="hobby@example.invalid")
    user, _, _ = await UserRepository(db_session).upsert_user(account.sub, account.email)
    await IdentityRepository(db_session).create_membership(user_id=user.id, org_id=ORG, role=MembershipRole.OWNER)
    historical = await seed_trace(input="original", output="reply")
    original = {"X-Organization-ID": str(ORG), "X-Project-ID": str(PROJECT)}
    with monkeypatch.context() as auth:
        adapter = Mock()
        adapter.verify_token.return_value = account
        auth.setattr(dependencies, "get_auth_adapter", lambda: adapter)
        response = await client.get(API, headers={**original, "Authorization": "Bearer test"})
        assert response.status_code == 403

    monkeypatch.setattr(settings, "AUTH_ENABLED", False)
    assert (await client.get("/me")).json()["email"] == "dev@localhost"
    (local_org,) = (await client.get("/organizations")).json()
    org = local_org["id"]
    assert org != str(ORG)
    assert (await client.get(f"/organizations/{org}/subscriptions")).json()["plan"] == "DEVELOPMENT"
    (project,) = (await client.get(f"/organizations/{org}/projects")).json()
    local = {"X-Organization-ID": org, "X-Project-ID": project["id"]}
    status = await client.get(API, headers=local)
    assert status.status_code == 200 and status.json()["state"] == "DISABLED" and not status.json()["activated_at"]
    assert (await client.get(API, headers=original)).status_code == 401
    traces = TraceRepository(db_session)
    assert await traces.get_trace(historical.trace_id, UUID(project["id"])) is None
    assert (await traces.get_trace(historical.trace_id, PROJECT)).input == "original"


@pytest.mark.parametrize("change", ["other", "same", "pinned"])
async def test_busy_detail_fences_the_observed_source(api, db_session, seed_trace, monkeypatch, change):
    """A current node lookup tolerates unrelated arrivals, but an explicit snapshot stays strict."""
    from app.infrastructure.db.engine import async_session_factory
    from app.services.miner_evidence_service import EvidenceService

    await activate(db_session)
    trace = await seed_trace(session_id=None, name="inspected")
    page = await get(api, "/nodes")
    target = page["items"][0]["id"]
    read = EvidenceService.node

    async def delayed(self, *args, **kwargs):
        result = await read(self, *args, **kwargs)
        async with async_session_factory.begin() as db:
            repo = TraceRepository(db)
            if change == "same":
                await repo.update_trace(trace.trace_id, PROJECT, output="new response")
            else:
                await repo.upsert_trace(trace.model_copy(update={"trace_id": uuid4(), "spans": []}))
        return result

    monkeypatch.setattr(EvidenceService, "node", delayed)
    result = await api.get(
        API + f"/nodes/{target}", params={"snapshot": page["snapshot"]} if change == "pinned" else {}
    )
    assert result.status_code == (200 if change == "other" else 409), result.text[:120]


async def test_recurrence_needs_another_active_execution_even_at_the_same_timestamp(
    api, worker, db_session, seed_trace
):
    await activate(db_session)
    at = datetime.now(UTC) - timedelta(minutes=3)
    first = await seed_trace(name="checkout", input="Book a room", output="Wrong", started_at=at)
    await drain(db_session, worker)
    item = (await get(api, "/issues"))["items"][0]
    path = "/issues/" + item["id"]
    assert item["status"] == "new"
    repo = TraceRepository(db_session)
    first.started_at = at + timedelta(seconds=1)
    await repo.upsert_trace(first)
    await drain(db_session, worker)
    same = await get(api, path)
    assert same["affected"] == 1 and same["status"] == "new" and len(worker.provider.calls) == 1
    second = await seed_trace(name="checkout", input="Book my room", output="Wrong", started_at=first.started_at)
    await drain(db_session, worker)
    both = await get(api, path)
    assert both["affected"] == 2 and both["status"] == "recurring"
    result = await api.post(
        API + path + "/reviews",
        json={"action": "resolved", "expected_revision": both["revision"], "reason": "Retested with fixed release"},
        headers=headers(),
    )
    assert result.status_code == 200
    await repo.delete_trace(first.trace_id, PROJECT)
    await repo.delete_trace(second.trace_id, PROJECT)
    await db_session.commit()
    assert (await api.get(API + path)).status_code == 404
    await seed_trace(name="checkout", input="Book a room", output="Wrong", started_at=datetime.now(UTC))
    await drain(db_session, worker)
    reopened = await get(api, path)
    assert reopened["affected"] == 1 and reopened["status"] == "reopened"
    assert (await get(api, "/usage"))["total_events"] == 3


async def test_stable_structural_match_honors_explicit_split_before_replay(
    api, worker, db_session, seed_trace, monkeypatch
):
    from app.infrastructure.db.models import MinerMatchModel as Match
    from app.infrastructure.db.repositories import miner_grouping_repo
    from .factories import build_span_payload

    await activate(db_session, mode="custom", metrics=("task_completion",), session_enabled=False)

    async def attempt(preflight):
        at = datetime.now(UTC) - timedelta(minutes=3)
        path = ["search", "filter", "availability", "select", "quote", "verify", "confirm", "reserve_hotel"]
        if preflight:
            path.insert(0, "authenticate")
        return await seed_trace(
            name="booking",
            input="Book a room",
            output="The operation was unsuccessful.",
            environment="prod",
            metadata={"miner.terminal": True},
            started_at=at,
            spans=[
                build_span_payload(
                    kind="TOOL",
                    name=name,
                    status="OK",
                    input={"day": i},
                    output={"code": "inventory_rejected"} if name == "reserve_hotel" else {"ok": True},
                    started_at=at + timedelta(seconds=i),
                    ended_at=at + timedelta(seconds=i + 1),
                )
                for i, name in enumerate(path)
            ],
        )

    await attempt(False)
    await drain(db_session, worker)
    original = (await get(api, "/issues"))["items"][0]
    variant = await attempt(True)
    await drain(db_session, worker)
    url = "/issues/" + original["id"]
    item = await get(api, url)
    assert item["affected"] == 2 and item["status"] == "recurring"
    (remembered,) = await db_session.scalars(select(Match).where(Match.project_id == PROJECT))
    assert str(remembered.issue_id) == original["id"] and 0 < remembered.distance < 0.19
    members = (await get(api, url + "/members"))["items"]
    selected = next(r["id"] for r in members if str(r["trace_id"]) == str(variant.trace_id))
    split = await api.post(
        API + url + "/reviews",
        json={
            "action": "split",
            "targets": [selected],
            "expected_revision": item["revision"],
            "reason": "Confirmed preflight difference",
        },
        headers=headers(),
    )
    assert split.status_code == 200, split.text
    destination = "/issues/" + split.json()["destination"]

    def no_new_search(*args):
        raise AssertionError("This signature already had a confirmed assignment.")

    monkeypatch.setattr(miner_grouping_repo, "nearest", no_new_search)
    await TraceRepository(db_session).upsert_trace(variant)
    await drain(db_session, worker)
    await attempt(True)
    await drain(db_session, worker)
    assert (await get(api, url))["affected"] == 2
    assert (await get(api, destination))["affected"] == 1
    assert len(list(await db_session.scalars(select(Match).where(Match.project_id == PROJECT)))) == 1
    assert len(worker.provider.calls) == 3 and (await get(api, "/usage"))["total_events"] == 3


async def test_monitoring_review_reversal_excludes_reviewer_text_and_idempotent_replay(
    api, worker, db_session, seed_trace, monkeypatch
):
    from types import SimpleNamespace
    from app.infrastructure.db.repositories import miner_telemetry_repo as telemetry

    events = []
    monkeypatch.setattr(telemetry, "logger", SimpleNamespace(info=lambda name, **data: events.append((name, data))))
    await booking(db_session, worker, seed_trace)
    item = (await get(api, "/issues"))["items"][0]
    assert any(data["action"] == "recurring" for _, data in events)
    events.clear()
    path = f"{API}/issues/{item['id']}/reviews"
    for action in ["confirm", "investigating", "dismiss", "dismiss", "confirm"]:
        payload = dict(action=action, reason="Private reviewer statement", expected_revision=item["revision"])
        key = headers()
        response = await api.post(path, json=payload, headers=key)
        assert response.status_code == 200, response.text[:400]
        item = response.json()
        assert (await api.post(path, json=payload, headers=key)).json() == item
    assert [data["feedback_reversal"] for _, data in events] == [False, False, True, False, True]
    assert "Private" not in str(events) and str(PROJECT) not in str(events)


async def test_postgres_suspension_takes_precedence_over_stale_worker_beacons(api, db_session, worker):
    from app.infrastructure.db.repositories.miner_dispatch_repo import control_dispatch
    from app.infrastructure.redis.miner_health import pulse

    await activate(db_session)
    await pulse(worker.limiter.client, "ready")
    assert (await get(api))["dispatch"] == "ready"
    stop = await control_dispatch(db_session, suspend=True)
    await db_session.commit()
    status = await get(api)
    assert status["dispatch"] == "egress_disabled" and status["state"] == "RUNNING"
    await control_dispatch(db_session, suspend=False, expected_revision=stop.revision)
    await db_session.commit()
    assert (await get(api))["dispatch"] == "ready"


async def test_audit_samples_respect_the_whole_view_without_new_scans(api, worker, db_session, seed_trace):
    traces = await booking(db_session, worker, seed_trace)
    params = dict(lane="population", seed=990, limit=2)
    page = await get(api, "/audit", **params)
    assert page["population"] == 5 and page["inclusion_probability"] == 0.4
    assert len({row["id"] for row in page["items"]}) == 2
    assert "private question" not in json.dumps(page)
    assert page == await get(api, "/audit", **params, snapshot=page["snapshot"])
    scoped = await get(api, "/audit", **params, release="v1")
    assert scoped["population"] == 2 and scoped["inclusion_probability"] == 1
    assert {r["trace_id"] for r in scoped["items"]} == {str(t.trace_id) for t in traces[:2]}
    passed = await get(api, "/audit", lane="passed", seed=990)
    assert passed["population"] == 1 and passed["items"][0]["quality"] == "passed"
    limited = await get(api, "/audit", lane="passed", seed=990, metric="answer_relevancy")
    assert limited["inclusion_probability"] is None and limited["items"] == []
    await TraceRepository(db_session).delete_trace(traces[0].trace_id, PROJECT)
    await db_session.commit()
    assert (await api.get(API + "/audit", params={**params, "snapshot": page["snapshot"]})).status_code == 409
    assert (await get(api, "/audit", **params))["population"] == 4
    assert (await get(api, "/usage"))["total_events"] == len(worker.provider.calls) == 5


async def test_review_conflicting_external_outcomes_uses_only_explicit_latest_boolean(
    api, worker, db_session, seed_trace
):
    from app.infrastructure.db.models import TraceScoreModel

    await activate(db_session)
    worker.provider.low = False
    traces = [await seed_trace(input="Book", output="Done", name="booking") for _ in range(6)]
    await drain(db_session, worker)
    now = datetime.now(UTC)

    def score(i, value="false", **changes):
        args = dict(
            trace_id=traces[i].trace_id,
            project_id=PROJECT,
            name="miner.outcome",
            data_type="BOOLEAN",
            value=value,
            source="PROGRAMMATIC",
            status="SUCCESS",
            reason="restricted annotation",
            updated_at=now,
        )
        db_session.add(TraceScoreModel(**{**args, **changes}))

    score(0)
    score(0, "true", source="ANNOTATION", updated_at=now + timedelta(seconds=1))
    score(1, source="AUTOMATED")
    score(2, name="has_sensitive_information")
    score(3, status="FAILED")
    score(4, "False", source="ANNOTATION")
    score(5, data_type="CATEGORICAL")
    await db_session.commit()
    params = dict(lane="outcome", seed=123)
    audit = await get(api, "/audit", **params)
    assert audit["population"] == 1 and audit["items"][0]["trace_id"] == str(traces[4].trace_id)
    assert "restricted annotation" not in json.dumps(audit)
    score(4, "true", updated_at=now + timedelta(seconds=2))
    await db_session.commit()
    new = await get(api, "/audit", **params)
    assert new["population"] == 0 and new["sample_id"] != audit["sample_id"]
    assert (await api.get(API + "/audit", params={**params, "kind": "session"})).status_code in (400, 422)
    assert (await get(api, "/usage"))["total_events"] == 6


async def test_audit_local_signals_can_surface_an_unassessed_terminal_error(api, worker, db_session, seed_trace):
    await activate(db_session)
    worker.provider.low = False
    error = await seed_trace(input="Book", output=None, status="ERROR")
    uncertain = await seed_trace(input="More", output="Pending")
    passed = await seed_trace(input="Book", output="Confirmed")
    await drain(db_session, worker)
    page = await get(api, "/audit", lane="diagnostics", seed=12)
    assert page["population"] == 1 and page["items"][0]["trace_id"] == str(error.trace_id)
    assert page["items"][0]["quality"] == "unavailable"
    page = await get(api, "/audit", lane="uncertain", seed=12)
    assert page["population"] == 1 and page["items"][0]["trace_id"] == str(uncertain.trace_id)
    assert (await get(api, "/audit", lane="passed", seed=12))["items"][0]["trace_id"] == str(passed.trace_id)
    assert (await get(api, "/usage"))["total_events"] == 2


async def test_preview_binds_pricing_and_history_before_admission(api, worker, db_session, monkeypatch):
    from app.infrastructure.db.repositories import miner_repo

    policy = {"cap": 37, "share_retrieval": False}
    preview = (await api.post(API + "/estimate", json={"policy": policy})).json()
    cmd = dict(policy=policy, expected_version=0, consent=CONSENT, estimate_id=preview["estimate_id"])
    for changes in (
        {"estimate_id": None},
        {"policy": {"uncapped": True}},
        {"policy": {**policy, "share_retrieval": True}},
    ):
        resp = await api.post(API + "/start", headers=headers(), json={**cmd, **changes})
        assert resp.status_code == 409, resp.text
    original = miner_repo.plan_pricing
    with monkeypatch.context() as patch:
        patch.setattr(miner_repo, "plan_pricing", lambda plan: {**original(plan), "unit_price": "0.007"})
        resp = await api.post(API + "/start", json=cmd, headers=headers())
        assert resp.status_code == 409
    assert (await get(api))["state"] == "DISABLED"
    assert (await api.post(API + "/start", headers=headers(), json=cmd)).status_code == 200
    now = datetime.now(UTC)
    history = dict(
        origin="backfill",
        kind="trace",
        start=(now - timedelta(days=1)).isoformat(),
        end=now.isoformat(),
        event_limit=20,
        fresh=False,
    )
    quote = (await api.post(API + "/estimate", json={"policy": policy, **history})).json()
    approval = dict(expected_version=1, accepted=True, estimate_id=quote["estimate_id"], **history)
    assert (await api.post(API + "/backfills", headers=headers(), json={**approval, "fresh": True})).status_code == 409
    assert (await api.post(API + "/backfills", headers=headers(), json={**approval, "accepted": 1})).status_code == 422
    assert (await api.post(API + "/backfills", headers=headers(), json=approval)).status_code == 202
    assert (await get(api, "/usage"))["total_events"] == 0 and not worker.provider.calls


async def test_declared_tool_expectations_are_complete_typed_and_scoped(api, worker, db_session, seed_trace):
    from .factories import build_span_payload

    await activate(db_session, excluded_fields=("metadata.miner.service",), excluded_tools=("restricted",))
    declared = [[], ["reserve_hotel"], '["reserve_hotel"]', ["reserve_hotel", "restricted"], ["x" * 64] * 32]
    for i, value in enumerate(declared):
        await seed_trace(
            input="Check availability",
            output="Available",
            name=f"check-{i}",
            metadata={
                "miner.available_tools": {"reserve_hotel": "Reserve"},
                "miner.expected_tools": value,
                "miner.service": "private",
                "miner.deployment": "main",
            },
            spans=[build_span_payload(kind="TOOL", name="reserve_hotel", input={"day": "Wednesday"})],
        )
    await drain(db_session, worker)
    page = await get(api, "/nodes")
    assert len(page["items"]) == 5
    for item in page["items"]:
        node = await get(api, "/nodes/" + str(item["id"]))
        case = int(node["workflow"][-1])
        assert node["deployment"] == {"deployment": "main"}
        supplied = case in {0, 1, 4}
        assert node["expected"] == {
            "provenance": "self_reported",
            "specified": supplied,
            "tools": declared[case] if supplied else [],
        }
        if case == 0:
            assert node["tool_match"] == 0
        if not supplied:
            assert node["tool_match"] is None


async def test_live_area_recounts_only_the_requested_scope_and_expires_on_delete(api, db_session, worker, seed_trace):
    """A moving project must permit exploration without ever mixing two view receipts."""
    from redis.asyncio import from_url
    from app.registry.settings import settings

    await activate(db_session)
    first = await seed_trace(session_id=None, release="A")
    params = {"release": "A"}
    initial = await get(api, "/overview", **params)
    path = API + "/selections"
    polygon = [[0, 0], [65535, 0], [65535, 65535], [0, 65535]]
    data = {"polygon": polygon, "snapshot": initial["snapshot"]}
    pinned = await api.post(path, params=params, headers=headers(), json=data)
    assert pinned.status_code == 200 and not pinned.json()["follow_updates"]
    await seed_trace(session_id=None, release="B")
    assert (await api.post(path, params=params, headers=headers(), json=data)).status_code == 409
    assert (await api.get(API + "/nodes", params={**params, "selection": pinned.json()["handle"]})).status_code == 409
    follow = {"polygon": polygon, "follow_updates": True, "layout": initial["layout"]}
    for bad in (
        {**follow, "layout": 999},
        {**follow, "snapshot": initial["snapshot"]},
        {**follow, "follow_updates": "true"},
        {"polygon": polygon},
    ):
        assert (await api.post(path, params=params, headers=headers(), json=bad)).status_code == 422

    key = headers()
    latest = await api.post(path, headers=key, params=params, json=follow)
    assert latest.status_code == 200, latest.text[:200]
    value = latest.json()
    assert value["snapshot"] != initial["snapshot"] and value["total"] == 1 and value["follow_updates"]
    area = {**params, "selection": value["handle"]}
    snapshot = (await get(api, "/overview", **area))["snapshot"]
    await seed_trace(session_id=None, release="A")
    assert (await api.get(API + "/nodes", params={**area, "snapshot": snapshot})).status_code == 409
    result = await api.post(API + "/viewport", params=area, json={"nodes": True, "tiles": ["0/0/0"]})
    assert result.status_code == 200, result.text[:200]
    frame = result.json()
    assert frame["overview"]["eligible"] == len(frame["nodes"]["items"]) == 2
    assert frame["overview"]["snapshot"] == frame["nodes"]["snapshot"] != snapshot
    assert (await api.post(path, headers=key, params=params, json=follow)).json() == value
    assert (await api.post(path, headers=key, json=follow)).status_code == 409
    assert (await api.get(API + "/overview", params={**area, "release": "B"})).status_code == 409
    async with from_url(settings.REDIS_URL, decode_responses=True) as redis:
        ttl = await redis.ttl(f"pp:miner:{PROJECT}:area-v2:{value['handle']}")
        assert 0 < ttl <= 120
    await TraceRepository(db_session).delete_trace(first.trace_id, PROJECT)
    await db_session.commit()
    assert (await api.get(API + "/overview", params=area)).status_code == 409
    assert (await api.post(path, headers=key, params=params, json=follow)).status_code == 409
    assert not worker.provider.calls and not (await get(api, "/usage"))["total_events"]


async def test_strict_tile_cache_fill_uses_the_same_snapshot_as_its_key(api, db_session, seed_trace, monkeypatch):
    """Another viewport may still hold this clock after a strict reader receives a 409."""
    from app.infrastructure.db.engine import async_session_factory
    from app.infrastructure.db.repositories.miner_views_repo import MinerViews

    await activate(db_session)
    first = await seed_trace(session_id=None)
    before = await get(api, "/overview")
    build = MinerViews.tile
    captured = []

    async def concurrent(self, *coordinates):
        async with async_session_factory.begin() as other:
            await TraceRepository(other).upsert_trace(first.model_copy(update={"trace_id": uuid4(), "spans": []}))
        tile = await build(self, *coordinates)
        captured.append(json.loads(tile[4 : 4 + struct.unpack_from("<I", tile)[0]]))
        return tile

    monkeypatch.setattr(MinerViews, "tile", concurrent)
    response = await api.get(API + "/map/0/0/0", params={"snapshot": before["snapshot"]})
    assert response.status_code == 409
    assert captured[0]["total"] == 1
    assert captured[0]["snapshot"] == before["snapshot"]
    assert (await get(api, "/overview"))["eligible"] == 2


async def test_issue_assignment_scopes_membership_audit_and_removal(api, worker, db_session, seed_trace):
    """The user can belong to two orgs. Only this membership is valid and it must survive replay."""
    await booking(db_session, worker, seed_trace)
    identities = IdentityRepository(db_session)
    user, _, _ = await UserRepository(db_session).upsert_user(str(uuid4()), "triage@example.test", "Analyst")
    other = await identities.create_organization("Other project owner")
    foreign = await identities.create_membership(user.id, other.id)
    member = await identities.create_membership(user.id, ORG)
    await db_session.commit()
    first = (await get(api, "/issues"))["items"][0]
    assert first["assignee_membership_id"] is None
    path = "/issues/" + first["id"]
    review = API + path + "/reviews"
    payload = dict(action="assign", expected_revision=first["revision"], reason="Investigate availability")
    for invalid in (foreign.id, user.id, uuid4()):
        result = await api.post(review, json=dict(**payload, assignee_membership_id=str(invalid)), headers=headers())
        assert result.status_code in (400, 422)
    assert (await api.post(review, json=payload, headers=headers())).status_code == 422
    key = headers()
    payload["assignee_membership_id"] = str(member.id)
    saved = await api.post(review, json=payload, headers=key)
    assert saved.status_code == 200, saved.text
    assert (await api.post(review, json=payload, headers=key)).json() == saved.json()
    assigned = await get(api, path)
    assert assigned["status"] == first["status"] and assigned["revision"] == first["revision"] + 1
    assert assigned["assignee_membership_id"] == assigned["reviews"][0]["assignee_membership_id"] == str(member.id)
    assert len(assigned["reviews"]) == 1 and "triage@example.test" not in str(assigned)
    unassign = dict(action="unassign", expected_revision=assigned["revision"], reason="Return to triage")
    assert (await api.post(review, json=unassign, headers=headers())).status_code == 200
    released = await get(api, path)
    assert released["assignee_membership_id"] is None
    payload["expected_revision"] = released["revision"]
    assert (await api.post(review, json=payload, headers=headers())).status_code == 200
    snapshot = (await get(api, path))["snapshot"]
    await identities.delete_membership(user.id, ORG)
    await db_session.commit()
    assert (await api.get(API + path, params={"snapshot": snapshot})).status_code == 409
    after = await get(api, path)
    assert after["assignee_membership_id"] is None and after["revision"] == first["revision"] + 4
    assert after["reviews"][0]["assignee_membership_id"] == str(member.id)
    assert after["affected"] == first["affected"] and (await get(api, "/usage"))["total_events"] == 5
    assert await identities.get_membership(user.id, other.id)
