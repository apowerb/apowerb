"""Tests for the Floo MCP toolset factory.

The connection shape is pinned: Streamable HTTP to
https://api.getfloo.com/mcp with the tool-config ``FLOO_KEY`` sent as a
Bearer token. The ADK classes are mocked — no network, no real Floo
account.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from apowerb.tools_store.portfolio import floo


def _build(monkeypatch, api_key):
    if api_key is None:
        monkeypatch.delenv("FLOO_KEY", raising=False)
    else:
        monkeypatch.setenv("FLOO_KEY", api_key)
    with (
        patch.object(floo, "McpToolset") as toolset,
        patch.object(floo, "StreamableHTTPServerParams") as params,
    ):
        params.return_value = MagicMock()
        result = floo.mcp_tool_set_floo()
    return result, toolset, params


def test_factory_connects_to_floo_mcp_with_bearer_key(monkeypatch):
    result, toolset, params = _build(monkeypatch, "test-key")
    params.assert_called_once_with(
        url="https://api.getfloo.com/mcp",
        headers={"Authorization": "Bearer test-key"},
    )
    toolset.assert_called_once_with(connection_params=params.return_value)
    assert result is toolset.return_value


def test_factory_without_key_sends_no_auth_header(monkeypatch):
    _, _, params = _build(monkeypatch, None)
    params.assert_called_once_with(
        url="https://api.getfloo.com/mcp",
        headers={},
    )
