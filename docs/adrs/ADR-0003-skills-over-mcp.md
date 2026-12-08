---
status: accepted
date: 2026-12-07
decision-makers: [joestump, joestump-agent]
related: [ADR-0001]
---

# ADR-0003: Serve Bundled Agent Skills over the Skills-over-MCP Extension

## Context and Problem Statement

The server's operating knowledge — Signal's no-markdown formatting rules, which
tool to reach for, attachment handling, the trust model — reaches clients today
as server instructions (channel mode), built-in prompts (`signal_style`,
`signal_reply`), and tool descriptions. Those arrive eagerly (always in context)
or on demand only when the client knows to ask. The MCP ecosystem has since
standardized a better delivery mechanism: the Skills extension
(`io.modelcontextprotocol/skills`, SEP-2640, Final) lets an MCP server publish
[Agent Skills](https://agentskills.io) — directories with a `SKILL.md` and
optional supporting files — alongside its tools. Hosts discover them with
`skills/list` / `skills/get`, verify content against per-file SHA-256 digests
and sizes, and load a `SKILL.md` lazily only when it is relevant. Claude and
Claude Code shipped client support in public beta on 2026-11-24
(https://claude.com/resources/articles/skills-over-mcp-tasks-and-more).

How should signal-mcp serve its operating guidance as MCP skills, given that
the server is pinned to `mcp` 1.x on `fastmcp` 3.x — a stack that predates
skills support in both libraries — and that client support beyond Claude is
still catching up?

## Decision Drivers

* **Guidance ships with the server**: skills should update with the tools they
  describe; a host that installs the server gets its guidance with nothing
  separate to install (the core promise of Skills over MCP).
* **Lazy loading**: formatting rules and workflows should not sit in every
  prompt; the extension loads a skill only when the model needs it.
* **Dependency discipline**: the repo deliberately pins `fastmcp<4` (the 4.0
  task-subsystem changes are "worth its own upgrade PR, not a version bump" —
  see pyproject.toml) and `mcp<2`. A solution requiring the 2.x stack would
  drag in an unrelated major upgrade.
* **Verifiable content**: hosts bind user approval to a skill's `resources`
  manifest, so the server must publish stable digests and sizes, and reads must
  serve bytes that match them.
* **Legacy-host interop**: a host without the extension must see harmless
  ordinary resources, and the base protocol must behave exactly as before.
* **Client reality**: Claude/Claude Code support the extension in beta today;
  Crush needs a fork change. The server side should not wait for either.

## Considered Options

* **Option 1**: Upgrade to `fastmcp` 4.2 / `mcp` 2.x and use the native skills
  support (fastmcp's `SkillCatalogProvider`; python-sdk#3485, merged for the
  2.x line but unreleased).
* **Option 2**: Implement the extension on the pinned stack: hand-rolled wire
  types, `skills/list` / `skills/get` request handlers, a capability
  advertisement merged over fastmcp's own, and concrete `skill://` resources —
  the approach the ext-skills implementations guide prescribes for stacks
  built before SDK support ships.
* **Option 3**: Status quo — keep guidance in instructions, prompts, and tool
  descriptions only.

## Decision Outcome

Chosen option: **Option 2 — implement SEP-2640 on the pinned stack**, because it
delivers the full extension contract without a major dependency upgrade, keeps
the guidance-ships-with-the-server property, and leaves Option 1 available as
its own future upgrade PR (at which point the hand-rolled wire types and the
request-union patch are replaced by the SDK's native `Skills` extension).
Option 3 fails the lazy-loading and nothing-to-install drivers.

Concretely:

1. **Bundled catalog**: skills live under `signal_mcp/_skills/<name>/` in Agent
   Skills format (`SKILL.md` with YAML frontmatter, optional supporting files),
   scanned once at startup and shipped in the wheel. The first skill is
   `signal-messaging`: plaintext formatting rules, tool choice, attachments,
   and the trust model. A skill over the SEP-2640 limits (512 files / 16 MiB)
   or with malformed frontmatter is skipped with a warning rather than served.
2. **Wire contract**: `skills/list` (single page, `resultType: "complete"`) and
   `skills/get` (one entry; `-32602` Invalid params for URIs the server does
   not serve, including non-`SKILL.md` URIs). Entries carry the complete
   `resources` manifest — every file with its `sha256:{hex}` digest and byte
   size — and results carry SEP-2549's `ttlMs` / `cacheScope` freshness hints
   (static catalog: 300 s, `public`). Pre-2026-07-28 clients ignore unknown
   result fields.
3. **Request routing on mcp 1.29**: the SDK validates every inbound request
   against the `ClientRequest` union and dispatches handlers by the validated
   type, so `skills/*` methods must join the union or draw INVALID_PARAMS
   before any handler runs. `signal_mcp.skills` replaces
   `mcp.types.ClientRequest` with an extended `RootModel`; both `ServerSession`
   and the server's request matcher read that name as a module attribute at
   call time, so the swap routes the two new methods while every base-protocol
   member keeps validating and matching unchanged. The patch is idempotent,
   commented as interim, and pinned by tests that prove the base protocol is
   untouched (`tools/list`, unknown-method errors, the full handshake).
4. **Capability advertisement**: merged into `capabilities.extensions` through
   a wrapper around fastmcp's `get_capabilities` — the same `extra="allow"`
   field fastmcp 3.4 already uses for its MCP Apps extension, so both survive.
   mcp 1.29 has no `server/discover`, so hosts observe the declaration in the
   `initialize` response; clients that probe `discover` first get the documented
   error-and-fall-back behavior (issue #45).
5. **Skill files as resources**: every file registers as a concrete
   `skill://<name>/<path>` resource; `SKILL.md` carries its frontmatter
   name/description and `text/markdown`. Hosts without the extension see
   ordinary resources (exactly what the spec intends), and reads serve the same
   bytes the manifest digests, so host-side verification passes.
6. **`directoryRead` is not implemented** (optional in the extension): the
   manifest is complete, so directory listing adds nothing for static skills.
   Revisit if dynamically generated skills ever land.

### Consequences

* Good, because hosts with the extension get verifiable, lazily loaded guidance
  that updates with the server, with zero user install steps.
* Good, because hosts without it are unaffected: the skills are ordinary
  `skill://` resources, and the existing instructions/prompt paths keep working.
* Good, because the base protocol is provably untouched — the union patch is
  covered by wire-level tests, including the unknown-method regression from
  issue #45.
* Bad, because the request-union patch reaches into SDK internals
  (`mcp.types.ClientRequest`). It is guarded, tested, and documented as interim;
  it must be deleted when the repo takes the deferred mcp 2.x / fastmcp 4.x
  upgrade, where the SDK ships `Skills` natively.
* Bad, because mcp 1.29 cannot negotiate the 2026-07-28 protocol revision:
  clients see the extension over an older revision. Extension methods are
  version-independent, so this works with beta clients, but it caps how much of
  the modern spec surface the server can offer until the upgrade.
* Neutral, because client support is uneven: Claude/Claude Code honor the
  extension in beta; Crush support is a follow-up PR against the
  joestump-agent/crush fork. Until then Crush users get the skills as ordinary
  resources plus the existing prompts.