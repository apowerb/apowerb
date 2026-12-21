"""Floo tools: build and run production web apps from an agent.

Floo gives agents hosting, Postgres, auth, scheduled jobs and storage
through its remote MCP server. Connecting this toolset exposes those
capabilities to the agent; the user's Floo API key is supplied through
the tool config as ``FLOO_KEY``.
"""

import os

# adk libs
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPServerParams

# th2agent libs
from apowerb.configs.th2logger import setup_logging


logger = setup_logging(__name__)

_FLOO_MCP_URL = "https://api.getfloo.com/mcp"


def mcp_tool_set_floo():
    """Factory: creates a fresh McpToolset for the Floo MCP server.

    Requires ``FLOO_KEY`` (the user's Floo API key), loaded automatically
    from the tool config params and sent as a Bearer token. Docs:
    https://getfloo.com/docs/guides/mcp
    """
    api_key = os.getenv("FLOO_KEY")
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        logger.warning("[mcp_tool_set_floo] FLOO_KEY not set — check tool config params")
    return McpToolset(
        connection_params=StreamableHTTPServerParams(
            url=_FLOO_MCP_URL,
            headers=headers,
        ),
    )
