"""Claude Channel mode: real-time push of Signal messages to Claude.

Instead of requiring Claude to poll ``receive_message``, channel mode runs a
background forwarder that reads messages from the signal-cli daemon and pushes
them as ``notifications/claude/channel`` JSON-RPC notifications over stdio.
"""

import asyncio
import contextlib
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, NamedTuple

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from mcp.types import (
    ClientCapabilities,
    InitializeRequest,
    InitializeResult,
    JSONRPCMessage,
    JSONRPCNotification,
    Notification,
    NotificationParams,
)
from pydantic import ConfigDict

from signal_mcp import s3
from signal_mcp.config import config, is_trusted_sender
from signal_mcp.history import conversation_key
from signal_mcp.parse import Attachment, MessageResponse
from signal_mcp.prompts import SIGNAL_FORMATTING_RULES
from signal_mcp.routing import (
    Dispatch,
    get_route_table,
    get_session_registry,
    resolve_recipients,
)
from signal_mcp.rpc import SignalCLIError, get_client
from signal_mcp.tools import _send_receipt, mcp

logger = logging.getLogger(__name__)

CHANNEL_INSTRUCTIONS = (
    """\
This is a Signal messaging channel. The user can message you from their phone
via Signal, and you can message them back.

Inbound messages from Signal arrive as <channel source="signal" sender="..." \
sender_name="..." group="...">. The body text is the content.
The notification's ``meta`` object carries the conversation counterparty's
Signal identifier as ``sender`` (use it as ``user_id`` for
``send_message_to_user``), ``sender_name`` when known, ``group`` when set, and
``timestamp`` — the inbound message's Signal timestamp.
``sender`` is always the identifier to reply to, never merely the envelope
author. When the operator sends something from their phone or another linked
device, that syncs to this server with the account's own number as the
envelope author; ``meta`` then carries ``sync_sent: "true"`` and an ``author``
field with that account number, while ``sender`` holds the person the operator
was actually talking to. Reply and react to ``sender`` — using ``author`` would
send the answer to the operator's own Note-to-Self thread instead of to the
conversation it belongs in.
To react to a message instead of replying in words, call
send_reaction_to_user with user_id=sender, target_author=sender and
target_timestamp=timestamp — or, when group is set,
send_reaction_to_group with group_id=group and the same target_author and
target_timestamp. Both reaction tools require target_author and
target_timestamp to identify the message being reacted to; omitting or
guessing them attaches the reaction to nothing and the user sees no change.
When ``author`` is present (a sync-sent event), pass ``author`` as
target_author rather than ``sender`` — the operator wrote that message, so it
is their number that identifies it — while user_id/group_id still take
``sender``/``group``. A reaction whose target_author does not match the real
author of target_timestamp's message attaches to nothing.
Messages may carry file attachments, delivered as annotation lines in the
body like [attachment: /path/to/file (image/jpeg, 245 KB)]. The path is a
local file — open it with your Read tool (images render natively). When S3
storage is enabled the annotation instead carries a presigned URL, like
[attachment: https://host/bucket/key?... (image/jpeg, 245 KB)]: download it to
a scratch directory and then read the file. The URL is short-lived, so fetch
it promptly. A line noting "file not available locally" means only the
metadata is known.
Emoji reactions arrive as their own channel events with a body like
[reaction: 👍 to message 1744185565466 from +15551234567] (or
[reaction removed: ...] when the sender withdraws one). Their meta carries
``reaction`` (the emoji), ``reaction_target_timestamp`` and
``reaction_target_author`` identifying the message that was reacted to, and
``reaction_removed: "true"`` when the sender withdrew it. On a reaction event
``timestamp`` is the reaction's own timestamp, NOT the reacted-to message's:
to react back, pass ``reaction_target_timestamp`` as target_timestamp and
``reaction_target_author`` as target_author. Using ``timestamp`` here points
at a message that does not exist and the reaction silently goes nowhere.
When reaction_target_author is your own account, the user reacted to one of
YOUR messages. Reactions are lightweight feedback: treat 👍-style reactions as
acknowledgement, and do not send a reply unless the reaction calls for one.
Use send_message_to_user with the sender attribute as user_id to reply to a
direct message. When the group attribute is set the message came from a group:
reply with send_message_to_group passing group as group_id, so the answer lands
in the group rather than as a direct message to its author.
Use send to proactively message the operator's phone (no phone number needed).
Every inbound message MUST be acknowledged immediately, before any work
begins — silence until the finished answer arrives is never acceptable. The
lightweight default is an emoji reaction to the sender's message (the
reaction tools above; the notification's meta carries the target_author and
timestamp they need). For a message that carries real work — a task, a
question, a request — pair the reaction with a brief text acknowledgement
naming what is being started, then send the real reply when the work lands.
An acknowledgement is never a substitute for the eventual answer.
Replies carry extra meta keys: ``in_reply_to_timestamp`` (the quoted
message's Signal timestamp), ``in_reply_to_author``, and
``in_reply_to_text`` (a short preview of the quoted message). When
``in_reply_to_author`` equals the account number, the operator is replying
to one of this account's own earlier messages — yours or a sibling agent's.
A message that @-mentions someone carries each mention written as
``@[uuid]`` (or ``@[name]`` where a display name is known) exactly where the
mentioned account stood in the body, and ``meta.mentions`` lists those
mentions in body order. To mention someone in a message you send, write that
same ``@[uuid]`` form in the text and it is delivered as a real Signal
mention.
When the user asks to see messages or conversation threads, read the A2UI
chat-surface resources: signal://conversations/a2ui lists buffered
conversations, and signal://conversation/{id}/a2ui renders one thread as
two-sided chat bubbles. Group ids are base64 and may contain / and =, so
they must be percent-encoded in the URI. These surfaces show this server
instance's in-memory view since it started — they are not an archive; the
phone is the complete record.

"""
    + SIGNAL_FORMATTING_RULES
)

