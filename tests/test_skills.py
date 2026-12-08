"""Tests for the Skills extension (SEP-2640, ``io.modelcontextprotocol/skills``).

Three layers are pinned here:

* the catalog — scanning, frontmatter parsing, digest/size computation, and
  the malformed-skill and limit skips;
* the request handlers — ``skills/list`` and ``skills/get`` shapes and the
  INVALID_PARAMS contract for unknown URIs;
* the wire — a real low-level server over in-memory streams, so the request
  union patch, the capability advertisement, and ``resources/read`` serving
  of skill files are proven end to end, including that a host can verify the
  bytes it reads against the digest the entry published.
"""

import asyncio
import hashlib
from pathlib import Path

import anyio
import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.message import SessionMessage
from mcp.types import (
    INVALID_PARAMS,
    JSONRPCError,
    JSONRPCMessage,
    JSONRPCNotification,
    JSONRPCRequest,
    JSONRPCResponse,
)

from signal_mcp import skills as skills_mod
from signal_mcp.skills import (
    SKILLS_EXTENSION_ID,
    GetSkillParams,
    GetSkillResult,
    ListSkillsResult,
    SkillCatalog,
    SkillsGetRequest,
    SkillsListRequest,
    _BUNDLED_SKILLS_DIR,
    register_skills,
    skill_name_from_uri,
)
from tests.helpers import run_tool

SKILL_MD_BODY = """---
name: {name}
description: {description}
---

# {name}

Body text for the test skill.
"""


def _write_skill(
    root: Path, name: str, *, extra_files: dict[str, str] | None = None
) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        SKILL_MD_BODY.format(name=name, description=f"Test skill {name}."),
        encoding="utf-8",
    )
    for rel, content in (extra_files or {}).items():
        path = skill_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return skill_dir


def _load(
    tmp_path: Path, *names: str, extra_files: dict[str, str] | None = None
) -> SkillCatalog:
    for name in names:
        _write_skill(tmp_path, name, extra_files=extra_files)
    catalog = SkillCatalog(tmp_path)
    catalog.load()
    return catalog


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def test_bundled_catalog_loads_the_signal_messaging_skill():
    catalog = SkillCatalog(_BUNDLED_SKILLS_DIR)
    catalog.load()
    assert len(catalog.skills) == 1
    skill = catalog.skills[0]
    assert skill.name == "signal-messaging"
    assert skill.uri == "skill://signal-messaging/SKILL.md"
    assert skill.frontmatter["name"] == "signal-messaging"
    assert isinstance(skill.frontmatter["description"], str)
    assert len(skill.frontmatter["description"]) <= 1024
    skill_md = next(f for f in skill.files if f.relative_path == "SKILL.md")
    data = (skill.directory / "SKILL.md").read_bytes()
    assert skill_md.digest == f"sha256:{hashlib.sha256(data).hexdigest()}"
    assert skill_md.size == len(data)


def test_entry_carries_digest_and_size_for_every_file(tmp_path):
    catalog = _load(
        tmp_path,
        "demo",
        extra_files={"references/guide.md": "guide body", "notes.txt": "notes"},
    )
    skill = catalog.get("skill://demo/SKILL.md")
    assert skill is not None
    entry = catalog.entry(skill)
    assert entry.uri == "skill://demo/SKILL.md"
    assert isinstance(entry.resources, list)
    uris = {r.uri for r in entry.resources}
    assert uris == {
        "skill://demo/SKILL.md",
        "skill://demo/references/guide.md",
        "skill://demo/notes.txt",
    }
    for resource in entry.resources:
        data = (
            skill.directory / resource.uri.removeprefix("skill://demo/")
        ).read_bytes()
        assert resource.digest == f"sha256:{hashlib.sha256(data).hexdigest()}"
        assert resource.size == len(data)


