"""CLAUDE.md section generator.

Implements: SPEC-016, EPIS-003 (context injection and epistemic routing)

Takes registry data + seed data and produces the markdown content
for auto-generated sections at each level (repo, organ, workspace).
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from organvm_engine.plans.index import PlanIndex

from organvm_engine.contextmd import AUTO_END, AUTO_START, CONTEXT_DOCUMENT_RELPATH
from organvm_engine.contextmd.templates import (
    AGENTS_SECTION,
    AMMOI_SECTION,
    ATOMS_NOT_RUN_HINT,
    ATOMS_REPO_QUEUE_SECTION,
    CONTEXT_DOCUMENT_HEADER,
    ECOSYSTEM_STATUS_SECTION,
    HANDOFF_STATUS_SECTION,
    IDENTITY_POINTER_SECTION,
    LOGOS_SECTION,
    NETWORK_STATUS_SECTION,
    ONTOLOGIA_STATUS_SECTION,
    ORGAN_SECTION,
    PLAN_CONTEXT_SECTION,
    POINTER_SECTION,
    REPO_SECTION,
    SESSION_REVIEW_SECTION,
    SOP_DIRECTIVES_SECTION,
    SYSTEM_LIBRARY_SECTION,
    TRIVIUM_SECTION,
    VARIABLE_STATUS_SECTION,
    WORKSPACE_SECTION,
    format_consumes_edge,
    format_no_edges,
    format_produces_edge,
)
from organvm_engine.registry.query import find_repo, resolve_entity

CONTEXT_DOCUMENT_PATH = "CLAUDE.md"
DEFAULT_CONTEXT_REF = "main"


def _github_blob_url(owner: str, repo: str, ref: str, path: str) -> str:
    """Build an unambiguous GitHub blob URL from separately encoded segments."""
    encoded_path = "/".join(quote(part, safe="") for part in path.split("/"))
    return (
        f"https://github.com/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/blob/{quote(ref, safe='')}/{encoded_path}"
    )


def _context_ref(
    registry: dict,
    owner: str,
    repo: str,
    declaration: dict,
) -> tuple[str, str]:
    """Resolve the declared or registry-backed ref without claiming it exists."""
    for key in ("ref", "revision", "branch"):
        value = declaration.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), f"seed.{key}"
    entry = _registered_context_repository(registry, owner, repo)
    for key in ("default_branch", "defaultBranch"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), f"registry.{key}"
    return DEFAULT_CONTEXT_REF, "fallback.main"


def _registered_context_repository(registry: dict, owner: str, repo: str) -> dict:
    """Bind a context ref to the declared owner/name, never name alone."""
    matches = [
        entry
        for organ in registry.get("organs", {}).values()
        for entry in organ.get("repositories", [])
        if isinstance(entry.get("name"), str)
        and entry["name"].casefold() == repo.casefold()
        and isinstance(entry.get("org"), str)
        and entry["org"].strip().casefold() == owner.casefold()
    ]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous context repository identity: {owner}/{repo}")
    return matches[0] if matches else {}


def _remote_context_reference(
    *,
    owner: str,
    repo: str,
    registry: dict,
    declaration: dict,
    direction: str,
) -> dict[str, str]:
    """Return a renderable remote reference plus provenance of its chosen ref."""
    ref, ref_source = _context_ref(registry, owner, repo, declaration)
    return {
        "direction": direction,
        "repository": f"{owner}/{repo}",
        "ref": ref,
        "ref_source": ref_source,
        "path": CONTEXT_DOCUMENT_PATH,
        "url": _github_blob_url(owner, repo, ref, CONTEXT_DOCUMENT_PATH),
    }


def _produced_consumer_reference(
    consumer: dict,
    registry: dict,
    *,
    default_owner: str,
) -> dict[str, str] | None:
    """Normalize and resolve one produced edge's consumer repository."""
    raw_repo = consumer.get("repo")
    if not isinstance(raw_repo, str) or not raw_repo.strip():
        return None
    repo = raw_repo.strip()
    result = find_repo(registry, repo)
    entry = result[1] if result else {}
    if "github_org" in consumer:
        raw_owner = consumer["github_org"]
    else:
        preferred = _registered_context_repository(registry, default_owner, repo)
        if preferred:
            raw_owner = default_owner
        else:
            matches = [
                candidate
                for organ in registry.get("organs", {}).values()
                for candidate in organ.get("repositories", [])
                if isinstance(candidate.get("name"), str)
                and candidate["name"].casefold() == repo.casefold()
            ]
            if len(matches) > 1:
                raise ValueError(f"Ambiguous consumer repository identity: {repo}")
            raw_owner = matches[0].get("org") if matches else entry.get("org") or default_owner
    if not isinstance(raw_owner, str) or not raw_owner.strip():
        return None
    return _remote_context_reference(
        owner=raw_owner.strip(),
        repo=repo,
        registry=registry,
        declaration=consumer,
        direction="produces",
    )


def _consumed_reference(consumed: dict, registry: dict) -> dict[str, str] | None:
    """Normalize and resolve one consumed edge's exact owner/repository identity."""
    raw_source = consumed.get("source")
    if not isinstance(raw_source, str):
        return None
    source = raw_source.strip()
    if source.count("/") != 1:
        return None
    owner, repo = (part.strip() for part in source.split("/", 1))
    if not owner or not repo:
        return None
    return _remote_context_reference(
        owner=owner,
        repo=repo,
        registry=registry,
        declaration=consumed,
        direction="consumes",
    )


def _relative_context_link(
    *,
    from_organ_key: str,
    from_repo: str,
    to_owner: str,
    to_repo: str,
    registry: dict,
    from_file: str,
) -> str | None:
    """Relative link from a file in one repo to another repo's CLAUDE.md, or None.

    The link is workspace-relative and starts at the directory holding
    ``from_file``, the repo-relative path of the file that will carry it: the
    consuming repo lives at ``<from-organ-dir>/<from-repo>`` and the target at
    ``<to-owner>/<to-repo>`` (a declared owner doubles as its organ directory
    in this topology). When the declared owner is the GitHub owner the registry
    records, one account can own repos of every organ, so the directory is that
    of the target's registered organ. Only when the declared owner names a known
    workspace directory and the target repo resolves in the registry; otherwise None
    and the caller keeps the remote blob URL, so external or unresolvable
    targets stay remote and receipted (see test_contextmd_remote_links).
    """
    from organvm_engine.organ_config import dir_to_registry_key, registry_key_to_dir

    from_dir = registry_key_to_dir().get(from_organ_key)
    if not from_dir:
        return None
    if to_owner not in dir_to_registry_key():
        return None
    try:
        resolved = _context_repository(registry, to_repo, to_owner)
    except ValueError:
        return None
    if resolved is None:
        return None
    to_organ_key, to_entry = resolved
    to_dir = to_owner
    registered_owner = to_entry.get("org")
    # GitHub owner names ignore case, and the registry holds more than one spelling.
    if isinstance(registered_owner, str) and registered_owner.casefold() == to_owner.casefold():
        to_dir = registry_key_to_dir().get(to_organ_key, to_owner)
    target = PurePosixPath(to_dir) / to_repo / CONTEXT_DOCUMENT_PATH
    start = (PurePosixPath(from_dir) / from_repo / from_file).parent
    return os.path.relpath(str(target), start=str(start))


