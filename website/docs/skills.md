---
sidebar_position: 6
---

# Agent Skills

signal-mcp bundles [Agent Skills](https://agentskills.io) and serves them over
the [Skills-over-MCP extension](https://modelcontextprotocol.io/extensions/skills/overview)
(`io.modelcontextprotocol/skills`). MCP hosts that implement the extension
discover the server's skills with `skills/list`, verify each file against its
SHA-256 digest and byte size, and load a skill lazily — the guidance enters
context only when the model needs it, and it ships with the server it
describes, so there is nothing to install separately.

## What ships

| Skill | URI | Teaches |
|-------|-----|---------|
| `signal-messaging` | `skill://signal-messaging/SKILL.md` | Signal's plaintext formatting rules, tool choice, attachments, the trust model |

Skills are directories under `signal_mcp/_skills/` in the installed package
and update with the server release. A skill is a directory with a `SKILL.md`
(YAML frontmatter: `name`, `description`) plus any supporting files; a skill
over the extension's limits (512 files / 16 MiB) or with malformed
frontmatter is skipped at startup rather than served.

## Client support

- **Claude and Claude Code**: supported in public beta — on by default for
  Pro/Max/Ultra plans, available to Team once an admin enables it.
- **Hosts without the extension**: skill files are ordinary `skill://`
  resources. They appear in `resources/list` and read through
  `resources/read` like any other resource; nothing breaks, and the existing
  prompts and channel-mode instructions keep working unchanged.

## How the server implements it

The server declares `io.modelcontextprotocol/skills` in its capabilities and
implements `skills/list` and `skills/get`. Each entry carries the skill's
complete manifest — every file with its `sha256:{hex}` digest and byte size —
so a host can verify any later `resources/read` against the entry the user
approved, and re-fetch with `skills/get` when a digest stops matching.
Results carry `resultType: "complete"` plus the SEP-2549 freshness hints
(`ttlMs`, `cacheScope`); the catalog is static for the life of the process,
so the hints are generous and scoped `public`.

The optional `resources/directory/read` is not implemented: manifests are
complete, so listing a skill's directories adds nothing for static skills.

## Reference

- [Skills-over-MCP extension spec](https://modelcontextprotocol.io/extensions/skills/overview)
- [Agent Skills specification](https://agentskills.io/specification)
- [ADR-0003](https://github.com/joestump/signal-mcp/blob/main/docs/adrs/ADR-0003-skills-over-mcp.md)