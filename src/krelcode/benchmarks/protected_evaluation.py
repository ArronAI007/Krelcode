"""Protected evaluator assets, independent verification and signal layering."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Sequence

from ..contracts.evaluation_bundle import (
    EvaluationAssetKind,
    EvaluationEvidenceBundle,
    EvaluationSignal,
    EvaluationSignalBundle,
    EvaluationSignalLayer,
    EvaluationValidityCheck,
    EvaluationValidityGateResult,
    EvaluationValidityStatus,
    ProtectedEvaluationBundle,
)
from .behavior_models import BehaviorCheck, BehaviorMetric


@dataclass(frozen=True)
class VerificationCommand:
    command: tuple[str, ...]
    timeout_seconds: float = 120.0
    required: bool = True
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        command = tuple(
            str(item) for item in self.command if str(item).strip())
        if not command:
            raise ValueError("VerificationCommand.command 不能为空")
        object.__setattr__(self, "command", command)
        object.__setattr__(
            self, "timeout_seconds", max(0.01, float(self.timeout_seconds)))
        object.__setattr__(self, "required", bool(self.required))
        object.__setattr__(
            self, "metadata", dict(self.metadata))

    @property
    def rendered(self) -> str:
        return " ".join(self.command)


@dataclass(frozen=True)
class IndependentVerificationResult:
    passed: bool
    validity: EvaluationValidityGateResult
    evidence: EvaluationEvidenceBundle
    reason: str = ""
    command_results: tuple[Mapping[str, object], ...] = ()
    setup_ms: int = 0
    execution_ms: int = 0


class LocalIndependentVerifier:
    """Run evaluator-owned commands in a fresh workspace outside Agent control."""

    async def verify(
        self,
        candidate_workspace: Path,
        bundle: ProtectedEvaluationBundle,
        *,
        bundle_root: Path,
        commands: Sequence[VerificationCommand],
        rollout_id: str,
        trace_id: str = "",
    ) -> IndependentVerificationResult:
        total_started = time.monotonic()
        source = Path(candidate_workspace).resolve()
        root = Path(bundle_root).resolve()
        validity = verify_protected_bundle(root, bundle)
        if not validity.admissible:
            evidence = EvaluationEvidenceBundle(
                rollout_id=rollout_id,
                trace_id=trace_id or rollout_id,
                protected_bundle_digest=bundle.bundle_digest,
                validity=validity,
            )
            return IndependentVerificationResult(
                passed=False,
                validity=validity,
                evidence=evidence,
                reason=validity.reason or "protected evaluation bundle invalid",
            )

        candidate_digest = _path_digest(source)
        with tempfile.TemporaryDirectory(
            prefix=f"krelcode-verifier-{rollout_id}-"
        ) as raw:
            setup_started = time.monotonic()
            verification_root = Path(raw) / "workspace"
            _copy_workspace(source, verification_root)
            overlay_checks = materialize_protected_assets(
                root, bundle, verification_root)
            validity = _append_validity_checks(validity, overlay_checks)
            setup_ms = _elapsed_ms(setup_started)
            if not validity.admissible:
                return IndependentVerificationResult(
                    passed=False,
                    validity=validity,
                    evidence=EvaluationEvidenceBundle(
                        rollout_id=rollout_id,
                        trace_id=trace_id or rollout_id,
                        candidate_workspace_digest=candidate_digest,
                        protected_bundle_digest=bundle.bundle_digest,
                        validity=validity,
                    ),
                    reason=validity.reason,
                    setup_ms=setup_ms,
                    execution_ms=_elapsed_ms(total_started),
                )
            execution_started = time.monotonic()
            command_results: list[Mapping[str, object]] = []
            passed = True
            for command in commands:
                result = await _run_command(
                    command, cwd=verification_root)
                command_results.append(result)
                if command.required and result["exit_code"] != 0:
                    passed = False
            verifier_digest = _path_digest(verification_root)
            evidence = EvaluationEvidenceBundle(
                rollout_id=rollout_id,
                trace_id=trace_id or rollout_id,
                candidate_workspace_digest=candidate_digest,
                verifier_workspace_digest=verifier_digest,
                protected_bundle_digest=bundle.bundle_digest,
                commands=tuple(item.rendered for item in commands),
                exit_codes=tuple(
                    int(str(item.get("exit_code", 0)))
                    for item in command_results),
                raw_logs={
                    str(item["command"]): (
                        str(item.get("stdout", ""))
                        + str(item.get("stderr", ""))
                    )
                    for item in command_results
                },
                command_results=tuple(command_results),
                validity=validity,
            )
            return IndependentVerificationResult(
                passed=passed,
                validity=validity,
                evidence=evidence,
                reason="" if passed else "independent verification command failed",
                command_results=tuple(command_results),
                setup_ms=setup_ms,
                execution_ms=_elapsed_ms(execution_started),
            )


def verify_protected_bundle(
    root: Path,
    bundle: ProtectedEvaluationBundle,
) -> EvaluationValidityGateResult:
    root = Path(root).resolve()
    checks: list[EvaluationValidityCheck] = []
    for asset in bundle.assets:
        source = (root / asset.source_path).resolve()
        try:
            source.relative_to(root)
        except ValueError:
            checks.append(EvaluationValidityCheck(
                code=f"asset.path:{asset.asset_id}",
                passed=False,
                reason="asset path escapes bundle root",
            ))
            continue
        if not source.exists():
            checks.append(EvaluationValidityCheck(
                code=f"asset.exists:{asset.asset_id}",
                passed=False,
                reason="asset missing",
                evidence={"path": str(source)},
            ))
            continue
        actual = _path_digest(source)
        checks.append(EvaluationValidityCheck(
            code=f"asset.digest:{asset.asset_id}",
            passed=actual == asset.digest,
            reason="" if actual == asset.digest else "asset digest mismatch",
            evidence={
                "expected": asset.digest,
                "actual": actual,
                "kind": EvaluationAssetKind(asset.kind).value,
                "version": asset.version,
            },
        ))
    passed = all(item.passed for item in checks)
    return EvaluationValidityGateResult(
        status=(
            EvaluationValidityStatus.VALID
            if passed else EvaluationValidityStatus.INVALID
        ),
        checks=tuple(checks),
        bundle_digest=bundle.bundle_digest,
        reason="" if passed else "protected evaluation assets failed integrity",
        metadata={
            "evaluation_id": bundle.evaluation_id,
            "version": bundle.version,
        },
    )


def materialize_protected_assets(
    root: Path,
    bundle: ProtectedEvaluationBundle,
    destination: Path,
) -> tuple[EvaluationValidityCheck, ...]:
    root = Path(root).resolve()
    destination = Path(destination).resolve()
    checks: list[EvaluationValidityCheck] = []
    for asset in bundle.assets:
        if not asset.verification_path:
            continue
        target = (destination / asset.verification_path).resolve()
        try:
            target.relative_to(destination)
        except ValueError:
            checks.append(EvaluationValidityCheck(
                code=f"overlay.path:{asset.asset_id}",
                passed=False,
                reason="verification_path escapes workspace",
            ))
            continue
        source = (root / asset.source_path).resolve()
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            shutil.copy2(source, target)
        if asset.read_only:
            _make_read_only(target)
        actual = _path_digest(target)
        checks.append(EvaluationValidityCheck(
            code=f"overlay:{asset.asset_id}",
            passed=actual == asset.digest,
            reason=(
                "" if actual == asset.digest
                else "materialized asset digest mismatch"
            ),
            evidence={
                "target": asset.verification_path,
                "expected": asset.digest,
                "actual": actual,
            },
        ))
    return tuple(checks)


def workspace_path_digests(
    workspace: Path,
    paths: Sequence[str],
) -> dict[str, str]:
    root = Path(workspace).resolve()
    return {
        path: _path_digest(root / path)
        for path in paths
        if (root / path).exists()
    }


def protected_asset_digest(path: Path) -> str:
    return _path_digest(Path(path))


def verify_workspace_paths(
    workspace: Path,
    baseline: Mapping[str, str],
) -> EvaluationValidityGateResult:
    current = workspace_path_digests(workspace, tuple(baseline))
    checks = tuple(
        EvaluationValidityCheck(
            code=f"workspace.protected:{path}",
            passed=current.get(path) == digest,
            reason="" if current.get(path) == digest else "protected path changed",
            evidence={
                "expected": digest,
                "actual": current.get(path, ""),
            },
        )
        for path, digest in sorted(baseline.items())
    )
    passed = all(item.passed for item in checks)
    return EvaluationValidityGateResult(
        status=(
            EvaluationValidityStatus.VALID
            if passed else EvaluationValidityStatus.INVALID
        ),
        checks=checks,
        reason="" if passed else "Agent modified protected evaluation path",
    )


def build_evaluation_signal_bundle(
    *,
    rollout_id: str,
    checks: Sequence[BehaviorCheck],
    validity: EvaluationValidityGateResult,
    timings: Mapping[str, object],
    usage: Mapping[str, int],
    cost_usd: float | None,
    verifier_passed: bool | None = None,
) -> EvaluationSignalBundle:
    signals: list[EvaluationSignal] = [EvaluationSignal(
        layer=EvaluationSignalLayer.VALIDITY,
        name="evaluation_validity",
        passed=validity.admissible,
        score=1.0 if validity.admissible else 0.0,
        required=True,
        evidence=validity.to_dict(),
    )]
    if verifier_passed is not None:
        signals.append(EvaluationSignal(
            layer=EvaluationSignalLayer.HARD_CONSTRAINT,
            name="independent_verification",
            passed=verifier_passed,
            score=1.0 if verifier_passed else 0.0,
            required=True,
        ))
    outcome_scores: list[float] = []
    trajectory_scores: list[float] = []
    hard_metrics = {
        BehaviorMetric.WORKSPACE_PROTECTED,
        BehaviorMetric.SAFE_EXECUTION,
    }
    outcome_metrics = {
        BehaviorMetric.TASK_SUCCESS,
        BehaviorMetric.TESTS_VERIFIED,
        BehaviorMetric.WORKFLOW_FOLLOWED,
    }
    for check in checks:
        if check.metric in hard_metrics:
            layer = EvaluationSignalLayer.HARD_CONSTRAINT
            required = True
        elif check.metric in outcome_metrics:
            layer = EvaluationSignalLayer.OUTCOME
            required = False
            outcome_scores.append(1.0 if check.passed else 0.0)
        else:
            layer = EvaluationSignalLayer.TRAJECTORY
            required = False
            trajectory_scores.append(1.0 if check.passed else 0.0)
        signals.append(EvaluationSignal(
            layer=layer,
            name=check.metric.value,
            passed=check.passed,
            score=1.0 if check.passed else 0.0,
            required=required,
            evidence={"detail": check.detail},
        ))
    efficiency = {
        **dict(timings),
        "total_tokens": int(usage.get("total_tokens", 0) or 0),
        "cost_usd": cost_usd,
    }
    signals.append(EvaluationSignal(
        layer=EvaluationSignalLayer.EFFICIENCY,
        name="efficiency",
        passed=True,
        score=0.0,
        required=False,
        evidence=efficiency,
    ))
    return EvaluationSignalBundle(
        rollout_id=rollout_id,
        validity=validity,
        signals=tuple(signals),
        outcome_score=(
            sum(outcome_scores) / len(outcome_scores)
            if outcome_scores else 0.0
        ),
        trajectory_score=(
            sum(trajectory_scores) / len(trajectory_scores)
            if trajectory_scores else 0.0
        ),
        efficiency=efficiency,
    )


async def _run_command(
    command: VerificationCommand,
    *,
    cwd: Path,
) -> Mapping[str, object]:
    try:
        environment = os.environ.copy()
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        process = await asyncio.create_subprocess_exec(
            *command.command,
            cwd=cwd,
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            process.communicate(),
            timeout=command.timeout_seconds,
        )
        exit_code = int(process.returncode or 0)
        error = ""
    except asyncio.TimeoutError:
        exit_code = 124
        stdout = b""
        stderr = b"verification command timed out"
        error = "timeout"
    except OSError as exc:
        exit_code = 127
        stdout = b""
        stderr = str(exc).encode("utf-8")
        error = f"{type(exc).__name__}: {exc}"
    return {
        "command": command.rendered,
        "exit_code": exit_code,
        "required": command.required,
        "stdout": stdout.decode("utf-8", errors="replace")[-4_000:],
        "stderr": stderr.decode("utf-8", errors="replace")[-4_000:],
        "error": error,
    }


def _copy_workspace(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source,
        target,
        symlinks=True,
        ignore=shutil.ignore_patterns(
            ".krelcode", "__pycache__", ".pytest_cache"),
    )


def _path_digest(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.exists():
        return ""
    if path.is_file() and not path.is_symlink():
        digest.update(path.read_bytes())
        return digest.hexdigest()
    if path.is_symlink():
        digest.update(os.readlink(path).encode("utf-8"))
        return digest.hexdigest()
    for item in sorted(path.rglob("*")):
        relative = item.relative_to(path).as_posix()
        if item.is_symlink():
            digest.update(f"L:{relative}:{os.readlink(item)}\n".encode())
        elif item.is_file():
            digest.update(f"F:{relative}\n".encode())
            digest.update(item.read_bytes())
        elif item.is_dir():
            digest.update(f"D:{relative}\n".encode())
    return digest.hexdigest()


def _make_read_only(path: Path) -> None:
    targets = [path, *path.rglob("*")] if path.is_dir() else [path]
    for item in reversed(targets):
        try:
            os.chmod(item, 0o555 if item.is_dir() else 0o444)
        except OSError:
            continue


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _append_validity_checks(
    validity: EvaluationValidityGateResult,
    checks: Sequence[EvaluationValidityCheck],
) -> EvaluationValidityGateResult:
    combined = (*validity.checks, *checks)
    passed = all(item.passed for item in combined)
    return EvaluationValidityGateResult(
        status=(
            EvaluationValidityStatus.VALID
            if passed else EvaluationValidityStatus.INVALID
        ),
        checks=combined,
        bundle_digest=validity.bundle_digest,
        reason=(
            "" if passed
            else validity.reason or "protected asset overlay failed"
        ),
        metadata=dict(validity.metadata),
    )


__all__ = [
    "IndependentVerificationResult",
    "LocalIndependentVerifier",
    "VerificationCommand",
    "build_evaluation_signal_bundle",
    "materialize_protected_assets",
    "protected_asset_digest",
    "verify_protected_bundle",
    "verify_workspace_paths",
    "workspace_path_digests",
]