def resolve_agents_remote_references(
    seed: dict | None,
    registry: dict,
    *,
    default_owner: str,
) -> list[dict[str, str]]:
    """Resolve every AGENTS dependency link for rendering and broker receipts."""
    if not seed:
        return []
    references: list[dict[str, str]] = []
    for produced in seed.get("produces", []) or []:
        if not isinstance(produced, dict) or produced.get("target"):
            continue
        for consumer in produced.get("consumers", []) or []:
            if not isinstance(consumer, dict):
                continue
            reference = _produced_consumer_reference(
                consumer,
                registry,
                default_owner=default_owner,
            )
            if reference is not None:
                references.append(reference)
    for consumed in seed.get("consumes", []) or []:
        if not isinstance(consumed, dict):
            continue
        reference = _consumed_reference(consumed, registry)
        if reference is not None:
            references.append(reference)
    return references


def _context_repository(registry: dict, repo_name: str, owner: str) -> tuple[str, dict] | None:
    """Disambiguate repeated repository names using the supplied identity."""
    matches = [
        (key, entry)
        for key, organ in registry.get("organs", {}).items()
        for entry in organ.get("repositories", [])
        if entry.get("name") == repo_name
    ]
    if len(matches) < 2:
        return matches[0] if matches else None
    exact = [(key, entry) for key, entry in matches if entry.get("org") == owner]
    if len(exact) == 1:
        return exact[0]
    from organvm_engine.organ_config import registry_key_to_dir

    topology = registry_key_to_dir()
    aliases = [
        (key, entry) for key, entry in matches
        if owner in {
            key, topology.get(key),
            registry["organs"][key].get("directory"),
            registry["organs"][key].get("dir"),
        }
    ]
    if not exact and len(aliases) == 1:
        return aliases[0]
    raise ValueError(f"ambiguous context repository identity: {owner}/{repo_name}")


_COMMIT_PIN = re.compile(r"[0-9a-f]{40}")
_DELIVERY_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def _pin_suffix(consumed: dict) -> str:
    """`` at `<commit>` `` when a consumed edge's ``ref`` is a full commit id.

    A branch, tag or shortened id can move or be ambiguous, so it is not
    rendered as a pin; an edge without a commit ``ref`` keeps its plain line.
    """
    ref = consumed.get("ref")
    if isinstance(ref, str) and _COMMIT_PIN.fullmatch(ref):
        return f" at `{ref}`"
    return ""


def _declared_delivery(seed: dict | None) -> str:
    """The seed's ``metadata.delivery`` name (such as reference-only), or ""."""
    metadata = seed.get("metadata") if seed else None
    delivery = metadata.get("delivery") if isinstance(metadata, dict) else None
    if isinstance(delivery, str) and _DELIVERY_NAME.fullmatch(delivery):
        return delivery
    return ""


def _repo_edges_lines(seed: dict | None) -> list[str]:
    """The Produces/Consumes arrow lines for a repo section, from its seed.

    Shared by generate_repo_section and the repo-form identity pointer, so
    the pointer carries exactly the lines the context document renders.
    """
    edges: list[str] = []
    if seed:
        for p in seed.get("produces", []) or []:
            if isinstance(p, dict):
                target = p.get("target") or _format_consumers(p.get("consumers")) or "unspecified"
                artifact = p.get("artifact") or p.get("type") or "unspecified"
                edges.append(format_produces_edge(target, artifact, p.get("event", "")))
            else:
                edges.append(f"- **Produces** → `{p}`")
        for c in seed.get("consumes", []) or []:
            if isinstance(c, dict):
                source = c.get("source") or "unspecified"
                artifact = c.get("artifact") or c.get("type") or "unspecified"
                edges.append(
                    format_consumes_edge(source, artifact, c.get("event", "")) + _pin_suffix(c),
                )
            else:
                edges.append(f"- **Consumes** ← `{c}`")
    return edges


def generate_repo_section(
    repo_name: str,
    org: str,
    registry: dict,
    seed: dict | None = None,
    plan_index: "PlanIndex | None" = None,
    sop_entries: list | None = None,
    agent: str | Sequence[str] | None = None,
    repo_path: str | None = None,
    timestamp: str | None = None,
    include_live_context: bool = True,
) -> str:
    """Generate the auto-generated section for a repo-level CLAUDE.md / GEMINI.md."""

    resolved = _resolve_repo_context(
        repo_name, org, registry, include_live_context=include_live_context,
    )
    if resolved is None:
        return f"{AUTO_START}\n<!-- ERROR: Repo '{repo_name}' not found -->\n{AUTO_END}"
    organ_key, repo_data, organ_data = resolved

    # Format edges
    edges = _repo_edges_lines(seed)
    edges_block = "\n".join(edges) if edges else format_no_edges()

    # Format siblings
    all_repos = organ_data.get("repositories", [])
    siblings = [r.get("name") for r in all_repos if r.get("name") != repo_name]
    siblings_block = ", ".join(f"`{s}`" for s in siblings[:15])
    if len(siblings) > 15:
        siblings_block += f" ... and {len(siblings) - 15} more"

    # Governance notes
    gov = []
    if organ_key == "ORGAN-III":
        gov.append("- Strictly unidirectional flow: I→II→III. No dependencies on Theory (I).")
    elif organ_key == "ORGAN-II":
        gov.append("- Consumes Theory (I) concepts, produces artifacts for Commerce (III).")
    elif organ_key == "ORGAN-I":
        gov.append("- Foundational theory layer. No upstream dependencies.")

    governance_block = "\n".join(gov) if gov else "- *Standard ORGANVM governance applies*"

    delivery = _declared_delivery(seed)
    section = REPO_SECTION.format(
        organ_key=organ_key,
        organ_name=organ_data.get("name", organ_key),
        tier=repo_data.get("tier", "standard"),
        promotion_status=repo_data.get("promotion_status", "LOCAL"),
        org=org,
        repo_name=repo_name,
        delivery_field=f" | **Delivery:** `{delivery}`" if delivery else "",
        edges_block=edges_block,
        siblings_block=siblings_block,
        governance_block=governance_block,
        timestamp=timestamp or _timestamp(),
    )

    # Inject session review protocol before the AUTO:END marker
    end_marker = "<!-- ORGANVM:AUTO:END -->"
    if end_marker in section:
        # Build plan context if plan_index is provided
        system_library_section = (
            _build_system_library_context() if include_live_context else ""
        )
        plan_section = (
            _build_plan_context(repo_name, organ_key, plan_index)
            if include_live_context
            else ""
        )
        atoms_section = (
            _build_atoms_context(repo_name, organ_key) if include_live_context else ""
        )
        sop_section = _build_sop_directives(sop_entries)
        prompting_hint = _build_prompting_hint(agent) if include_live_context else ""
        ecosystem_section = (
            _build_ecosystem_context(repo_name, organ_key) if include_live_context else ""
        )
        network_section = (
            _build_network_context(repo_name, organ_key) if include_live_context else ""
        )
        ontologia_section = _build_ontologia_context(repo_name) if include_live_context else ""
        handoff_status_section = (
            _build_handoff_status_context(repo_path) if include_live_context else ""
        )
        injected = ""
        if handoff_status_section:
            injected += handoff_status_section
        injected += SESSION_REVIEW_SECTION
        if system_library_section:
            injected += "\n" + system_library_section
        if sop_section:
            injected += "\n" + sop_section
        if prompting_hint:
            injected += "\n" + prompting_hint
        if ecosystem_section:
            injected += "\n" + ecosystem_section
        if network_section:
            injected += "\n" + network_section
        if plan_section:
            injected += "\n" + plan_section
        if atoms_section:
            injected += "\n" + atoms_section
        if ontologia_section:
            injected += "\n" + ontologia_section
        variable_section = _build_variable_context() if include_live_context else ""
        if variable_section:
            injected += "\n" + variable_section
        ammoi_section = _build_ammoi_context() if include_live_context else ""
        if ammoi_section:
            injected += "\n" + ammoi_section
        trivium_section = _build_trivium_context(organ_key) if include_live_context else ""
        if trivium_section:
            injected += "\n" + trivium_section
        logos_section = (
            _build_logos_context(repo_name, repo_data) if include_live_context else ""
        )
        if logos_section:
            injected += "\n" + logos_section
        section = section.replace(
            end_marker,
            injected + "\n" + end_marker,
        )

    return section


