"""Offline structure and live model behavior benchmarks for Krelcode."""

from __future__ import annotations

from typing import Any

__all__ = [
    "BEHAVIOR_BENCHMARK_SCHEMA_VERSION",
    "BEHAVIOR_CASES",
    "BENCHMARK_CASES",
    "BENCHMARK_SUITES",
    "BenchmarkSuite",
    "BenchmarkSuiteError",
    "FROZEN_PROMPT_PARITY_CONTRACT_HASH",
    "FROZEN_PROMPT_PARITY_SUITE_HASH",
    "PROMPT_BASELINE_SCHEMA_VERSION",
    "PROMPT_BENCHMARK_SCHEMA_VERSION",
    "PROMPT_PARITY_CONTRACT",
    "PROMPT_PARITY_CONTRACT_VERSION",
    "PROMPT_PARITY_MINIMUM_TRIALS",
    "PROMPT_PARITY_SCHEMA_VERSION",
    "PROMPT_TUNING_SCHEMA_VERSION",
    "AcceptanceArea",
    "AcceptanceCheckResult",
    "AcceptanceCheckStatus",
    "AcceptanceEvidenceKind",
    "AcceptanceRequirement",
    "FINAL_ACCEPTANCE_CONTRACT",
    "FINAL_ACCEPTANCE_CONTRACT_VERSION",
    "FINAL_ACCEPTANCE_LIVE_MAX_AGE_SECONDS",
    "FINAL_ACCEPTANCE_SCHEMA_VERSION",
    "FROZEN_FINAL_ACCEPTANCE_CONTRACT_HASH",
    "FinalAcceptanceContract",
    "FinalAcceptanceReport",
    "FinalAcceptanceRunner",
    "FinalAcceptanceStatus",
    "BehaviorBenchmarkRunner",
    "BehaviorCase",
    "BehaviorCheck",
    "BehaviorErrorKind",
    "BehaviorMetric",
    "BehaviorReport",
    "BehaviorReportSummary",
    "BehaviorTrialResult",
    "CodingFaultController",
    "CodingFaultEffect",
    "CodingFaultPlan",
    "CodingScenarioExecution",
    "CodingScenarioSpec",
    "CODING_SCENARIO_FIXTURES",
    "FaultLifecycleEvent",
    "FaultLifecycleStage",
    "SIMULATION_BEHAVIOR_CASES",
    "StatefulCodingUserSimulator",
    "evaluate_fault_recovery",
    "load_coding_scenario_spec",
    "run_coding_scenario",
    "RolloutEnvironmentInfo",
    "RolloutStatus",
    "RolloutTimings",
    "BehaviorFixture",
    "BehaviorFixturePort",
    "BenchmarkPorts",
    "EvaluationHarnessPort",
    "TraceReplayPort",
    "ProductionTraceReplayAdapter",
    "ReplaySafetyAssessment",
    "assess_replay_safety",
    "ReplayTrace",
    "TraceReplayReport",
    "ModelRoutingReplayReport",
    "RoutingReplayCase",
    "RoutingReplayStep",
    "replay_model_routing",
    "CanaryDecision",
    "CanaryEvaluator",
    "EvaluationRunManifest",
    "EvaluationImprovementLoop",
    "SelfImprovementCycleReport",
    "SelfImprovementExperience",
    "SelfImprovementLoop",
    "ExperimentArmMetrics",
    "ExperimentComparator",
    "ExperimentComparison",
    "FailureClusterer",
    "FailureSample",
    "HarnessPatchPlanner",
    "LayeredEvaluationAggregator",
    "RegressionCorpusBuilder",
    "RegressionCorpusError",
    "RegressionCorpusStore",
    "ReleasePolicy",
    "ScorerRegistry",
    "ScorerSample",
    "scorer_code_digest",
    "LocalIndependentVerifier",
    "VerificationCommand",
    "ProtectedEvaluationBundle",
    "StaleHarnessRuleDetector",
    "StaleRuleCandidate",
    "TruthReconciler",
    "build_evaluation_manifest",
    "layered_from_evaluation_report",
    "manifest_compatibility_errors",
    "manifest_diff",
    "VersionManifestPort",
    "evaluate_and_admit",
    "evaluate_candidate",
    "DEFAULT_BEHAVIOR_REPORT_PATH",
    "aggregate_behavior_report_files",
    "aggregate_behavior_reports",
    "FailureAttribution",
    "FailureCause",
    "FailureTrajectoryAnalyzer",
    "ParityDimension",
    "ParityGateCheck",
    "ParityRequirement",
    "PromptBenchmarkCase",
    "PromptBenchmarkCheck",
    "PromptBenchmarkMetric",
    "PromptBenchmarkMode",
    "PromptBenchmarkReport",
    "PromptBenchmarkResult",
    "PromptBenchmarkRunner",
    "PromptParityBaseline",
    "PromptParityContract",
    "PromptParityGateResult",
    "PromptParityStatus",
    "PromptTuningCandidate",
    "PromptTuningReport",
    "TuningRisk",
    "ToolObservation",
    "analyze_failure_trajectories",
    "contract_summary",
    "evaluate_prompt_parity",
    "load_behavior_report",
    "load_prompt_baseline",
    "load_behavior_report_summary",
    "parse_shard",
    "resolve_suite",
    "run_offline_acceptance",
    "main",
    "save_prompt_baseline",
    "save_behavior_report",
    "shard_cases",
]