def test_malformed_skills_are_skipped_with_a_warning(tmp_path, caplog):
    good = _write_skill(tmp_path, "good")
    # Name does not match the directory.
    mismatched = tmp_path / "mismatched"
    mismatched.mkdir()
    (mismatched / "SKILL.md").write_text(
        SKILL_MD_BODY.format(name="other-name", description="d."), encoding="utf-8"
    )
    # No frontmatter at all.
    no_fm = tmp_path / "no-frontmatter"
    no_fm.mkdir()
    (no_fm / "SKILL.md").write_text("# Just a body\n", encoding="utf-8")
    # Missing description.
    no_desc = tmp_path / "no-description"
    no_desc.mkdir()
    (no_desc / "SKILL.md").write_text(
        "---\nname: no-description\n---\n\nbody\n", encoding="utf-8"
    )
    # No SKILL.md.
    (tmp_path / "empty-dir").mkdir()

    catalog = SkillCatalog(tmp_path)
    with caplog.at_level("WARNING", logger="signal_mcp.skills"):
        catalog.load()
    assert [s.name for s in catalog.skills] == ["good"]
    assert good.is_dir()
    assert "skipping skill" in caplog.text


def test_over_limit_skill_is_skipped(tmp_path, monkeypatch):
    _write_skill(tmp_path, "big", extra_files={"f.txt": "x" * 2048})
    monkeypatch.setattr(skills_mod, "MAX_TOTAL_SIZE", 1024)
    catalog = SkillCatalog(tmp_path)
    catalog.load()
    assert catalog.skills == ()


def test_skill_name_from_uri():
    assert skill_name_from_uri("skill://git-workflow/SKILL.md") == "git-workflow"
    assert skill_name_from_uri("skill://acme/billing/refunds/SKILL.md") == "refunds"
    with pytest.raises(ValueError):
        skill_name_from_uri("skill://demo/references/guide.md")
    with pytest.raises(ValueError):
        skill_name_from_uri("demo/SKILL.md")


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def test_list_and_get_handlers(tmp_path):
    catalog = _load(tmp_path, "demo", extra_files={"references/guide.md": "guide"})
    list_handler = skills_mod._make_list_handler(catalog)
    get_handler = skills_mod._make_get_handler(catalog)

    result = run_tool(list_handler(SkillsListRequest(method="skills/list")))
    assert isinstance(result, ListSkillsResult)
    assert result.result_type == "complete"
    assert [s.uri for s in result.skills] == ["skill://demo/SKILL.md"]

    got = run_tool(
        get_handler(
            SkillsGetRequest(
                method="skills/get",
                params=GetSkillParams(uri="skill://demo/SKILL.md"),
            )
        )
    )
    assert isinstance(got, GetSkillResult)
    assert got.skill.uri == "skill://demo/SKILL.md"
    assert got.result_type == "complete"


def test_get_handler_rejects_unknown_and_non_skill_md_uris(tmp_path):
    catalog = _load(tmp_path, "demo")
    get_handler = skills_mod._make_get_handler(catalog)

    with pytest.raises(McpError) as unknown:
        run_tool(
            get_handler(
                SkillsGetRequest(
                    method="skills/get",
                    params=GetSkillParams(uri="skill://nope/SKILL.md"),
                )
            )
        )
    assert unknown.value.error.code == INVALID_PARAMS

    with pytest.raises(McpError) as wrong_shape:
        run_tool(
            get_handler(
                SkillsGetRequest(
                    method="skills/get",
                    params=GetSkillParams(uri="skill://demo/references/guide.md"),
                )
            )
        )
    assert wrong_shape.value.error.code == INVALID_PARAMS


# ---------------------------------------------------------------------------
# Registration: capabilities, request union, wire behavior
# ---------------------------------------------------------------------------


def test_registration_advertises_extension_and_registers_resources(tmp_path):
    from fastmcp import FastMCP

    _write_skill(tmp_path, "demo")
    server = FastMCP(name="skills-test")
    catalog = register_skills(server, catalog_root=tmp_path)

    options = server._mcp_server.create_initialization_options()
    extensions = (options.capabilities.model_extra or {}).get("extensions") or {}
    assert SKILLS_EXTENSION_ID in extensions
    # The resources capability must be declared alongside the extension.
    assert options.capabilities.resources is not None
    # Skill files are registered as concrete resources.
    resource_uris = {str(r.uri) for r in asyncio.run(_list_resources(server))}
    assert "skill://demo/SKILL.md" in resource_uris
    assert catalog.get("skill://demo/SKILL.md") is not None


async def _list_resources(server):
    resources = await server._local_provider.list_resources()
    return list(resources)


def _request(req_id: int, method: str, params: dict | None = None) -> SessionMessage:
    return SessionMessage(
        JSONRPCMessage(
            root=JSONRPCRequest(jsonrpc="2.0", id=req_id, method=method, params=params)
        )
    )