def _agents_identity_lines(
    repo_name: str,
    org: str,
    registry: dict,
    seed: dict | None,
    organ_key: str,
    *,
    from_file: str,
) -> tuple[str, str, str]:
    """The subscription / produces / consumes blocks for an AGENTS.md section.

    Shared by generate_agents_section and the agents-form identity pointer,
    so the pointer carries the lines the context document renders. Only the
    depth of a relative link differs: ``from_file`` is the repo-relative path
    of the file the lines are written to.
    A consume whose target is a co-located workspace repo links relatively
    (the form downstream contracts pin); external or unresolvable targets
    keep the remote blob URL, as the receipt references do.
    """
    # Format subscriptions
    subs = []
    if seed:
        for s in seed.get("subscriptions", []) or []:
            if isinstance(s, dict):
                subs.append(f"- Event: `{s.get('event')}` → Action: {s.get('action')}")
            else:
                subs.append(f"- Event: `{s}`")
    subs_block = "\n".join(subs) if subs else "- *No active event subscriptions*"

    # Format produces/consumes for agents
    prod = []
    cons = []
    if seed:
        for p in seed.get("produces", []) or []:
            if isinstance(p, dict):
                art = p.get("artifact") or p.get("type") or "unknown"
                target = p.get("target")
                if not target and p.get("consumers"):
                    targets = []
                    for consumer in p.get("consumers") or []:
                        if isinstance(consumer, dict):
                            # Link to the consumer repo context if possible
                            reference = _produced_consumer_reference(
                                consumer,
                                registry,
                                default_owner=org,
                            )
                            if reference is not None:
                                repo_n = reference["repository"].split("/", 1)[1]
                                targets.append(f"[`{repo_n}`]({reference['url']})")
                            else:
                                targets.append(consumer.get("organ") or "unknown")
                        else:
                            targets.append(str(consumer))
                    target = ", ".join(targets)
                target = target or "unspecified"
                prod.append(f"- **Produce** `{art}` for {target}")
            else:
                prod.append(f"- **Produce** `{p}`")
        for c in seed.get("consumes", []) or []:
            if isinstance(c, dict):
                art = c.get("artifact") or c.get("type") or "unknown"
                declared_source = c.get("source")
                source = declared_source.strip() if isinstance(declared_source, str) else ""
                source = source or "unspecified"
                # If source is org/repo, try to link it
                reference = _consumed_reference(c, registry)
                if reference is not None:
                    owner, _, repo = reference["repository"].partition("/")
                    relative = _relative_context_link(
                        from_organ_key=organ_key,
                        from_repo=repo_name,
                        to_owner=owner,
                        to_repo=repo,
                        registry=registry,
                        from_file=from_file,
                    )
                    link = relative if relative is not None else reference["url"]
                    source_link = f"[`{reference['repository']}`]({link})"
                else:
                    source_link = f"`{source}`"
                cons.append(f"- **Consume** `{art}` from {source_link}{_pin_suffix(c)}")
            else:
                cons.append(f"- **Consume** `{c}`")

    produces_block = "\n".join(prod) if prod else "- *No production responsibilities*"
    consumes_block = "\n".join(cons) if cons else "- *No external dependencies*"
    return subs_block, produces_block, consumes_block


def generate_agents_section(
    repo_name: str,
    org: str,
    registry: dict,
    seed: dict | None = None,
    timestamp: str | None = None,
) -> str:
    """Generate the full agent context, as written to the context document."""

    result = _context_repository(registry, repo_name, org)
    if not result:
        return f"{AUTO_START}\n<!-- ERROR: Repo '{repo_name}' not found -->\n{AUTO_END}"

    organ_key, _ = result
    organ_data = registry.get("organs", {}).get(organ_key, {})

    subs_block, produces_block, consumes_block = _agents_identity_lines(
        repo_name, org, registry, seed, organ_key,
        from_file=CONTEXT_DOCUMENT_RELPATH,
    )

    # Simple governance for agents
    gov = ["- Adhere to unidirectional flow: I→II→III", "- Never commit secrets or credentials"]

    delivery = _declared_delivery(seed)
    return AGENTS_SECTION.format(
        organ_key=organ_key,
        organ_name=organ_data.get("name", organ_key),
        delivery_sentence=f" Delivery: `{delivery}`." if delivery else "",
        subscriptions_block=subs_block,
        produces_block=produces_block,
        consumes_block=consumes_block,
        governance_block="\n".join(gov),
        timestamp=timestamp or _timestamp(),
    )


