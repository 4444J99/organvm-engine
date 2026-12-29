"""Discover collaboration hubs that declare themselves without a root ``seed.yaml``.

A hub is a repository that coordinates other repositories and states its structure in its own
manifest rather than in the seed contract. Two manifest shapes are read today:

* ``manifest.yaml`` at the repository root: a mapping with a ``schema`` string and a ``ventures``
  and/or ``businesses`` list of units.
* ``organ/manifest.json``: a JSON mapping with an ``organ`` name and a ``siblings`` mapping of
  unit name to repository.

Detection is by structure, never by file name alone, so an unrelated ``manifest.yaml`` (a package
manifest, a store manifest) is not picked up. A repository with a root ``seed.yaml`` is never
reported as a hub: the seed contract wins. Hubs are read-only here; nothing is written to them.

``discover_seeds`` is unchanged and still returns only ``seed.yaml`` paths, because its callers
read those paths as YAML. A hub is reported through :func:`discover_hubs`, which maps the manifest
into the seed shape (``org``, ``repo``, ``metadata``) so a caller can treat it like any other seed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from organvm_engine.paths import workspace_root
from organvm_engine.seed.discover import scan_org_names

KIND_YAML = "hub-manifest-yaml"
KIND_ORGAN_JSON = "hub-organ-manifest-json"


@dataclass(frozen=True)
class HubSeed:
    """A hub repository found by its own manifest, mapped to the seed shape."""

    repo_dir: Path
    manifest_path: Path
    kind: str
    seed: dict[str, Any] = field(default_factory=dict)

    @property
    def identity(self) -> str:
        return f"{self.seed['org']}/{self.seed['repo']}"


def _read_yaml_hub(path: Path) -> dict[str, Any] | None:
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("schema"), str):
        return None
    units: list[dict[str, Any]] = []
    for key in ("businesses", "ventures"):
        rows = doc.get(key)
        if isinstance(rows, list):
            units.extend(u for u in rows if isinstance(u, dict))
    if not units or not any(isinstance(u.get("id"), str) for u in units):
        return None
    return {"schema": doc["schema"], "units": [{"id": u["id"], "state": u.get("state"), "repository": u.get("repository")} for u in units if isinstance(u.get("id"), str)]}


def _read_json_hub(path: Path) -> dict[str, Any] | None:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("organ"), str) or not isinstance(doc.get("siblings"), dict):
        return None
    units = [{"id": str(k), "state": None, "repository": v} for k, v in doc["siblings"].items() if isinstance(v, str)]
    if not units:
        return None
    return {"schema": doc["organ"], "units": units}


_READERS = (
    ("manifest.yaml", KIND_YAML, _read_yaml_hub),
    ("organ/manifest.json", KIND_ORGAN_JSON, _read_json_hub),
)


def read_hub(repo_dir: Path) -> HubSeed | None:
    """Return the hub described by ``repo_dir``'s manifest, or None when it is not a hub.

    One unreadable candidate never interrupts discovery of the rest: a filesystem error while
    probing, a parser that runs out of recursion depth, or a malformed manifest all make that
    candidate (or that one manifest shape) not-a-hub.
    """
    try:
        if (repo_dir / "seed.yaml").is_file():
            return None
    except OSError:
        return None  # cannot tell whether the seed contract applies; skip the candidate
    for rel, kind, reader in _READERS:
        manifest = repo_dir / rel
        try:
            if not manifest.is_file():
                continue
            parsed = reader(manifest)
        except (OSError, RecursionError):
            continue
        if parsed is None:
            continue
        seed = {
            "schema_version": "1.0",
            "org": repo_dir.parent.name,
            "repo": repo_dir.name,
            "metadata": {"discovered_from": kind, "manifest": rel, "manifest_schema": parsed["schema"]},
            "hub_units": parsed["units"],
        }
        return HubSeed(repo_dir=repo_dir, manifest_path=manifest, kind=kind, seed=seed)
    return None


def discover_hubs(workspace: Path | str | None = None, orgs: list[str] | None = None) -> list[HubSeed]:
    """Walk ``<workspace>/<org>/<repo>`` and return the hubs that have no root seed.yaml."""
    ws = Path(workspace) if workspace else workspace_root()
    hubs: list[HubSeed] = []
    for org_name in scan_org_names(ws, orgs):
        org_dir = ws / org_name
        try:
            if not org_dir.is_dir():
                continue
            candidates = sorted(org_dir.iterdir())
        except OSError:
            continue
        for repo_dir in candidates:
            try:
                is_repo = repo_dir.is_dir()
            except OSError:
                continue
            if is_repo and (hub := read_hub(repo_dir)) is not None:
                hubs.append(hub)
    return sorted(hubs, key=lambda h: str(h.repo_dir))
