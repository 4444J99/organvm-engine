"""The generator writes docs/organvm-context.md and leaves only a pointer in instruction files."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

import pytest

from organvm_engine.contextmd import AUTO_END, AUTO_START
from organvm_engine.contextmd.generator import (
    compose_context_document,
    generate_agents_section,
    generate_context_pointer,
    generate_identity_pointer,
    generate_repo_section,
)
from organvm_engine.contextmd.migrate import migrate_legacy
from organvm_engine.contextmd.reader import is_pointer_block, read_generated_context
from organvm_engine.contextmd.sync import _inject_section_result, sync_all, sync_repo
from organvm_engine.registry.loader import load_registry

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
DOCUMENT = Path("docs") / "organvm-context.md"
T1 = "2026-11-16T10:00:00Z"
T2 = "2026-11-16T10:05:00Z"

EXPECTED_POINTER = (
    f"{AUTO_START}\n"
    "If `.conductor/active-handoff.md` exists, read it before any work.\n"
    "Generated system context is in `docs/organvm-context.md`. Read it when you need it.\n"
    "If it has a Session Review Protocol, follow that before ending a session that changed files.\n"
    "It is refreshed by `organvm context sync --write`. "
    f"*Last synced: {T1}*\n"
    f"{AUTO_END}"
)

# Wordings the generator wrote before; repos carry them until their next sync.
_EARLIER_BODY = (
    "Generated system context (organ, edges, directives, task queue, density) is in "
    "`docs/organvm-context.md`.\n"
    "Read it when you need it; it is refreshed by `organvm context sync --write`. "
    f"*Last synced: {T1}*\n"
)
_HANDOFF_LINE = "If `.conductor/active-handoff.md` exists, read it before any work.\n"
EARLIER_POINTERS = {
    "first": f"{AUTO_START}\n{_EARLIER_BODY}{AUTO_END}",
    "with-handoff": f"{AUTO_START}\n{_HANDOFF_LINE}{_EARLIER_BODY}{AUTO_END}",
    "with-identity": (
        f"{AUTO_START}\n### Edges\n- **Produces** → `ORGAN-V`: essay-templates\n\n"
        f"{_EARLIER_BODY}{AUTO_END}"
    ),
}


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(
        "organvm_engine.contextmd.receipt.generator_git_identity",
        lambda *args, **kwargs: {"commit": "a" * 40, "tree": "b" * 40},
    )
    monkeypatch.setattr("organvm_engine.contextmd.sync.precompute_ammoi", lambda: None)
    monkeypatch.setattr(
        "organvm_engine.pulse.emitter.emit_engine_event", lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "organvm_engine.ledger.emit.testament_emit", lambda *args, **kwargs: None,
    )


@pytest.fixture
def registry():
    return load_registry(FIXTURES / "registry-minimal.json")


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    (root / "organvm-i-theoria" / "recursive-engine").mkdir(parents=True)
    return root


def repo_of(workspace: Path) -> Path:
    return workspace / "organvm-i-theoria" / "recursive-engine"


def run_sync(workspace: Path, **kwargs):
    return sync_all(
        workspace=workspace,
        registry_path=str(FIXTURES / "registry-minimal.json"),
        additional_workspace_roots=[],
        organs=["ORGAN-I"],
        **kwargs,
    )


LEVEL_FILES = ("CLAUDE.md", "GEMINI.md", "AGENTS.md")


def seed_markers(*levels: Path) -> None:
    """Give every level the three instruction files, each with an (old) AUTO block."""
    for level in levels:
        for name in LEVEL_FILES:
            (level / name).write_text(f"# Manual {name}\n\n{AUTO_START}\nold\n{AUTO_END}\n")


def all_levels(workspace: Path) -> tuple[Path, Path, Path]:
    return workspace, workspace / "organvm-i-theoria", repo_of(workspace)


def block_words(path: Path) -> int:
    text = path.read_text()
    block = text[text.index(AUTO_START) : text.index(AUTO_END) + len(AUTO_END)]
    return len(block.replace(AUTO_START, "").replace(AUTO_END, "").split())


# ── pointer text ──────────────────────────────────────────────────────


def test_pointer_text_is_exactly_the_decided_pointer():
    assert generate_context_pointer(T1) == EXPECTED_POINTER


def test_pointer_is_a_short_block_with_the_sync_stamp_inside_it():
    pointer = generate_context_pointer(T1)
    assert len(pointer.replace(AUTO_START, "").replace(AUTO_END, "").split()) <= 60
    inside = pointer.split(AUTO_START, 1)[1].split(AUTO_END, 1)[0]
    assert f"Last synced: {T1}" in inside
    assert is_pointer_block(inside)


def test_pointer_names_no_section_the_document_may_lack():
    # the same text points at workspace and organ documents, and these sections are optional
    pointer = generate_context_pointer(T1).lower()
    for section in ("edges", "directives", "task queue", "density"):
        assert section not in pointer


def test_the_review_the_pointer_asks_for_names_the_session_being_ended(workspace):
    # several agents share a machine: the latest session is often someone else's
    repo = repo_of(workspace)
    (repo / "CLAUDE.md").write_text(f"# Manual\n\n{AUTO_START}\nold\n{AUTO_END}\n")
    run_sync(workspace)
    document = (repo / DOCUMENT).read_text()
    assert "## Session Review Protocol" in document
    assert "`organvm session review <id>` with this session's own ID" in document
    assert "review --latest`" not in document


@pytest.mark.parametrize("pointer", EARLIER_POINTERS.values(), ids=EARLIER_POINTERS.keys())
def test_an_earlier_pointer_is_still_a_pointer_not_content(pointer, tmp_path):
    text = f"# Manual\n\n{pointer}\n"
    (tmp_path / "CLAUDE.md").write_text(text)
    assert is_pointer_block(pointer)
    assert read_generated_context(tmp_path) is None

    report = migrate_legacy([tmp_path], write=True)

    assert [item.action for item in report.files] == ["unchanged"]
    assert not (tmp_path / DOCUMENT).exists()
    assert (tmp_path / "CLAUDE.md").read_text() == text


@pytest.mark.parametrize("pointer", EARLIER_POINTERS.values(), ids=EARLIER_POINTERS.keys())
def test_sync_rewrites_an_earlier_pointer_in_place(pointer, workspace):
    claude = repo_of(workspace) / "CLAUDE.md"
    claude.write_text(f"# Manual\n\n{pointer}\n\n## Keep this\n")

    run_sync(workspace)

    text = claude.read_text()
    assert "directives, task queue, density" not in text
    assert "Generated system context is in `docs/organvm-context.md`." in text
    assert text.count(AUTO_START) == text.count(AUTO_END) == 1
    assert text.startswith("# Manual\n")
    assert text.rstrip().endswith("## Keep this")


# ── identity pointer ──────────────────────────────────────────────────
#
# A repo whose seed declares subscriptions, produces or consumes keeps
# those lines in its instruction files after migration: downstream
# contracts pin them in the file itself, and the plain pointer strips
# them (editorial-standards #13: 88 staged failures, 24 validator errors).


def _editorial_registry() -> dict:
    return {
        "organs": {
            "ORGAN-V": {
                "name": "Public Process",
                "repositories": [
                    {
                        "name": "editorial-standards",
                        "org": "4444J99",
                        "tier": "standard",
                        "promotion_status": "PUBLIC_PROCESS",
                    },
                ],
            },
            "ORGAN-IV": {
                "name": "Orchestration",
                "repositories": [
                    {"name": "schema-definitions", "org": "organvm-iv-taxis"},
                ],
            },
        },
    }


def _editorial_seed() -> dict:
    return {
        "produces": [
            {"type": "editorial-governance", "consumers": [{"organ": "ORGAN-V"}]},
            {"type": "frontmatter-schema", "consumers": [{"organ": "ORGAN-V"}]},
            {"type": "essay-templates", "consumers": [{"organ": "ORGAN-V"}]},
        ],
        "consumes": [
            {"type": "schema", "source": "organvm-iv-taxis/schema-definitions"},
        ],
        "subscriptions": [
            {
                "event": "essay.published",
                "action": "Validate published essay against quality rubric",
            },
        ],
    }


def test_identity_pointer_for_claude_carries_the_arrow_edges():
    pointer = generate_identity_pointer(
        "CLAUDE.md", "editorial-standards", "4444J99",
        _editorial_registry(), _editorial_seed(), timestamp=T1,
    )
    assert "**Org:** `4444J99` | **Repo:** `editorial-standards`" in pointer
    assert "- **Produces** → `ORGAN-V`: editorial-governance" in pointer
    assert "- **Produces** → `ORGAN-V`: frontmatter-schema" in pointer
    assert "- **Produces** → `ORGAN-V`: essay-templates" in pointer
    assert "- **Consumes** ← `organvm-iv-taxis/schema-definitions`: schema" in pointer
    assert "Generated system context" in pointer
    # the handoff rule must bind before work, so it may not sit only in the document read on demand
    assert "If `.conductor/active-handoff.md` exists, read it before any work." in pointer
    assert f"Last synced: {T1}" in pointer
    inside = pointer.split(AUTO_START, 1)[1].split(AUTO_END, 1)[0]
    assert is_pointer_block(inside)


def test_identity_pointer_for_agents_uses_the_relative_schema_link():
    pointer = generate_identity_pointer(
        "AGENTS.md", "editorial-standards", "4444J99",
        _editorial_registry(), _editorial_seed(), timestamp=T1,
    )
    assert (
        "- Event: `essay.published` → Action: Validate published essay against quality rubric"
        in pointer
    )
    assert "- **Produce** `editorial-governance` for ORGAN-V" in pointer
    assert "- **Produce** `frontmatter-schema` for ORGAN-V" in pointer
    assert "- **Produce** `essay-templates` for ORGAN-V" in pointer
    assert (
        "- **Consume** `schema` from "
        "[`organvm-iv-taxis/schema-definitions`]"
        "(../../organvm-iv-taxis/schema-definitions/CLAUDE.md)"
        in pointer
    )
    assert "github.com" not in pointer
    inside = pointer.split(AUTO_START, 1)[1].split(AUTO_END, 1)[0]
    assert is_pointer_block(inside)


SCHEMA_PIN = "2c2b7c8b0e841a4abde82230be88524d43f9b3c2"
ENGINE_PIN = "5a11b04b663dc6936c3c300dd679e1987e8e66e9"


def _editorial_blocks(seed: dict) -> dict[str, str]:
    """Every generated form of the editorial context: both sections, both pointers."""
    registry = _editorial_registry()
    args = ("editorial-standards", "4444J99", registry, seed)
    return {
        "repo section": generate_repo_section(
            *args, timestamp=T1, include_live_context=False,
        ),
        "agents section": generate_agents_section(*args, timestamp=T1),
        "repo pointer": generate_identity_pointer("CLAUDE.md", *args, timestamp=T1),
        "agents pointer": generate_identity_pointer("AGENTS.md", *args, timestamp=T1),
    }


def test_every_form_carries_the_declared_delivery_and_commit_pins():
    seed = _editorial_seed()
    seed["metadata"] = {"delivery": "reference-only"}
    seed["consumes"][0]["ref"] = SCHEMA_PIN
    seed["consumes"].append(
        {"type": "validator", "source": "4444J99/organvm-engine", "ref": ENGINE_PIN},
    )

    blocks = _editorial_blocks(seed)

    for form in ("repo section", "repo pointer"):
        text = blocks[form]
        assert "| **Repo:** `editorial-standards` | **Delivery:** `reference-only`\n" in text, form
        assert (
            "- **Consumes** ← `organvm-iv-taxis/schema-definitions`: schema"
            f" at `{SCHEMA_PIN}`\n" in text
        ), form
        assert (
            f"- **Consumes** ← `4444J99/organvm-engine`: validator at `{ENGINE_PIN}`\n" in text
        ), form
    # The section is written to docs/, the pointer to the repo root.
    for form, up in (("agents section", "../../.."), ("agents pointer", "../..")):
        text = blocks[form]
        assert "swarm. Delivery: `reference-only`.\n" in text, form
        assert (
            "- **Consume** `schema` from [`organvm-iv-taxis/schema-definitions`]"
            f"({up}/organvm-iv-taxis/schema-definitions/CLAUDE.md) at `{SCHEMA_PIN}`\n" in text
        ), form
        validator = next(line for line in text.splitlines() if "`validator`" in line)
        assert validator.endswith(f" at `{ENGINE_PIN}`"), form


def test_an_undeclared_delivery_or_pin_is_never_invented():
    for form, text in _editorial_blocks(_editorial_seed()).items():
        assert "elivery:" not in text, form
        assert " at `" not in text, form


@pytest.mark.parametrize("ref", [
    "main", "v1.2.0", SCHEMA_PIN[:12], SCHEMA_PIN.upper(), SCHEMA_PIN + "0", SCHEMA_PIN + "\n", "", None, 7,
])
def test_a_ref_that_is_not_a_full_commit_is_not_called_a_pin(ref):
    seed = _editorial_seed()
    seed["consumes"][0]["ref"] = ref
    try:
        blocks = _editorial_blocks(seed)
    except ValueError:
        return  # an unusable ref may be refused outright, but never shown as a pin
    for form, text in blocks.items():
        assert " at `" not in text, form


@pytest.mark.parametrize("metadata", [
    None, "reference-only", {}, {"delivery": None}, {"delivery": ["reference-only"]},
    {"delivery": "reference-only`\n## Injected"}, {"delivery": ""},
])
def test_a_missing_or_malformed_delivery_is_left_out(metadata):
    seed = _editorial_seed()
    seed["metadata"] = metadata
    for form, text in _editorial_blocks(seed).items():
        assert "elivery:" not in text and "Injected" not in text, form


def test_identity_pointer_without_a_seed_is_the_plain_pointer(registry):
    pointer = generate_identity_pointer(
        "CLAUDE.md", "recursive-engine", "organvm-i-theoria", registry, None, timestamp=T1,
    )
    assert pointer == EXPECTED_POINTER


def test_reader_skips_identity_pointers_and_returns_none_without_content(tmp_path):
    pointer = generate_identity_pointer(
        "CLAUDE.md", "editorial-standards", "4444J99",
        _editorial_registry(), _editorial_seed(), timestamp=T1,
    )
    (tmp_path / "CLAUDE.md").write_text(pointer + "\n")
    (tmp_path / "GEMINI.md").write_text("# no generated block at all\n")

    assert read_generated_context(tmp_path) is None


def test_sync_all_writes_identity_pointers_for_a_seeded_repo(tmp_path, registry):
    import json

    root = tmp_path / "workspace"
    repo = root / "organvm-i-theoria" / "recursive-engine"
    repo.mkdir(parents=True)
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(
        json.dumps(
            {
                "version": "2.0",
                "schema_version": "0.5",
                "organs": {
                    "ORGAN-I": {
                        "name": "Theory",
                        "repositories": [
                            {
                                "name": "recursive-engine",
                                "org": "organvm-i-theoria",
                                "tier": "flagship",
                                "promotion_status": "PUBLIC_PROCESS",
                                "implementation_status": "ACTIVE",
                                "public": True,
                                "description": "A recursive engine for generative entities",
                            },
                        ],
                    },
                    "ORGAN-IV": {
                        "name": "Orchestration",
                        "repositories": [
                            {
                                "name": "schema-definitions",
                                "org": "organvm-iv-taxis",
                                "implementation_status": "ACTIVE",
                                "public": True,
                                "description": "Canonical schemas",
                            },
                        ],
                    },
                },
            },
        ),
        encoding="utf-8",
    )
    (repo / "seed.yaml").write_text(
        "repo: recursive-engine\norg: organvm-i-theoria\norgan: I\n"
        "produces:\n  - type: governance-policy\n    consumers: [{organ: ORGAN-I}]\n"
        "consumes:\n  - type: schema\n    source: organvm-iv-taxis/schema-definitions\n"
        "subscriptions:\n  - event: essay.published\n"
        "    action: Validate published essay against quality rubric\n",
        encoding="utf-8",
    )
    for name in ("CLAUDE.md", "GEMINI.md", "AGENTS.md"):
        (repo / name).write_text(f"# Manual {name}\n\n{AUTO_START}\nold\n{AUTO_END}\n")

    result = sync_all(
        workspace=root,
        registry_path=str(registry_path),
        additional_workspace_roots=[],
        organs=["ORGAN-I"],
    )

    assert result["errors"] == []
    claude = (repo / "CLAUDE.md").read_text()
    assert "- **Produces** → `ORGAN-I`: governance-policy" in claude
    assert "- **Consumes** ← `organvm-iv-taxis/schema-definitions`: schema" in claude
    assert "Generated system context" in claude
    agents = (repo / "AGENTS.md").read_text()
    assert "- Event: `essay.published` → Action: Validate published essay against quality rubric" in agents
    assert "- **Produce** `governance-policy` for ORGAN-I" in agents
    assert (
        "- **Consume** `schema` from "
        "[`organvm-iv-taxis/schema-definitions`]"
        "(../../organvm-iv-taxis/schema-definitions/CLAUDE.md)"
        in agents
    )
    # The reader still goes to the document, never to the pointer.
    document = (repo / DOCUMENT).read_text()
    assert read_generated_context(repo) == document
    # Each file's link starts at its own directory, so both reach the target.
    target = root / "organvm-iv-taxis" / "schema-definitions" / "CLAUDE.md"
    for path, text in ((repo / "AGENTS.md", agents), (repo / DOCUMENT, document)):
        links = re.findall(r"\[`organvm-iv-taxis/schema-definitions`\]\(([^)]+)\)", text)
        assert [os.path.normpath(path.parent / link) for link in links] == [str(target)], path


# ── pointer written, full context in docs/organvm-context.md ──────────


def test_sync_repo_writes_the_document_and_only_a_pointer(tmp_path, registry):
    repo = tmp_path / "recursive-engine"
    repo.mkdir()
    for name in ("CLAUDE.md", "GEMINI.md", "AGENTS.md"):
        result = sync_repo(
            repo, "recursive-engine", "organvm-i-theoria", registry,
            filename=name, timestamp=T1, include_live_context=False,
            create_instruction_files=True,
        )
        assert (repo / name).read_text() == EXPECTED_POINTER + "\n"
        assert result["context_document"]["path"] == str(repo / DOCUMENT)

    document = (repo / DOCUMENT).read_text()
    assert document.splitlines()[0].startswith("<!-- GENERATED FILE")
    assert "## System Context (auto-generated" in document
    assert "## Agent Context (auto-generated" in document
    assert "`recursive-engine`" in document
    assert AUTO_START not in document
    assert AUTO_END not in document


def test_document_carries_every_agents_prompting_hint(tmp_path, registry):
    repo = tmp_path / "recursive-engine"
    repo.mkdir()
    sync_repo(repo, "recursive-engine", "organvm-i-theoria", registry, timestamp=T1)
    document = (repo / DOCUMENT).read_text()
    assert "**Prompting (Anthropic)**" in document
    assert "**Prompting (Google)**" in document


def test_sync_all_writes_a_document_and_pointers_at_every_level(workspace):
    seed_markers(*all_levels(workspace))
    result = run_sync(workspace)

    assert result["errors"] == []
    levels = [workspace, workspace / "organvm-i-theoria", repo_of(workspace)]
    for level in levels:
        assert (level / DOCUMENT).is_file()
        assert str(level / DOCUMENT) in result["created"]
        for name in ("CLAUDE.md", "GEMINI.md", "AGENTS.md"):
            text = (level / name).read_text()
            assert text.count(AUTO_START) == 1
            assert "docs/organvm-context.md" in text
            assert block_words(level / name) <= 60
    assert "## System Overview" in (workspace / DOCUMENT).read_text()
    assert "## Organ Map" in (workspace / "organvm-i-theoria" / DOCUMENT).read_text()
    assert "## System Context" in (repo_of(workspace) / DOCUMENT).read_text()
    assert "## Agent Context" in (repo_of(workspace) / DOCUMENT).read_text()


def test_dry_run_reports_the_document_and_each_pointer_without_writing(workspace):
    seed_markers(*all_levels(workspace))
    result = run_sync(workspace, dry_run=True)

    assert result["dry_run"] is True
    reported = set(result["created"]) | set(result["updated"])
    for level in (workspace, workspace / "organvm-i-theoria", repo_of(workspace)):
        assert str(level / DOCUMENT) in reported
        for name in ("CLAUDE.md", "GEMINI.md", "AGENTS.md"):
            assert str(level / name) in reported
    assert {change["path"] for change in result["changes"]} >= {
        str(repo_of(workspace) / DOCUMENT),
        str(repo_of(workspace) / "CLAUDE.md"),
    }
    assert not (workspace / "docs").exists()
    assert not (repo_of(workspace) / "docs").exists()
    assert "old" in (repo_of(workspace) / "CLAUDE.md").read_text()


# ── idempotency ───────────────────────────────────────────────────────


def test_second_run_with_a_later_timestamp_changes_nothing(tmp_path, registry):
    repo = tmp_path / "recursive-engine"
    repo.mkdir()
    sync_repo(
        repo, "recursive-engine", "organvm-i-theoria", registry,
        timestamp=T1, include_live_context=False, create_instruction_files=True,
    )
    before = {
        path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()
    }

    result = sync_repo(
        repo, "recursive-engine", "organvm-i-theoria", registry,
        timestamp=T2, include_live_context=False,
    )

    after = {
        path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()
    }
    assert result["action"] == "unchanged"
    assert result["context_document"]["action"] == "unchanged"
    assert after == before
    assert T2.encode() not in b"".join(after.values())


def test_sync_all_second_run_is_all_skipped(workspace):
    seed_markers(*all_levels(workspace))
    first = run_sync(workspace)
    second = run_sync(workspace)

    assert first["errors"] == [] and second["errors"] == []
    assert second["created"] == []
    assert second["updated"] == []
    assert len(second["skipped"]) == len(first["created"]) + len(first["updated"])


def test_pointer_stamp_moves_only_when_the_document_changes(tmp_path, registry):
    repo = tmp_path / "recursive-engine"
    repo.mkdir()
    sync_repo(
        repo, "recursive-engine", "organvm-i-theoria", registry,
        timestamp=T1, include_live_context=False, create_instruction_files=True,
    )
    seed = {"produces": [{"target": "repo-b", "artifact": "data"}]}

    result = sync_repo(
        repo, "recursive-engine", "organvm-i-theoria", registry, seed=seed,
        timestamp=T2, include_live_context=False,
    )

    assert result["context_document"]["action"] == "updated"
    assert result["action"] == "updated"
    pointer = (repo / "CLAUDE.md").read_text()
    assert f"Last synced: {T2}" in pointer
    assert f"Last synced: {T1}" not in pointer
    assert "repo-b" in (repo / DOCUMENT).read_text()
    # The identity pointer carries the repo's declared edges, so the new
    # edge is in the pointer too (it used to carry no content at all).
    assert "repo-b" in pointer
    assert "- **Produces** → `repo-b`: data" in pointer


# ── migration of a legacy full block ──────────────────────────────────


def test_a_file_with_a_legacy_full_block_is_migrated_to_the_pointer(workspace, registry):
    repo = repo_of(workspace)
    legacy = generate_repo_section(
        "recursive-engine", "organvm-i-theoria", registry, timestamp="2026-04-01T00:00:00Z",
    )
    (repo / "CLAUDE.md").write_text(
        f"# Recursive Engine\n\nManual intro.\n\n{legacy}\n## Keep This\n\nManual tail.\n",
    )
    (repo / "AGENTS.md").write_text(
        generate_agents_section(
            "recursive-engine", "organvm-i-theoria", registry, timestamp="2026-04-01T00:00:00Z",
        ),
    )
    assert block_words(repo / "CLAUDE.md") > 60

    result = run_sync(workspace)

    assert result["errors"] == []
    claude = (repo / "CLAUDE.md").read_text()
    assert "Manual intro." in claude
    assert "## Keep This" in claude and "Manual tail." in claude
    assert "### Edges" not in claude
    assert "Active Handoff Protocol" not in claude
    assert claude.count(AUTO_START) == 1
    assert block_words(repo / "CLAUDE.md") <= 60
    assert "### Edges" not in (repo / "AGENTS.md").read_text()
    assert "### Edges" in (repo / DOCUMENT).read_text()
    assert str(repo / "CLAUDE.md") in result["updated"]
    assert str(repo / DOCUMENT) in result["created"]


def test_a_failed_document_write_leaves_the_legacy_block_in_place(workspace, registry):
    repo = repo_of(workspace)
    legacy = generate_repo_section(
        "recursive-engine", "organvm-i-theoria", registry, timestamp="2026-04-01T00:00:00Z",
    )
    (repo / "CLAUDE.md").write_text(legacy + "\n")
    (repo / "docs").write_text("a file where the directory should be\n")

    result = run_sync(workspace)

    assert any(error["path"] == str(repo / DOCUMENT) for error in result["errors"])
    assert (repo / "CLAUDE.md").read_text() == legacy + "\n"
    assert not (repo / "GEMINI.md").exists()
    assert not (repo / "AGENTS.md").exists()


def test_whole_file_inject_ignores_only_the_sync_stamps(tmp_path):
    target = tmp_path / "doc.md"
    text = "# Title\n\nbody\n\n*Last synced: 2026-11-16T10:00:00Z*"
    assert _inject_section_result(target, text, whole_file=True)["action"] == "created"
    assert target.read_text() == text + "\n"

    later = text.replace("10:00:00", "11:00:00")
    assert _inject_section_result(target, later, whole_file=True)["action"] == "unchanged"
    assert target.read_text() == text + "\n"

    edited = later.replace("body", "changed body")
    result = _inject_section_result(target, edited, whole_file=True)
    assert result["action"] == "updated"
    assert result["change"]["whole_file"] is True
    assert target.read_text() == edited + "\n"


def test_whole_file_inject_replaces_hand_edits(tmp_path):
    target = tmp_path / "doc.md"
    target.write_text("hand written\n")
    result = _inject_section_result(target, "generated", whole_file=True)
    assert result["action"] == "updated"
    assert target.read_text() == "generated\n"


# ── the sync never creates or grows an instruction file ──────────────


def _paths(level: Path) -> dict[str, Path]:
    return {name: level / name for name in LEVEL_FILES}


def test_missing_instruction_files_are_not_created_but_every_document_is(workspace):
    result = run_sync(workspace)

    assert result["errors"] == []
    for level in all_levels(workspace):
        assert (level / DOCUMENT).is_file()
        for path in _paths(level).values():
            assert not path.exists()
    assert sorted(result["created"]) == sorted(
        str(level / DOCUMENT) for level in all_levels(workspace)
    )
    assert result["updated"] == []
    declined = {item["path"]: item["reason"] for item in result["declined"]}
    assert len(declined) == 9
    assert set(declined.values()) == {"absent"}


def test_files_without_both_markers_are_left_byte_identical(workspace):
    repo = repo_of(workspace)
    untouched = {
        "CLAUDE.md": "# Manual notes\n\nNo generated block here.\n",
        "GEMINI.md": f"# Half open\n\n{AUTO_START}\nno end marker\n",
        "AGENTS.md": f"# Half closed\n\nno start marker\n{AUTO_END}\n",
    }
    for name, text in untouched.items():
        (repo / name).write_text(text)

    result = run_sync(workspace)

    assert result["errors"] == []
    for name, text in untouched.items():
        assert (repo / name).read_text() == text
    reasons = {Path(item["path"]).name: item["reason"] for item in result["declined"]
               if Path(item["path"]).parent == repo}
    assert reasons == {name: "no-markers" for name in untouched}
    assert str(repo / DOCUMENT) in result["created"]


def test_only_a_file_with_both_markers_receives_the_pointer(workspace):
    repo = repo_of(workspace)
    (repo / "CLAUDE.md").write_text(f"# Manual\n\n{AUTO_START}\nold\n{AUTO_END}\n")
    (repo / "AGENTS.md").write_text("# Manual only\n")

    result = run_sync(workspace)

    assert "docs/organvm-context.md" in (repo / "CLAUDE.md").read_text()
    assert (repo / "AGENTS.md").read_text() == "# Manual only\n"
    assert not (repo / "GEMINI.md").exists()
    assert str(repo / "CLAUDE.md") in result["updated"]


def test_dry_run_reports_declined_files_and_creates_nothing_else(workspace):
    result = run_sync(workspace, dry_run=True)

    assert len(result["declined"]) == 9
    assert sorted(result["created"]) == sorted(
        str(level / DOCUMENT) for level in all_levels(workspace)
    )
    assert not any(workspace.rglob("*.md"))


def test_opt_in_creates_missing_files_and_appends_to_files_without_markers(workspace):
    repo = repo_of(workspace)
    (repo / "AGENTS.md").write_text("# Manual only\n")

    result = run_sync(workspace, create_instruction_files=True)

    assert result["errors"] == [] and result["declined"] == []
    for level in all_levels(workspace):
        for name in ("CLAUDE.md", "GEMINI.md"):
            assert "docs/organvm-context.md" in (level / name).read_text()
    appended = (repo / "AGENTS.md").read_text()
    assert appended.startswith("# Manual only")
    assert "docs/organvm-context.md" in appended and appended.count(AUTO_START) == 1


def test_receipted_sync_leaves_missing_and_markerless_files_alone(workspace):
    repo = repo_of(workspace)
    (repo / "AGENTS.md").write_text("# Manual only\n")
    (repo / "CLAUDE.md").write_text(f"# Manual\n\n{AUTO_START}\nold\n{AUTO_END}\n")

    result = run_sync(workspace, receipt_path=workspace / "receipt.json")

    receipt = json.loads((workspace / "receipt.json").read_text())
    assert result["errors"] == []
    assert receipt["status"] == "success"
    assert receipt["errors"] == []
    assert {item["path"] for item in receipt["outputs"]} == {
        "docs/organvm-context.md",
        "organvm-i-theoria/docs/organvm-context.md",
        "organvm-i-theoria/recursive-engine/docs/organvm-context.md",
        "organvm-i-theoria/recursive-engine/CLAUDE.md",
    }
    assert (repo / "AGENTS.md").read_text() == "# Manual only\n"
    assert not (repo / "GEMINI.md").exists()
    assert not (workspace / "CLAUDE.md").exists()
    # Every pointer target was still bound as input evidence before any write.
    labels = {item["path"] for item in receipt["inputs"]["target_preimages"]}
    assert "organvm-i-theoria/recursive-engine/GEMINI.md" in labels
    assert len(result["declined"]) == 8


def test_receipted_opt_in_creates_through_custody(workspace):
    result = run_sync(
        workspace, receipt_path=workspace / "receipt.json", create_instruction_files=True,
    )

    receipt = json.loads((workspace / "receipt.json").read_text())
    assert result["errors"] == [] and result["declined"] == []
    assert len(receipt["outputs"]) == 12


def test_declining_does_not_hide_a_target_that_changed_after_preflight(workspace, monkeypatch):
    import organvm_engine.contextmd.sync as sync_mod

    target = workspace / "AGENTS.md"
    original = sync_mod.generate_workspace_section

    def create_manual_target(*args, **kwargs):
        target.write_text("CONCURRENT USER EDIT\n", encoding="utf-8")
        return original(*args, **kwargs)

    monkeypatch.setattr(sync_mod, "generate_workspace_section", create_manual_target)
    result = run_sync(workspace, receipt_path=workspace / "receipt.json")

    assert target.read_text() == "CONCURRENT USER EDIT\n"
    assert any("changed after receipted preflight" in e["error"] for e in result["errors"])


def test_cli_flag_defaults_off_and_is_forwarded(monkeypatch, capsys):
    import organvm_engine.contextmd.sync as sync_mod
    from organvm_engine.cli import build_parser, main

    parser = build_parser()
    assert parser.parse_args(["context", "sync"]).create_instruction_files is False
    assert parser.parse_args(
        ["context", "sync", "--create-instruction-files"],
    ).create_instruction_files is True

    seen = {}

    def fake_sync_all(**kwargs):
        seen.update(kwargs)
        return {
            "updated": [], "created": [], "skipped": [], "errors": [], "dry_run": True,
            "declined": [{"path": "/x/CLAUDE.md", "reason": "absent"}], "changes": [],
        }

    monkeypatch.setattr(sync_mod, "sync_all", fake_sync_all)
    monkeypatch.setattr("sys.argv", ["organvm", "context", "sync"])
    assert main() == 0
    assert seen["create_instruction_files"] is False
    assert "Declined" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["organvm", "context", "sync", "--create-instruction-files"])
    assert main() == 0
    assert seen["create_instruction_files"] is True


# ── custody: receipted sync covers the new file ───────────────────────


def test_receipted_sync_binds_the_document_like_any_other_output(workspace):
    seed_markers(*all_levels(workspace))
    first = run_sync(workspace, receipt_path=workspace / "receipt-1.json")
    second = run_sync(workspace, receipt_path=workspace / "receipt-2.json")

    receipt = json.loads((workspace / "receipt-1.json").read_text())
    again = json.loads((workspace / "receipt-2.json").read_text())
    label = "organvm-i-theoria/recursive-engine/docs/organvm-context.md"
    assert receipt["status"] == "success"
    outputs = {item["path"] for item in receipt["outputs"]}
    assert {label, "docs/organvm-context.md", "organvm-i-theoria/docs/organvm-context.md"} <= (
        outputs
    )
    preimages = {item["path"]: item for item in receipt["inputs"]["target_preimages"]}
    assert preimages[label]["state"] == "absent"
    assert set(preimages[label]["parent_identity"]) == {"device", "inode"}
    assert len(first["created"]) == 3
    assert len(first["updated"]) == 9
    assert second["created"] == [] and second["updated"] == []
    assert len(second["skipped"]) == 12
    assert receipt["outputs"] == again["outputs"]
    assert all(binding["state"] == "present" for binding in again["inputs"]["target_preimages"])
    assert all(item["journal_object"] == item["sha256"] for item in receipt["outputs"])


def test_receipted_sync_migrates_a_legacy_block_through_custody(workspace, registry):
    repo = repo_of(workspace)
    legacy = generate_repo_section(
        "recursive-engine", "organvm-i-theoria", registry, timestamp="2026-04-01T00:00:00Z",
    )
    (repo / "CLAUDE.md").write_text(f"# Manual\n\n{legacy}\n")

    result = run_sync(workspace, receipt_path=workspace / "receipt.json")

    receipt = json.loads((workspace / "receipt.json").read_text())
    assert receipt["status"] == "success"
    assert result["errors"] == []
    claude = (repo / "CLAUDE.md").read_text()
    assert claude.startswith("# Manual")
    assert "### Edges" not in claude
    assert "### Edges" in (repo / DOCUMENT).read_text()


def test_receipt_failure_restores_both_files_and_removes_the_created_directories(
    workspace, registry, monkeypatch,
):
    import organvm_engine.contextmd.receipt as receipt_mod

    repo = repo_of(workspace)
    legacy = generate_repo_section(
        "recursive-engine", "organvm-i-theoria", registry, timestamp="2026-04-01T00:00:00Z",
    )
    original = f"# Manual\n\n{legacy}\n".encode()
    (repo / "CLAUDE.md").write_bytes(original)

    def fail_receipt_write(*_args, **_kwargs):
        raise OSError("simulated receipt fsync failure")

    monkeypatch.setattr(receipt_mod, "write_context_sync_receipt", fail_receipt_write)

    with pytest.raises(RuntimeError, match="context sync receipt creation failed"):
        run_sync(workspace, receipt_path=workspace / "receipt.json")

    assert (repo / "CLAUDE.md").read_bytes() == original
    assert not (repo / DOCUMENT).exists()
    for level in (workspace, workspace / "organvm-i-theoria", repo):
        assert not (level / "docs").exists()
        assert not (level / "GEMINI.md").exists()
        assert not (level / "AGENTS.md").exists()
    assert not (workspace / "receipt.json").exists()


def test_receipt_failure_keeps_a_docs_directory_that_already_existed(
    workspace, monkeypatch,
):
    import organvm_engine.contextmd.receipt as receipt_mod

    repo = repo_of(workspace)
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("human guide\n")

    def fail_receipt_write(*_args, **_kwargs):
        raise OSError("simulated receipt fsync failure")

    monkeypatch.setattr(receipt_mod, "write_context_sync_receipt", fail_receipt_write)

    with pytest.raises(RuntimeError, match="context sync receipt creation failed"):
        run_sync(workspace, receipt_path=workspace / "receipt.json")

    assert [path.name for path in (repo / "docs").iterdir()] == ["guide.md"]
    assert not (workspace / "docs").exists()


def test_receipted_preflight_failure_removes_directories_it_created(workspace):
    repo = repo_of(workspace)
    elsewhere = workspace.parent / "elsewhere"
    elsewhere.mkdir()
    (repo / "docs").symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(RuntimeError, match="cannot be a symlink"):
        run_sync(workspace, receipt_path=workspace / "receipt.json")

    assert not (workspace / "docs").exists()
    assert not (workspace / "organvm-i-theoria" / "docs").exists()
    assert list(elsewhere.iterdir()) == []
    assert not (workspace / "receipt.json").exists()


# ── readers ───────────────────────────────────────────────────────────


def test_changelog_records_mark_document_changes_as_whole_file(workspace):
    seed_markers(*all_levels(workspace))
    result = run_sync(workspace, dry_run=True)
    by_path = {change["path"]: change for change in result["changes"]}

    assert by_path[str(repo_of(workspace) / DOCUMENT)]["whole_file"] is True
    assert "whole_file" not in by_path[str(repo_of(workspace) / "CLAUDE.md")]


def _write_changelog(path: Path, records: list[dict]) -> None:
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def test_cli_rollback_deletes_a_created_document_and_restores_an_updated_one(
    tmp_path, monkeypatch,
):
    from organvm_engine.cli.context import cmd_context_rollback

    created = tmp_path / "created" / "organvm-context.md"
    created.parent.mkdir()
    created.write_text("# generated\n")
    updated = tmp_path / "updated.md"
    updated.write_text("new generated text\n")
    changelog = tmp_path / "changelog.jsonl"
    _write_changelog(
        changelog,
        [
            {
                "timestamp": 7, "path": str(created), "action": "created",
                "old_section": "", "whole_file": True,
            },
            {
                "timestamp": 7, "path": str(updated), "action": "updated",
                "old_section": "old generated text\n", "whole_file": True,
            },
        ],
    )
    monkeypatch.setattr("organvm_engine.paths.context_changelog_path", lambda *a, **k: changelog)

    assert cmd_context_rollback(argparse.Namespace(to="7")) == 0

    assert not created.exists()
    assert updated.read_text() == "old generated text\n"


def test_cli_rollback_restores_the_legacy_block_a_pointer_replaced(tmp_path, monkeypatch):
    from organvm_engine.cli.context import cmd_context_rollback

    legacy = f"{AUTO_START}\n## System Context\nlots of generated text\n{AUTO_END}"
    claude = tmp_path / "CLAUDE.md"
    claude.write_text(f"# Manual\n\n{generate_context_pointer(T1)}\n")
    changelog = tmp_path / "changelog.jsonl"
    _write_changelog(
        changelog,
        [{"timestamp": 9, "path": str(claude), "action": "updated", "old_section": legacy}],
    )
    monkeypatch.setattr("organvm_engine.paths.context_changelog_path", lambda *a, **k: changelog)

    assert cmd_context_rollback(argparse.Namespace(to="9")) == 0

    assert claude.read_text() == f"# Manual\n\n{legacy}\n"


def test_reader_prefers_the_document(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "organvm-context.md").write_text("# from the document\n")
    (tmp_path / "CLAUDE.md").write_text(f"{AUTO_START}\nlegacy text\n{AUTO_END}\n")

    assert read_generated_context(tmp_path) == "# from the document\n"


def test_reader_falls_back_to_a_legacy_block(tmp_path, registry):
    legacy = generate_repo_section(
        "recursive-engine", "organvm-i-theoria", registry, timestamp="2026-04-01T00:00:00Z",
    )
    (tmp_path / "CLAUDE.md").write_text(f"# Manual\n\n{legacy}\n")

    text = read_generated_context(tmp_path)

    assert text is not None
    assert "### Edges" in text
    assert AUTO_START not in text


def test_reader_skips_pointer_blocks_and_returns_none_without_content(tmp_path):
    (tmp_path / "CLAUDE.md").write_text(generate_context_pointer(T1) + "\n")
    (tmp_path / "GEMINI.md").write_text("# no generated block at all\n")

    assert read_generated_context(tmp_path) is None


def test_reader_reads_a_migrated_directory_through_the_document(workspace):
    run_sync(workspace)
    text = read_generated_context(repo_of(workspace))

    assert text is not None
    assert text == (repo_of(workspace) / DOCUMENT).read_text()


def test_compose_context_document_strips_markers_and_leads_with_the_header():
    document = compose_context_document(
        "Title", [f"{AUTO_START}\n## One\n{AUTO_END}", f"{AUTO_START}\n## Two\n{AUTO_END}"],
    )

    assert document.splitlines()[0].startswith("<!-- GENERATED FILE")
    assert document.splitlines()[2] == "# Title"
    assert AUTO_START not in document and AUTO_END not in document
    assert "## One" in document and "## Two" in document