def _build_organ_edges(
    organ_key: str,
    seeds: list[dict] | None = None,
    registry: dict | None = None,
) -> str:
    """Build inter-organ edge lines from the seed graph for one organ."""
    if not seeds:
        return "- *No seed data available*"

    try:
        from organvm_engine.contextmd.sync import _canonical_seed_identity, _registry_seed_aliases
        from organvm_engine.organ_config import registry_key_to_dir
        from organvm_engine.seed.graph import SeedGraph
        from organvm_engine.seed.reader import seed_identity

        aliases, organ_aliases = _registry_seed_aliases(registry or {})
        endpoint_organs: dict[str, set[str]] = {}
        for (owner, repo), candidates in aliases.items():
            endpoint_organs[f"{owner}/{repo}"] = {key for key, _ in candidates}

        topology_directories = registry_key_to_dir()
        d2k: dict[str, str] = {}
        for key, organ in (registry or {}).get("organs", {}).items():
            d2k[str(key)] = str(key)
            directory = organ.get("directory") or organ.get("dir")
            if isinstance(directory, str) and directory:
                d2k[directory] = str(key)
            topology_directory = topology_directories.get(str(key))
            if isinstance(topology_directory, str) and topology_directory:
                d2k[topology_directory] = str(key)
            for repo in organ.get("repositories", []):
                registered_org = repo.get("org")
                if isinstance(registered_org, str) and registered_org:
                    d2k[registered_org] = str(key)

        # Build a lightweight graph from the passed seeds
        graph = SeedGraph()
        for seed in seeds:
            identity = seed_identity(seed)
            canonical_organ, canonical_repo = _canonical_seed_identity(seed, aliases, organ_aliases)
            if not canonical_organ.startswith("unregistered:"):
                identity = f"{canonical_organ}/{canonical_repo}"
            graph.nodes.append(identity)
            for entry in seed.get("consumes", []) or []:
                source = entry.get("source", "") if isinstance(entry, dict) else str(entry)
                ctype = entry.get("type", "data") if isinstance(entry, dict) else "data"
                if source and isinstance(source, str):
                    graph.edges.append((source, identity, ctype))
            for entry in seed.get("produces", []) or []:
                if isinstance(entry, dict):
                    ptype = entry.get("type", "artifact")
                    # Handle "target" (singular string)
                    target = entry.get("target")
                    if isinstance(target, str) and target:
                        graph.edges.append((identity, target, ptype))
                    # Handle "targets" (list of strings)
                    for t in entry.get("targets", []) or []:
                        if isinstance(t, str):
                            graph.edges.append((identity, t, ptype))
                    # Handle "consumers" — string or dict with "organ" key
                    for consumer in entry.get("consumers", []) or []:
                        if isinstance(consumer, str) and consumer != "ALL":
                            graph.edges.append((identity, consumer, ptype))
                        elif isinstance(consumer, dict) and consumer.get("organ"):
                            graph.edges.append((identity, consumer["organ"], ptype))

        # Resolve org part of identity → registry key
        # Handles: "organvm-i-theoria/repo", "meta-organvm", "ORGAN-IV", "META-ORGANVM"
        def _organ_of(identity: str) -> str:
            candidates = endpoint_organs.get(identity.casefold())
            if candidates is not None:
                if len(candidates) != 1:
                    raise ValueError(f"ambiguous organ endpoint: {identity}")
                return next(iter(candidates))
            org_part = identity.split("/", maxsplit=1)[0] if "/" in identity else identity
            owner_organs = {
                key for (owner, _), matches in aliases.items()
                if owner == org_part.casefold() for key, _ in matches
            }
            if len(owner_organs) > 1:
                raise ValueError(f"ambiguous organ owner: {org_part}")
            # Direct dir→key lookup
            if org_part in d2k:
                return d2k[org_part]
            # Already a registry key (e.g., "ORGAN-IV", "META-ORGANVM")
            if org_part.startswith("ORGAN-") or org_part == "META-ORGANVM":
                return org_part
            return "UNKNOWN"

        # Filter to edges involving this organ where the other end is different
        lines: list[str] = []
        seen: set[str] = set()
        for src, tgt, etype in graph.edges:
            src_organ = _organ_of(src)
            tgt_organ = _organ_of(tgt)
            if src_organ == tgt_organ:
                continue
            if "UNKNOWN" in (src_organ, tgt_organ):
                continue
            if organ_key not in (src_organ, tgt_organ):
                continue
            key = f"{src_organ}→{tgt_organ}"
            if key in seen:
                continue
            seen.add(key)
            src_name = src.split("/")[-1] if "/" in src else src
            tgt_name = tgt.split("/")[-1] if "/" in tgt else tgt
            if src_organ == organ_key:
                lines.append(f"- {src_name} → {tgt_organ} ({etype})")
            else:
                lines.append(f"- {src_organ} → {tgt_name} ({etype})")

        if not lines:
            return "- *No inter-organ edges detected*"
        return "\n".join(sorted(lines))
    except Exception:
        return "- *Edges computed from system-wide seed graph*"


def generate_organ_section(
    organ_key: str,
    registry: dict,
    seeds: list[dict] | None = None,
    timestamp: str | None = None,
    include_live_context: bool = True,
) -> str:
    """Generate the auto-generated section for an organ-level CLAUDE.md."""

    organ_data = registry.get("organs", {}).get(organ_key, {})
    if not organ_data:
        return f"{AUTO_START}\n<!-- ERROR: Organ '{organ_key}' not found -->\n{AUTO_END}"

    repos = organ_data.get("repositories", [])

    # Format repo list
    repo_lines = []
    for r in repos[:20]:
        repo_lines.append(f"- `{r.get('name')}` ({r.get('tier')}, {r.get('promotion_status')})")
    repo_list_block = "\n".join(repo_lines)
    if len(repos) > 20:
        repo_list_block += f"\n- ... and {len(repos) - 20} more"

    # Aggregate promotion distribution
    dist = {}
    for r in repos:
        s = r.get("promotion_status", "LOCAL")
        dist[s] = dist.get(s, 0) + 1
    promotion_block = ", ".join(f"{k}: {v}" for k, v in sorted(dist.items()))

    # Compute inter-organ edges from seed graph
    organ_edges_block = _build_organ_edges(organ_key, seeds, registry)

    section = ORGAN_SECTION.format(
        organ_key=organ_key,
        organ_name=organ_data.get("name", organ_key),
        repo_count=len(repos),
        flagship_count=len([r for r in repos if r.get("tier") == "flagship"]),
        standard_count=len([r for r in repos if r.get("tier") == "standard"]),
        infra_count=len([r for r in repos if r.get("tier") == "infrastructure"]),
        organ_edges_block=organ_edges_block,
        repo_list_block=repo_list_block,
        promotion_block=promotion_block,
        timestamp=timestamp or _timestamp(),
    )
    end_marker = "<!-- ORGANVM:AUTO:END -->"
    system_library_section = _build_system_library_context() if include_live_context else ""
    if system_library_section and end_marker in section:
        section = section.replace(end_marker, system_library_section + "\n" + end_marker)
    return section


def generate_workspace_section(
    registry: dict,
    seeds: list[dict] | None = None,
    timestamp: str | None = None,
    include_live_context: bool = True,
) -> str:
    """Generate the auto-generated section for the workspace-level CLAUDE.md."""

    organs = registry.get("organs", {})
    total_repos = 0
    rows = []

    for key, data in organs.items():
        repos = data.get("repositories", [])
        total_repos += len(repos)
        flagship = len([r for r in repos if r.get("tier") == "flagship"])
        # Status distribution
        s_dist = {}
        for r in repos:
            s = r.get("promotion_status", "LOCAL")
            s_dist[s] = s_dist.get(s, 0) + 1
        status_str = f"{s_dist.get('GRADUATED', 0)}G, {s_dist.get('PUBLIC_PROCESS', 0)}P"

        rows.append(f"| {key} | {len(repos)} | {flagship} | {status_str} |")

    omega_met, omega_total = _read_omega_counts() if include_live_context else (0, 17)

    section = WORKSPACE_SECTION.format(
        total_repos=total_repos,
        organ_count=len(organs),
        organ_table_rows="\n".join(rows),
        seed_coverage=f"{len(seeds) if seeds else 0}/{total_repos}",
        ci_count="TBD",
        omega_met=omega_met,
        omega_total=omega_total,
        timestamp=timestamp or _timestamp(),
    )
    end_marker = "<!-- ORGANVM:AUTO:END -->"
    system_library_section = _build_system_library_context() if include_live_context else ""
    if system_library_section and end_marker in section:
        section = section.replace(end_marker, system_library_section + "\n" + end_marker)
    return section


