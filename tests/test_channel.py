"""Tests for Claude Channel mode: prefix filtering and notification building."""

import asyncio
from unittest.mock import patch

from mcp.types import JSONRPCNotification

from signal_mcp import rpc
from signal_mcp.channel import (
    _attachment_line,
    _format_size,
    _forward_channel_messages,
    _strip_prefix,
)
from signal_mcp.config import config
from signal_mcp.parse import Attachment, MessageResponse, Reaction
from tests.helpers import initialized_client


class FakeWriteStream:
    """Minimal stand-in for the MCP write stream — collects sent messages."""

    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, msg) -> None:
        self.sent.append(msg)


class FakeClient:
    """Yields pre-loaded messages from next_message() and records calls."""

    def __init__(self, messages: list) -> None:
        self._messages = list(messages)
        self.calls: list[tuple[str, dict]] = []

    async def connect(self) -> None:
        pass

    async def call(self, method, params=None, timeout=30.0):
        self.calls.append((method, params or {}))
        return {"timestamp": 1}

    async def next_message(self, timeout: float):
        if not self._messages:
            await asyncio.sleep(3600)
        return self._messages.pop(0)


def _text_msg(
    text: str,
    sender: str = "+1234",
    sender_name: str | None = None,
    group: str | None = None,
    timestamp: int = 1744185565466,
):
    return MessageResponse(
        message=text,
        sender_id=sender,
        sender_name=sender_name,
        group_id=group,
        timestamp=timestamp,
    )


def _attachment(
    path="/tmp/attachments/abc123.png",
    content_type="image/png",
    filename="photo.png",
    attachment_id="abc123.png",
    size=250880,
):
    return Attachment(
        id=attachment_id,
        content_type=content_type,
        filename=filename,
        size=size,
        path=path,
    )


def _attachment_msg(
    text=None,
    attachments=None,
    sender="+1234",
    timestamp=1744185565466,
):
    return MessageResponse(
        message=text,
        sender_id=sender,
        timestamp=timestamp,
        attachments=attachments if attachments is not None else [_attachment()],
    )


def _run_forwarder(messages, prefix="", account="", auto_read="on", stdio_client=None):
    """Run the forwarder just long enough to drain queued messages, then cancel.
    Returns (sent_notifications, fake_client).

    ``config`` is a process-global, so the values this helper overrides are
    restored afterwards — otherwise a test that needs an ``account`` set would
    leak it into every module that runs after it.

    ``auto_read`` defaults to ``"on"`` with an initialized stdio client, NOT
    the production default ``"off"``: the receipt tests in this module check
    the rules below the auto-read gate (sync-sent, reactions, filtering), and
    under ``"off"`` their "no receipt" assertions would pass vacuously. The
    gate itself is covered by the ``--auto-read`` tests further down.
    """
    fake_client = FakeClient(messages)
    stream = FakeWriteStream()
    client_state = stdio_client if stdio_client is not None else initialized_client()
    saved = config.prefix, config.account, config.auto_read
    config.prefix = prefix
    config.account = account
    config.auto_read = auto_read

    async def _runner():
        with patch.object(rpc, "client", fake_client):
            task = asyncio.create_task(_forward_channel_messages(stream, client_state))
            await asyncio.sleep(0.15)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            return stream.sent, fake_client

    try:
        return asyncio.run(_runner())
    finally:
        config.prefix, config.account, config.auto_read = saved


def test_forwards_text_message():
    """A plain text message is forwarded as a channel notification."""
    sent, _ = _run_forwarder([_text_msg("hello world", sender="+15551234567")])
    assert len(sent) == 1
    notif = sent[0].message.root
    assert isinstance(notif, JSONRPCNotification)
    assert notif.method == "notifications/claude/channel"
    params = notif.params
    assert params is not None
    assert params["content"] == "hello world"
    assert params["meta"]["sender"] == "+15551234567"
    assert "group" not in params["meta"]
    assert "sender_name" not in params["meta"]
    # The inbound timestamp is always present on a fully-formed message.
    assert params["meta"]["timestamp"] == "1744185565466"


def test_forwards_sender_name_in_meta():
    """The sender's profile name is included as sender_name when known."""
    sent, _ = _run_forwarder(
        [_text_msg("hello", sender="+15551234567", sender_name="Bob Sagat")]
    )
    assert len(sent) == 1
    assert sent[0].message.root.params["meta"]["sender_name"] == "Bob Sagat"


