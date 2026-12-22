---
sidebar_position: 4
description: Push incoming Signal messages to Claude in real time without polling
---

# Claude Channel Mode

Channel mode is a powerful integration with [Claude Code](https://code.claude.com/) and [Crush](https://github.com/charmbracelet/crush) that pushes incoming Signal messages directly to your agent as they arrive — no polling required.

## How it works

Instead of Claude calling `receive_message` in a loop, the MCP server runs a background task that watches the signal-cli daemon's message queue. When a new message arrives, it's immediately forwarded to Claude via the `notifications/claude/channel` MCP notification.

This page covers the classic single-agent, stdio deployment. When **several agents** share one signal-cli daemon, run one central server over HTTP instead so replies reach the agent that sent the message — see [Reply Routing](./reply-routing).

Emoji reactions are forwarded as their own channel events: react to one of the agent's messages from your phone and it sees a body like `[reaction: 👍 to message 1744185565466 from +15551234567]` (or `[reaction removed: …]` when you withdraw one), with the emoji and the reacted-to message's timestamp/author also in the notification `meta`. Reactions respect the trusted-sender gate, never trigger a read receipt, and are not subject to `--prefix` filtering (they carry no text to match).

```mermaid
flowchart LR
    phone["Phone"]
    signal["Signal<br/>servers"]
    daemon["signal-cli<br/>daemon"]
    mcp["Signal MCP"]
    agent["Agent<br/>(Claude / Crush)"]

    phone ==> signal ==> daemon ==> mcp
    mcp ==>|"notifications/claude/channel"| agent
    mcp -.->|"sendReceipt · only with --auto-read"| daemon

    classDef phone fill:#cabcf6,stroke:#7c96f5,stroke-width:2px,color:#17171b;
    classDef plain fill:#f2f2f5,stroke:#c9c9d1,stroke-width:2px,color:#2b2b31;
    classDef hero fill:#3b45fd,stroke:#212ab0,stroke-width:2px,color:#ffffff;
    classDef agent fill:#e3e8fe,stroke:#3b45fd,stroke-width:2px,color:#17171b;

    class phone phone;
    class signal,daemon plain;
    class mcp hero;
    class agent agent;
```

Claude sees the message as a `<channel>` tag in its conversation context (Crush does the same) and can respond immediately using the `send` or `send_message_to_user` tools.

## Enabling channel mode

Add the `--channel` flag (or set the `SIGNAL_CHANNEL` environment variable):

```bash
signal-mcp --operator YOUR_PHONE_NUMBER --channel
```

Or in your MCP config (`~/.claude.json` or `.mcp.json`):

```json
{
  "mcpServers": {
    "signal": {
      "type": "stdio",
      "command": "signal-mcp",
      "args": [
        "--operator",
        "+15551234567",
        "--channel"
      ],
      "env": {
        "SIGNAL_MCP_CHANNEL": "1"
      }
    }
  }
}
```

Then start Claude Code with the channel loaded:

```bash
claude --dangerously-load-development-channels server:signal
```

Send a **Note to Self** on Signal from your phone. Your agent will see it arrive in real time.

## Trusted senders (inbound gating)

Channel mode pushes message text straight into your agent's context, so inbound gating is **deny-by-default**: with no trusted senders configured, only messages whose envelope `source` equals `--operator` — your own number, e.g. Note to Self — are forwarded. Anything else is dropped with a log line: no notification, no read receipt.

To let other people through, configure the allowlist with the repeatable `--trusted-sender` flag or the comma-separated `SIGNAL_MCP_TRUSTED_SENDERS` environment variable:

```bash
signal-mcp --operator +15551234567 --channel \
    --trusted-sender +15551234567 \
    --trusted-sender +15555550101
```

Or in your MCP config:

```json
{
  "env": {
    "SIGNAL_MCP_TRUSTED_SENDERS": "+15551234567,+15555550101"
  }
}
```

Once configured, the list is exhaustive — include your own number if you still want Note to Self forwarded.

The check always applies to the message **author** (the envelope `source`), never the group id: membership in a group — even an allowlisted one — cannot be used to inject prompts.

In normal (polling) mode the same filter applies to `receive_message`, but only when trusted senders are configured — unconfigured polling is unchanged.

## Read receipts (`--auto-read`)

Channel mode does **not** mark forwarded messages as read unless you turn it on. A read receipt sent from signal-cli is synced to the account's other linked devices (signal-cli 0.14.x), so when the daemon is linked to **your own number** every receipt marks the message read on your phone, and the phone then skips the notification. A session that is not really listening still triggers one, and you miss messages you never saw.

Neither Claude Code nor Crush tells the server whether it consumes channel events. Both opt a server in on the client side (`--dangerously-load-development-channels server:signal`, `--channels signal`), send the same `initialize` either way, and silently drop events from a server they did not opt in. So a stdio write proves nothing, and the default is off.

| Mode | Behaviour |
|------|-----------|
| `off` *(default)* | Never send a read receipt automatically. The agent can still call [`mark_read`](./tools#mark_read) for a message it actually handled. |
| `client` | Send one only when the receiving client declared `capabilities.experimental["claude/channel"]` in its `initialize` request. No shipping client declares this yet, so today this behaves like `off` for Claude Code and Crush. |
| `on` | Send one for every delivered message: you vouch that the client consumes channel events. Use it only when no person's phone shares the account, such as an agent with its own Signal number. |

```bash
signal-mcp --operator +15551234567 --account +15555550100 --channel --auto-read on
```

Or via environment variable (`1`/`true`/`yes` mean `on`, `0`/`false`/`no` mean `off`):

```json
{
  "env": {
    "SIGNAL_MCP_AUTO_READ": "client"
  }
}
```

Whatever the mode, a receipt goes out only after the client has finished `initialize`, at most once per message, and never for reactions, sync-sent messages, or messages dropped by the sender or prefix filters. Over HTTP (`--transport http`), `client` mode checks each session that actually received the event. On startup and at `initialize` the server logs the mode and whether the client declared the capability, so `signal-mcp` logs show why a message was or was not marked read.

## Prefix filtering

If you use Note to Self for things other than Claude, set a prefix so only tagged messages are forwarded. The prefix is stripped before delivery:

```bash
signal-mcp --operator YOUR_PHONE_NUMBER --channel --prefix cc
```

Or via environment variable:

```json
{
  "env": {
    "SIGNAL_MCP_PREFIX": "cc"
  }
}
```

With the prefix set to `cc`:

- **"cc what's the weather"** → forwarded as "what's the weather"
- **"buy milk"** → silently ignored

Matching is case-insensitive.

## Message format

Incoming messages arrive in Claude's context as `<channel>` tags:

```xml
<channel source="signal" sender="+15551234567" group="group-id-here==">
  Message body text here
</channel>
```

| Attribute | Description |
|-----------|-------------|
| `source` | Always `signal` |
| `sender` | The Signal phone number of the sender |
| `group` | Present only for group messages (the group's internal ID) |

## Replies and quoted messages

When the operator replies to one of the agent's messages, the notification `meta` also carries `in_reply_to_timestamp` (the quoted message's Signal timestamp), `in_reply_to_author`, and `in_reply_to_text` (a short preview of the quoted message). A reply whose `in_reply_to_author` equals the account number is a reply to one of your own messages. Notifications for messages that are not replies carry none of these keys.

## Mentions

A message that @-mentions someone arrives with each mention written into the body where it stood, as `@[<uuid>]` (or `@[name]` where a display name is known), instead of the replacement character Signal puts there; `meta.mentions` lists those mentions in body order. To mention someone in a reply, write the same `@[<uuid>]` form where the mention should read and it is delivered as a real Signal mention. See [Mentions](tools.md#mentions) for the send-side details.

## Reply tools

Agents have two ways to respond:

1. **`send`** — sends to the channel operator's phone (the `--operator` number). Use when the agent proactively wants to notify you.
2. **`send_message_to_user`** — sends to any phone number. Use when replying to a specific sender from a channel message.

## Security considerations

- The channel server runs locally and communicates over stdio — no network exposure for the MCP protocol itself.
- signal-cli as a linked device receives everything your phone receives, so inbound messages are gated on the **trusted senders** allowlist (see above). In channel mode this is deny-by-default: with nothing configured, only your own messages (`--operator`) reach the agent.
- Use **prefix filtering** on top of sender gating to limit *which* of the trusted messages reach Claude — the prefix filters content, the allowlist filters identity.
- Leave **`--auto-read` off** when the daemon is linked to a person's own number: every automatic receipt marks the message read on their phone and silences its notification. See [Read receipts](#read-receipts---auto-read).