def _build_sop_directives(sop_entries: list | None) -> str:
    """Build the Active Directives section from resolved SOP entries."""
    if not sop_entries:
        return ""

    # Defense in depth: callers may pass raw discovery output, which can
    # carry an unknown-scope shadow copy of a governed SOP. Drop the shadow
    # here too, so a future duplicate can never double-render in CLAUDE.md
    # even if discovery regresses. (discover_sops already applies the same
    # rule; the call is idempotent.)
    from organvm_engine.sop.discover import dedupe_sop_entries

    sop_entries = dedupe_sop_entries(list(sop_entries))

    rows = []
    all_complements: list[str] = []
    for e in sop_entries:
        desc = e.title or e.sop_name or e.filename
        rows.append(f"| {e.scope} | {e.phase} | {e.sop_name or e.filename} | {desc} |")
        all_complements.extend(e.complements or [])

    if not rows:
        return ""

    table = (
        "| Scope | Phase | Name | Description |\n"
        "|-------|-------|------|-------------|\n" + "\n".join(rows)
    )

    skills_line = ""
    if all_complements:
        unique = sorted(set(all_complements))
        skills_line = f"Linked skills: {', '.join(unique)}"

    return SOP_DIRECTIVES_SECTION.format(
        directives_table=table,
        linked_skills_line=skills_line,
    )


def _build_handoff_status_context(repo_path: str | None) -> str:
    """Build a repo-local handoff status section when an active handoff exists."""
    if not repo_path:
        return ""

    try:
        from organvm_engine.handoff import format_age, inspect_repo_handoff

        info = inspect_repo_handoff(repo_path)
    except Exception:
        return ""
    if info is None:
        return ""

    created = info.created_at.isoformat().replace("+00:00", "Z") if info.created_at else "missing"
    expires = info.expires_at.isoformat().replace("+00:00", "Z") if info.expires_at else "missing"
    lines = [
        (
            f"- `.conductor/active-handoff.md`: **{info.status.upper()}** "
            f"(age {format_age(info.age)}; created_at {created}; expires_at {expires})"
        ),
    ]
    if not info.metadata_complete:
        lines.append("- Metadata incomplete: add `created_at` and `expires_at` to the handoff.")
    if info.status in {"stale", "expired"}:
        lines.append("- Warning: verify constraints before relying on this handoff.")
    if info.reasons:
        lines.append(f"- Reason: {'; '.join(info.reasons)}")

    return HANDOFF_STATUS_SECTION.format(handoff_status="\n".join(lines))


def _build_plan_context(
    repo_name: str,
    organ_key: str,
    plan_index: "PlanIndex | None",
) -> str:
    """Build the plan context section for a repo's CLAUDE.md.

    Shows up to 5 active plans in this repo + up to 5 related plans from
    other repos/agents that share the same organ.
    """
    if plan_index is None:
        return ""

    entries = plan_index.entries if hasattr(plan_index, "entries") else []
    if not entries:
        return ""

    # Plans in this repo
    repo_plans = [e for e in entries if e.repo == repo_name and e.status == "active"]
    # Related plans: same organ, different repo or different agent
    related = [
        e for e in entries if e.organ == organ_key and e.repo != repo_name and e.status == "active"
    ]

    if not repo_plans and not related:
        return ""

    # Format repo plans (max 5)
    plan_lines = []
    for e in repo_plans[:5]:
        pct = f"{e.completed_count}/{e.task_count}" if e.task_count else "0/0"
        plan_lines.append(f"- `{e.slug}` ({e.agent}, {e.date}) — {pct} tasks complete")
    if len(repo_plans) > 5:
        plan_lines.append(f"- ... and {len(repo_plans) - 5} more")
    plan_list = "\n".join(plan_lines) if plan_lines else "- *No active plans in this repo*"

    # Format related plans (max 5)
    related_lines = []
    for e in related[:5]:
        related_lines.append(
            f"- `{e.repo}/{e.slug}` ({e.agent}) — {e.title[:50]}",
        )
    if len(related) > 5:
        related_lines.append(f"- ... and {len(related) - 5} more")
    no_related = "- *No related plans in this organ*"
    related_plans = "\n".join(related_lines) if related_lines else no_related

    return PLAN_CONTEXT_SECTION.format(
        plan_list=plan_list,
        related_plans=related_plans,
    )


@lru_cache(maxsize=1)
def _system_library_stats() -> tuple[str, str, str, str]:
    """Return cached counts and path for the system library."""
    import re

    from organvm_engine.paths import corpus_dir, workspace_root

    plan_count = "unknown"
    chain_count = "unknown"
    sop_count = "unknown"
    library_path = "meta-organvm/praxis-perpetua/library/"

    try:
        ws = workspace_root()
        library_root = corpus_dir().parent / "praxis-perpetua" / "library"
    except Exception:
        return plan_count, chain_count, sop_count, library_path

    try:
        library_path = f"{library_root.relative_to(ws).as_posix()}/"
    except ValueError:
        # Context files are published across machines. An external local
        # library is not a portable discovery target or a valid source for
        # machine-independent counts.
        return plan_count, chain_count, sop_count, "unavailable outside current workspace"

    if not library_root.exists():
        return plan_count, chain_count, sop_count, library_path

    chains_dir = library_root / "chains"
    if chains_dir.is_dir():
        chain_count = str(len(list(chains_dir.glob("*.yaml"))))

    plans_index = library_root / "plans" / "INDEX.md"
    if plans_index.is_file():
        text = plans_index.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"\*\*Plan files discovered:\*\*\s*(\d+)", text)
        if match:
            plan_count = match.group(1)

    if plan_count == "unknown":
        try:
            from organvm_engine.session.plans import discover_plans

            plan_count = str(len(discover_plans(workspace=ws)))
        except Exception:
            pass

    try:
        from organvm_engine.sop.discover import discover_sops

        sop_count = str(len(discover_sops(workspace=ws)))
    except Exception:
        pass

    return plan_count, chain_count, sop_count, library_path


def _build_system_library_context() -> str:
    """Build the system library discovery section for repo context files."""
    plans_count, chains_count, sops_count, library_path = _system_library_stats()
    return SYSTEM_LIBRARY_SECTION.format(
        plans_count=plans_count,
        chains_count=chains_count,
        sops_count=sops_count,
        library_path=library_path,
    )


