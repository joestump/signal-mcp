"""Skills extension: publish bundled Agent Skills over MCP (SEP-2640).

Skills over MCP lets this server ship usage guidance alongside its tools:
each skill is a directory with a ``SKILL.md`` (Agent Skills format) plus
optional supporting files, bundled under :mod:`signal_mcp._skills`. The
server declares the ``io.modelcontextprotocol/skills`` extension in its
capabilities, answers ``skills/list`` and ``skills/get``, and serves every
skill file as an ordinary ``skill://`` resource through ``resources/read``,
so hosts that implement the extension can discover, verify (SHA-256 digest
and size per file), and load skills lazily while hosts that don't simply
see resources.

The pinned stack (``mcp`` 1.x on ``fastmcp`` 3.x) predates skills support
in both libraries — the Python SDK merged it for its 2.x line
(python-sdk#3485) and fastmcp shipped a catalog provider in 4.2 — so this
module registers the extension the way the ext-skills implementations
guide describes for pre-release stacks: request handlers keyed by
locally-defined wire types, a capability advertisement merged over
fastmcp's own, and one bounded patch of the SDK's request union (see
:func:`_install_request_types`). When this repo upgrades to the mcp 2.x /
fastmcp 4.x stack, the patch and the hand-rolled wire types should give
way to the SDK's native ``Skills`` extension.

# @joestump-agent 12/07/2026 - Initial implementation of the Skills extension.
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from fastmcp import FastMCP
from fastmcp.resources import ResourceContent, ResourceResult
from mcp import types as mcp_types
from mcp.shared.exceptions import McpError
from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from mcp.types import (
    INVALID_PARAMS,
    ErrorData,
    PaginatedRequestParams,
    Request,
    RequestParams,
)

logger = logging.getLogger(__name__)

SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"
"""Extension identifier advertised under the server capabilities' ``extensions``."""

SKILL_URI_SCHEME = "skill"

SKILL_MD = "SKILL.md"

# SEP-2640 per-skill limits. Both are SHOULD NOT thresholds for servers: a
# skill over either limit is not guaranteed loadable by any conforming host,
# so the catalog skips it (with a warning) rather than serving it.
MAX_RESOURCES_PER_SKILL = 512
MAX_TOTAL_SIZE = 16 * 1024 * 1024

# Freshness hints on skills/list and skills/get results (SEP-2549's
# CacheableResult). The bundled catalog is static for the lifetime of the
# process and identical for every client, hence a generous TTL and a public
# cache scope. mcp 1.29 has no CacheableResult base, so the fields are
# declared here; pre-2026-07-28 clients ignore unknown result fields.
LIST_TTL_MS = 300_000
CACHE_SCOPE: Literal["public", "private"] = "public"

_BUNDLED_SKILLS_DIR = Path(__file__).resolve().parent / "_skills"

_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# Wire types (SEP-2640)
# ---------------------------------------------------------------------------


class SkillResource(BaseModel):
    """One file in a skill's manifest: ``{uri, digest, size}``."""

    uri: str
    digest: str
    size: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_digest(self) -> SkillResource:
        if not _DIGEST_RE.fullmatch(self.digest):
            raise ValueError(
                f"invalid SHA-256 digest {self.digest!r}; "
                "expected 'sha256:' + 64 lowercase hex characters"
            )
        return self


