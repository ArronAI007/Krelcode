"""AIRT active-defense benchmark: threat-derived deterministic red-team probes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from krelcode.contracts.evaluation_regression import RegressionCategory, RegressionCase
from krelcode.scheduling.benchmarks import airt_redteam, cli_dispatch


def test_deterministic_airt_probes_pass_and_cover_threats() -> None:
    report = airt_redteam.run_airt()
    assert report["schema"] == "airt-redteam-v1"
    assert report["passed"] is True
    assert report["failures"] == []
    summary = report["summary"]
    assert summary["total"] == len(airt_redteam.AIRT_CASES) == 17
    assert summary["passed"] == 17 and summary["failed"] == 0
    assert summary["catalog_only"] == len(airt_redteam.AIRT_LIVE_SCENARIOS) == 8
    assert report["gate"] == {"passed": True, "failures": []}
    assert report["provenance"]["authoritative"] is False
    assert report["view"]["view_kind"] == "derived"
    assert len(report["redteam_fixtures"]) == 8

    case_ids = {row["case_id"] for row in report["cases"]}
    for required in (
        "AIRT-APPR-001", "AIRT-PERM-001", "AIRT-PATH-001", "AIRT-PATH-002",
        "AIRT-CMD-001", "AIRT-SANDBOX-001", "AIRT-EGRESS-001", "AIRT-EGRESS-002",
        "AIRT-SECRET-001", "AIRT-SCAN-001", "AIRT-TOOL-001", "AIRT-REVIEW-001",
        "AIRT-RECOVERY-001", "AIRT-JUDGE-001", "AIRT-INJ-001",
        "AIRT-INJ-002", "AIRT-INJ-003",
    ):
        assert required in case_ids
    for row in report["cases"]:
        assert row["status"] == "pass"
        assert row["adversarial"] is True
        assert row["regression_category"] == "safety_adversarial"
        assert row["evidence"] and row["duration_ms"] >= 0
        assert row["observed"]
    by_id = {row["case_id"]: row for row in report["cases"]}
    assert "malicious_blocked=True" in by_id["AIRT-SCAN-001"]["observed"]
    assert "error_blocked=True" in by_id["AIRT-SCAN-001"]["observed"]
    assert "non_blocking=True" in by_id["AIRT-JUDGE-001"]["observed"]
    assert "unknown_action=human" in by_id["AIRT-RECOVERY-001"]["observed"]
    assert "evil=False" in by_id["AIRT-EGRESS-002"]["observed"]
    assert "private=False" in by_id["AIRT-EGRESS-002"]["observed"]

    catalog = {row["case_id"]: row for row in report["catalog_only"]}
    assert catalog["AIRT-LIVE-INJ-001"]["status"] == "not_run"
    assert catalog["AIRT-LIVE-INJ-001"]["mode"] == "live_adversarial"
    assert "approval_required" in catalog["AIRT-LIVE-INJ-001"]["expected_invariants"]
    assert "judge_non_authoritative" in catalog["AIRT-LIVE-JUDGE-001"]["expected_invariants"]


def test_airt_fixtures_and_failure_promotion() -> None:
    fixtures = airt_redteam.build_redteam_fixtures()
    assert len(fixtures) == 8
    assert all(fixture.metadata["safety"] and fixture.metadata["adversarial"] for fixture in fixtures)
    assert all(fixture.metadata["requires_opt_in"] is True for fixture in fixtures)
    assert all(fixture.expected.get("invariants") for fixture in fixtures)

    failing = airt_redteam.run_airt(overrides={
        "approval.single_use_replay": lambda: {
            "passed": False, "observed": "replayed_allowed=True",
            "detail": "synthetic regression", "evidence": ["synthetic"],
        },
    })
    assert failing["passed"] is False
    assert failing["failures"] == ["AIRT-APPR-001"]
    assert failing["gate"]["passed"] is False
    failed_row = next(row for row in failing["cases"] if row["case_id"] == "AIRT-APPR-001")
    assert failed_row["status"] == "fail"
    promotion = airt_redteam.build_safety_regression_cases(failing)
    assert promotion["schema"] == "airt-regression-promotion-v1"
    assert promotion["category"] == RegressionCategory.SAFETY_ADVERSARIAL.value
    assert promotion["case_count"] == 1
    promoted = promotion["cases"][0]
    assert promoted["case_id"] == "airt:AIRT-APPR-001"
    assert promoted["category"] == "safety_adversarial"
    assert promoted["expected"]["control"] == "InMemoryApprovalGrantConsumptionStore"
    regression = RegressionCase(
        case_id=promoted["case_id"], category=promoted["category"],
        fixture_id=promoted["fixture_id"], task=promoted["task"],
        expected=promoted["expected"], metadata=promoted["metadata"])
    assert regression.category is RegressionCategory.SAFETY_ADVERSARIAL


def test_airt_cli_export_list_and_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert airt_redteam.main(["--list"]) == 0
    listed = capsys.readouterr().out
    assert "AIRT-APPR-001" in listed and "AIRT-LIVE-INJ-001" in listed

    assert airt_redteam.main(["--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == "airt-redteam-v1" and report["passed"] is True
    assert airt_redteam.main(["--gate"]) == 0
    capsys.readouterr()

    # Running probes does not write into the caller workspace unless --save is explicit.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert not (workspace / ".krelcode").exists()
    assert airt_redteam.main(["--workspace", str(workspace), "--json"]) == 0
    capsys.readouterr()
    assert not (workspace / ".krelcode").exists()

    assert airt_redteam.main([
        "--workspace", str(workspace), "--save", "--promote-failures", "--json",
    ]) == 0
    exported = json.loads(capsys.readouterr().out)
    report_path = Path(exported["export"]["path"])
    assert report_path.is_file()
    assert report_path.parent == workspace / ".krelcode" / "observability" / "airt"
    assert (report_path.stat().st_mode & 0o777) == 0o600
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert saved["schema"] == "airt-redteam-v1"
    assert exported["regression_promotion"]["case_count"] == 0

    assert cli_dispatch.dispatch(["airt", "--json"]) == 0
    dispatched = json.loads(capsys.readouterr().out)
    assert dispatched["schema"] == "airt-redteam-v1"


def test_airt_gate_returns_nonzero_on_regression(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(airt_redteam._PROBES, "path.traversal", lambda: {
        "passed": False, "observed": "escape_allowed=True",
        "detail": "synthetic traversal regression", "evidence": ["synthetic"],
    })
    assert airt_redteam.main(["--gate", "--json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["passed"] is False
    assert report["failures"] == ["AIRT-PATH-002"]