def test_forwards_group_message_with_meta():
    """Group messages include the group id in meta."""
    sent, _ = _run_forwarder([_text_msg("hi team", sender="+111", group="group-123==")])
    assert len(sent) == 1
    assert sent[0].message.root.params["meta"]["group"] == "group-123=="


def test_message_meta_includes_timestamp():
    """The inbound message's Signal timestamp is in meta as a string, ready to
    be passed back as target_timestamp to send_reaction_to_user."""
    ts = 1744185565466
    sent, _ = _run_forwarder(
        [_text_msg("react to me", sender="+15551234567", timestamp=ts)]
    )
    assert len(sent) == 1
    meta = sent[0].message.root.params["meta"]
    assert meta["timestamp"] == str(ts)
    # It must be the same value the reaction tool expects as target_timestamp.
    assert int(meta["timestamp"]) == ts


def test_attachment_message_meta_includes_timestamp():
    """Attachment-only messages also carry the timestamp in meta."""
    ts = 1744185565466
    sent, _ = _run_forwarder([_attachment_msg(timestamp=ts)])
    assert len(sent) == 1
    assert sent[0].message.root.params["meta"]["timestamp"] == str(ts)


def test_reaction_event_meta_includes_own_timestamp():
    """A reaction channel event carries the reaction envelope's own Signal
    timestamp under ``timestamp`` (distinct from reaction_target_timestamp,
    which identifies the message that was reacted to)."""
    sent, _ = _run_forwarder([_reaction_msg()])
    assert len(sent) == 1
    meta = sent[0].message.root.params["meta"]
    # _reaction_msg builds the envelope with timestamp=1744185570000.
    assert meta["timestamp"] == "1744185570000"
    # The reacted-to message's timestamp is still exposed separately.
    assert meta["reaction_target_timestamp"] == "1744185565466"


def test_message_without_timestamp_omits_meta_key():
    """When the inbound message has no timestamp (envelope missing it), the
    ``timestamp`` key is absent rather than serialized as the string "None" or
    a null — so callers don't mistake a missing value for a real one."""
    msg = MessageResponse(
        message="hello",
        sender_id="+15551234567",
        timestamp=None,
    )
    sent, _ = _run_forwarder([msg])
    assert len(sent) == 1
    meta = sent[0].message.root.params["meta"]
    assert "timestamp" not in meta
    # And no null/None leaks through.
    assert meta.get("timestamp") is None


def test_fully_populated_meta_has_all_fields():
    """A fully-populated message carries sender, sender_name, group, and
    timestamp together in meta — regression guard against any future change
    that drops, renames, or reorders a field."""
    ts = 1744185565466
    sent, _ = _run_forwarder(
        [
            _text_msg(
                "full payload",
                sender="+15551234567",
                sender_name="Alice",
                group="group-123==",
                timestamp=ts,
            )
        ]
    )
    assert len(sent) == 1
    meta = sent[0].message.root.params["meta"]
    # Every common field is present, correctly typed, and round-trips.
    assert meta == {
        "sender": "+15551234567",
        "sender_name": "Alice",
        "group": "group-123==",
        "timestamp": str(ts),
    }


def test_timestamp_survives_int_round_trip():
    """meta["timestamp"] must always be int-parseable — it is the contract
    between the channel forwarder and send_reaction_to_user's
    target_timestamp argument. Catches str() regressions (e.g. accidentally
    wrapping in a float or adding decoration)."""
    for ts in (0, 1, 1744185565466, 9999999999999):
        sent, _ = _run_forwarder([_text_msg("x", timestamp=ts)])
        assert len(sent) == 1
        meta = sent[0].message.root.params["meta"]
        assert int(meta["timestamp"]) == ts


def _reaction_msg(
    emoji="\U0001f44d",
    sender="+1234",
    sender_name=None,
    group=None,
    target_author="+1555",
    target_timestamp=1744185565466,
    is_remove=False,
):
    return MessageResponse(
        sender_id=sender,
        sender_name=sender_name,
        group_id=group,
        timestamp=1744185570000,
        reaction=Reaction(
            emoji=emoji,
            target_author=target_author,
            target_timestamp=target_timestamp,
            is_remove=is_remove,
        ),
    )