_SIZE_UNITS = ("B", "KB", "MB", "GB", "TB")

# Channel forwarder resilience knobs. The forwarder blocks in next_message for
# up to _RECEIVE_TIMEOUT (a daemon disconnect wakes it sooner via the queue
# sentinel). When the daemon is unreachable it retries with exponential backoff
# from _INITIAL_BACKOFF up to _MAX_BACKOFF, so the channel survives a daemon
# that is down at startup or restarts mid-session.
_RECEIVE_TIMEOUT = 3600.0
_INITIAL_BACKOFF = 1.0
_MAX_BACKOFF = 30.0

# The experimental capability a channel server declares to be a channel. A
# client may declare the same key in its OWN initialize capabilities to say
# it consumes notifications/claude/channel; that declaration is the only
# signal ``--auto-read client`` trusts. Neither Claude Code (2.1.x) nor Crush
# sends it today: both opt a server in on the client side
# (--dangerously-load-development-channels / --channels), send an identical
# initialize either way, and silently drop events from a server they did not
# opt in. A stdio write is therefore no evidence that anyone read the message.
CHANNEL_CAPABILITY = "claude/channel"


def client_declares_channel(capabilities: ClientCapabilities | None) -> bool:
    """True when a client's initialize capabilities claim channel consumption.

    Looks for ``capabilities.experimental["claude/channel"]`` — the same key
    a channel server declares, mirrored onto the client side.
    """
    if capabilities is None or not capabilities.experimental:
        return False
    return CHANNEL_CAPABILITY in capabilities.experimental


def _session_declares_channel(session: Any) -> bool:
    """True when an MCP server session's client declared channel consumption.

    Reads the client's initialize params off the SDK ``ServerSession``;
    anything without them (not yet initialized, a test double) is False.
    """
    params = getattr(session, "client_params", None)
    return client_declares_channel(getattr(params, "capabilities", None))


@dataclass
class StdioClientState:
    """What the single stdio client said about itself at initialize.

    Written once by :class:`ChannelClientMiddleware`, read by the forwarder
    to decide whether a forwarded message may be auto-marked read.
    """

    initialized: bool = False
    consumes_channel: bool = False
    client_name: str = ""


