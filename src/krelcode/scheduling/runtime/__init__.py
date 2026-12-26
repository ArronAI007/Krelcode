"""Production runtime adapters."""

from importlib import import_module as _import_module

_MODULES = (".execution", ".environment", ".capacity", ".daemon", ".jobs")

__all__ = [
    "LocalRuntimeTaskHandle",
    "LocalRuntimeResourceRegistry",
    "LocalTaskRuntime",
    "RuntimeResourceAdapter",
    "EnvironmentCompatibilityError",
    "EnvironmentError",
    "LocalEnvironmentProvisioner",
    "CapacityLimits",
    "LocalCapacityController",
    "daemon",
    "execution",
    "jobs",
    "mcp",
    "sandbox",
    "scheduler",
    "tools",
]


def __getattr__(name: str) -> object:
    if name not in __all__:
        raise AttributeError(name)
    for relative in _MODULES:
        module = _import_module(relative, __name__)
        try:
            value = getattr(module, name)
        except AttributeError:
            continue
        globals()[name] = value
        return value
    raise AttributeError(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