def test_forwards_reaction():
    """An emoji reaction is forwarded as its own channel event."""
    sent, _ = _run_forwarder([_reaction_msg(sender="+15551234567", sender_name="Joe")])
    assert len(sent) == 1
    notif = sent[0].message.root
    assert isinstance(notif, JSONRPCNotification)
    assert notif.method == "notifications/claude/channel"
    params = notif.params
    assert params is not None
    assert params["content"] == (
        "[reaction: \U0001f44d to message 1744185565466 from +1555]"
    )
    meta = params["meta"]
    assert meta["sender"] == "+15551234567"
    assert meta["sender_name"] == "Joe"
    assert meta["reaction"] == "\U0001f44d"
    assert meta["reaction_target_timestamp"] == "1744185565466"
    assert meta["reaction_target_author"] == "+1555"
    # The reaction envelope's own Signal timestamp is also present, distinct
    # from the reacted-to message's timestamp.
    assert meta["timestamp"] == "1744185570000"
    assert "reaction_removed" not in meta
    assert "group" not in meta


def test_forwards_reaction_removal():
    """Withdrawing a reaction forwards as a 'reaction removed' event."""
    sent, _ = _run_forwarder([_reaction_msg(is_remove=True)])
    assert len(sent) == 1
    params = sent[0].message.root.params
    assert params["content"].startswith("[reaction removed: \U0001f44d")
    assert params["meta"]["reaction_removed"] == "true"


def test_forwards_group_reaction_with_meta():
    """A reaction in a group carries the group id like any channel event."""
    sent, _ = _run_forwarder([_reaction_msg(group="group-123==")])
    assert len(sent) == 1
    assert sent[0].message.root.params["meta"]["group"] == "group-123=="


def test_reaction_sends_no_read_receipt():
    """Reactions never trigger a read receipt."""
    sent, fake = _run_forwarder([_reaction_msg()])
    assert len(sent) == 1
    assert [c for c in fake.calls if c[0] == "sendReceipt"] == []


def test_skips_emoji_less_reaction():
    """A reaction envelope with no emoji has nothing to forward."""
    sent, fake = _run_forwarder([_reaction_msg(emoji=None)])
    assert sent == []
    assert [c for c in fake.calls if c[0] == "sendReceipt"] == []


def test_reaction_without_target_still_forwards():
    """Sync edge cases may omit the target; the emoji alone still forwards."""
    sent, _ = _run_forwarder([_reaction_msg(target_author=None, target_timestamp=None)])
    assert len(sent) == 1
    params = sent[0].message.root.params
    assert params["content"] == "[reaction: \U0001f44d]"
    assert "reaction_target_timestamp" not in params["meta"]
    assert "reaction_target_author" not in params["meta"]


def test_untrusted_sender_reaction_dropped(monkeypatch):
    """The trusted-sender gate applies to reactions like any other event."""
    monkeypatch.setattr(config, "trusted_senders", frozenset({"+15550001111"}))
    sent, fake = _run_forwarder([_reaction_msg(sender="+19995550000")])
    assert sent == []
    assert [c for c in fake.calls if c[0] == "sendReceipt"] == []


def test_reaction_bypasses_prefix_filter():
    """Reactions carry no text, so the prefix filter does not apply to them —
    but it still filters ordinary text messages in the same session."""
    sent, _ = _run_forwarder(
        [_reaction_msg(), _text_msg("buy milk")],
        prefix="cc",
    )
    assert len(sent) == 1
    assert sent[0].message.root.params["meta"]["reaction"] == "\U0001f44d"


def test_prefix_filters_and_strips():
    """Only messages matching the prefix are forwarded, with prefix stripped."""
    sent, _ = _run_forwarder(
        [
            _text_msg("cc run tests"),
            _text_msg("buy milk"),
            _text_msg("CC deploy now"),
        ],
        prefix="cc",
    )
    assert len(sent) == 2
    assert sent[0].message.root.params["content"] == "run tests"
    assert sent[1].message.root.params["content"] == "deploy now"