def _build_atoms_context(repo_name: str, organ_key: str) -> str:
    """Build the atoms task queue section for a repo's CLAUDE.md.

    Reads pre-computed rollup JSON (not raw JSONL) so context sync stays fast.
    """
    from organvm_engine.atoms.rollup import load_repo_task_queue, load_rollup
    from organvm_engine.organ_config import registry_key_to_dir
    from organvm_engine.paths import workspace_root

    rk_to_dir = registry_key_to_dir()
    organ_dir_name = rk_to_dir.get(organ_key)
    if not organ_dir_name:
        return ""

    organ_dir = workspace_root() / organ_dir_name
    rollup = load_rollup(organ_dir)
    if rollup is None:
        return ATOMS_NOT_RUN_HINT

    queue = load_repo_task_queue(rollup, repo_name)
    if queue is None or queue["pending_count"] == 0:
        return ""

    # Format task list (max 8)
    task_lines = []
    for t in queue["tasks"][:8]:
        tags = ", ".join(t.get("tags", [])[:3])
        tag_str = f" [{tags}]" if tags else ""
        task_lines.append(f"- `{t.get('id', '?')}` {t.get('title', 'untitled')}{tag_str}")
    if queue["pending_count"] > 8:
        task_lines.append(f"- ... and {queue['pending_count'] - 8} more")
    task_list = "\n".join(task_lines)

    # Cross-organ link count
    cross_links = rollup.get("cross_organ_links", [])

    # Top tags from all pending tasks across all repos
    from collections import Counter

    tag_counter: Counter[str] = Counter()
    for repo_tasks in rollup.get("pending_by_repo", {}).values():
        for t in repo_tasks:
            tag_counter.update(t.get("tags", []))
    top_tags = ", ".join(f"`{t}`" for t, _ in tag_counter.most_common(5)) or "none"

    # Last run timestamp from manifest (if available)
    import json

    manifest_path = organ_dir / ".atoms" / "pipeline-manifest.json"
    last_run = "unknown"
    if manifest_path.exists():
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
            last_run = m.get("generated", "unknown")[:19]
        except (json.JSONDecodeError, OSError):
            pass

    return ATOMS_REPO_QUEUE_SECTION.format(
        pending_count=queue["pending_count"],
        last_run=last_run,
        task_list=task_list,
        cross_link_count=len(cross_links),
        top_tags=top_tags,
    )


def _build_ecosystem_context(repo_name: str, organ_key: str) -> str:
    """Build ecosystem status snippet for a repo if ecosystem.yaml exists."""
    from organvm_engine.organ_config import registry_key_to_dir
    from organvm_engine.paths import workspace_root

    rk_to_dir = registry_key_to_dir()
    organ_dir_name = rk_to_dir.get(organ_key)
    if not organ_dir_name:
        return ""

    eco_path = workspace_root() / organ_dir_name / repo_name / "ecosystem.yaml"
    if not eco_path.is_file():
        return ""

    try:
        from organvm_engine.ecosystem.reader import get_pillars, read_ecosystem

        data = read_ecosystem(eco_path)
        pillars = get_pillars(data)
    except Exception:
        return ""

    if not pillars:
        return ""

    lines = []
    for pillar_name, arms in pillars.items():
        total = len(arms)
        live = sum(1 for a in arms if a.get("status") in ("live", "active"))
        planned = sum(1 for a in arms if a.get("status") == "planned")
        lines.append(f"- **{pillar_name}**: {live}/{total} live, {planned} planned")

    if not lines:
        return ""

    # Derive organ short key for CLI hint
    organ_short = organ_key.replace("ORGAN-", "").replace("META-ORGANVM", "META")

    return ECOSYSTEM_STATUS_SECTION.format(
        pillar_summary="\n".join(lines),
        repo_name=repo_name,
        organ_short=organ_short,
    )


def _build_network_context(repo_name: str, organ_key: str) -> str:
    """Build network mirror snippet for a repo if network-map.yaml exists."""
    from organvm_engine.organ_config import registry_key_to_dir
    from organvm_engine.paths import workspace_root

    rk_to_dir = registry_key_to_dir()
    organ_dir_name = rk_to_dir.get(organ_key)
    if not organ_dir_name:
        return ""

    nmap_path = workspace_root() / organ_dir_name / repo_name / "network-map.yaml"
    if not nmap_path.is_file():
        return ""

    try:
        from organvm_engine.network.mapper import read_network_map
        from organvm_engine.network.metrics import convergence_points

        nmap = read_network_map(nmap_path)
    except Exception:
        return ""

    if nmap.mirror_count == 0:
        return ""

    lines = []
    for lens in ("technical", "parallel", "kinship"):
        entries = nmap.mirrors_by_lens(lens)
        if entries:
            projects = ", ".join(e.project for e in entries[:5])
            suffix = f" +{len(entries) - 5} more" if len(entries) > 5 else ""
            lines.append(f"- **{lens}** ({len(entries)}): {projects}{suffix}")

    if not lines:
        return ""

    # Count convergences across all maps for context
    try:
        from organvm_engine.network.mapper import discover_network_maps

        all_maps = [m for _, m in discover_network_maps(workspace_root())]
        conv_count = len(convergence_points(all_maps))
    except Exception:
        conv_count = 0

    return NETWORK_STATUS_SECTION.format(
        mirror_summary="\n".join(lines),
        convergence_count=conv_count,
        repo_name=repo_name,
    )


def _build_ontologia_context(repo_name: str) -> str:
    """Resolve repo's ontologia UID and return a short status snippet."""
    try:
        from ontologia.registry.store import open_store
    except ImportError:
        return ""

    try:
        store = open_store()
        resolver = store.resolver()
        result = resolver.resolve(repo_name)
        if not result:
            return ""
        return ONTOLOGIA_STATUS_SECTION.format(
            entity_uid=result.identity.uid,
            matched_by=result.matched_by,
            repo_name=repo_name,
        )
    except Exception:
        return ""


def _build_variable_context() -> str:
    """Render live system variables from ontologia's VariableStore into a markdown table.

    Completely fault-tolerant — returns empty string on any failure,
    including ontologia not being installed or having no variables.
    """
    try:
        from ontologia.registry.store import open_store
        from ontologia.variables.variable import Scope
    except ImportError:
        return ""

    try:
        store = open_store()
        vs = store.variable_store
        variables = vs.list_at_scope(Scope.GLOBAL)

        if not variables:
            return ""

        rows = []
        for var in sorted(variables, key=lambda v: v.key):
            updated = var.updated_at[:10] if var.updated_at else "unknown"
            value_str = str(var.value) if var.value is not None else ""
            rows.append(f"| `{var.key}` | {value_str} | {var.scope.value} | {updated} |")

        metric_count = len(store.list_metrics())
        observation_count = store.observation_store.count

        return VARIABLE_STATUS_SECTION.format(
            variable_rows="\n".join(rows),
            metric_count=metric_count,
            observation_count=observation_count,
        )
    except Exception:
        return ""


# Module-level AMMOI cache for context sync (computed once per sync_all)
_ammoi_cache: dict = {"ammoi": None}


def precompute_ammoi() -> None:
    """Pre-compute AMMOI for context injection. Called once per sync_all."""
    try:
        from organvm_engine.pulse.ammoi import compute_ammoi

        _ammoi_cache["ammoi"] = compute_ammoi(include_events=True)
    except Exception:
        _ammoi_cache["ammoi"] = None


