"""krelcode update: source resolution, installer invocation and old-process cleanup."""

from __future__ import annotations

import signal
from pathlib import Path

import krelcode.scaffold as cli
from krelcode.scheduling.entrypoints import cli as entry_cli
from krelcode.scheduling.bootstrap.parser import build_parser


def _source_checkout(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "src" / "krelcode").mkdir(parents=True, exist_ok=True)
    (path / "pyproject.toml").write_text(
        '[project]\nname = "krelcode"\n', encoding="utf-8")
    return path


def test_update_command_is_accepted_by_parser() -> None:
    args = build_parser().parse_args(["update"])
    assert args.command == "update"


def test_cli_fast_path_dispatches_update(monkeypatch) -> None:
    seen: list[list[str]] = []

    def fake_update(argv):
        seen.append(list(argv or ()))
        return 7

    monkeypatch.setattr(cli, "run_update", fake_update)
    assert entry_cli.main(["update", "--help"]) == 7
    assert seen == [["--help"]]


def test_resolve_update_source_from_install_env(tmp_path, monkeypatch) -> None:
    source = _source_checkout(tmp_path / "repo")
    install_root = tmp_path / "install"
    install_root.mkdir()
    (install_root / "install.env").write_text(
        f"source={source}\ninstalled_at=2026-12-31T00:00:00Z\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("KRELCODE_UPDATE_SOURCE", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli._resolve_update_source(install_root) == str(source.resolve())


def test_resolve_update_source_rejects_invalid_explicit_path(tmp_path) -> None:
    with_path = tmp_path / "not-a-repo"
    with_path.mkdir()
    try:
        cli._resolve_update_source(tmp_path, str(with_path))
    except RuntimeError as exc:
        assert "源码目录无效" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_is_krelcode_command_matches_python_module_and_binary() -> None:
    assert cli._is_krelcode_command(
        "/Users/me/.local/share/krelcode/venv/bin/python -m krelcode --mock")
    assert cli._is_krelcode_command("python3 -m krelcode update")
    assert cli._is_krelcode_command("/usr/bin/env python3 -m krelcode")
    assert cli._is_krelcode_command("/Users/me/.local/bin/krelcode")
    assert not cli._is_krelcode_command(
        "bash install.sh --source /Users/me/Krelcode")
    assert not cli._is_krelcode_command("grep krelcode README.md")
    assert not cli._is_krelcode_command(
        "python3 -c 'import krelcode; print(krelcode)'")


def test_find_krelcode_processes_excludes_self_and_ancestors(monkeypatch) -> None:
    monkeypatch.setattr(cli.os, "getpid", lambda: 100)
    monkeypatch.setattr(cli.os, "getppid", lambda: 50)
    table = [
        (100, 50, "/venv/bin/python -m krelcode update"),
        (50, 1, "/bin/zsh"),
        (200, 50, "/venv/bin/python -m krelcode --ui fullscreen"),
        (201, 50, "/usr/bin/python3 -m krelcode --mock"),
        (202, 50, "/bin/sh -c grep krelcode README.md"),
        (203, 50, "/Users/me/.local/bin/krelcode"),
    ]
    found = cli._find_krelcode_processes(table)
    assert [pid for pid, _command in found] == [200, 201, 203]


def test_run_update_installs_then_stops_old_processes(
    tmp_path, monkeypatch,
) -> None:
    calls: list[tuple[str, object]] = []

    monkeypatch.setattr(cli, "_default_install_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_default_bin_dir", lambda: tmp_path / "bin")
    monkeypatch.setattr(
        cli, "_resolve_update_source", lambda _root, _explicit: "/repo")
    monkeypatch.setattr(
        cli, "_resolve_install_script",
        lambda _source, _root: tmp_path / "install.sh")

    def fake_install(root, bin_dir, source, script):
        calls.append(("install", (str(root), str(bin_dir), source, str(script))))
        return 0

    def fake_find():
        calls.append(("find", None))
        return [(200, "python -m krelcode"), (201, "python -m krelcode")]

    def fake_stop(processes):
        calls.append(("stop", [pid for pid, _command in processes]))
        return 0

    monkeypatch.setattr(cli, "_run_installer", fake_install)
    monkeypatch.setattr(cli, "_find_krelcode_processes", fake_find)
    monkeypatch.setattr(cli, "_stop_old_processes", fake_stop)

    assert cli.run_update([]) == 0
    assert [name for name, _payload in calls] == ["install", "find", "stop"]
    assert calls[-1] == ("stop", [200, 201])


def test_run_update_keeps_old_processes_when_install_fails(
    tmp_path, monkeypatch,
) -> None:
    stop_called = []
    monkeypatch.setattr(cli, "_default_install_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "_default_bin_dir", lambda: tmp_path / "bin")
    monkeypatch.setattr(
        cli, "_resolve_update_source", lambda _root, _explicit: "/repo")
    monkeypatch.setattr(
        cli, "_resolve_install_script",
        lambda _source, _root: tmp_path / "install.sh")
    monkeypatch.setattr(cli, "_run_installer", lambda *_args: 3)
    monkeypatch.setattr(
        cli, "_find_krelcode_processes",
        lambda: stop_called.append("find") or [])
    monkeypatch.setattr(
        cli, "_stop_old_processes",
        lambda _processes: stop_called.append("stop") or 0)

    assert cli.run_update([]) == 3
    assert stop_called == []


def test_stop_old_processes_terminates_and_kills_stubborn_process(
    monkeypatch,
) -> None:
    killed: list[tuple[int, int]] = []
    alive = {10, 20}

    def fake_kill(pid, sig):
        killed.append((pid, sig))
        if sig == signal.SIGKILL:
            alive.discard(pid)

    monkeypatch.setattr(cli.os, "kill", fake_kill)
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid in alive)
    rc = cli._stop_old_processes(
        [(10, "python -m krelcode"), (20, "python -m krelcode")],
        timeout=0.2,
    )
    assert rc == 0
    assert (10, signal.SIGTERM) in killed
    assert (20, signal.SIGTERM) in killed
    assert (20, signal.SIGKILL) in killed
