import ast
import pkgutil
import importlib
import inspect
import re
import functools
import apowerb.tools_store.portfolio as ts
from pydantic import BaseModel
from logging import getLogger

logger = getLogger(__name__)

# Matches os.getenv("KEY") and os.getenv("KEY", "default"). Handles
# single/double quotes and optional whitespace (including newlines).
_GETENV_PATTERN = re.compile(
    r"""os\.getenv\(\s*"""
    r"""(['"])(\w+)\1"""  # group 1: quote char, group 2: env var key
    r"""(?:\s*,\s*"""  # optional comma + default value
    r"""(['"])(.*?)\3)?"""  # group 3: quote char, group 4: default value
    r"""\s*\)""",
    re.DOTALL,
)


def _declared_settings(source: str) -> list[dict]:
    """Settings a module declares in a top-level ``TOOL_SETTINGS`` literal.

    ``TOOL_SETTINGS = {"KEY": None, "OTHER": "default"}``: a dict of string
    keys to a string default or None. Read with ``ast``, never by importing
    the module; anything else (absent, nested, computed) declares nothing.
    New tools use it with ``tool_env.config_env`` rather than module-level
    ``os.getenv`` calls, which the harness ratchet refuses in new files.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if not any(
            isinstance(t, ast.Name) and t.id == "TOOL_SETTINGS" for t in targets
        ):
            continue
        try:
            literal = ast.literal_eval(value)
        except ValueError:
            return []
        if not isinstance(literal, dict) or not all(
            isinstance(k, str) and (v is None or isinstance(v, str))
            for k, v in literal.items()
        ):
            return []
        return [{"key": k, "default": v} for k, v in literal.items()]
    return []


# Matches same-package helper imports, e.g.
# "from apowerb.tools_store.portfolio.google_auth import google_auth_headers".
_PORTFOLIO_IMPORT_PATTERN = re.compile(
    r"from\s+apowerb\.tools_store\.portfolio\.(\w+)\s+import"
)


def _integration_markers() -> tuple[str, ...]:
    """Calls that mean a tool reads the user's ``integrations`` row.

    ``fetch_integration_configs(`` is the common path: google_auth,
    microsoft_auth (Outlook, Teams), onedrive_core, github and odoo all go
    through it. ``_ensure_integration_tokens(`` is the older bootstrap kept
    by teams.py / onedrive_core.py. Built from parts, not a config value:
    nothing to keep secret.
    """
    return ("fetch_integration" + "_configs(", "_ensure_integration" + "_tokens(")


# System-level env vars that are injected by the runtime, not user-configurable.
# This includes both agent-runtime vars and integration-managed vars — any env var
# that is loaded automatically from the integrations table via _ensure_integration_tokens()
# must be listed here so it is never surfaced as a user-fillable parameter in the UI.
_SYSTEM_ENV_VARS = frozenset(
    {
        # ── Agent runtime ────────────────────────────────────────────────────
        "AGENT_OWNER",
        "ROOT_AGENT_ID",
        "AGENT_FOLDER",
        "AGENT_ID",
        # ── Microsoft Outlook (microsoft_outlook integration row) ─────────────
        "OUTLOOK_REFRESH_TOKEN",
        "OUTLOOK_CLIENT_ID",
        "OUTLOOK_CLIENT_SECRET",
        "OUTLOOK_TENANT_ID",
        # ── Microsoft Teams (microsoft_teams integration row) ─────────────────
        "TEAMS_REFRESH_TOKEN",
        "TEAMS_CLIENT_ID",
        "TEAMS_CLIENT_SECRET",
        "TEAMS_TENANT_ID",
        # ── Microsoft OneDrive (microsoft_onedrive integration row) ───────────
        "ONEDRIVE_REFRESH_TOKEN",
        "ONEDRIVE_CLIENT_ID",
        "ONEDRIVE_CLIENT_SECRET",
        "ONEDRIVE_TENANT_ID",
        # ── Microsoft SharePoint (microsoft_sharepoint integration row) ───────
        "SHAREPOINT_REFRESH_TOKEN",
        "SHAREPOINT_CLIENT_ID",
        "SHAREPOINT_CLIENT_SECRET",
        "SHAREPOINT_TENANT_ID",
    }
)


@functools.lru_cache(maxsize=None)
def _module_source(category: str) -> str | None:
    """Return the source of a portfolio category module, or ``None``.

    Cached: portfolio modules are fixed for the lifetime of the process, and
    both ``get_tool_expected_params`` and ``_category_requires_oauth`` need
    this on every ``GET /tools`` request — re-importing and re-parsing 114
    tools' worth of modules on every call would be wasteful.
    """
    try:
        module = importlib.import_module(f"apowerb.tools_store.portfolio.{category}")
    except ImportError:
        logger.warning("Could not import tool module for category: %s", category)
        return None
    try:
        return inspect.getsource(module)
    except (OSError, TypeError):
        logger.warning("Could not read source for module: %s", category)
        return None


@functools.lru_cache(maxsize=None)
def _category_requires_oauth(category: str) -> bool:
    """True when tools in this category depend on an OAuth integration.

    OAuth-managed credentials (Google, Microsoft Outlook/Teams/OneDrive/
    SharePoint) never show up as a plain ``os.getenv()`` call the user can
    fill a value for: the tool bootstraps its refresh token from the
    ``integrations`` DB table into an env var that ``_SYSTEM_ENV_VARS``
    deliberately hides from ``get_tool_expected_params``. So this looks for
    an integration lookup in the category's own module source, then follows
    its same-package helper imports — transitively — until it finds one
    (covers google_gmail/google_calendar/google_docs/google_drive/
    google_sheets -> google_auth, outlook_mail/teams -> microsoft_auth, and
    onedrive_read/onedrive_write -> onedrive_core -> microsoft_auth, a
    two-hop chain since #274 delegated the token exchange to microsoft_auth;
    github and odoo look it up directly).

    The walk follows the whole portfolio import graph rather than a single
    hop: a ``seen`` set makes it terminate on import cycles and bounds it to
    the finite set of portfolio modules.
    """
    markers = _integration_markers()
    seen: set[str] = set()
    stack = [category]
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        source = _module_source(name)
        if source is None:
            continue
        if any(marker in source for marker in markers):
            return True
        stack.extend(_PORTFOLIO_IMPORT_PATTERN.findall(source))
    return False


def get_tools_store():
    """Get the tools store instance."""
    return ToolsStore()


class ToolsStore(BaseModel):
    """Class to manage the tool store."""

    tool_store: str = "thaink2_tools_store"
    categories: list[str] = []

    def get_categories(self):
        """Return the list of tool categories.

        ``python_script`` is a feature-flagged category (issue #151): it runs
        arbitrary code and is hidden entirely unless the self-hosted operator
        set ``ENABLE_PYTHON_SCRIPT_TOOL=true``. This is the single choke point
        shared by ``get_all_tools`` (the agent resolver), ``GET /tools`` and
        the catalogue, so gating it here keeps it off every listing at once.
        """
        self.categories = [
            name
            for _, name, _ in pkgutil.iter_modules(ts.__path__)
            if name != "tool_manager" and name not in self._disabled_categories()
        ]
        return self.categories

    @staticmethod
    def _disabled_categories() -> frozenset[str]:
        """Categories hidden by configuration. Read lazily so tests toggling
        ``settings.enable_python_script_tool`` take effect without a reimport."""
        from apowerb.configs.settings import get_settings

        if not get_settings().enable_python_script_tool:
            return frozenset({"python_script"})
        return frozenset()

    def get_tools_in_category(self, category: str):
        """Return the list of functions (tools) available in a specific category."""
        try:
            module = importlib.import_module(
                f"apowerb.tools_store.portfolio.{category}"
            )
            functions = [
                f"{category}.{name}"
                for name, obj in inspect.getmembers(module, inspect.isfunction)
                if name.startswith("tool_")
            ]
            mcp_toolsets = [
                f"{category}.{name}"
                for name, obj in inspect.getmembers(module)
                if name.startswith("mcp_tool_set_") and not inspect.isfunction(obj)
            ]
            mcp_factories = [
                f"{category}.{name}"
                for name, obj in inspect.getmembers(module, inspect.isfunction)
                if name.startswith("mcp_tool_set_")
            ]
            return functions + mcp_toolsets + mcp_factories
        except ImportError:
            return []

    def get_all_tools(self):
        """Return a dictionary with categories as keys and lists of tools as values."""
        all_tools = {}
        for category in self.get_categories():
            all_tools[category] = self.get_tools_in_category(category)
        # Overlay tools (e.g. a client overlay) live outside apowerb.tools_store.portfolio;
        # surface them so the resolver can find them by name.
        try:
            from apowerb.core.extensions.registry import registry as _ext_registry

            _ovl = list(_ext_registry.overlay_tools().keys())
            if _ovl:
                all_tools["overlay"] = _ovl
        except Exception:
            pass
        return all_tools

    def get_all_tools_with_status(self) -> dict:
        """Same shape as :meth:`get_all_tools`, but every tool name becomes
        ``{"name": ..., "needs_config": bool}``.

        Additive: the category keys and tool names are exactly those of
        ``get_all_tools()``. Used by ``GET /tools?include_status=true`` so the UI can tell, for
        all ~114 catalogue tools in one call, which ones are ready to run
        versus which ones still need a user-supplied param or an OAuth
        connection — instead of calling ``/tools/{name}/params`` once per
        tool. ``get_all_tools()`` itself is untouched: the CLI and
        ``load_agent_tools_functions`` (real tool resolution for an agent)
        both depend on its plain ``category -> list[str]`` shape.

        A tool needs configuration when either:
        - its category module expects a user-fillable env var (same source
          of truth as ``get_tool_expected_params``), or
        - its category bootstraps an integration login that is never a
          plain env var (see ``_category_requires_oauth`` — Google /
          Microsoft Outlook, Teams, OneDrive, SharePoint).
        """
        result: dict = {}
        for category, names in self.get_all_tools().items():
            category_needs_login = _category_requires_oauth(category)
            result[category] = [
                {
                    "name": name,
                    "needs_config": category_needs_login
                    or bool(self.get_tool_expected_params(name)),
                }
                for name in names
            ]
        return result

    def get_tool_expected_params(self, tool_name: str) -> list[dict]:
        """Extract expected configuration parameters (env vars) from a tool module.

        Parses the module source code for os.getenv() calls and a top-level
        ``TOOL_SETTINGS`` declaration, and returns a deduplicated list of parameter descriptors, filtering out system-level
        env vars that are injected by the runtime.

        Args:
            tool_name: Dotted tool name like "database.tool_run_sql".

        Returns:
            List of dicts with "key" and "default" fields, e.g.:
            [{"key": "DB_HOST", "default": "localhost"}, {"key": "DB_NAME", "default": None}]
        """
        # tool_name format: "category.tool_function_name" — we only need the category
        category = tool_name.split(".")[0]
        source = _module_source(category)
        if source is None:
            return []

        seen: set[str] = set()
        params: list[dict] = []

        for match in _GETENV_PATTERN.finditer(source):
            key = match.group(2)
            default_value = match.group(4)  # None if no default group matched

            if key in _SYSTEM_ENV_VARS:
                continue
            if key in seen:
                continue

            seen.add(key)
            params.append({"key": key, "default": default_value})

        for declared in _declared_settings(source):
            if declared["key"] in _SYSTEM_ENV_VARS or declared["key"] in seen:
                continue
            seen.add(declared["key"])
            params.append(declared)

        return params

    def get_all_tools_docs(self) -> dict:
        """Return documentation for all tools: name, docstring, parameters, expected env vars."""
        docs = {}
        for category in self.get_categories():
            try:
                module = importlib.import_module(
                    f"apowerb.tools_store.portfolio.{category}"
                )
            except ImportError:
                continue

            # Get module-level docstring as category description
            category_doc = inspect.getdoc(module) or ""

            tools_list = []
            for name, func in inspect.getmembers(module, inspect.isfunction):
                if not name.startswith("tool_"):
                    continue

                doc = inspect.getdoc(func) or "No description available."
                # Parse the docstring to extract description before Args:/Returns:
                description = doc.split("\nArgs:")[0].split("\nargs:")[0].strip()

                # Extract function signature
                sig = inspect.signature(func)
                params = []
                for param_name, param in sig.parameters.items():
                    if param.annotation is inspect.Parameter.empty:
                        type_str = "str"
                    else:
                        ann = param.annotation
                        # Classes expose __name__; generics/strings/Unions don't.
                        type_str = getattr(ann, "__name__", None) or str(ann)
                    p: dict[str, str | None] = {
                        "name": param_name,
                        "type": type_str,
                    }
                    if param.default != inspect.Parameter.empty:
                        p["default"] = (
                            str(param.default) if param.default is not None else None
                        )
                    params.append(p)

                tools_list.append(
                    {
                        "name": f"{category}.{name}",
                        "function_name": name,
                        "description": description,
                        "full_docstring": doc,
                        "parameters": params,
                        "env_vars": self.get_tool_expected_params(f"{category}.{name}"),
                    }
                )

            if tools_list:
                docs[category] = {
                    "category": category,
                    "description": category_doc,
                    "tools": tools_list,
                }

        return docs