def __getattr__(name: str) -> Any:
    if name not in __all__:
        raise AttributeError(name)
    if name in {
        "CodingFaultController", "CodingFaultEffect", "CodingFaultPlan",
        "CodingScenarioExecution", "CodingScenarioSpec",
        "FaultLifecycleEvent", "FaultLifecycleStage",
        "StatefulCodingUserSimulator", "evaluate_fault_recovery",
        "load_coding_scenario_spec", "run_coding_scenario",
    }:
        from . import coding_simulation

        return getattr(coding_simulation, name)
    if name in {"SIMULATION_BEHAVIOR_CASES", "CODING_SCENARIO_FIXTURES"}:
        from .behavior_simulation_cases import (
            CODING_SCENARIO_FIXTURES,
            SIMULATION_BEHAVIOR_CASES,
        )

        return (
            SIMULATION_BEHAVIOR_CASES
            if name == "SIMULATION_BEHAVIOR_CASES"
            else CODING_SCENARIO_FIXTURES
        )
    if (
        name.startswith((
            "Acceptance",
            "FinalAcceptance",
            "FINAL_ACCEPTANCE",
            "FROZEN_FINAL_ACCEPTANCE",
        ))
        or name == "run_offline_acceptance"
    ):
        from . import acceptance

        return getattr(acceptance, name)
    if name in {
        "BehaviorFixture", "BehaviorFixturePort", "BenchmarkPorts",
        "EvaluationHarnessPort", "TraceReplayPort", "VersionManifestPort",
        "evaluate_and_admit", "evaluate_candidate",
    }:
        from . import ports

        return getattr(ports, name)
    if name in {
        "ProductionTraceReplayAdapter", "ReplaySafetyAssessment",
        "ReplayTrace", "TraceReplayReport", "assess_replay_safety",
    }:
        from . import trace_replay

        return getattr(trace_replay, name)
    if name in {
        "ModelRoutingReplayReport",
        "RoutingReplayCase",
        "RoutingReplayStep",
        "replay_model_routing",
    }:
        from . import model_routing_replay

        return getattr(model_routing_replay, name)
    if name in {
        "build_evaluation_manifest",
        "manifest_compatibility_errors",
        "manifest_diff",
    }:
        from . import evaluation_manifest

        return getattr(evaluation_manifest, name)
    if name in {
        "LayeredEvaluationAggregator", "layered_from_evaluation_report",
    }:
        from . import evaluation_layers

        return getattr(evaluation_layers, name)
    if name in {
        "FailureClusterer", "FailureSample", "HarnessPatchPlanner",
        "StaleHarnessRuleDetector", "StaleRuleCandidate",
    }:
        from . import failure_clusters

        return getattr(failure_clusters, name)
    if name in {
        "RegressionCorpusBuilder", "RegressionCorpusError",
        "RegressionCorpusStore",
    }:
        from . import regression_corpus

        return getattr(regression_corpus, name)
    if name in {"ScorerRegistry", "ScorerSample"}:
        from . import scorers

        return getattr(scorers, name)
    if name == "scorer_code_digest":
        from .scorers import scorer_code_digest

        return scorer_code_digest
    if name in {
        "LocalIndependentVerifier", "VerificationCommand",
        "ProtectedEvaluationBundle",
    }:
        if name == "ProtectedEvaluationBundle":
            from krelcode.contracts.evaluation_bundle import ProtectedEvaluationBundle

            return ProtectedEvaluationBundle
        from .protected_evaluation import (
            LocalIndependentVerifier,
            VerificationCommand,
        )

        return {
            "LocalIndependentVerifier": LocalIndependentVerifier,
            "VerificationCommand": VerificationCommand,
        }[name]
    if name == "TruthReconciler":
        from . import truth

        return getattr(truth, name)
    if name in {"CanaryDecision", "CanaryEvaluator", "ReleasePolicy"}:
        from . import release_policy

        return getattr(release_policy, name)
    if name == "EvaluationRunManifest":
        from krelcode.contracts.evaluation_control import EvaluationRunManifest

        return EvaluationRunManifest
    if name in {
        "RolloutEnvironmentInfo", "RolloutStatus", "RolloutTimings",
    }:
        from krelcode.contracts import rollout

        return getattr(rollout, name)
    if name in {
        "EvaluationImprovementLoop",
        "SelfImprovementCycleReport",
        "SelfImprovementExperience",
        "SelfImprovementLoop",
    }:
        from . import improvement_loop

        return getattr(improvement_loop, name)
    if name in {
        "ExperimentArmMetrics", "ExperimentComparator",
        "ExperimentComparison",
    }:
        from . import experiment_comparison

        return getattr(experiment_comparison, name)
    if name in {
        "BehaviorReportSummary", "DEFAULT_BEHAVIOR_REPORT_PATH",
        "aggregate_behavior_report_files", "load_behavior_report",
        "load_behavior_report_summary", "save_behavior_report",
    }:
        from . import report_store

        return getattr(report_store, name)
    if name.startswith("BenchmarkSuite") or name in {
        "BENCHMARK_SUITES", "parse_shard", "resolve_suite", "shard_cases",
    }:
        from . import suite

        return getattr(suite, name)
    if (
        name.startswith("Behavior")
        or name.startswith("BEHAVIOR_")
        or name in {"ToolObservation", "aggregate_behavior_reports"}
    ):
        from . import behavior

        return getattr(behavior, name)
    if name.startswith(("Parity", "PromptParity", "PROMPT_PARITY", "PROMPT_BASELINE", "FROZEN_PROMPT")) or name in {
        "contract_summary", "evaluate_prompt_parity", "load_prompt_baseline",
        "save_prompt_baseline",
    }:
        from . import parity

        return getattr(parity, name)
    if (
        name.startswith(("Failure", "PromptTuning", "Tuning", "PROMPT_TUNING_"))
        or name == "analyze_failure_trajectories"
    ):
        from . import tuning

        return getattr(tuning, name)
    from . import prompt

    return getattr(prompt, name)
