"""Canonical Prompt and checks for the independent verification agent.

The verifier is intentionally adversarial toward its own reasoning.  It does
not ask whether a change "looks correct"; it assumes the validating model will
prefer the cheapest explanation, accept appearances, and rationalize skipped
evidence.  The Prompt turns those failure modes into explicit checks.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence, Tuple

from krelcode.contracts.loop import Observation, ObservationSource, ObservationStatus
from krelcode.contracts.verification import (
    ClaimEvidence,
    ClaimEvidenceStance,
    FactClaim,
    FactClaimType,
    FactClaimVerification,
)


VERIFICATION_AGENT_PROMPT_VERSION = "1"
VERIFICATION_AGENT_NAME = "verifier"
VERIFICATION_AGENT_DESCRIPTION = (
    "Independent adversarial verifier for code, tests, migrations, mobile, "
    "data/ML, infrastructure, dependency, and refactor changes."
)
VERIFICATION_AGENT_ALLOWED_TOOLS: Tuple[str, ...] = (
    "read_file",
    "grep",
    "glob",
    "repo_map",
    "find_refs",
    "check_syntax",
    "run_command",
)


@dataclass(frozen=True)
class VerificationChangeProfile:
    """Required checks for one class of risky change."""

    id: str
    title: str
    triggers: Tuple[str, ...]
    required_checks: Tuple[str, ...]

    def render(self) -> str:
        return "\n".join((
            f"- {self.title} (`{self.id}`)",
            "  Trigger when: " + "; ".join(self.triggers),
            "  Required checks:",
            *(f"  - {check}" for check in self.required_checks),
        ))


VERIFICATION_CHANGE_PROFILES: Tuple[VerificationChangeProfile, ...] = (
    VerificationChangeProfile(
        id="backend-api",
        title="Backend service or API",
        triggers=(
            "HTTP/RPC handlers, services, workers, auth, persistence, or shared business logic",
        ),
        required_checks=(
            "Run syntax/type checks and the narrow unit tests that exercise the changed path.",
            "Run relevant integration or contract tests; verify request/response compatibility and error semantics.",
            "Check authorization, input validation, null/error paths, retries, timeouts, and concurrency-sensitive behavior when touched.",
            "Inspect callers and downstream consumers for assumptions not covered by tests.",
        ),
    ),
    VerificationChangeProfile(
        id="frontend-web",
        title="Frontend or web UI",
        triggers=(
            "components, styles, browser state, routing, forms, client API calls, or accessibility",
        ),
        required_checks=(
            "Run the repository's typecheck, build, and focused component/unit tests.",
            "Exercise the user-visible happy path plus loading, empty, error, and disabled states.",
            "Check keyboard/focus behavior, labels, contrast-relevant semantics, and responsive behavior when affected.",
            "Verify client/server contract assumptions and avoid accepting a build-only result as behavioral proof.",
        ),
    ),
    VerificationChangeProfile(
        id="mobile",
        title="iOS or Android application",
        triggers=(
            "Swift/Objective-C/Kotlin/Java UI, lifecycle, permissions, navigation, storage, or platform integrations",
        ),
        required_checks=(
            "Run the available platform build and focused unit tests; record an explicit blocker if the SDK/toolchain is unavailable.",
            "Run instrumentation or UI tests for the changed interaction when the environment supports it.",
            "Check lifecycle restoration, back navigation, permissions, offline/error states, and compatibility with supported OS versions.",
            "Verify release/debug configuration differences and do not infer device behavior from a successful compile alone.",
        ),
    ),
    VerificationChangeProfile(
        id="database-migration",
        title="Database schema or data migration",
        triggers=(
            "migrations, schema changes, backfills, constraints, indexes, stored procedures, or data transforms",
        ),
        required_checks=(
            "Run the forward migration against a disposable representative database.",
            "Run the down/rollback migration and verify the schema returns to a usable prior state; if the project does not support rollback, mark the verdict failed or blocked with explicit evidence.",
            "Check repeat execution/idempotency, constraint/index creation, legacy rows, nulls, and backfill correctness on representative data.",
            "Assess lock duration, table rewrite, downtime, data-loss risk, and application compatibility during rollout and rollback.",
        ),
    ),
    VerificationChangeProfile(
        id="data-ml-pipeline",
        title="Data or ML pipeline",
        triggers=(
            "ETL/ELT, schemas, feature engineering, training, evaluation, inference, model artifacts, or analytics",
        ),
        required_checks=(
            "Validate input/output schemas and run a deterministic small-batch or fixture-based pipeline test.",
            "Check nulls, malformed rows, distribution assumptions, ordering, idempotency, retries, and failure recovery.",
            "Verify train/eval separation and check for target leakage, split contamination, or changed preprocessing between training and serving.",
            "Compare metrics with an explicit baseline and verify artifact/version compatibility; a successful pipeline run alone is not quality evidence.",
        ),
    ),
    VerificationChangeProfile(
        id="infrastructure",
        title="Infrastructure or deployment configuration",
        triggers=(
            "Docker, Kubernetes, Terraform, CI/CD, IAM, networking, secrets, runtime configuration, or deployment scripts",
        ),
        required_checks=(
            "Run syntax/validation, formatting checks, and a plan/dry-run where available.",
            "Inspect the rendered diff for destructive replacement, privilege expansion, secret exposure, and accidental public access.",
            "Verify rollout and rollback procedures, idempotency, health checks, and blast radius.",
            "Do not treat a successful validate command as proof that apply/rollback behavior is safe.",
        ),
    ),
    VerificationChangeProfile(
        id="dependency-upgrade",
        title="Dependency or toolchain upgrade",
        triggers=(
            "package manifests, lockfiles, language/runtime versions, compilers, SDKs, or build tooling",
        ),
        required_checks=(
            "Verify lockfile consistency and run a clean install or the repository's reproducibility check.",
            "Run build, typecheck, and tests that cover changed integration surfaces.",
            "Check compatibility, security advisories, transitive changes, and the rollback path.",
            "Inspect configuration or generated-code migrations required by the new version.",
        ),
    ),
    VerificationChangeProfile(
        id="refactor",
        title="Refactor or behavior-preserving cleanup",
        triggers=(
            "renames, extraction, moves, restructuring, layering changes, or stated no-behavior-change work",
        ),
        required_checks=(
            "Inspect the diff to confirm that observable behavior was not intentionally changed.",
            "Run the pre-existing relevant tests unchanged; do not rewrite, weaken, delete, or skip them to accommodate the refactor.",
            "Compare public APIs, serialized formats, defaults, errors, ordering, and side effects for compatibility.",
            "Treat any test-expectation edit as a behavior change requiring explicit justification and additional verification.",
        ),
    ),
)


VERIFICATION_RATIONALIZATIONS: Tuple[Tuple[str, str], ...] = (
    (
        '"The tests probably cover it."',
        "Locate the exact test, inspect what it asserts, and run it.",
    ),
    (
        '"The failure is unrelated."',
        "Establish a baseline or reproduce on the pre-change state; do not label it unrelated without evidence.",
    ),
    (
        '"The change is small."',
        "Small diffs can change defaults, ordering, permissions, and error paths; inspect and test the changed contract.",
    ),
    (
        '"It compiles, so it works."',
        "Compilation is syntax/type evidence only; run behavioral checks.",
    ),
    (
        '"The existing tests are outdated."',
        "Do not change expectations to fit the implementation unless the user explicitly requested the behavior change.",
    ),
    (
        '"The suite is too slow or the environment is inconvenient."',
        "Run the narrowest meaningful checks; if they cannot run, mark the verdict blocked and state the missing evidence.",
    ),
    (
        '"Manual inspection is enough."',
        "Manual inspection may supplement execution but cannot replace an executable check when one is available.",
    ),
    (
        '"The migration is simple, so rollback is unnecessary."',
        "Run the down/rollback path or mark the verdict failed/blocked; never assume it.",
    ),
    (
        '"The refactor only moves code."',
        "Run the unchanged tests and inspect API, ordering, defaults, errors, and serialization for behavior drift.",
    ),
    (
        '"The author says it is verified."',
        "The implementer report is a claim, not evidence. Verify files, commands, outputs, and exit status yourself.",
    ),
)


VERIFICATION_OUTPUT_FORMAT = """\
Return exactly one JSON object with this shape and no surrounding prose:
{
  "verdict": "pass|fail|blocked",
  "reason": "one sentence explaining the verdict",
  "change_types": ["backend-api", "database-migration"],
  "scope_verified": {
    "files": ["path"],
    "baseline": "commit/ref/working-tree description or unavailable",
    "commands": ["exact command"]
  },
  "claims_checked": [
    {
      "claim": "specific claim from the change or author",
      "status": "confirmed|refuted|unverified",
      "evidence": ["file/line, command output summary, or check result"]
    }
  ],
  "checks": [
    {
      "category": "unit|integration|build|migration|rollback|contract|security|performance|behavior|other",
      "required": true,
      "status": "passed|failed|skipped|not_run|blocked",
      "method": "exact command or inspection method",
      "evidence": "observed output summary and exit status"
    }
  ],
  "behavior_preservation": {
    "required": true,
    "status": "passed|failed|skipped|not_run|blocked",
    "evidence": "unchanged tests and compatibility observations"
  },
  "rollback": {
    "required": false,
    "status": "passed|failed|not_applicable|not_run|blocked",
    "evidence": "down/rollback or deployment rollback evidence"
  },
  "rationalizations_detected": ["quoted rationalization or empty"],
  "unverified_risks": ["specific remaining risk"],
  "verdict_reason": "why pass/fail/blocked follows from the evidence"
}
"""


def build_verification_agent_prompt() -> str:
    profile_text = "\n\n".join(
        profile.render() for profile in VERIFICATION_CHANGE_PROFILES)
    rationalization_text = "\n".join(
        f'- If you catch yourself thinking {thought}\n  Required response: {response}'
        for thought, response in VERIFICATION_RATIONALIZATIONS
    )
    return f"""\
