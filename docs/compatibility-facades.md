# Compatibility Facade Retirement Policy

Krelcode keeps historical import paths only through the machine-readable
inventory in [`architecture/compatibility_facades.toml`](../architecture/compatibility_facades.toml).
The inventory is enforced by `tests/test_compatibility_facades.py` and by the
CI command below:

```bash
python scripts/check_compatibility_facades.py
```

## Required Records

Every compatibility Facade records:

- its file path and legacy import path;
- one or more replacement import paths;
- the first deprecated version;
- the planned removal version;
- whether production code still imports it;
- the exact production files that still use it.

`internal_uses` is a ratchet baseline. Moving an internal caller to the new path
must remove that caller from the list in the same change. Adding a new internal
import to a legacy path fails architecture tests.

## Facade Rules

1. A compatibility Facade may contain only a module docstring, imports,
   `__all__`, and the generic `__getattr__` / `__dir__` delegation used to keep
   wildcard exports stable.
2. It must not define classes, execute business logic, register runtime
   services, or call network, filesystem, or process APIs.
3. A Facade must point directly at a non-Facade module. Facade-to-Facade chains
   are rejected.
4. New production code must import from `new_imports`; only tests that verify
   backwards compatibility may continue using a legacy path.
5. The module docstring must begin with one of the recognized compatibility
   markers. This makes newly introduced Facades visible to the discovery check.

## Lifecycle

The current compatibility generation is deprecated in `0.81.0` and targets
removal in `1.0.0`. A Facade can be deleted only after all of these conditions
hold:

1. Its `internal_uses` list is empty.
2. Replacement-path import tests and documentation are in place.
3. The removal is called out in release notes.
4. The Facade file and its manifest record are deleted together.

At every major-version review, `reviewed_at` must be updated after checking all
removal conditions. If the current major version differs from `reviewed_at`,
the compatibility audit fails and blocks release until the inventory is
reviewed. A due Facade that still exists also fails the audit; postponement must
be an explicit reviewed change to the manifest, not an implicit exception.

## Early retirements

The following records were retired **before** their planned removal version
because they had no remaining consumers and only restated a canonical module:

| Facade | Canonical module | Retired in |
|---|---|---|
| `src/krelcode/decision/agent/context/tokens.py` | `krelcode.core.tokens` | `0.81.0` |

Retirement removed the file and its manifest record together, per the policy
above. The same change also deleted four *unregistered* restatement modules that
would otherwise have entered the inventory: `session/state_store.py`,
`session/artifact_store.py`, `session/event_log.py` (canonical modules live in
`krelcode.state.storage.*`) — new code must import the canonical module directly.

## 0.81.0 generation retirement (64 facades)

The `agent.*`, `agent.prompt.*`, `agent.context.*` and `session.*` facades of the
0.81.0 generation were retired ahead of `1.0.0` once every production and test
importer pointed at the canonical module:

* 25 facades had **zero** importers and were deleted outright;
* 39 more were deleted after `1,051` import statements in `182` files were
  repointed at `new_imports` targets;
* 13 records remain and **must not** be retired mechanically, because a frozen
  acceptance contract pins their *file paths* as evidence artifacts
  (`benchmarks/acceptance_models.py`, hash-frozen in
  `tests/test_step112_final_acceptance.py`), or because they are the documented
  application root (`app.py`). Retiring them requires a reviewed change to the
  acceptance contract and its pinned hash.

### Rule learned: never derive a facade's mapping from `new_imports` alone

`src/krelcode/execution/tools/base.py` declares `new_imports = ["krelcode.contracts.tool"]`
but re-exports `ToolContext` from `krelcode.execution.safety.tool_context` — a subclass that
auto-mounts an `ExecutionSandbox`. A rewrite that maps *every* exported name to
the declared target silently replaced that class with the bare contract DTO and
made `ToolContext(workspace_root=...)` produce `sandbox=None`, which hung session
tests instead of failing fast.

When retiring a facade, derive the mapping from **the facade's own import
statements** (`from X import name`), not from `new_imports`, and prefer the
provenance over "which target defines a name of the same spelling".

批量退休门面的操作细则与踩坑记录见
[`docs/architecture-maintenance.md`](architecture-maintenance.md)。
