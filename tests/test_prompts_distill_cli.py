"""`organvm prompts distill` behaviour when its input export is absent."""

from __future__ import annotations

import argparse
import json

from organvm_engine.cli.prompts import cmd_prompts_distill


def _args(**overrides):
    base = {
        "input": None,
        "output_dir": None,
        "dry_run": True,
        "write": False,
        "json": False,
        "scaffold": False,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def _point_atoms_dir(monkeypatch, path):
    from organvm_engine import paths

    monkeypatch.setattr(paths, "atoms_dir", lambda *a, **k: path)


def test_dry_run_missing_default_input_is_explicit_skip(tmp_path, monkeypatch, capsys):
    _point_atoms_dir(monkeypatch, tmp_path)
    assert cmd_prompts_distill(_args()) == 0
    out = capsys.readouterr().out
    assert "SKIPPED: default input not found" in out
    assert "organvm prompts clipboard" in out


def test_dry_run_missing_default_input_json_status(tmp_path, monkeypatch, capsys):
    _point_atoms_dir(monkeypatch, tmp_path)
    assert cmd_prompts_distill(_args(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "skipped_missing_default_input"
    assert payload["input"] == str(tmp_path / "clipboard-prompts.json")
    assert f"--input {tmp_path / 'ai-prompts-clipboard-export.json'}" in payload["next"]


def test_explicit_missing_input_still_fails(tmp_path, monkeypatch, capsys):
    _point_atoms_dir(monkeypatch, tmp_path)
    missing = tmp_path / "nope.json"
    assert cmd_prompts_distill(_args(input=str(missing))) == 1
    assert "Input file not found" in capsys.readouterr().err


def test_write_mode_missing_default_input_still_fails(tmp_path, monkeypatch, capsys):
    _point_atoms_dir(monkeypatch, tmp_path)
    assert cmd_prompts_distill(_args(write=True)) == 1
    assert "Input file not found" in capsys.readouterr().err