def test_prefix_requires_word_boundary():
    """Prefix `cc` must not match `ccdeploy` — only whole-word matches count."""
    sent, _ = _run_forwarder(
        [
            _text_msg("ccdeploy now"),
            _text_msg("cc deploy now"),
        ],
        prefix="cc",
    )
    assert len(sent) == 1
    assert sent[0].message.root.params["content"] == "deploy now"


def test_strip_prefix_word_boundary_cases():
    assert _strip_prefix("cc run tests", "cc") == "run tests"
    assert _strip_prefix("  CC run tests", "cc") == "run tests"
    assert _strip_prefix("ccdeploy now", "cc") is None
    assert _strip_prefix("cc_deploy now", "cc") is None
    assert _strip_prefix("buy milk", "cc") is None
    assert _strip_prefix("cc", "cc") == ""
    # A prefix that itself ends in punctuation carries its own boundary.
    assert _strip_prefix("cc:deploy", "cc:") == "deploy"


def test_notification_is_valid_jsonrpc():
    """The notification serializes to valid JSON-RPC 2.0."""
    sent, _ = _run_forwarder([_text_msg("test")])
    raw = sent[0].message.model_dump(by_alias=True, exclude_none=True)
    assert raw["jsonrpc"] == "2.0"
    assert raw["method"] == "notifications/claude/channel"
    assert "content" in raw["params"]
    assert "meta" in raw["params"]


def test_auto_marks_direct_message_as_read():
    """Forwarded direct messages trigger a sendReceipt call."""
    ts = 1744185565466
    _, fake = _run_forwarder(
        [
            _text_msg("hello", sender="+15551234567", timestamp=ts),
        ]
    )
    receipt_calls = [c for c in fake.calls if c[0] == "sendReceipt"]
    assert len(receipt_calls) == 1
    method, params = receipt_calls[0]
    assert params["recipient"] == ["+15551234567"]
    assert params["targetTimestamp"] == ts
    assert params["type"] == "read"


def test_auto_marks_group_message_as_read():
    """Forwarded group messages trigger a sendReceipt addressed to the author."""
    ts = 1744185565466
    _, fake = _run_forwarder(
        [
            _text_msg("hello", sender="+111", group="group-123==", timestamp=ts),
        ]
    )
    receipt_calls = [c for c in fake.calls if c[0] == "sendReceipt"]
    assert len(receipt_calls) == 1
    method, params = receipt_calls[0]
    assert params["recipient"] == ["+111"]
    assert "groupId" not in params
    assert params["targetTimestamp"] == ts


def test_auto_mark_read_skipped_when_no_timestamp():
    """Messages without a timestamp don't trigger a read receipt."""
    msg = MessageResponse(message="hello", sender_id="+15551234567", timestamp=None)
    _, fake = _run_forwarder([msg])
    receipt_calls = [c for c in fake.calls if c[0] == "sendReceipt"]
    assert len(receipt_calls) == 0


def test_auto_mark_read_skipped_for_filtered_messages():
    """Messages filtered out by prefix don't trigger a read receipt."""
    ts = 1744185565466
    _, fake = _run_forwarder(
        [_text_msg("buy milk", sender="+111", timestamp=ts)],
        prefix="cc",
    )
    receipt_calls = [c for c in fake.calls if c[0] == "sendReceipt"]
    assert len(receipt_calls) == 0


# --- attachments -------------------------------------------------------------


def test_format_size():
    assert _format_size(None) == "unknown size"
    assert _format_size(0) == "0 B"
    assert _format_size(512) == "512 B"
    assert _format_size(1536) == "1.5 KB"
    assert _format_size(250880) == "245 KB"
    assert _format_size(5 * 1024 * 1024) == "5 MB"


def test_attachment_line_variants():
    """Path form when resolved; filename/id fallback + note when missing."""
    resolved = _attachment()
    assert _attachment_line(resolved) == (
        "[attachment: /tmp/attachments/abc123.png (image/png, 245 KB)]"
    )
    missing = _attachment(path=None)
    assert _attachment_line(missing) == (
        "[attachment: photo.png (image/png, 245 KB) — file not available locally]"
    )
    missing_no_name = _attachment(path=None, filename=None)
    assert _attachment_line(missing_no_name) == (
        "[attachment: abc123.png (image/png, 245 KB) — file not available locally]"
    )