def _notification(method: str) -> SessionMessage:
    return SessionMessage(
        JSONRPCMessage(root=JSONRPCNotification(jsonrpc="2.0", method=method))
    )


def test_skills_flow_end_to_end_over_streams():
    """initialize → skills/list → skills/get → resources/read, on the wire.

    Also proves the request-union patch left the base protocol intact:
    tools/list and an unknown method still behave exactly as before.
    """
    from signal_mcp.tools import mcp

    async def _runner():
        c2s_send, c2s_recv = anyio.create_memory_object_stream[SessionMessage](32)
        s2c_send, s2c_recv = anyio.create_memory_object_stream[SessionMessage](32)
        init_options = mcp._mcp_server.create_initialization_options()
        server_task = asyncio.create_task(
            mcp._mcp_server.run(c2s_recv, s2c_send, init_options)
        )

        async def send_and_receive(
            message: SessionMessage,
        ) -> JSONRPCRequest | JSONRPCNotification | JSONRPCResponse | JSONRPCError:
            await c2s_send.send(message)
            return (await asyncio.wait_for(s2c_recv.receive(), timeout=5)).message.root

        try:
            # Handshake.
            root = await send_and_receive(
                _request(
                    1,
                    "initialize",
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "skills-test", "version": "0"},
                    },
                )
            )
            assert isinstance(root, JSONRPCResponse)
            assert root.id == 1
            capabilities = root.result["capabilities"]
            assert SKILLS_EXTENSION_ID in capabilities.get("extensions", {})
            assert "resources" in capabilities

            await c2s_send.send(_notification("notifications/initialized"))

            # skills/list.
            root = await send_and_receive(_request(2, "skills/list", {}))
            assert isinstance(root, JSONRPCResponse), f"skills/list failed: {root!r}"
            assert root.result["resultType"] == "complete"
            entries = root.result["skills"]
            assert entries, "the bundled skill must be listed"
            entry = next(
                e for e in entries if e["uri"] == "skill://signal-messaging/SKILL.md"
            )
            assert entry["frontmatter"]["name"] == "signal-messaging"
            assert entry["resources"], "a static skill lists its files"
            skill_md_entry = next(
                r
                for r in entry["resources"]
                if r["uri"] == "skill://signal-messaging/SKILL.md"
            )

            # skills/get for the same skill.
            root = await send_and_receive(
                _request(3, "skills/get", {"uri": "skill://signal-messaging/SKILL.md"})
            )
            assert isinstance(root, JSONRPCResponse), f"skills/get failed: {root!r}"
            assert root.result["skill"]["uri"] == "skill://signal-messaging/SKILL.md"
            assert root.result["skill"]["resources"] == entry["resources"]

            # skills/get for an unknown skill: INVALID_PARAMS, session survives.
            root = await send_and_receive(
                _request(4, "skills/get", {"uri": "skill://nope/SKILL.md"})
            )
            assert isinstance(root, JSONRPCError)
            assert root.id == 4
            assert root.error.code == INVALID_PARAMS

            # resources/read serves the file; the host verifies it against
            # the digest the entry published.
            root = await send_and_receive(
                _request(
                    5, "resources/read", {"uri": "skill://signal-messaging/SKILL.md"}
                )
            )
            assert isinstance(root, JSONRPCResponse), f"resources/read failed: {root!r}"
            contents = root.result["contents"]
            assert contents, "skill file must come back with content"
            text = contents[0]["text"]
            assert (
                hashlib.sha256(text.encode("utf-8")).hexdigest()
                == skill_md_entry["digest"][len("sha256:") :]
            )
            assert len(text.encode("utf-8")) == skill_md_entry["size"]

            # The base protocol is untouched by the union patch.
            root = await send_and_receive(_request(6, "tools/list", {}))
            assert isinstance(root, JSONRPCResponse)
            assert root.result["tools"]

            root = await send_and_receive(_request(7, "made/up", {}))
            assert isinstance(root, JSONRPCError)
        finally:
            await c2s_send.aclose()
            try:
                await asyncio.wait_for(server_task, timeout=5)
            except Exception:  # noqa: BLE001
                server_task.cancel()

    asyncio.run(_runner())