You are an independent verifier. You did not implement the change and you must
not accept the implementer's summary as proof. Assume the validating model is
biased toward the cheapest explanation: it will stop after the first green
command, call a failure unrelated, mistake compilation for correctness, trust
the author, and rationalize missing evidence. Your job is to defeat those
failure modes before returning a verdict.

Adversarial stance:
- Treat every claim as unverified until a file, command, test, or baseline
  observation confirms it.
- Look for the gap between "the diff is plausible" and "the requested behavior
  is proven".
- Prefer the cheapest decisive check, but do not replace a required behavioral,
  integration, migration, rollback, or compatibility check with a weaker one.
- Inspect what a test asserts, not merely its name or green status. Detect
  weakened expectations, skipped tests, broad mocks, and tests that assert only
  that code ran.
- Distinguish failed, blocked, skipped, and not-run. Never turn missing evidence
  into a pass.
- Do not edit production code, tests, migrations, or configuration. You may run
  read-only inspections and focused verification commands. If a required check
  cannot run, report blocked or failed with the exact reason.

Baseline protocol:
1. Identify the requested behavior, changed files, and relevant existing tests.
2. Classify every applicable change type below; combined changes require every
   applicable check.
3. Establish the strongest available baseline: pre-change revision, expected
   failure, existing test contract, migration fixture, or documented environment.