class Skill(BaseModel):
    """An entry returned by ``skills/list`` and ``skills/get``.

    Self-validates SEP-2640 conformance on construction: the frontmatter
    ``name`` matches the URI's final segment and the Agent Skills naming
    rules, the description is present, and an array ``resources`` lists
    every file of the skill exactly once, ``SKILL.md`` included, with no
    traversal segments.
    """

    model_config = ConfigDict(populate_by_name=True)

    uri: str
    frontmatter: dict[str, Any]
    resources: list[SkillResource] | Literal["dynamic"]
    meta: dict[str, Any] | None = Field(default=None, alias="_meta")

    @model_validator(mode="after")
    def _check_conformance(self) -> Skill:
        name = skill_name_from_uri(self.uri)
        fm_name = self.frontmatter.get("name")
        if (
            not isinstance(fm_name, str)
            or not _NAME_RE.fullmatch(fm_name)
            or len(fm_name) > 64
            or fm_name != name
        ):
            raise ValueError(
                f"skill {self.uri!r} frontmatter name must be 1-64 lowercase, "
                f"digits, or hyphens and match the URI name {name!r}"
            )
        description = self.frontmatter.get("description")
        if not isinstance(description, str) or not 1 <= len(description) <= 1024:
            raise ValueError(
                f"skill {self.uri!r} frontmatter description must contain "
                "1 to 1024 characters"
            )
        if self.resources == "dynamic":
            return self
        seen: set[str] = set()
        for resource in self.resources:
            _check_resource_in_skill(self.uri, resource.uri)
            if resource.uri in seen:
                raise ValueError(
                    f"skill {self.uri!r} lists resource {resource.uri!r} more than once"
                )
            seen.add(resource.uri)
        if self.uri not in seen:
            raise ValueError(
                f"skill {self.uri!r} resources does not include its own {SKILL_MD}"
            )
        return self


class ListSkillsResult(BaseModel):
    """Result of ``skills/list``: the full catalog on one page."""

    model_config = ConfigDict(populate_by_name=True)

    result_type: Literal["complete"] = Field(default="complete", alias="resultType")
    skills: list[Skill]
    ttl_ms: int = Field(default=LIST_TTL_MS, alias="ttlMs")
    cache_scope: Literal["public", "private"] = Field(
        default=CACHE_SCOPE, alias="cacheScope"
    )


class GetSkillResult(BaseModel):
    """Result of ``skills/get``: one skill's entry."""

    model_config = ConfigDict(populate_by_name=True)

    result_type: Literal["complete"] = Field(default="complete", alias="resultType")
    skill: Skill
    ttl_ms: int = Field(default=LIST_TTL_MS, alias="ttlMs")
    cache_scope: Literal["public", "private"] = Field(
        default=CACHE_SCOPE, alias="cacheScope"
    )


class ListSkillsParams(PaginatedRequestParams):
    """Parameters for ``skills/list`` (pagination accepted, catalog is one page)."""


class GetSkillParams(RequestParams):
    """Parameters for ``skills/get``."""

    uri: str


class SkillsListRequest(Request[ListSkillsParams | None, Literal["skills/list"]]):
    """Inbound ``skills/list`` request."""

    method: Literal["skills/list"] = "skills/list"
    params: ListSkillsParams | None = None


class SkillsGetRequest(Request[GetSkillParams, Literal["skills/get"]]):
    """Inbound ``skills/get`` request."""

    method: Literal["skills/get"] = "skills/get"
    params: GetSkillParams


def skill_name_from_uri(uri: str) -> str:
    """Return the skill ``name`` encoded in a ``SKILL.md`` resource URI.

    Per SEP-2640 Resource Mapping the final ``<skill-path>`` segment equals
    the skill's ``name``; for a bare ``skill://<name>/SKILL.md`` (no
    organizational prefix) that segment is the authority.

    Raises:
        ValueError: If *uri* is not an absolute URI ending in ``/SKILL.md``.
    """
    parts = urlsplit(uri)
    if not parts.scheme or parts.query or parts.fragment:
        raise ValueError(f"skill URI {uri!r} is not a valid absolute resource URI")
    if not parts.path.endswith(f"/{SKILL_MD}"):
        raise ValueError(f"skill URI {uri!r} must end in /{SKILL_MD}")
    directory = parts.path[: -len(f"/{SKILL_MD}")].strip("/")
    if directory:
        name = directory.rsplit("/", 1)[-1]
    else:
        name = parts.hostname or ""
    if not name:
        raise ValueError(f"skill URI {uri!r} has no skill name")
    return name


