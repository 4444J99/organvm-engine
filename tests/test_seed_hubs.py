"""Hubs that declare themselves by their own manifest are found without a root seed.yaml."""

import json
from pathlib import Path

from organvm_engine.seed.discover import discover_seeds
from organvm_engine.seed.hubs import KIND_ORGAN_JSON, KIND_YAML, discover_hubs, read_hub

YAML_HUB = """schema: example-hub.v1
businesses:
  - {id: shop, state: live}
ventures:
  - {id: widget, state: building, repository: org/widget}
"""
ORG = "organvm-iii-ergon"


def _repo(ws: Path, name: str, files: dict[str, str]) -> Path:
    repo = ws / ORG / name
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    return repo


def test_yaml_hub_without_seed_is_found_and_mapped(tmp_path):
    _repo(tmp_path, "hub-a", {"manifest.yaml": YAML_HUB})
    (hub,) = discover_hubs(tmp_path)
    assert hub.kind == KIND_YAML
    assert hub.identity == f"{ORG}/hub-a"
    assert [u["id"] for u in hub.seed["hub_units"]] == ["shop", "widget"]
    assert discover_seeds(tmp_path) == []  # seed callers are unchanged


def test_json_organ_hub_is_found(tmp_path):
    doc = {"organ": "hub-b", "siblings": {"one": "org/one", "two": "org/two"}}
    _repo(tmp_path, "hub-b", {"organ/manifest.json": json.dumps(doc)})
    (hub,) = discover_hubs(tmp_path)
    assert hub.kind == KIND_ORGAN_JSON
    assert {u["id"]: u["repository"] for u in hub.seed["hub_units"]} == {"one": "org/one", "two": "org/two"}


def test_root_seed_wins(tmp_path):
    _repo(tmp_path, "hub-c", {"manifest.yaml": YAML_HUB, "seed.yaml": "schema_version: '1.0'\n"})
    assert discover_hubs(tmp_path) == []
    assert len(discover_seeds(tmp_path)) == 1


def test_unrelated_manifests_are_not_hubs(tmp_path):
    _repo(tmp_path, "pkg", {"manifest.yaml": "name: pkg\nversion: 1\n"})
    _repo(tmp_path, "store", {"manifest.yaml": "schema: store.v1\nitems: [a, b]\n"})
    _repo(tmp_path, "broken", {"manifest.yaml": "schema: [unclosed"})
    _repo(tmp_path, "organ-no-siblings", {"organ/manifest.json": json.dumps({"organ": "x"})})
    _repo(tmp_path, "bad-json", {"organ/manifest.json": "{not json"})
    assert discover_hubs(tmp_path) == []
    assert read_hub(tmp_path / ORG / "missing") is None


def test_malformed_manifests_do_not_abort_discovery(tmp_path):
    _repo(tmp_path, "odd-units", {"manifest.yaml": "schema: s.v1\nventures: 3\n"})
    (tmp_path / ORG / "bad-utf8").mkdir()
    (tmp_path / ORG / "bad-utf8" / "manifest.yaml").write_bytes(b"\xff\xfe\x00")
    _repo(tmp_path, "no-repos", {"organ/manifest.json": json.dumps({"organ": "x", "siblings": {"one": 42}})})
    _repo(tmp_path, "real", {"manifest.yaml": YAML_HUB})
    assert [h.repo_dir.name for h in discover_hubs(tmp_path)] == ["real"]


def test_workspace_manifest_scopes_hub_discovery(tmp_path):
    _repo(tmp_path, "hub-a", {"manifest.yaml": YAML_HUB})
    assert [h.repo_dir.name for h in discover_hubs(tmp_path, orgs=["no-such-org"])] == []
    assert len(discover_hubs(tmp_path, orgs=[ORG])) == 1


def test_deeply_nested_manifest_does_not_stop_discovery(tmp_path):
    _repo(tmp_path, "deep", {"manifest.yaml": "schema: s.v1\nextra: " + "[" * 1100 + "]" * 1100 + "\nventures: [{id: a}]\n"})
    _repo(tmp_path, "deep-json", {"organ/manifest.json": '{"organ":"x","siblings":{"a":"o/a"},"extra":' + "[" * 1100 + "]" * 1100 + "}"})
    _repo(tmp_path, "real", {"manifest.yaml": YAML_HUB})
    assert "real" in [h.repo_dir.name for h in discover_hubs(tmp_path)]


def test_filesystem_errors_while_probing_one_candidate_do_not_stop_discovery(tmp_path, monkeypatch):
    _repo(tmp_path, "locked", {"organ/manifest.json": json.dumps({"organ": "x", "siblings": {"a": "o/a"}})})
    _repo(tmp_path, "real", {"manifest.yaml": YAML_HUB})
    real_is_file = Path.is_file

    def flaky(self):
        if "locked" in self.parts and self.name != "locked":
            raise PermissionError(13, "denied", str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", flaky)
    assert [h.repo_dir.name for h in discover_hubs(tmp_path)] == ["real"]


def test_unreadable_org_directory_is_skipped(tmp_path, monkeypatch):
    _repo(tmp_path, "real", {"manifest.yaml": YAML_HUB})
    real_iterdir = Path.iterdir

    def broken(self):
        if self.name == "other-org":
            raise PermissionError(13, "denied", str(self))
        return real_iterdir(self)

    (tmp_path / "other-org").mkdir()
    monkeypatch.setattr(Path, "iterdir", broken)
    assert [h.repo_dir.name for h in discover_hubs(tmp_path, orgs=["other-org", ORG])] == ["real"]