class ChannelClientMiddleware(Middleware):
    """Record the stdio client's channel declaration at ``initialize``.

    stdio channel mode has exactly one client and no per-message
    acknowledgement, so the initialize handshake is the only place the server
    can learn anything about whether that client reads channel events.
    """

    def __init__(self, state: StdioClientState) -> None:
        self.state = state

    async def on_initialize(
        self,
        context: MiddlewareContext[InitializeRequest],
        call_next: CallNext[InitializeRequest, InitializeResult | None],
    ) -> InitializeResult | None:
        result = await call_next(context)
        params = context.message.params
        self.state.client_name = params.clientInfo.name
        self.state.consumes_channel = client_declares_channel(params.capabilities)
        self.state.initialized = True
        receipts = _auto_read_permitted(
            _Delivery(delivered=True, consumer_declared=self.state.consumes_channel)
        )
        logger.info(
            "Channel client %r initialized: %s %s; auto-read=%s, so read "
            "receipts are %s",
            self.state.client_name,
            "declared" if self.state.consumes_channel else "did not declare",
            CHANNEL_CAPABILITY,
            config.auto_read,
            "ON" if receipts else "off",
        )
        return result


class _Delivery(NamedTuple):
    """Outcome of dispatching one channel notification.

    ``delivered`` — at least one initialized client session was handed the
    notification. ``consumer_declared`` — at least one of those sessions
    declared at initialize that it consumes channel events.
    """

    delivered: bool
    consumer_declared: bool


def _auto_read_permitted(delivery: _Delivery) -> bool:
    """Whether ``config.auto_read`` allows a read receipt for this delivery.

    A receipt from a linked device is synced to the account's other devices,
    so on a human's own number it marks the message read on their phone and
    suppresses its notification. ``off`` (the default) never sends one;
    ``client`` sends one only when a recipient declared channel consumption;
    ``on`` trusts the operator that any delivered message was consumed.
    """
    if config.auto_read == "on":
        return delivery.delivered
    if config.auto_read == "client":
        return delivery.consumer_declared
    return False


class _ChannelNotificationParams(NotificationParams):
    """Params for the (nonstandard) claude/channel notification over HTTP.

    Mirrors the stdio wire shape exactly — ``params.content`` and
    ``params.meta`` — so hosts consume both transports identically. The
    SDK's own ``NotificationParams`` drops undeclared keys, so the extra
    ``content`` field needs this subclass.
    """

    model_config = ConfigDict(extra="allow")

    content: str
    meta: dict[str, str]  # type: ignore[assignment]


def _format_size(size: int | None) -> str:
    """Format a byte count human-readably (e.g. ``245 KB``).

    Uses 1024-based units, trims trailing zeros (``1.5 KB``, not ``1.50 KB``),
    and returns ``"unknown size"`` when the size is not known.
    """
    if size is None:
        return "unknown size"
    value = float(size)
    index = 0
    while value >= 1024 and index < len(_SIZE_UNITS) - 1:
        value /= 1024
        index += 1
    formatted = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{formatted} {_SIZE_UNITS[index]}"


def _attachment_line(attachment: Attachment) -> str:
    """Render one attachment as a bracketed annotation line for the channel.

    When the attachment was uploaded to S3 the line carries its presigned URL::

        [attachment: https://host/bucket/key?... (image/png, 245 KB)]

    Otherwise, when the file resolved on disk, it carries the local path::

        [attachment: /path/to/file (image/png, 245 KB)]

    When neither is available (``url`` and ``path`` both ``None``) the line
    falls back to the sender's original filename or the attachment id, and says
    so::

        [attachment: photo.png (image/png, 245 KB) — file not available locally]
    """
    content_type = attachment.content_type or "unknown type"
    size = _format_size(attachment.size)
    if attachment.url:
        return f"[attachment: {attachment.url} ({content_type}, {size})]"
    if attachment.path:
        return f"[attachment: {attachment.path} ({content_type}, {size})]"
    name = attachment.filename or attachment.id or "unknown"
    return f"[attachment: {name} ({content_type}, {size}) — file not available locally]"