def _build_ammoi_context() -> str:
    """Build the AMMOI density line for context injection."""
    ammoi = _ammoi_cache.get("ammoi")
    if ammoi is None:
        return ""

    organ_parts = []
    for oid in sorted(ammoi.organs.keys()):
        od = ammoi.organs[oid]
        organ_parts.append(f"{oid}:{od.density:.0%}")
    organ_line = ", ".join(organ_parts[:4])
    if len(organ_parts) > 4:
        organ_line += f" +{len(organ_parts) - 4} more"

    d24h = ammoi.density_delta_24h
    d7d = ammoi.density_delta_7d
    d24h_str = f"{'+' if d24h > 0 else ''}{d24h:.1%}" if d24h is not None else "vacuum"
    d7d_str = f"{'+' if d7d > 0 else ''}{d7d:.1%}" if d7d is not None else "vacuum"
    ts = ammoi.timestamp[:19] if len(ammoi.timestamp) >= 19 else ammoi.timestamp

    # Advisory count (best-effort)
    adv_count = 0
    try:
        from organvm_engine.pulse.advisories import read_advisories

        adv_count = len(read_advisories(limit=100, unacked_only=True))
    except Exception:
        pass

    # Scale line: organs / repos / components
    if ammoi.total_components:
        scale_line = (
            f"8 organs / {ammoi.total_entities} repos / {ammoi.total_components} components"
        )
    else:
        scale_line = f"8 organs / {ammoi.total_entities} repos"
    if ammoi.hierarchy_depth > 2:
        scale_line += f" (depth {ammoi.hierarchy_depth})"

    return AMMOI_SECTION.format(
        density_pct=f"{ammoi.system_density:.0%}",
        edges=ammoi.active_edges,
        tensions=ammoi.tension_count,
        clusters=ammoi.cluster_count,
        advisories=adv_count,
        events_24h=ammoi.event_frequency_24h,
        inference_score=f"{ammoi.inference_score:.0%}",
        scale_line=scale_line,
        organ_density_line=organ_line,
        last_pulse=ts,
        delta_24h=d24h_str,
        delta_7d=d7d_str,
    )


def _build_prompting_hint(agent: str | Sequence[str] | None) -> str:
    """Build the prompting standards hint line(s) for one agent or several."""
    if not agent:
        return ""
    agents = [agent] if isinstance(agent, str) else list(agent)
    try:
        from organvm_engine.prompting.loader import format_guidelines_hint, load_guidelines
    except ImportError:
        return ""
    hints: list[str] = []
    for name in agents:
        guidelines = load_guidelines(name)
        if guidelines:
            hint = format_guidelines_hint(guidelines)
            if hint not in hints:
                hints.append(hint)
    if not hints:
        return ""
    return "\n" + "\n".join(hints) + "\n"


def _format_consumers(consumers: list | None) -> str:
    """Format a list of consumer entries into a comma-separated string."""
    if not consumers:
        return ""
    parts = []
    for c in consumers:
        if isinstance(c, dict):
            parts.append(c.get("repo") or c.get("organ") or str(c))
        else:
            parts.append(str(c))
    return ", ".join(parts)


def _read_omega_counts() -> tuple[int, int]:
    """Read omega criteria met/total from the evidence map.

    Parses the summary table in omega-evidence-map.md looking for
    '| MET | N |', '| IN PROGRESS | N |', '| NOT STARTED | N |' rows.
    Falls back to (0, 17) if the file is unreadable.
    """
    import re

    from organvm_engine.paths import corpus_dir

    evidence_path = corpus_dir() / "docs" / "evaluation" / "omega-evidence-map.md"
    try:
        text = evidence_path.read_text()
    except (FileNotFoundError, OSError):
        return 0, 17

    counts = {}
    for line in text.splitlines():
        m = re.match(r"\|\s*(MET|IN PROGRESS|NOT STARTED)\s*\|\s*(\d+)\s*\|", line)
        if m:
            counts[m.group(1)] = int(m.group(2))

    met = counts.get("MET", 0)
    total = met + counts.get("IN PROGRESS", 0) + counts.get("NOT STARTED", 0)
    return met, total if total > 0 else 17


def _build_trivium_context(registry_organ_key: str) -> str:
    """Build trivium dialect identity section for a repo's context file.

    Args:
        registry_organ_key: Registry-format key like "ORGAN-I" or "META-ORGANVM".
    """
    try:
        from organvm_engine.organ_config import get_organ_map
        from organvm_engine.trivium.dialects import (
            dialect_for_organ,
            dialect_profile,
            organ_for_dialect,
        )
        from organvm_engine.trivium.taxonomy import pairs_for_organ
    except ImportError:
        return ""

    try:
        # Convert registry key ("ORGAN-I") to CLI key ("I")
        reg_to_cli = {
            v.get("registry_key", ""): k
            for k, v in get_organ_map().items()
            if v.get("registry_key")
        }
        organ_key = reg_to_cli.get(registry_organ_key)
        if not organ_key:
            return ""
        dialect = dialect_for_organ(organ_key)
        profile = dialect_profile(dialect)
        pairs = pairs_for_organ(dialect)

        tier_order = {"formal": 0, "structural": 1, "analogical": 2, "emergent": 3}
        ranked = sorted(pairs, key=lambda p: tier_order.get(p.tier.value, 9))
        top_3 = ranked[:3]

        strongest = ", ".join(
            f"{organ_for_dialect(p.target if p.source == dialect else p.source)} ({p.tier.value})"
            for p in top_3
        )

        return TRIVIUM_SECTION.format(
            dialect_name=dialect.name,
            classical_parallel=profile.classical_parallel,
            translation_role=profile.translation_role,
            strongest_pairs=strongest,
            organ_key=organ_key,
        )
    except Exception:
        return ""


def _build_logos_context(repo_name: str, repo_data: dict) -> str:
    """Build the Logos Documentation Layer section.

    Args:
        repo_name: Repository name.
        repo_data: Registry entry for the repo.
    """
    from pathlib import Path

    # Standard workspace resolution
    workspace = Path.home() / "Workspace"

    from organvm_engine.organ_config import get_organ_map

    organ_map = get_organ_map()

    # Try to find the repo on disk
    repo_path = None
    for organ_info in organ_map.values():
        candidate = workspace / organ_info["dir"] / repo_name
        if candidate.exists():
            repo_path = candidate
            break

    if not repo_path:
        # Fallback to current directory if not found in workspace
        repo_path = Path.cwd()

    logos_dir = repo_path / "docs" / "logos"
    logos_status = "ACTIVE" if logos_dir.exists() else "MISSING"

    # Simple symmetry check — scan all top-level directories for code files
    code_extensions = ["*.py", "*.ts", "*.js", "*.go", "*.rs"]
    has_nature = False

    # Check common code directories and the repo root
    code_dirs = [
        repo_path / d
        for d in [
            "src",
            "lib",
            "app",
            "pkg",
            "titan",
            "tools",
            "runtime",
            "hive",
            "gateway",
            "dashboard",
            "adapters",
            "agents",
            "cli",
        ]
    ]
    code_dirs.append(repo_path)  # Also check repo root

    for code_dir in code_dirs:
        if code_dir.exists() and code_dir.is_dir():
            for ext in code_extensions:
                # Only check one level deep in each directory to avoid deep recursion
                if any(code_dir.glob(f"{ext}")):
                    has_nature = True
                    break
                # Also check one subdirectory level
                if any(code_dir.glob(f"*/{ext}")):
                    has_nature = True
                    break
            if has_nature:
                break

    # Counterpart exists if there are markdown files in docs/logos/
    has_counterpart = logos_dir.exists() and any(logos_dir.glob("*.md"))

    if has_nature and not has_counterpart:
        symmetry_score = "0.5 (GHOST)"
        logos_compliance_note = "Implementation exists without record."
    elif not has_nature and has_counterpart:
        symmetry_score = "0.5 (DREAM)"
        logos_compliance_note = "Record exists without implementation."
    elif has_nature and has_counterpart:
        symmetry_score = "1.0 (SYMMETRIC)"
        logos_compliance_note = "Nature and Counterpart are in balance."
    else:
        # Default for infrastructure/meta which might not have src/
        symmetry_score = "1.0 (SYMMETRIC)" if has_counterpart else "0.0 (VACUUM)"
        logos_compliance_note = (
            "Nature and Counterpart are in balance."
            if has_counterpart
            else "Formation is currently void."
        )

    # Essay link (if flagship or explicitly mapped)
    essay_link = ""
    if repo_data.get("tier") == "flagship":
        essay_link = "- **[Public Essay](https://organvm-v-logos.github.io/public-process/)** — System-wide narrative entry."

    return LOGOS_SECTION.format(
        logos_status=logos_status,
        symmetry_score=symmetry_score,
        logos_essay_link=essay_link,
        logos_compliance_note=logos_compliance_note,
    )