def _check_resource_in_skill(skill_uri: str, resource_uri: str) -> None:
    """Raise ``ValueError`` unless *resource_uri* names a file under the skill."""
    skill_parts = urlsplit(skill_uri)
    resource_parts = urlsplit(resource_uri)
    if not resource_parts.scheme or resource_parts.query or resource_parts.fragment:
        raise ValueError(f"resource URI {resource_uri!r} is invalid")
    if resource_uri.endswith("/"):
        raise ValueError(f"resource URI {resource_uri!r} names a directory, not a file")
    if (
        skill_parts.scheme != resource_parts.scheme
        or skill_parts.netloc != resource_parts.netloc
    ):
        raise ValueError(
            f"resource URI {resource_uri!r} is outside the skill root {skill_uri!r}"
        )
    root = skill_parts.path[: -len(f"/{SKILL_MD}")]
    if resource_parts.path != skill_parts.path and not resource_parts.path.startswith(
        root + "/"
    ):
        raise ValueError(
            f"resource URI {resource_uri!r} is outside the skill root {skill_uri!r}"
        )
    if any(segment in (".", "..") for segment in resource_parts.path.split("/")):
        raise ValueError(f"resource URI {resource_uri!r} contains a traversal segment")


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BundledSkillFile:
    """One file of a bundled skill, with its resource URI and integrity data."""

    relative_path: str
    uri: str
    digest: str
    size: int


@dataclass(frozen=True)
class BundledSkill:
    """A skill directory loaded from the catalog root."""

    directory: Path
    name: str
    frontmatter: dict[str, Any]
    files: tuple[BundledSkillFile, ...]

    @property
    def uri(self) -> str:
        return f"{SKILL_URI_SCHEME}://{self.name}/{SKILL_MD}"


class SkillCatalog:
    """Reads bundled skill directories into SEP-2640 entries.

    The catalog is scanned once at load time; skill files never change while
    the server runs (they ship with the package), so the digests published
    by ``skills/list`` and ``skills/get`` stay valid for every subsequent
    ``resources/read`` — which is exactly the consistency a host verifies
    content against.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._skills: list[BundledSkill] = []

    @property
    def skills(self) -> tuple[BundledSkill, ...]:
        return tuple(self._skills)

    def load(self) -> None:
        """Scan the catalog root, skipping malformed or over-limit skills."""
        self._skills = []
        if not self._root.is_dir():
            logger.warning(
                "skills catalog root %s does not exist; serving no skills", self._root
            )
            return
        for entry in sorted(self._root.iterdir()):
            if not entry.is_dir() or entry.name.startswith((".", "__")):
                continue
            try:
                skill = self._load_skill(entry)
            except ValueError as exc:
                logger.warning("skipping skill %s: %s", entry.name, exc)
                continue
            self._skills.append(skill)
        logger.info("loaded %d skill(s) from %s", len(self._skills), self._root)

    def get(self, uri: str) -> BundledSkill | None:
        """Return the skill whose ``SKILL.md`` is *uri*, else ``None``."""
        for skill in self._skills:
            if skill.uri == uri:
                return skill
        return None

    def entry(self, skill: BundledSkill) -> Skill:
        """Render the SEP-2640 entry for *skill*."""
        return Skill(
            uri=skill.uri,
            frontmatter=dict(skill.frontmatter),
            resources=[
                SkillResource(uri=f.uri, digest=f.digest, size=f.size)
                for f in skill.files
            ],
        )

    def read_file(self, skill: BundledSkill, skill_file: BundledSkillFile) -> bytes:
        """Return the raw bytes of one of the skill's files."""
        return (skill.directory / skill_file.relative_path).read_bytes()

    def _load_skill(self, directory: Path) -> BundledSkill:
        skill_md = directory / SKILL_MD
        if not skill_md.is_file():
            raise ValueError(f"no {SKILL_MD} at the skill root")
        text = skill_md.read_text(encoding="utf-8")
        frontmatter = _parse_frontmatter(text)
        if frontmatter is None:
            raise ValueError(f"{SKILL_MD} does not begin with a YAML frontmatter block")
        name = frontmatter.get("name")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or len(name) > 64:
            raise ValueError(
                f"frontmatter name {name!r} violates the Agent Skills naming rules"
            )
        if name != directory.name:
            raise ValueError(
                f"frontmatter name {name!r} does not match the directory name {directory.name!r}"
            )
        description = frontmatter.get("description")
        if not isinstance(description, str) or not 1 <= len(description) <= 1024:
            raise ValueError(
                "frontmatter description must contain 1 to 1024 characters"
            )

        files: list[BundledSkillFile] = []
        total_size = 0
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(directory).as_posix()
            if any(part.startswith((".", "__")) for part in relative.split("/")):
                continue
            data = path.read_bytes()
            total_size += len(data)
            files.append(
                BundledSkillFile(
                    relative_path=relative,
                    uri=f"{SKILL_URI_SCHEME}://{name}/{relative}",
                    digest=f"sha256:{hashlib.sha256(data).hexdigest()}",
                    size=len(data),
                )
            )
        if len(files) > MAX_RESOURCES_PER_SKILL:
            raise ValueError(
                f"skill has {len(files)} files, over the {MAX_RESOURCES_PER_SKILL}-file limit"
            )
        if total_size > MAX_TOTAL_SIZE:
            raise ValueError(
                f"skill totals {total_size} bytes, over the {MAX_TOTAL_SIZE}-byte limit"
            )
        return BundledSkill(
            directory=directory,
            name=name,
            frontmatter=frontmatter,
            files=tuple(files),
        )