def _base_meta(msg: MessageResponse) -> dict[str, str]:
    """Build the ``meta`` fields common to every channel event.

    ``sender`` is the **conversation counterparty** — the identifier to reply
    or react to, which is what every consumer of this meta does with it (the
    channel instructions say to pass it as ``user_id``, and Crush's
    ``channel_reply`` router reads this exact key as its reply target). For
    ordinary inbound traffic that is the message's author. For a *sync-sent*
    envelope — anything the account sent from the phone or another linked
    device, which a linked device receives with ``envelope.source`` set to the
    account's OWN number — the author is useless as a reply target, so
    ``sender`` carries ``destination`` (the person the account was talking to)
    instead. Without this, every synced message and reaction routes back to
    the account's own Note-to-Self thread. :func:`conversation_key` owns that
    resolution so the channel and the history buffer thread traffic
    identically.

    ``author`` is added only when it differs from ``sender`` (i.e. on
    sync-sent traffic) and carries the true envelope source, so a consumer
    that needs to know who actually wrote the message still can.
    ``sync_sent`` is ``"true"`` on those same events.

    ``sender_name`` and ``group`` are added only when set. ``timestamp``
    carries the inbound message's Signal timestamp as a string — it is the
    value to pass back as ``target_timestamp`` to ``send_reaction_to_user`` /
    ``send_reaction_to_group`` to react to this specific message. ``mentions``
    is added only when the body mentions accounts: the mentioned identities in
    body order, a display name when one is known and otherwise the UUID, which
    is also the form a reply needs to mention them back. Callers may
    extend the returned dict with event-specific fields (e.g. reaction
    details).
    """
    # Groups are routed via meta["group"], so resolve the DM counterparty
    # here with group_id=None and let the group key be set separately below.
    counterparty = conversation_key(
        group_id=None,
        sender_id=msg.sender_id,
        destination=msg.destination,
        account=config.account,
    )
    meta: dict[str, str] = {"sender": counterparty or msg.sender_id or ""}
    if msg.sender_id and msg.sender_id != meta["sender"]:
        meta["author"] = msg.sender_id
    if msg.is_sync_sent:
        meta["sync_sent"] = "true"
    if msg.sender_name:
        meta["sender_name"] = msg.sender_name
    if msg.group_id:
        meta["group"] = msg.group_id
    if msg.timestamp is not None:
        meta["timestamp"] = str(msg.timestamp)
    # Reply metadata (SPEC-0002): present in every channel mode whenever the
    # message quotes another message; the keys are absent for non-replies.
    if msg.quote is not None:
        if msg.quote.timestamp is not None:
            meta["in_reply_to_timestamp"] = str(msg.quote.timestamp)
        if msg.quote.author:
            meta["in_reply_to_author"] = msg.quote.author
        if msg.quote.text:
            meta["in_reply_to_text"] = msg.quote.text
    if msg.mentions:
        meta["mentions"] = ", ".join(
            mention.name or mention.uuid for mention in msg.mentions
        )
    return meta


def _channel_notification(content: str, meta: dict[str, str]) -> SessionMessage:
    """Wrap ``content`` and ``meta`` in a ``notifications/claude/channel`` event.

    The single place the channel notification shape is constructed, so text
    messages and reactions stay in lockstep. Returns a ``SessionMessage``
    because that is what the SDK's stdio write stream carries — its stdout
    writer dereferences ``.message``, so a bare ``JSONRPCMessage`` would
    crash the transport.
    """
    return SessionMessage(
        JSONRPCMessage(
            root=JSONRPCNotification(
                jsonrpc="2.0",
                method="notifications/claude/channel",
                params={"content": content, "meta": meta},
            )
        )
    )


def _reaction_notification(msg: MessageResponse) -> tuple[str, dict[str, str]] | None:
    """Build the channel notification for an inbound emoji reaction.

    The body is a single annotation line in the same bracketed style as
    attachments::

        [reaction: 👍 to message 1744185565466 from +15551234567]
        [reaction removed: 👍 to message 1744185565466 from +15551234567]

    ``meta`` carries the sender fields every channel event has, plus
    ``reaction`` (the emoji), ``reaction_target_timestamp`` and
    ``reaction_target_author`` (identifying the reacted-to message), and
    ``reaction_removed: "true"`` when the sender withdrew the reaction.

    Returns ``None`` for reaction envelopes with no emoji — signal-cli can
    emit these for edge-case syncs, and there is nothing meaningful to
    forward.
    """
    reaction = msg.reaction
    if reaction is None or not reaction.emoji:
        return None

    verb = "reaction removed" if reaction.is_remove else "reaction"
    target_bits = []
    if reaction.target_timestamp is not None:
        target_bits.append(f"to message {reaction.target_timestamp}")
    if reaction.target_author:
        target_bits.append(f"from {reaction.target_author}")
    target = (" " + " ".join(target_bits)) if target_bits else ""
    content = f"[{verb}: {reaction.emoji}{target}]"

    meta = _base_meta(msg)
    meta["reaction"] = reaction.emoji
    if reaction.target_timestamp is not None:
        meta["reaction_target_timestamp"] = str(reaction.target_timestamp)
    if reaction.target_author:
        meta["reaction_target_author"] = reaction.target_author
    if reaction.is_remove:
        meta["reaction_removed"] = "true"

    return content, meta