def _timestamp() -> str:
    """Return ISO 8601 timestamp for sync tracking."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── Pointer and shared context document ───────────────────────────


def generate_context_pointer(timestamp: str | None = None) -> str:
    """Generate the short pointer that instruction files carry between the markers.

    The same text goes into CLAUDE.md, GEMINI.md and AGENTS.md at every level
    (workspace, organ, repo); the path is relative to the file's own directory.
    """
    return POINTER_SECTION.format(
        context_path=CONTEXT_DOCUMENT_RELPATH,
        timestamp=timestamp or _timestamp(),
    )


def _seed_declares_identity(seed: dict | None) -> bool:
    """Whether a seed declares canonical identity lines worth preserving."""
    if not seed:
        return False
    for key in ("produces", "consumes", "subscriptions"):
        entries = seed.get(key)
        if isinstance(entries, list) and entries:
            return True
    return False


def _resolve_repo_context(
    repo_name: str,
    org: str,
    registry: dict,
    *,
    include_live_context: bool = True,
) -> tuple[str, dict, dict] | None:
    """Return (organ_key, repo_data, organ_data) or None when unregistered.

    Mirrors generate_repo_section's resolution: a live entity match wins
    only when it agrees with the registry entry's organ.
    """
    result = _context_repository(registry, repo_name, org)
    resolved = resolve_entity(repo_name, registry=registry) if include_live_context else None
    if resolved and resolved.get("registry_entry") and (
        result is None or resolved.get("organ_key") == result[0]
    ):
        organ_key, repo_data = resolved["organ_key"], resolved["registry_entry"]
    else:
        if not result:
            return None
        organ_key, repo_data = result
    return organ_key, repo_data, registry.get("organs", {}).get(organ_key, {})


def generate_repo_identity_block(
    repo_name: str,
    org: str,
    registry: dict,
    seed: dict | None = None,
    *,
    include_live_context: bool = True,
) -> str | None:
    """The canonical identity lines for CLAUDE.md / GEMINI.md, or None.

    The same Organ / Org / Edges lines generate_repo_section renders, so a
    contract pinned on the instruction file keeps passing after migration.
    None when the seed declares no identity content or the repo is unregistered.
    """
    if not _seed_declares_identity(seed):
        return None
    resolved = _resolve_repo_context(
        repo_name, org, registry, include_live_context=include_live_context,
    )
    if resolved is None:
        return None
    organ_key, repo_data, organ_data = resolved
    delivery = _declared_delivery(seed)
    lines = [
        f"**Organ:** {organ_key} ({organ_data.get('name', organ_key)})"
        f" | **Tier:** {repo_data.get('tier', 'standard')}"
        f" | **Status:** {repo_data.get('promotion_status', 'LOCAL')}",
        f"**Org:** `{org}` | **Repo:** `{repo_name}`"
        + (f" | **Delivery:** `{delivery}`" if delivery else ""),
        "",
        "### Edges",
    ]
    lines.extend(_repo_edges_lines(seed))
    return "\n".join(lines)


def generate_agents_identity_block(
    repo_name: str,
    org: str,
    registry: dict,
    seed: dict | None = None,
) -> str | None:
    """The canonical identity lines for AGENTS.md, or None.

    The same swarm / subscription / Produce / Consume lines
    generate_agents_section renders, so a contract pinned on the
    instruction file keeps passing after migration. None when the seed
    declares no identity content or the repo is unregistered.
    """
    if not _seed_declares_identity(seed):
        return None
    result = _context_repository(registry, repo_name, org)
    if not result:
        return None
    organ_key, _ = result
    organ_data = registry.get("organs", {}).get(organ_key, {})
    subs_block, produces_block, consumes_block = _agents_identity_lines(
        repo_name, org, registry, seed, organ_key,
        from_file="AGENTS.md",
    )
    delivery = _declared_delivery(seed)
    return "\n".join(
        [
            f"This repo participates in the **{organ_key} ({organ_data.get('name', organ_key)})** swarm."
            + (f" Delivery: `{delivery}`." if delivery else ""),
            "",
            "### Active Subscriptions",
            subs_block,
            "",
            "### Production Responsibilities",
            produces_block,
            "",
            "### External Dependencies",
            consumes_block,
        ],
    )


def generate_identity_pointer(
    filename: str,
    repo_name: str,
    org: str,
    registry: dict,
    seed: dict | None = None,
    *,
    timestamp: str | None = None,
    include_live_context: bool = True,
) -> str:
    """Pointer for a repo instruction file, carrying its canonical identity.

    A repo whose seed declares subscriptions, produces or consumes keeps
    those lines in the file (downstream contracts pin them there); the
    shared context document still carries the full text. A repo with no
    declared identity keeps the plain short pointer.
    """
    if filename == "AGENTS.md":
        identity = generate_agents_identity_block(repo_name, org, registry, seed)
    else:
        identity = generate_repo_identity_block(
            repo_name, org, registry, seed, include_live_context=include_live_context,
        )
    if identity is None:
        return generate_context_pointer(timestamp)
    return IDENTITY_POINTER_SECTION.format(
        identity_block=identity,
        context_path=CONTEXT_DOCUMENT_RELPATH,
        timestamp=timestamp or _timestamp(),
    )


def strip_auto_markers(section: str) -> str:
    """Remove the AUTO sentinel lines so a section can live in a whole-file document."""
    kept = [line for line in section.splitlines() if line.strip() not in (AUTO_START, AUTO_END)]
    return "\n".join(kept).strip("\n")


def compose_context_document(title: str, sections: Sequence[str]) -> str:
    """Join generated sections into one generator-owned markdown document."""
    parts = [CONTEXT_DOCUMENT_HEADER, f"# {title}"]
    parts.extend(strip_auto_markers(section) for section in sections)
    return "\n\n".join(part for part in parts if part)