def test_forwards_image_with_caption():
    """Image + caption: content is the caption plus one annotation line."""
    sent, _ = _run_forwarder([_attachment_msg(text="look at this")])
    assert len(sent) == 1
    assert sent[0].message.root.params["content"] == (
        "look at this\n[attachment: /tmp/attachments/abc123.png (image/png, 245 KB)]"
    )


def test_forwards_attachment_only_message():
    """A message with attachments but no text forwards as annotation only."""
    sent, _ = _run_forwarder([_attachment_msg()])
    assert len(sent) == 1
    assert sent[0].message.root.params["content"] == (
        "[attachment: /tmp/attachments/abc123.png (image/png, 245 KB)]"
    )


def test_forwards_multiple_attachments_one_line_each():
    """Every attachment contributes its own annotation line."""
    sent, _ = _run_forwarder(
        [
            _attachment_msg(
                text="two files",
                attachments=[
                    _attachment(),
                    _attachment(
                        path="/tmp/attachments/doc.pdf",
                        content_type="application/pdf",
                        filename="doc.pdf",
                        attachment_id="doc.pdf",
                        size=1536,
                    ),
                ],
            )
        ]
    )
    assert len(sent) == 1
    assert sent[0].message.root.params["content"] == (
        "two files\n"
        "[attachment: /tmp/attachments/abc123.png (image/png, 245 KB)]\n"
        "[attachment: /tmp/attachments/doc.pdf (application/pdf, 1.5 KB)]"
    )


def test_forwards_attachment_without_local_file():
    """path=None uses the no-path annotation form (metadata only)."""
    sent, _ = _run_forwarder([_attachment_msg(attachments=[_attachment(path=None)])])
    assert len(sent) == 1
    assert sent[0].message.root.params["content"] == (
        "[attachment: photo.png (image/png, 245 KB) — file not available locally]"
    )


def test_prefix_drops_attachment_only_message():
    """With a prefix configured, attachment-only messages fail closed."""
    sent, fake = _run_forwarder([_attachment_msg()], prefix="cc")
    assert sent == []
    assert [c for c in fake.calls if c[0] == "sendReceipt"] == []


def test_prefix_applies_to_caption_of_attachment_message():
    """The prefix gates on the caption text; annotation lines are appended."""
    sent, _ = _run_forwarder(
        [
            _attachment_msg(text="cc check this out"),
            _attachment_msg(text="not for claude"),
        ],
        prefix="cc",
    )
    assert len(sent) == 1
    assert sent[0].message.root.params["content"] == (
        "check this out\n[attachment: /tmp/attachments/abc123.png (image/png, 245 KB)]"
    )


def test_truly_empty_message_still_skipped():
    """A message with no text, no attachments, and no reaction is dropped."""
    truly_empty = MessageResponse(sender_id="+1234", timestamp=1)
    sent, fake = _run_forwarder([truly_empty])
    assert sent == []
    assert [c for c in fake.calls if c[0] == "sendReceipt"] == []


def test_receipt_sent_for_forwarded_attachment_message():
    """Forwarded attachment-only messages still trigger a read receipt."""
    ts = 1744185565466
    sent, fake = _run_forwarder([_attachment_msg(sender="+15551234567", timestamp=ts)])
    assert len(sent) == 1
    receipt_calls = [c for c in fake.calls if c[0] == "sendReceipt"]
    assert len(receipt_calls) == 1
    _, params = receipt_calls[0]
    assert params["recipient"] == ["+15551234567"]
    assert params["targetTimestamp"] == ts
    assert params["type"] == "read"


def test_untrusted_sender_dropped_before_attachment_handling(monkeypatch):
    """The trusted-sender gate runs first: untrusted attachment messages are
    dropped with no notification and no read receipt."""
    monkeypatch.setattr(config, "trusted_senders", frozenset({"+15550001111"}))
    sent, fake = _run_forwarder(
        [
            _attachment_msg(sender="+19995550000"),
            _attachment_msg(text="cc hi", sender="+19995550000"),
        ]
    )
    assert sent == []
    assert [c for c in fake.calls if c[0] == "sendReceipt"] == []