def _strip_prefix(text: str, prefix: str) -> str | None:
    """Strip ``prefix`` from ``text`` when it matches on a word boundary.

    Matching is case-insensitive and ignores leading whitespace. When the
    prefix ends in a word character it must not run straight into another word
    character — prefix ``cc`` matches ``cc deploy`` and ``cc: deploy`` but not
    ``ccdeploy``. Returns the remaining text (whitespace-stripped), or ``None``
    when the prefix doesn't match.
    """
    stripped = text.lstrip()
    pattern = re.escape(prefix)
    if prefix and (prefix[-1].isalnum() or prefix[-1] == "_"):
        pattern += r"(?!\w)"
    match = re.match(pattern, stripped, re.IGNORECASE)
    if match is None:
        return None
    return stripped[match.end() :].lstrip()


def _routing_target(msg: MessageResponse) -> tuple[int | None, str | None]:
    """The (timestamp, author) a reply or reaction is addressed to.

    A reply resolves through its ``quote``; a reaction through its
    ``target_timestamp``/``target_author`` — the same keys the dispatch
    table resolves, whatever the envelope kind.
    """
    if msg.reaction is not None:
        return msg.reaction.target_timestamp, msg.reaction.target_author
    if msg.quote is not None:
        return msg.quote.timestamp, msg.quote.author
    return None, None


async def _deliver_to_sessions(
    dispatch: Dispatch, content: str, meta: dict[str, str]
) -> _Delivery:
    """Deliver one channel notification to each recipient session.

    Per-session failures are isolated and logged with the failed session's
    agent id, and the session is dropped from the registry — a closed
    stream is how a disconnected HTTP session announces itself — so the
    agent reads as offline on the next dispatch. ``delivered`` is True when
    at least one session received the notification, ``consumer_declared``
    when at least one of those declared channel consumption at initialize.
    """
    delivered = False
    consumer_declared = False
    registry = get_session_registry()
    for agent_id, session_id, session in dispatch.recipients:
        send_notification = getattr(session, "send_notification", None)
        if send_notification is None:
            logger.warning(
                "Channel forwarder: recipient session has no "
                f"send_notification: agent={agent_id} session={session_id}"
            )
            registry.unregister(session_id)
            continue
        try:
            await send_notification(
                Notification(
                    method="notifications/claude/channel",
                    params=_ChannelNotificationParams(content=content, meta=meta),
                )
            )
            delivered = True
            consumer_declared = consumer_declared or _session_declares_channel(session)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Channel forwarder: failed to dispatch channel notification "
                f"to agent={agent_id} session={session_id}: {e}"
            )
            registry.unregister(session_id)
    return _Delivery(delivered=delivered, consumer_declared=consumer_declared)


