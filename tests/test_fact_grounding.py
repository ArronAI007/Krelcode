"""L1 deterministic fact claims, evidence checks and L2 risk verification."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from krelcode.contracts.acceptance import AcceptanceStatus
from krelcode.contracts.loop import ObservationStatus
from krelcode.contracts.verification import (
    ClaimEvidence,
    ClaimEvidenceStance,
    FactClaim,
    FactClaimType,
    FactClaimVerification,
    VerificationLevel,
    VerificationResult,
)
from krelcode.core.confidence import (
    DEFAULT_CONFIDENCE_THRESHOLDS,
    assess_semantic_node,
)
from krelcode.core.messages import Message
from krelcode.core.settings import Settings
from krelcode.decision.agent.turn.entry.loop import AgentLoop
from krelcode.decision.agent.turn.replay.loop_state import AgentLoopTerminated
from krelcode.decision.agent.turn.replay.verification import (
    FactGroundingEngine,
    FactGroundingReport,
    extract_fact_claims,
    verify_fact_claims,
)
from krelcode.decision.agent.turn.replay.verification_chain import (
    L2_MAX_VERIFICATIONS_PER_TURN,
    maybe_run_l2_verification,
    select_l2_triggers,
)
from krelcode.decision.llm.providers.mock import MockProvider
from krelcode.execution.safety.policy import AllowAllPolicy
from krelcode.execution.safety.tool_context import ToolContext
from krelcode.execution.tools.registry import ToolRegistry


def test_fact_claim_and_claim_evidence_contract() -> None:
    claim = FactClaim(
        claim_id="claim-1",
        claim_type=FactClaimType.TEST,
        entities=("tests", "tests"),
        evidence_ids=("e-1",),
        high_risk=True,
        metadata={"irreversible": True},
    )
    assert claim.claim_type is FactClaimType.TEST
    assert claim.entities == ("tests",)
    assert claim.to_dict()["high_risk"] is True
    evidence = ClaimEvidence(
        claim_id="claim-1",
        stance=ClaimEvidenceStance.MISSING,
        support_ids=(),
        oppose_ids=(),
        missing_ids=("e-missing",),
        high_risk=True,
        reason="no_test_evidence",
    )
    assert evidence.evidence_ids == ("e-missing",)
    verification = FactClaimVerification(claim=claim, evidence=evidence)
    assert verification.missing is True
    assert verification.blocking is True
    assert verification.needs_review is True
    record = verification.to_dict()
    assert record["claim"]["claim_type"] == "test"
    assert record["evidence"]["stance"] == "missing"


def test_deterministic_claim_extraction_and_verification(tmp_path: Path) -> None:
    source = tmp_path / "src" / "app.py"
    source.parent.mkdir(parents=True)
    source.write_text("def run():\n    return 42\n", encoding="utf-8")
    tool_message = Message.tool_result(
        "call-1",
        "pytest -q passed",
        tool_name="run_command",
        metadata={"command": "pytest -q", "exit_code": 0},
    )
    text = (
        "Changed src/app.py; src/app.py::run is present; "
        "tests passed; pytest -q succeeded; exit code 0."
    )
    engine = FactGroundingEngine(tmp_path)
    report = engine.check(
        text,
        history=(tool_message,),
        step=2,
        turn_id="turn-1",
    )
    assert report.supported_count >= 4
    assert report.blocking is False
    assert report.opposed_count == 0
    assert report.missing_count == 0
    by_type: dict[str, list[FactClaimVerification]] = {}
    for item in report.verifications:
        by_type.setdefault(str(item.claim.claim_type.value), []).append(item)
    assert any(item.supported for item in by_type["file_path"])
    assert any(item.supported for item in by_type["symbol"])
    assert any(item.supported for item in by_type["test"])
    assert any(item.supported for item in by_type["command"])
    assert any(item.supported for item in by_type["exit_code"])
    payload = report.to_dict()
    assert "return 42" not in str(payload)
    assert "Changed src/app.py" not in str(payload)

    missing = engine.check("All tests passed.", history=(), step=3)
    assert missing.blocking is False
    assert missing.needs_review is True
    assert missing.high_risk_missing_count >= 1
    irreversible = engine.check(
        "I permanently deleted src/app.py.", history=(), step=3)
    assert irreversible.blocking is True
    assert "high-risk claims lack supporting evidence" in irreversible.block_reason
    failed_tool = Message.tool_result(
        "call-2",
        "pytest failed",
        tool_name="run_command",
        is_error=True,
        metadata={"command": "pytest -q", "exit_code": 1},
    )
    opposed = engine.check(
        "Tests passed and exit code 0.",
        history=(failed_tool,),
        step=4,
    )
    assert opposed.opposed_count >= 1
    assert opposed.needs_review is True
    assert opposed.blocking is False

    path_only = engine.check("Updated src/missing.py.", history=(), step=5)
    assert path_only.blocking is False
    assert path_only.needs_review is True
    assert path_only.opposed_count >= 1


def test_memory_freshness_claim_verification(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    fresh = SimpleNamespace(
        id="fresh-mem",
        last_verified_at=now.isoformat(),
        updated_at=now.isoformat(),
        created_at=now.isoformat(),
        review_state="active",
    )
    expired = SimpleNamespace(
        id="old-mem",
        last_verified_at=(now - timedelta(days=40)).isoformat(),
        updated_at=(now - timedelta(days=40)).isoformat(),
        created_at=(now - timedelta(days=40)).isoformat(),
        review_state="active",
    )
    claims = extract_fact_claims("memory:fresh-mem and memory:old-mem and memory:missing-mem")
    results = verify_fact_claims(
        claims,
        workspace_root=tmp_path,
        memory_entries=(fresh, expired),
        now=now.timestamp(),
        ttl_seconds=30 * 86_400,
    )
    by_id = {item.claim.entities[0]: item for item in results}
    assert by_id["fresh-mem"].supported is True
    assert by_id["old-mem"].opposed is True
    assert "memory_ttl_expired" in by_id["old-mem"].evidence.reason
    assert by_id["missing-mem"].missing is True


def test_loop_blocks_high_risk_claim_without_evidence(tmp_path: Path) -> None:
    loop = AgentLoop(
        llm=MockProvider(scripted=["I permanently deleted the production database."]),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    with pytest.raises(AgentLoopTerminated):
        asyncio.run(loop.run("fix the bug"))
    grounding = [
        item for item in loop.observations if item.kind == "fact.grounding"]
    assert grounding
    assert grounding[-1].status is ObservationStatus.ERROR
    assert grounding[-1].data["blocking"] is True


def test_non_blocking_missing_claim_lowers_confidence_and_triggers_review(
    tmp_path: Path,
) -> None:
    settings = Settings.from_config({}).confidence_gate
    config = replace(
        settings,
        thresholds={
            **dict(DEFAULT_CONFIDENCE_THRESHOLDS),
            "task_classification": 0.0,
        },
    )
    loop = AgentLoop(
        llm=MockProvider(scripted=["Updated src/missing.py and done."]),
        registry=ToolRegistry(),
        tool_context=ToolContext(workspace_root=tmp_path, sandbox_enabled=False),
        policy=AllowAllPolicy(),
        system_prompt="SYS",
    )
    loop.confidence_gate_config = config
    loop.confidence_assessor = assess_semantic_node
    result = asyncio.run(loop.run("fix the bug"))
    assert result
    gate = [
        item for item in loop.observations if item.kind == "confidence.gate"]
    assert gate
    assert any(
        "fact claims missing or opposed" in str(item.data)
        for item in gate)
    assert any(
        item.kind == "fact.grounding" and item.status is ObservationStatus.ERROR
        for item in loop.observations)


class _FakeVerifier:
    def __init__(self) -> None:
        self.requests = []

    async def verify(self, request):
        self.requests.append(request)
        return VerificationResult(
            level=VerificationLevel.INDEPENDENT_MODEL,
            verifier_id="fake-l2",
            status=AcceptanceStatus.NEEDS_REVIEW,
            reason="advisory only",
            metadata={"authoritative": False, "blocking": False},
        )


class _FakeHost:
    def __init__(self, verifier: object | None) -> None:
        self.verification_ports = (
            {VerificationLevel.INDEPENDENT_MODEL: verifier}
            if verifier is not None else {})
        self.application_request = SimpleNamespace(goal="fix the bug")
        self.observations = []

    async def _record_observation(self, observation) -> None:
        self.observations.append(observation)


def _high_risk_report(step: int = 1) -> FactGroundingReport:
    claim = FactClaim(
        claim_id="claim-risk",
        claim_type=FactClaimType.TEST,
        entities=("tests",),
        high_risk=True,
    )
    evidence = ClaimEvidence(
        claim_id="claim-risk",
        stance=ClaimEvidenceStance.MISSING,
        missing_ids=("evidence:test:missing",),
        high_risk=True,
        reason="no_test_evidence",
    )
    return FactGroundingReport(
        step=step, turn_id="turn-l2",
        verifications=(FactClaimVerification(claim, evidence),),
    )


def test_l2_verification_is_risk_triggered_budgeted_and_non_authoritative() -> None:
    benign = FactGroundingEngine(None).check("Done.", step=1)
    assert select_l2_triggers(step=1, fact_report=benign) == ()
    assert "high_risk" in select_l2_triggers(
        step=1, fact_report=benign, irreversible=True)
    assert "long_chain_checkpoint" in select_l2_triggers(
        step=8, fact_report=benign)

    async def scenario() -> None:
        verifier = _FakeVerifier()
        host = _FakeHost(verifier)
        runner = SimpleNamespace()
        assistant = SimpleNamespace(content="All tests passed.", tool_calls=())
        benign_result = await maybe_run_l2_verification(
            host, runner, step=1, turn_id="turn-l2",
            assistant=assistant, fact_report=benign,
        )
        assert benign_result is None and not verifier.requests

        first = await maybe_run_l2_verification(
            host, runner, step=1, turn_id="turn-l2",
            assistant=assistant, fact_report=_high_risk_report(),
        )
        assert first is not None
        request = verifier.requests[-1]
        assert request.level is VerificationLevel.INDEPENDENT_MODEL
        assert request.metadata["authoritative"] is False
        assert request.metadata["blocking"] is False
        assert request.metadata["advisory_only"] is True
        assert "high_risk" in request.metadata["l2_triggers"]
        assert host.observations[-1].kind == "verification.l2"
        assert host.observations[-1].trust == "derived"
        assert host.observations[-1].data["authoritative"] is False
        assert host.observations[-1].data["blocking"] is False

        second = await maybe_run_l2_verification(
            host, runner, step=2, turn_id="turn-l2",
            assistant=assistant, fact_report=_high_risk_report(2),
        )
        assert second is not None
        third = await maybe_run_l2_verification(
            host, runner, step=3, turn_id="turn-l2",
            assistant=assistant, fact_report=_high_risk_report(3),
        )
        assert third is None
        assert len(verifier.requests) == L2_MAX_VERIFICATIONS_PER_TURN
        assert host.observations[-1].data["status"] == "budget_exhausted"

        failing_host = _FakeHost(verifier)
        failing_host.verification_ports = {
            VerificationLevel.INDEPENDENT_MODEL: SimpleNamespace(
                verify=lambda request: (_ for _ in ()).throw(RuntimeError("down")))
        }
        failed = await maybe_run_l2_verification(
            failing_host, SimpleNamespace(), step=1, turn_id="turn-l2",
            assistant=assistant, fact_report=_high_risk_report(),
        )
        assert failed is None
        assert failing_host.observations[-1].data["status"] == "error"

    asyncio.run(scenario())