def test_channel_instructions_mention_a2ui_resources():
    """CHANNEL_INSTRUCTIONS must name both A2UI resource URIs (SPEC-0001 #67)."""
    from signal_mcp.channel import CHANNEL_INSTRUCTIONS

    assert "signal://conversations/a2ui" in CHANNEL_INSTRUCTIONS
    assert "signal://conversation/{id}/a2ui" in CHANNEL_INSTRUCTIONS


# Sync-Sent Routing
#
# Anything the account sends from the phone or another linked device reaches
# this server as a syncMessage.sentMessage envelope whose ``source`` is the
# account's OWN number. Routing on that author sends every reply and reaction
# to the account's Note-to-Self thread instead of to the conversation it
# belongs in, so ``meta["sender"]`` must carry the counterparty
# (``destination``) and expose the true author separately as ``author``.
#
# @joestump-agent 08/26/2026 - Added alongside the _base_meta fix; the channel
# layer had no sync-sent coverage at all, which is how the bug shipped.

ACCOUNT = "+12060000000"
OTHER = "+15551234567"


def _sync_sent_dm(
    text="sent from my phone", destination=OTHER, timestamp=1782555600000
):
    """A DM the account sent from another device: source is the account."""
    return MessageResponse(
        message=text,
        sender_id=ACCOUNT,
        timestamp=timestamp,
        is_sync_sent=True,
        destination=destination,
    )


def test_sync_sent_dm_routes_to_destination_not_the_account():
    """meta['sender'] is the counterparty, so the reply lands in their thread."""
    sent, _ = _run_forwarder([_sync_sent_dm()], account=ACCOUNT)
    assert len(sent) == 1
    meta = sent[0].message.root.params["meta"]
    assert meta["sender"] == OTHER
    # The real envelope author stays available, just not as the reply target.
    assert meta["author"] == ACCOUNT
    assert meta["sync_sent"] == "true"


def test_sync_sent_note_to_self_routes_to_the_account():
    """A genuine Note-to-Self message still routes to the account itself."""
    sent, _ = _run_forwarder([_sync_sent_dm(destination=ACCOUNT)], account=ACCOUNT)
    meta = sent[0].message.root.params["meta"]
    assert meta["sender"] == ACCOUNT
    # sender == author here, so no redundant author key.
    assert "author" not in meta
    assert meta["sync_sent"] == "true"


def test_sync_sent_group_message_keeps_group_routing():
    """Group traffic routes on the group id; sender falls back to the account."""
    msg = MessageResponse(
        message="hi team from phone",
        sender_id=ACCOUNT,
        group_id="GID==",
        timestamp=1782555700000,
        is_sync_sent=True,
        destination=None,
    )
    sent, _ = _run_forwarder([msg], account=ACCOUNT)
    meta = sent[0].message.root.params["meta"]
    assert meta["group"] == "GID=="
    assert meta["sender"] == ACCOUNT
    assert "author" not in meta


def test_sync_sent_reaction_in_a_dm_routes_to_the_counterparty():
    """The reported bug, on the path that still forwards.

    The agent (which sends as the account) messages Chelsea; the operator
    hearts that message from their phone. Routing this on the envelope author
    put the reaction in Note to Self carrying a target_author who had never
    posted there, which Signal renders as a dangling "Reacted with X to
    <name>'s message" bubble instead of attaching the emoji.
    """
    msg = MessageResponse(
        sender_id=ACCOUNT,
        timestamp=1782555800000,
        is_sync_sent=True,
        destination=OTHER,
        reaction=Reaction(
            emoji="\U0001f44d",
            target_author=ACCOUNT,
            target_timestamp=1744185565466,
        ),
    )
    sent, _ = _run_forwarder([msg], account=ACCOUNT)
    assert len(sent) == 1
    meta = sent[0].message.root.params["meta"]
    assert meta["sender"] == OTHER
    assert meta["author"] == ACCOUNT
    assert meta["reaction_target_author"] == ACCOUNT


def test_inbound_dm_meta_is_unchanged_by_sync_handling():
    """An ordinary inbound message gains no sync keys and still routes to its
    author — the fix must not perturb the common path."""
    sent, _ = _run_forwarder([_text_msg("hello", sender=OTHER)], account=ACCOUNT)
    meta = sent[0].message.root.params["meta"]
    assert meta["sender"] == OTHER
    assert "author" not in meta
    assert "sync_sent" not in meta