async def _dispatch_notification(
    msg: MessageResponse,
    content: str,
    meta: dict[str, str],
    write_stream: Any,
    stdio_client: StdioClientState | None = None,
) -> _Delivery:
    """Deliver one channel notification and report who got it.

    In stdio channel mode this is the single write stream, exactly as before
    routing existed. A stdio write is never acknowledged, so it counts as
    delivered only once the client has finished ``initialize``, and as
    consumed only when that client declared ``claude/channel`` there. In
    HTTP channel mode (``config.routing_enabled``) the recipients come from
    :func:`resolve_recipients`, and the notification's meta discloses the
    outcome via ``route_status`` and ``routed_agent``.
    """
    if not config.routing_enabled:
        await write_stream.send(_channel_notification(content, meta))
        state = stdio_client or StdioClientState()
        return _Delivery(
            delivered=state.initialized,
            consumer_declared=state.initialized and state.consumes_channel,
        )

    target_timestamp, target_author = _routing_target(msg)
    dispatch = resolve_recipients(
        target_timestamp=target_timestamp,
        target_author=target_author,
        account=config.account,
        routes=get_route_table(),
        sessions=get_session_registry(),
        default_agent=config.default_agent or None,
    )
    meta = dict(meta)
    meta["route_status"] = dispatch.route_status
    if dispatch.routed_agent:
        meta["routed_agent"] = dispatch.routed_agent
    logger.info(
        "Channel forwarder: dispatch route_status=%s routed_agent=%s "
        f"recipients={len(dispatch.recipients)}",
        dispatch.route_status,
        dispatch.routed_agent,
    )
    return await _deliver_to_sessions(dispatch, content, meta)


async def _forward_channel_messages(
    write_stream: Any, stdio_client: StdioClientState | None = None
) -> None:
    """Background task: forward signal-cli messages to Claude as channel events.

    Runs alongside the MCP server. Reads messages from the signal-cli daemon's
    receive queue and pushes them as ``notifications/claude/channel`` so Claude
    sees them in real time without needing to poll ``receive_message``.

    ``stdio_client`` carries what the stdio client declared at initialize
    (see :class:`ChannelClientMiddleware`); it gates automatic read receipts
    and is unused over HTTP, where each recipient session is checked instead.

    The forwarder survives daemon outages for the life of the server: if the
    daemon is unreachable at startup or drops mid-session, ``next_message``
    raises :class:`SignalCLIError` (or returns ``None`` on a disconnect
    sentinel) and the loop retries with capped exponential backoff instead of
    dying.
    """
    rpc_client = get_client()
    logger.info("Channel forwarder: listening for messages")
    backoff = _INITIAL_BACKOFF

    while True:
        try:
            msg = await rpc_client.next_message(timeout=_RECEIVE_TIMEOUT)
            # A successful receive cycle (message or idle timeout) means the
            # daemon is reachable again; reset the backoff.
            backoff = _INITIAL_BACKOFF
            if msg is None:
                continue

            # Trusted-sender gating runs FIRST — before attachment handling,
            # prefix filtering, and receipts. The check applies to the
            # message author (envelope source), never the group id.
            # Untrusted senders are dropped: no notification, no read
            # receipt.
            if not is_trusted_sender(msg.sender_id):
                logger.info(
                    "Channel forwarder: dropped message from "
                    f"untrusted sender {msg.sender_id}"
                )
                continue

            # Emoji reactions forward as their own channel events. They carry
            # no text, so the prefix filter below deliberately does not apply
            # (a reaction is a pointed, low-volume act by an already-trusted
            # sender; requiring a prefix would silently disable the feature
            # for prefix users). No read receipt is sent for a reaction —
            # Signal clients do not expect reads for reactions.
            if msg.reaction is not None:
                # A reaction the account made itself, on someone ELSE's
                # message, is not addressed to the agent — it is the operator
                # tapping an emoji in their own chat, which syncs here as a
                # side effect. Forwarding it made the agent echo a reaction
                # back for every heart the operator left on a friend's
                # message. The prefix filter cannot catch these (a reaction
                # has no text to prefix), so gate them here. A sync-sent
                # reaction targeting the account's OWN message still forwards:
                # that is the operator reacting to something the agent said,
                # which is exactly the lightweight-feedback path reactions
                # exist for.
                if (
                    msg.is_sync_sent
                    and config.account
                    and msg.reaction.target_author != config.account
                ):
                    logger.info(
                        "Channel forwarder: dropped sync-sent reaction to a "
                        "third party's message"
                    )
                    continue
                notification = _reaction_notification(msg)
                if notification is None:
                    logger.info(
                        "Channel forwarder: skipped emoji-less reaction "
                        f"envelope from {msg.sender_id}"
                    )
                    continue
                content, meta = notification
                await _dispatch_notification(
                    msg, content, meta, write_stream, stdio_client
                )
                logger.info(
                    f"Channel forwarder: forwarded reaction from {msg.sender_id}"
                )
                continue

            # Skip truly-empty messages. A message with text OR attachments
            # (including attachment-only messages) forwards.
            if not msg.message and not msg.attachments:
                continue

            text = msg.message or ""

            # Prefix filtering — if configured, only forward messages whose
            # text starts with the prefix (on a word boundary). The prefix
            # is stripped before delivery. The prefix applies to the text
            # portion only: an attachment-only message has no text to
            # match, so it is dropped (fail closed).
            if config.prefix:
                if not msg.message:
                    continue
                remainder = _strip_prefix(text, config.prefix)
                if remainder is None:
                    continue
                text = remainder

            # Upload attachments to S3 (best-effort) so the annotation lines
            # below carry presigned URLs instead of local paths. Runs only for
            # messages we are actually forwarding, and never blocks flow: an S3
            # failure just leaves url=None and falls back to the local path.
            await s3.store_inbound_attachments(msg)

            # Each attachment contributes one annotation line; for
            # attachment-only messages the content is just those lines.
            content_parts = [text] if text else []
            content_parts.extend(_attachment_line(a) for a in msg.attachments)
            content = "\n".join(content_parts)

            delivery = await _dispatch_notification(
                msg, content, _base_meta(msg), write_stream, stdio_client
            )
            logger.info(f"Channel forwarder: forwarded message from {msg.sender_id}")

            # Auto-mark as read, only when --auto-read allows it for this
            # delivery (off by default: a receipt from a linked device marks
            # the message read on the account's phone and silences its
            # notification, whether or not any agent read it). Sent at most
            # once per message, only when someone actually received it
            # (SPEC-0002 REQ "Single Read Receipt"). Never for sync-sent
            # traffic: the account itself authored those, so a receipt would
            # be the account telling itself it had read its own message.
            if (
                _auto_read_permitted(delivery)
                and msg.sender_id
                and msg.timestamp
                and not msg.is_sync_sent
            ):
                try:
                    await _send_receipt(msg.sender_id, msg.timestamp)
                except Exception:  # noqa: BLE001
                    logger.warning("Channel forwarder: failed to send read receipt")
        except asyncio.CancelledError:
            raise
        except SignalCLIError as e:
            # The daemon is unreachable (down at startup, or dropped and not
            # yet back). Back off and retry — do not kill the forwarder.
            logger.warning(
                f"Channel forwarder: signal-cli daemon unreachable ({e}); "
                f"retrying in {backoff:.0f}s"
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, _MAX_BACKOFF)
        except Exception as e:  # noqa: BLE001
            logger.error(f"Channel forwarder error: {e}")
            await asyncio.sleep(1)


