"""Offline consumer fixture, independent of database and dashboard code."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.miner.investigation import InvestigationContext

FIXTURE = Path(__file__).parents[1] / "fixtures/miner/booking-context.json"


def test_sanitized_booking_contract():
    snapshot = InvestigationContext.model_validate_json(FIXTURE.read_bytes())
    example = snapshot.failures[0]
    refs = {ref.handle: ref for ref in example.evidence}
    rejection = example.diagnostics[0]
    assert rejection["category"] == "inventory_rejected" and rejection["success_claim"]
    assert refs[rejection["handle"]].operation == "reserve_hotel"
    assert not refs[example.evidence[-1].handle].span_id
    assert example.evidence[-1].field == "output" and snapshot.controls
    assert snapshot.permissions == ("read_project_evidence",)
    assert not snapshot.current_at(snapshot.as_of, project_id=uuid4(), snapshot_id=snapshot.snapshot_id)
    assert not snapshot.current_at(snapshot.as_of, project_id=snapshot.project_id, snapshot_id="stale")
    assert not snapshot.current_at(
        snapshot.expires_at, project_id=snapshot.project_id, snapshot_id=snapshot.snapshot_id
    )


@pytest.mark.parametrize(
    "mutation", ["dangling", "foreign_source", "future_schema", "added_permission", "untrusted_repo"]
)
def test_invalid_fixtures_are_rejected(mutation):
    data = json.loads(FIXTURE.read_bytes())
    if mutation == "dangling":
        data["failures"][0]["issues"][0]["handles"] = ["E9999"]
    elif mutation == "foreign_source":
        data["failures"][0]["evidence"][0]["trace_id"] = str(uuid4())
    elif mutation == "future_schema":
        data["schema_version"] = "2.0"
    elif mutation == "added_permission":
        data["permissions"].append("write")
    else:
        data["repository_mapping"] = "untrusted"
    with pytest.raises(ValidationError):
        InvestigationContext.model_validate(data)


@pytest.mark.parametrize(
    "defect",
    [
        "missing_operation",
        "missing_success",
        "missing_cycle",
        "invalid_revision",
        "wrong_issue",
        "mixed_scope",
        "control_overlap",
        "missing_permission",
        "false_control",
    ],
)
def test_consumer_rejects_incoherent_control_and_diagnostic_references(defect):
    snapshot = json.loads(FIXTURE.read_bytes())
    obs = snapshot["failures"][0]
    diagnostic = obs["diagnostics"][0]
    if defect == "missing_operation":
        diagnostic["handle"] = "E9999"
    elif defect == "missing_success":
        diagnostic["later_success"] = "E9999"
    elif defect == "missing_cycle":
        diagnostic["handles"] = [diagnostic["handle"], "E9999"]
    elif defect == "invalid_revision":
        obs["assessment_generation"] = obs["generation"] + 1
    elif defect == "wrong_issue":
        snapshot["issue_id"] = str(uuid4())
    elif defect == "mixed_scope":
        obs["session_members"] = [obs["trace_id"]]
    elif defect == "control_overlap":
        snapshot["controls"].append(obs)
    elif defect == "missing_permission":
        snapshot["permissions"] = []
    else:
        snapshot["controls"][0]["issues"] = [{"id": snapshot["issue_id"], "handles": []}]
    with pytest.raises(ValidationError):
        InvestigationContext.model_validate(snapshot)


def test_compact_bindings_reproduce_the_independent_booking_contract():
    from app.core.miner.manifest import pack_manifest, unpack_manifest

    raw = json.loads(FIXTURE.read_bytes())
    original = InvestigationContext.model_validate(raw)
    for example in raw["failures"] + raw["controls"]:
        refs = [{k: v for k, v in ref.items() if v is not None} for ref in example["evidence"]]
        assert unpack_manifest(refs) == refs
        packed = pack_manifest(refs)
        assert len(json.dumps(packed)) < len(json.dumps(refs)) * 0.65
        example["evidence"] = unpack_manifest(json.loads(json.dumps(packed)))
        assert example["evidence"] == refs
    assert InvestigationContext.model_validate(raw) == original


@pytest.mark.parametrize("corrupt", ["version", "source", "slot", "negative", "unknown", "missing", "mixed"])
def test_manifest_rejects_lossy_references_and_broken_links(corrupt):
    from app.core.miner.manifest import pack_manifest, unpack_manifest

    ref = dict(
        handle="E1",
        field="output",
        trace_id=str(uuid4()),
        turn=2,
        status="COMPLETED",
        at="2026-12-19T01:28:37.841304Z",
        availability="redacted",
        hash="a" * 32,
    )
    packed = json.loads(json.dumps(pack_manifest([ref])))
    assert unpack_manifest(packed) == [ref]
    with pytest.raises(ValueError):
        if corrupt == "version":
            packed[0] = "refs-2"
        elif corrupt == "source":
            packed[1][0].pop()
        elif corrupt == "slot":
            pack_manifest([{**ref, "handle": "E9"}])
        elif corrupt == "negative":
            packed[2][0][0] = -1
        elif corrupt == "unknown":
            pack_manifest([{**ref, "new_key": True}])
        elif corrupt == "missing":
            packed[1].clear()
        else:
            packed = [ref, packed]
        unpack_manifest(packed)
