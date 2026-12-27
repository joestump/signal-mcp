"""Tests for account / operator parsing in the config module."""

import dataclasses

import pytest

from signal_mcp.config import config, parse_args


@pytest.fixture(autouse=True)
def _restore_config(monkeypatch: pytest.MonkeyPatch):
    """Snapshot and restore the global config around each test.

    Also clears the env vars that parse_args reads so a developer's shell
    (which may export SIGNAL_MCP_OPERATOR etc.) can't leak into assertions.
    """
    for var in ("SIGNAL_MCP_OPERATOR", "SIGNAL_MCP_ACCOUNT", "SIGNAL_MCP_TRANSPORT"):
        monkeypatch.delenv(var, raising=False)
    snapshot = dataclasses.replace(config)
    try:
        yield
    finally:
        for f in dataclasses.fields(config):
            setattr(config, f.name, getattr(snapshot, f.name))


def test_operator_required() -> None:
    """--operator (or SIGNAL_MCP_OPERATOR) is required."""
    with pytest.raises(SystemExit):
        parse_args([])


def test_account_defaults_to_operator() -> None:
    """When --account is omitted, the MCP runs as the operator (Note-to-Self)."""
    parse_args(["--operator", "+15550000001"])
    assert config.operator == "+15550000001"
    assert config.account == "+15550000001"


def test_account_distinct_from_operator() -> None:
    """--account sets the sender identity independently of --operator."""
    parse_args(["--operator", "+15550000001", "--account", "+353871760709"])
    assert config.operator == "+15550000001"
    assert config.account == "+353871760709"


def test_operator_and_account_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both values may come from the environment."""
    monkeypatch.setenv("SIGNAL_MCP_OPERATOR", "+15550000001")
    monkeypatch.setenv("SIGNAL_MCP_ACCOUNT", "+353871760709")
    parse_args([])
    assert config.operator == "+15550000001"
    assert config.account == "+353871760709"


# --- --auto-read / SIGNAL_MCP_AUTO_READ ---------------------------------------

_OP = ["--operator", "+15550000001"]


def test_auto_read_defaults_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIGNAL_MCP_AUTO_READ", raising=False)
    parse_args([*_OP, "--channel"])
    assert config.auto_read == "off"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--auto-read"], "on"),
        (["--auto-read", "on"], "on"),
        (["--auto-read", "client"], "client"),
        (["--auto-read", "off"], "off"),
        (["--auto-read=CLIENT"], "client"),
    ],
)
def test_auto_read_flag(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], expected: str
) -> None:
    monkeypatch.delenv("SIGNAL_MCP_AUTO_READ", raising=False)
    parse_args([*_OP, "--channel", *argv])
    assert config.auto_read == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", "on"),
        ("true", "on"),
        ("yes", "on"),
        ("on", "on"),
        ("client", "client"),
        ("0", "off"),
        ("false", "off"),
        ("", "off"),
    ],
)
def test_auto_read_env(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: str
) -> None:
    monkeypatch.setenv("SIGNAL_MCP_AUTO_READ", value)
    parse_args([*_OP, "--channel"])
    assert config.auto_read == expected


def test_auto_read_flag_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit flag beats the environment, in both directions."""
    monkeypatch.setenv("SIGNAL_MCP_AUTO_READ", "on")
    parse_args([*_OP, "--channel", "--auto-read", "off"])
    assert config.auto_read == "off"
    monkeypatch.setenv("SIGNAL_MCP_AUTO_READ", "off")
    parse_args([*_OP, "--channel", "--auto-read"])
    assert config.auto_read == "on"


@pytest.mark.parametrize("value", ["always", "read", "2"])
def test_auto_read_rejects_unknown_modes(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("SIGNAL_MCP_AUTO_READ", value)
    with pytest.raises(SystemExit):
        parse_args([*_OP, "--channel"])