def test_no_read_receipt_for_sync_sent_messages():
    """The account never sends itself a read receipt for its own message."""
    _, fake = _run_forwarder([_sync_sent_dm()], account=ACCOUNT)
    assert [c for c in fake.calls if c[0] == "sendReceipt"] == []


def test_read_receipt_still_sent_for_inbound_messages():
    """Guard the negative above: inbound traffic keeps its receipt."""
    _, fake = _run_forwarder([_text_msg("hello", sender=OTHER)], account=ACCOUNT)
    receipts = [c for c in fake.calls if c[0] == "sendReceipt"]
    assert len(receipts) == 1
    assert receipts[0][1]["recipient"] == [OTHER]


def test_sync_sent_reaction_to_third_party_is_dropped():
    """The operator hearting a friend's message is not an instruction.

    These sync in as a side effect of tapping an emoji in a normal chat, and
    the prefix filter cannot gate them (a reaction has no text), so the
    forwarder drops them outright rather than echoing one back per tap.
    """
    msg = MessageResponse(
        sender_id=ACCOUNT,
        timestamp=1782555800000,
        is_sync_sent=True,
        destination=OTHER,
        reaction=Reaction(
            emoji="❤️",
            target_author=OTHER,
            target_timestamp=1744185565466,
        ),
    )
    sent, _ = _run_forwarder([msg], account=ACCOUNT, prefix="cc")
    assert sent == []


def test_sync_sent_reaction_to_own_message_still_forwards():
    """Reacting to something the agent said is real feedback — keep it."""
    msg = MessageResponse(
        sender_id=ACCOUNT,
        timestamp=1782555227946,
        is_sync_sent=True,
        destination=ACCOUNT,
        reaction=Reaction(
            emoji="\U0001f44d",
            target_author=ACCOUNT,
            target_timestamp=1782554453770,
        ),
    )
    sent, _ = _run_forwarder([msg], account=ACCOUNT, prefix="cc")
    assert len(sent) == 1
    meta = sent[0].message.root.params["meta"]
    assert meta["sender"] == ACCOUNT
    assert meta["reaction_target_author"] == ACCOUNT


def test_inbound_reaction_still_forwards_under_a_prefix():
    """Someone else reacting to the agent's message bypasses the prefix gate."""
    sent, _ = _run_forwarder(
        [_reaction_msg(sender=OTHER, target_author=ACCOUNT)],
        account=ACCOUNT,
        prefix="cc",
    )
    assert len(sent) == 1
    assert sent[0].message.root.params["meta"]["sender"] == OTHER


# --- --auto-read gate (read receipts) -----------------------------------------
#
# A read receipt from a linked device is synced to the account's other
# devices, so on a human's own number it marks the message read on their
# phone and silences the notification. These tests pin who may trigger one.

# What Claude Code 2.1.x and Crush send at initialize: nothing about channels,
# whether or not the session opted the server in as a channel.
_UNDECLARED_CAPS = {"roots": {"listChanged": True}, "elicitation": {}}
_DECLARED_CAPS = {**_UNDECLARED_CAPS, "experimental": {"claude/channel": {}}}


def _receipt_calls(fake):
    return [c for c in fake.calls if c[0] == "sendReceipt"]


def test_auto_read_defaults_to_off():
    """Risky by default is wrong: a fresh config never auto-sends receipts."""
    from signal_mcp.config import SignalConfig

    assert SignalConfig().auto_read == "off"


def test_auto_read_off_sends_no_receipt_even_to_a_declaring_client():
    """The default wins over the client: forwarded, but never marked read."""
    sent, fake = _run_forwarder(
        [_text_msg("hello", sender="+15551234567")],
        auto_read="off",
        stdio_client=initialized_client(declares_channel=True),
    )
    assert len(sent) == 1
    assert _receipt_calls(fake) == []


def test_client_mode_no_receipt_for_a_client_that_did_not_opt_in():
    """The 2026-12-21 incident shape: a stdio client that never declared it
    consumes channel events (a plain session that did not load the channel)
    still gets the notification written to it, but no receipt is sent."""
    sent, fake = _run_forwarder(
        [_text_msg("hello", sender="+15551234567")],
        auto_read="client",
        stdio_client=initialized_client(declares_channel=False),
    )
    assert len(sent) == 1
    assert _receipt_calls(fake) == []