async def run_channel_async() -> None:
    """Run the MCP server in Claude Channel mode over stdio.

    Declares the ``claude/channel`` experimental capability and starts a
    background task that forwards inbound signal-cli messages to Claude as
    ``notifications/claude/channel`` events. The client's own initialize
    capabilities are recorded so automatic read receipts can be gated on them.
    """
    client_state = StdioClientState()
    mcp.add_middleware(ChannelClientMiddleware(client_state))
    async with stdio_server() as (read_stream, write_stream):
        init_options = mcp._mcp_server.create_initialization_options(
            experimental_capabilities={CHANNEL_CAPABILITY: {}}
        )
        forwarder = asyncio.create_task(
            _forward_channel_messages(write_stream, client_state)
        )
        try:
            await mcp._mcp_server.run(read_stream, write_stream, init_options)
        except Exception:
            # A fatal MCP session error must not leave a half-dead process.
            # The clean unwind can block indefinitely: stdio_server teardown
            # waits on its synchronous stdin reader thread, which only
            # returns on the next line of input or EOF — meanwhile the
            # process holds stdio open with the session gone, and clients
            # wait out their entire connect timeout with no response and no
            # EOF (issue #45). Exit hard so they see EOF immediately; the
            # skipped cleanup (forwarder task, daemon socket) dies with the
            # process anyway.
            logger.exception("MCP session died; exiting so clients see EOF")
            logging.shutdown()
            os._exit(1)
        finally:
            forwarder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await forwarder
            # Cancel the daemon reader task and close the socket on shutdown.
            await get_client().close()