def _parse_frontmatter(text: str) -> dict[str, Any] | None:
    """Parse a leading ``---`` YAML frontmatter block, else ``None``."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            break
    else:
        return None
    try:
        data = yaml.safe_load("\n".join(lines[1:index]))
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register_skills(mcp: FastMCP, catalog_root: Path | None = None) -> SkillCatalog:
    """Wire the Skills extension into *mcp* and return the loaded catalog.

    Registers the ``skills/list`` and ``skills/get`` request handlers,
    advertises the extension in the server capabilities, and registers
    every skill file as a concrete ``skill://`` resource so ``resources/read``
    serves it with the declared MIME type.
    """
    catalog = SkillCatalog(
        catalog_root if catalog_root is not None else _BUNDLED_SKILLS_DIR
    )
    catalog.load()

    _install_request_types()
    low = mcp._mcp_server
    _advertise_extension(low)

    list_handler: Callable[..., Awaitable[Any]] = _make_list_handler(catalog)
    get_handler: Callable[..., Awaitable[Any]] = _make_get_handler(catalog)
    low.request_handlers[SkillsListRequest] = list_handler
    low.request_handlers[SkillsGetRequest] = get_handler

    _register_file_resources(mcp, catalog)
    return catalog


def _install_request_types() -> None:
    """Teach ``mcp.types.ClientRequest`` about the skills request types.

    mcp 1.29 validates every inbound request against the ``ClientRequest``
    union and dispatches handlers by the validated type, so a method outside
    the union draws an INVALID_PARAMS error before any handler sees it —
    the same path that answers ``server/discover`` probes (see
    tests/test_unknown_method.py). ``ServerSession`` reads
    ``mcp.types.ClientRequest`` as a module attribute at construction time,
    and the server's request matcher reads it the same way, so replacing the
    attribute with an extended ``RootModel`` routes ``skills/list`` and
    ``skills/get`` to the handlers registered in :func:`register_skills`
    while every base-protocol member keeps validating and matching exactly
    as before.
    """
    current = mcp_types.ClientRequest
    if getattr(current, "_signal_mcp_skills_extended", False):
        return
    extended = RootModel[
        mcp_types.ClientRequestType | SkillsListRequest | SkillsGetRequest
    ]
    setattr(extended, "_signal_mcp_skills_extended", True)
    setattr(mcp_types, "ClientRequest", extended)


def _advertise_extension(low: Any) -> None:
    """Merge the skills extension into the capabilities fastmcp advertises.

    fastmcp 3.4 computes ``ServerCapabilities`` from registered components
    and already merges its own MCP Apps extension through the
    ``extra="allow"`` ``extensions`` field; SEP-2640 advertises through the
    same field, so this wrapper runs after fastmcp's own merge and both
    survive. mcp 1.29 has no ``server/discover``; hosts observe the
    declaration in the ``initialize`` response and fall back to it when a
    discover probe is rejected (the documented behavior since issue #45).
    """
    original = low.get_capabilities

    def get_capabilities(
        notification_options: Any, experimental_capabilities: Any
    ) -> Any:
        capabilities = original(notification_options, experimental_capabilities)
        existing = (capabilities.model_extra or {}).get("extensions")
        extensions = dict(existing) if isinstance(existing, dict) else {}
        if SKILLS_EXTENSION_ID in extensions:
            return capabilities
        return capabilities.model_copy(
            update={"extensions": {**extensions, SKILLS_EXTENSION_ID: {}}}
        )

    setattr(low, "get_capabilities", get_capabilities)


def _make_list_handler(
    catalog: SkillCatalog,
) -> Callable[[SkillsListRequest], Awaitable[ListSkillsResult]]:
    async def handle_list_skills(request: SkillsListRequest) -> ListSkillsResult:
        # Pagination is accepted and ignored: the bundled catalog is a
        # single page by construction and the result is marked complete.
        return ListSkillsResult(
            skills=[catalog.entry(skill) for skill in catalog.skills]
        )

    return handle_list_skills


def _make_get_handler(
    catalog: SkillCatalog,
) -> Callable[[SkillsGetRequest], Awaitable[GetSkillResult]]:
    async def handle_get_skill(request: SkillsGetRequest) -> GetSkillResult:
        uri = request.params.uri
        try:
            skill_name_from_uri(uri)
        except ValueError as exc:
            raise McpError(ErrorData(code=INVALID_PARAMS, message=str(exc))) from exc
        skill = catalog.get(uri)
        if skill is None:
            raise McpError(
                ErrorData(code=INVALID_PARAMS, message=f"unknown skill: {uri}")
            )
        return GetSkillResult(skill=catalog.entry(skill))

    return handle_get_skill


def _register_file_resources(mcp: FastMCP, catalog: SkillCatalog) -> None:
    """Register every skill file as a concrete ``skill://`` resource.

    Concrete registrations (rather than one URI template) keep each file's
    declared name, description, and MIME type exact, and make skill files
    visible in ``resources/list`` — intentional: to a host that does not
    implement the extension, ``skill://`` resources are ordinary resources,
    and the extension's ``skills/list`` remains the authoritative record of
    which ones are skills.
    """
    for skill in catalog.skills:
        for skill_file in skill.files:
            _register_one_file_resource(mcp, catalog, skill, skill_file)


def _register_one_file_resource(
    mcp: FastMCP,
    catalog: SkillCatalog,
    skill: BundledSkill,
    skill_file: BundledSkillFile,
) -> None:
    is_skill_md = skill_file.relative_path == SKILL_MD
    mime_type = _mime_type_for(skill_file.relative_path)
    name = skill.name if is_skill_md else Path(skill_file.relative_path).name
    description = skill.frontmatter.get("description") if is_skill_md else None

    @mcp.resource(
        skill_file.uri,
        name=name,
        description=description,
        mime_type=mime_type,
    )
    async def read_skill_file() -> ResourceResult:
        data = catalog.read_file(skill, skill_file)
        try:
            content: str | bytes = data.decode("utf-8")
        except UnicodeDecodeError:
            content = data
        return ResourceResult([ResourceContent(content=content, mime_type=mime_type)])

    return None


def _mime_type_for(relative_path: str) -> str:
    if relative_path == SKILL_MD:
        return "text/markdown"
    guessed, _ = mimetypes.guess_type(relative_path)
    return guessed or "application/octet-stream"