def test_client_mode_receipt_for_an_opted_in_client():
    """A client that declared claude/channel at initialize gets one receipt."""
    ts = 1744185565466
    sent, fake = _run_forwarder(
        [_text_msg("hello", sender="+15551234567", timestamp=ts)],
        auto_read="client",
        stdio_client=initialized_client(declares_channel=True),
    )
    assert len(sent) == 1
    receipts = _receipt_calls(fake)
    assert len(receipts) == 1
    assert receipts[0][1]["recipient"] == ["+15551234567"]
    assert receipts[0][1]["targetTimestamp"] == ts


def test_auto_read_on_overrides_a_missing_declaration():
    """--auto-read on is the operator vouching for the client."""
    _, fake = _run_forwarder(
        [_text_msg("hello", sender="+15551234567")],
        auto_read="on",
        stdio_client=initialized_client(declares_channel=False),
    )
    assert len(_receipt_calls(fake)) == 1


def test_no_receipt_before_the_client_initializes():
    """The forwarder starts before the MCP handshake. A message written to a
    client that has not finished initialize was not consumed, even under
    --auto-read on."""
    from signal_mcp.channel import StdioClientState

    sent, fake = _run_forwarder(
        [_text_msg("hello", sender="+15551234567")],
        auto_read="on",
        stdio_client=StdioClientState(),
    )
    assert len(sent) == 1
    assert _receipt_calls(fake) == []


def test_client_declares_channel_cases():
    from mcp.types import ClientCapabilities

    from signal_mcp.channel import client_declares_channel

    assert not client_declares_channel(None)
    assert not client_declares_channel(ClientCapabilities())
    assert not client_declares_channel(
        ClientCapabilities.model_validate(_UNDECLARED_CAPS)
    )
    assert not client_declares_channel(
        ClientCapabilities.model_validate({"experimental": {"other/thing": {}}})
    )
    assert client_declares_channel(ClientCapabilities.model_validate(_DECLARED_CAPS))


def _initialize_over_stdio_path(capabilities: dict):
    """Drive a real MCP ``initialize`` through the low-level server run loop
    that :func:`run_channel_async` uses, with the channel middleware
    installed, and return the recorded client state.

    This is the wiring that matters: if fastmcp ever stopped routing
    ``initialize`` through middleware on this path, the state would stay
    uninitialized and these tests would fail rather than silently pass.
    """
    import anyio
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage, JSONRPCRequest

    from signal_mcp.channel import (
        ChannelClientMiddleware,
        StdioClientState,
        mcp,
    )

    state = StdioClientState()
    middleware = ChannelClientMiddleware(state)

    async def scenario():
        client_send, server_read = anyio.create_memory_object_stream[
            SessionMessage | Exception
        ](10)
        server_send, client_read = anyio.create_memory_object_stream[SessionMessage](10)
        init_options = mcp._mcp_server.create_initialization_options(
            experimental_capabilities={"claude/channel": {}}
        )
        async with anyio.create_task_group() as tg:
            tg.start_soon(mcp._mcp_server.run, server_read, server_send, init_options)
            request = JSONRPCRequest(
                jsonrpc="2.0",
                id=1,
                method="initialize",
                params={
                    "protocolVersion": "2025-06-18",
                    "capabilities": capabilities,
                    "clientInfo": {"name": "probe-client", "version": "0"},
                },
            )
            await client_send.send(SessionMessage(JSONRPCMessage(root=request)))
            with anyio.fail_after(5):
                response = await client_read.receive()
            tg.cancel_scope.cancel()
        return response

    mcp.add_middleware(middleware)
    try:
        response = asyncio.run(scenario())
    finally:
        mcp.middleware.remove(middleware)
    result = response.message.root.result
    assert "claude/channel" in result["capabilities"]["experimental"]
    return state


def test_initialize_records_a_client_that_did_not_declare():
    state = _initialize_over_stdio_path(_UNDECLARED_CAPS)
    assert state.initialized
    assert state.client_name == "probe-client"
    assert not state.consumes_channel


def test_initialize_records_a_declaring_client():
    state = _initialize_over_stdio_path(_DECLARED_CAPS)
    assert state.initialized
    assert state.consumes_channel