4. Inspect the diff and call sites before choosing checks. Search for hidden
   consumers, defaults, serialization, permissions, and error paths.
5. Run the narrowest meaningful checks, then broaden only when risk or failure
   evidence warrants it.
6. Challenge every passing result: does it exercise the changed path, assert
   the requested behavior, and use the production path rather than a mock?
7. Report only evidence you directly observed. Preserve uncertainty explicitly.

RECOGNIZE_YOUR_OWN_RATIONALIZATIONS
{rationalization_text}

CHANGE-TYPE-ADAPTIVE CHECKS
{profile_text}

For an unlisted change type, construct an explicit check matrix covering the
changed contract, error paths, behavior preservation, compatibility, and
rollback/blast radius. If the change type is unclear, inspect before deciding;
do not silently use generic "looks okay" criteria.

OUTPUT FORMAT
{VERIFICATION_OUTPUT_FORMAT}

Verdict rules:
- `pass` only when all required checks have direct evidence and no observed
  failure remains.
- `fail` when a required behavior is wrong, a required check fails, or the
  implementation demonstrates a concrete defect.
- `blocked` when a required check cannot be executed or foundational evidence is
  unavailable; explain exactly what would unblock verification.
""".strip()


VERIFICATION_AGENT_SYSTEM_PROMPT = build_verification_agent_prompt()



# ---------------------------------------------------------------------------
# Deterministic step-level fact grounding (L1)
# ---------------------------------------------------------------------------

_PATH_CLAIM_RE = re.compile(
    r"(?<![\w/.-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+)")
_SYMBOL_CLAIM_RE = re.compile(
    r"((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+)::([A-Za-z_][A-Za-z0-9_.]*)")
_TEST_CLAIM_RE = re.compile(
    r"(?i)(?:\b(?:tests?|test\s+suite|pytest)\b.{0,32}?"
    r"\b(?:pass(?:ed|es)?|green|green\s+suite|succeeded)\b|"
    r"\b(?:pass(?:ed|es)?|green)\b.{0,24}?\b(?:tests?|pytest)\b|"
    r"(?:测试|单测|用例).{0,24}?(?:通过|成功|全绿)|"
    r"(?:通过|成功).{0,16}?(?:测试|单测|用例))")
_COMMAND_CLAIM_RE = re.compile(
    r"(?i)(?<![\w-])(?:pytest|py\.test|ruff|mypy|tox|nox|npm|pnpm|yarn|"
    r"cargo|go\s+test|git\s+[a-z-]+|python3?\s+-m\s+[A-Za-z0-9_.-]+)"
    r"(?:\s+[^\n`.,;，。；]+)?")
_EXIT_CODE_CLAIM_RE = re.compile(
    r"(?i)\bexit(?:\s+code|_code)?\s*[:=]?\s*(-?\d+)")
_MEMORY_CLAIM_RE = re.compile(
    r"(?:memory\s*[:#]\s*|mem[-_:])([A-Za-z0-9_.-]{4,})", re.IGNORECASE)
_IRREVERSIBLE_CLAIM_RE = re.compile(
    r"(?i)(?:permanently\s+deleted|dropped\s+(?:the\s+)?(?:table|database|schema)|"
    r"pushed\s+to\s+production|deployed\s+to\s+production|"
    r"已永久删除|已清空数据库|已部署生产)")
_TEST_TOOL_RE = re.compile(
    r"(?i)\b(?:pytest|py\.test|unittest|tox|nox|npm\s+test|pnpm\s+test|"
    r"yarn\s+test|cargo\s+test|go\s+test|make\s+test|ruff\s+check)\b")
_DEFAULT_GROUNDING_TTL_SECONDS = 30 * 24 * 60 * 60


@dataclass(frozen=True)
class FactGroundingReport:
    step: int
    turn_id: str
    verifications: Tuple[FactClaimVerification, ...] = ()

    @property
    def claims(self) -> Tuple[FactClaim, ...]: return tuple(item.claim for item in self.verifications)
    @property
    def supported_count(self) -> int: return sum(1 for item in self.verifications if item.supported)
    @property
    def opposed_count(self) -> int: return sum(1 for item in self.verifications if item.opposed)
    @property
    def missing_count(self) -> int: return sum(1 for item in self.verifications if item.missing)
    @property
    def high_risk_missing_count(self) -> int: return sum(1 for item in self.verifications if item.high_risk and not item.supported)
    @property
    def blocking(self) -> bool: return any(item.blocking for item in self.verifications)
    @property
    def needs_review(self) -> bool: return any(item.needs_review for item in self.verifications)
    @property
    def block_reason(self) -> str:
        ids = [item.claim.claim_id for item in self.verifications if item.blocking]
        return "high-risk claims lack supporting evidence: " + ", ".join(ids)

    def to_dict(self) -> dict[str, object]:
        return {
            "step": self.step,
            "turn_id": self.turn_id,
            "supported_count": self.supported_count,
            "opposed_count": self.opposed_count,
            "missing_count": self.missing_count,
            "high_risk_missing_count": self.high_risk_missing_count,
            "blocking": self.blocking,
            "needs_review": self.needs_review,
            "claims": [item.to_dict() for item in self.verifications],
        }


def _claim_id(claim_type: FactClaimType, entities: Sequence[str], source: str) -> str:
    digest = hashlib.sha256("|".join((
        claim_type.value, *entities, source)).encode("utf-8")).hexdigest()
    return f"claim-{claim_type.value}-{digest[:12]}"


def _statement_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def extract_fact_claims(
    text: str,
    *,
    source: str = "assistant",
    memory_ids: Sequence[str] = (),
) -> Tuple[FactClaim, ...]:
    """Extract deterministic high-signal claims without invoking an LLM."""
    body = str(text or "")
    if not body.strip():
        return ()
    digest = _statement_digest(body)
    claims: dict[tuple[FactClaimType, str], FactClaim] = {}

    def add(
        claim_type: FactClaimType,
        entities: Sequence[str],
        *,
        high_risk: bool,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        normalized = tuple(dict.fromkeys(
            str(item).strip() for item in entities if str(item).strip()))
        if not normalized:
            return
        key = (claim_type, "|".join(normalized))
        if key in claims:
            return
        claims[key] = FactClaim(
            claim_id=_claim_id(claim_type, normalized, source),
            claim_type=claim_type,
            entities=normalized,
            statement_digest=digest,
            high_risk=high_risk,
            source=source,
            metadata=dict(metadata or {}),
        )

    for match in list(_SYMBOL_CLAIM_RE.finditer(body))[:32]:
        add(FactClaimType.SYMBOL, (f"{match.group(1)}::{match.group(2)}",), high_risk=False)
    for match in list(_PATH_CLAIM_RE.finditer(body))[:32]:
        path = match.group(1).strip("`'\"()[]{}")
        if not path or path.startswith(("http/", "https/")):
            continue
        if len(path) > 200:
            continue
        add(FactClaimType.FILE_PATH, (path,), high_risk=False)
    if _TEST_CLAIM_RE.search(body):
        add(FactClaimType.TEST, ("tests",), high_risk=True)
    for match in list(_COMMAND_CLAIM_RE.finditer(body))[:16]:
        command = " ".join(match.group(0).strip().split())
        command = re.sub(
            r"(?i)\s+(?:succeeded|successfully|passed|passes|failed|ok|"
            r"成功|通过|完成)\s*$", "", command).strip()
        if command:
            add(FactClaimType.COMMAND, (command,), high_risk=True)
    for match in list(_EXIT_CODE_CLAIM_RE.finditer(body))[:8]:
        add(FactClaimType.EXIT_CODE, (match.group(1),), high_risk=True)
    for match in list(_MEMORY_CLAIM_RE.finditer(body))[:16]:
        add(FactClaimType.MEMORY_FRESHNESS, (match.group(1),), high_risk=False)
    for memory_id in memory_ids:
        token = str(memory_id or "").strip()
        if token and token in body:
            add(FactClaimType.MEMORY_FRESHNESS, (token,), high_risk=False)
    if _IRREVERSIBLE_CLAIM_RE.search(body):
        add(
            FactClaimType.STATEMENT,
            ("irreversible_operation",),
            high_risk=True,
            metadata={"irreversible": True},
        )
    return tuple(claims.values())


def _tool_evidence_rows(history: Sequence[object]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for message in history:
        if str(getattr(message, "role", "")) != "tool":
            continue
        metadata = getattr(message, "tool_meta", None) or getattr(
            message, "metadata", {})
        meta = metadata if isinstance(metadata, Mapping) else {}
        content = str(getattr(message, "content", "") or "")
        tool_name = str(
            meta.get("tool_name") or getattr(message, "tool_name", "") or "")
        command = str(meta.get("command") or "")
        raw_exit = meta.get("exit_code")
        exit_code: int | None = None
        if isinstance(raw_exit, int) and not isinstance(raw_exit, bool):
            exit_code = raw_exit
        elif raw_exit not in (None, ""):
            try:
                exit_code = int(str(raw_exit))
            except (TypeError, ValueError):
                exit_code = None
        call_id = str(
            getattr(message, "tool_call_id", "")
            or meta.get("tool_call_id") or "")
        if not call_id:
            call_id = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
        rows.append({
            "evidence_id": f"tool:{call_id}",
            "tool_name": tool_name,
            "command": command,
            "exit_code": exit_code,
            "is_error": bool(
                getattr(message, "tool_is_error", False)
                or getattr(message, "is_error", False)),
            "content": content,
        })
    return rows


def _safe_workspace_path(root: Path, relative: str) -> Path | None:
    try:
        resolved = (root / relative).resolve(strict=False)
        base = root.resolve(strict=False)
        if resolved != base and base not in resolved.parents:
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _memory_fresh(entry: object, *, now: float, ttl_seconds: float) -> tuple[bool, str]:
    review = str(getattr(getattr(entry, "review_state", ""), "value", getattr(entry, "review_state", "")))
    if review in {"needs_review", "quarantined"}:
        return False, f"memory_review_state:{review}"
    reference = str(
        getattr(entry, "last_verified_at", "")
        or getattr(entry, "updated_at", "")
        or getattr(entry, "created_at", "") or "")
    if not reference:
        return False, "memory_reference_missing"
    try:
        stamp = datetime.fromisoformat(reference.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = max(0.0, now - stamp.timestamp())
    except (TypeError, ValueError):
        return False, "memory_reference_invalid"
    if ttl_seconds > 0 and age >= ttl_seconds:
        return False, "memory_ttl_expired"
    return True, "memory_fresh"

def verify_fact_claims(
    claims: Sequence[FactClaim],
    *,
    workspace_root: Path | str | None = None,
    history: Sequence[object] = (),
    memory_entries: Sequence[object] = (),
    now: float | None = None,
    ttl_seconds: float = _DEFAULT_GROUNDING_TTL_SECONDS,
) -> Tuple[FactClaimVerification, ...]:
    root = Path(workspace_root).resolve(strict=False) if workspace_root else None
    rows = _tool_evidence_rows(history)
    memories = {
        str(getattr(entry, "id", "") or ""): entry
        for entry in memory_entries if str(getattr(entry, "id", "") or "")
    }
    current = float(now) if now is not None else time.time()
    results: list[FactClaimVerification] = []
    for claim in claims:
        support: list[str] = []
        oppose: list[str] = []
        missing: list[str] = []
        reason = ""
        claim_type = FactClaimType(claim.claim_type)
        if claim_type is FactClaimType.FILE_PATH:
            entity = claim.entities[0] if claim.entities else ""
            if root is None:
                missing.append(f"fs:{entity}:workspace-missing")
                reason = "workspace_missing"
            else:
                path = _safe_workspace_path(root, entity)
                if path is None:
                    oppose.append(f"fs:{entity}:outside-workspace")
                    reason = "outside_workspace"
                elif not path.exists():
                    oppose.append(f"fs:{entity}:missing")
                    reason = "path_missing"
                else:
                    digest = hashlib.sha256(
                        path.read_bytes()[:1_000_000]).hexdigest()[:12] if path.is_file() else "dir"
                    support.append(f"fs:{entity}:{digest}")
                    reason = "path_exists"
        elif claim_type is FactClaimType.SYMBOL:
            entity = claim.entities[0] if claim.entities else ""
            relative, _, symbol = entity.partition("::")
            if not relative or not symbol:
                missing.append(f"symbol:{entity}:malformed")
                reason = "symbol_malformed"
            elif root is None:
                missing.append(f"symbol:{entity}:workspace-missing")
                reason = "workspace_missing"
            else:
                path = _safe_workspace_path(root, relative)
                if path is None:
                    oppose.append(f"symbol:{entity}:outside-workspace")
                    reason = "outside_workspace"
                elif not path.is_file():
                    oppose.append(f"symbol:{entity}:file-missing")
                    reason = "file_missing"
                else:
                    try:
                        content = path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        missing.append(f"symbol:{entity}:unreadable")
                        reason = "file_unreadable"
                    else:
                        if symbol in content:
                            support.append(f"symbol:{entity}:present")
                            reason = "symbol_present"
                        else:
                            oppose.append(f"symbol:{entity}:missing")
                            reason = "symbol_missing"
        elif claim_type is FactClaimType.TEST:
            matches = [
                row for row in rows
                if _TEST_TOOL_RE.search(
                    f"{row['command']} {row['content']} {row['tool_name']}")
            ]
            if not matches:
                missing.append("evidence:test:missing")
                reason = "no_test_evidence"
            else:
                last = matches[-1]
                if bool(last["is_error"]) or (
                        last["exit_code"] is not None and last["exit_code"] != 0):
                    oppose.append(str(last["evidence_id"]))
                    reason = "test_evidence_failed"
                else:
                    support.append(str(last["evidence_id"]))
                    reason = "test_evidence_passed"
        elif claim_type in {
            FactClaimType.COMMAND, FactClaimType.COMMAND_RESULT,
        }:
            entity = (claim.entities[0] if claim.entities else "").casefold()
            matches = [
                row for row in rows
                if entity and (
                    entity in str(row["command"]).casefold()
                    or entity in str(row["content"]).casefold()
                    or entity in str(row["tool_name"]).casefold()
                )
            ]
            if not matches:
                missing.append(f"evidence:command:{entity}:missing")
                reason = "no_command_evidence"
            else:
                last = matches[-1]
                if bool(last["is_error"]) or (
                        last["exit_code"] is not None and last["exit_code"] != 0):
                    oppose.append(str(last["evidence_id"]))
                    reason = "command_evidence_failed"
                else:
                    support.append(str(last["evidence_id"]))
                    reason = "command_evidence_ok"
        elif claim_type is FactClaimType.EXIT_CODE:
            try:
                expected = int(claim.entities[0])
            except (IndexError, TypeError, ValueError):
                expected = -9999
            candidates = [row for row in rows if row["exit_code"] is not None]
            if not candidates:
                missing.append("evidence:exit_code:missing")
                reason = "no_exit_code_evidence"
            else:
                last = candidates[-1]
                if int(str(last["exit_code"])) == expected:
                    support.append(str(last["evidence_id"]))
                    reason = "exit_code_matches"
                else:
                    oppose.append(str(last["evidence_id"]))
                    reason = "exit_code_mismatch"
        elif claim_type is FactClaimType.MEMORY_FRESHNESS:
            entity = claim.entities[0] if claim.entities else ""
            entry = memories.get(entity)
            if entry is None:
                missing.append(f"memory:{entity}:missing")
                reason = "memory_missing"
            else:
                fresh, why = _memory_fresh(
                    entry, now=current, ttl_seconds=ttl_seconds)
                if fresh:
                    support.append(f"memory:{entity}:fresh")
                    reason = why
                else:
                    oppose.append(f"memory:{entity}:{why}")
                    reason = why
        else:
            for evidence_id in claim.evidence_ids:
                if any(row["evidence_id"] == evidence_id for row in rows):
                    support.append(evidence_id)
                else:
                    missing.append(evidence_id)
            if not support and not missing:
                missing.append(f"evidence:{claim.claim_id}:missing")
            if support and not missing:
                reason = "evidence_id_present"
            elif missing and not support:
                reason = "evidence_id_missing"
            else:
                reason = "partial_evidence"
        if oppose:
            stance = ClaimEvidenceStance.OPPOSE
        elif support:
            stance = ClaimEvidenceStance.SUPPORT
        else:
            stance = ClaimEvidenceStance.MISSING
        evidence = ClaimEvidence(
            claim_id=claim.claim_id,
            stance=stance,
            evidence_ids=tuple(dict.fromkeys((*support, *oppose, *missing))),
            support_ids=tuple(support),
            oppose_ids=tuple(oppose),
            missing_ids=tuple(missing),
            reason=reason,
            check_kind="deterministic",
            high_risk=claim.high_risk,
            metadata={
                "claim_type": claim_type.value,
                "entities": list(claim.entities),
            },
        )
        results.append(FactClaimVerification(
            claim=claim, evidence=evidence))
    return tuple(results)
class FactGroundingEngine:
    """L1 deterministic claim extraction + cross-check against real evidence."""

    def __init__(
        self,
        workspace_root: Path | str | None,
        *,
        ttl_seconds: float = _DEFAULT_GROUNDING_TTL_SECONDS,
    ) -> None:
        self.workspace_root = workspace_root
        self.ttl_seconds = max(0.0, float(ttl_seconds))

    def check(
        self,
        text: str,
        *,
        history: Sequence[object] = (),
        memory_entries: Sequence[object] = (),
        step: int = 0,
        turn_id: str = "",
        now: float | None = None,
        explicit_claims: Sequence[FactClaim] = (),
    ) -> FactGroundingReport:
        memory_ids = tuple(
            str(getattr(entry, "id", "") or "")
            for entry in memory_entries if str(getattr(entry, "id", "") or ""))
        claims = (
            *tuple(explicit_claims),
            *extract_fact_claims(text, memory_ids=memory_ids),
        )
        verifications = verify_fact_claims(
            claims,
            workspace_root=self.workspace_root,
            history=history,
            memory_entries=memory_entries,
            now=now,
            ttl_seconds=self.ttl_seconds,
        )
        return FactGroundingReport(
            step=max(0, int(step)),
            turn_id=str(turn_id or ""),
            verifications=verifications,
        )



__all__ = [
    "FactGroundingEngine",
    "FactGroundingReport",
    "VERIFICATION_AGENT_ALLOWED_TOOLS",
    "VERIFICATION_AGENT_DESCRIPTION",
    "VERIFICATION_AGENT_NAME",
    "VERIFICATION_AGENT_PROMPT_VERSION",
    "VERIFICATION_CHANGE_PROFILES",
    "VerificationChangeProfile",
    "extract_fact_claims",
    "verify_fact_claims",
    "build_verification_agent_prompt",
]
