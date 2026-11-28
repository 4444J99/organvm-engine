"""`organvm session export` refuses destinations without git custody."""

from __future__ import annotations

import argparse
import subprocess
from types import SimpleNamespace

import pytest

from organvm_engine.cli import session as session_cli


class _StubExport:
    def __init__(self, **_kwargs):
        pass

    def render(self) -> str:
        return "# review\n"


@pytest.fixture
def stub_session(monkeypatch, tmp_path):
    meta = SimpleNamespace(
        session_id="abcdef0123456789",
        date_str="2026-11-28",
        message_count=3,
        duration_minutes=5,
    )
    monkeypatch.setattr(session_cli, "find_session", lambda _sid: tmp_path / "s.jsonl")
    monkeypatch.setattr(session_cli, "parse_any_session", lambda _p: meta)
    monkeypatch.setattr(session_cli, "SessionExport", _StubExport)
    monkeypatch.setattr(session_cli, "render_any_prompts", lambda _p: "### P1\n")


def _args(output, **overrides):
    base = {"session_id": "abcdef", "slug": "custody", "output": str(output), "dry_run": False}
    base.update(overrides)
    return argparse.Namespace(**base)


def _git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def test_refuses_non_git_destination(stub_session, tmp_path, capsys):
    out = tmp_path / "plain" / "sessions"
    assert session_cli.cmd_session_export(_args(out)) == 1
    assert "not inside a git work tree" in capsys.readouterr().err
    assert not out.exists()


def test_allow_untracked_writes_anyway(stub_session, tmp_path):
    out = tmp_path / "plain" / "sessions"
    assert session_cli.cmd_session_export(_args(out, allow_untracked=True)) == 0
    assert (out / "2026-11-28--custody.md").exists()


def test_writes_inside_git_worktree(stub_session, tmp_path):
    repo = _git_repo(tmp_path / "repo")
    out = repo / "sessions"  # not yet created; nearest ancestor is tracked
    assert session_cli.cmd_session_export(_args(out)) == 0
    assert (out / "2026-11-28--custody.md").exists()
    assert (out / "2026-11-28--custody--prompts.md").exists()


def test_dry_run_warns_but_writes_nothing(stub_session, tmp_path, capsys):
    out = tmp_path / "plain" / "sessions"
    assert session_cli.cmd_session_export(_args(out, dry_run=True)) == 0
    assert "not inside a git work tree" in capsys.readouterr().out
    assert not out.exists()
