"""A portfolio module may declare its settings in ``TOOL_SETTINGS`` instead
of module-level ``os.getenv`` calls (which the harness ratchet refuses in new
files). The ToolsStore scanner reads the literal without importing the module.
"""

from __future__ import annotations

from apowerb.tools_store.tool_manager import _declared_settings, get_tools_store


def test_dict_literal_with_defaults():
    src = 'TOOL_SETTINGS = {"API_KEY": None, "REGION": "eu"}\n'
    assert _declared_settings(src) == [
        {"key": "API_KEY", "default": None},
        {"key": "REGION", "default": "eu"},
    ]


def test_annotated_assignment():
    src = 'TOOL_SETTINGS: dict[str, str | None] = {"TOKEN": None}\n'
    assert _declared_settings(src) == [{"key": "TOKEN", "default": None}]


def test_ignored_when_absent_nested_or_not_literal():
    assert _declared_settings("X = 1\n") == []
    assert _declared_settings('def f():\n    TOOL_SETTINGS = {"A": None}\n') == []
    assert _declared_settings("TOOL_SETTINGS = make()\n") == []
    assert _declared_settings('TOOL_SETTINGS = {"A": 3, 4: None}\n') == []
    assert _declared_settings("not python (\n") == []


def test_scanner_reads_declared_settings():
    store = get_tools_store()
    keys = [
        p["key"]
        for p in store.get_tool_expected_params("trello.tool_trello_list_cards")
    ]
    assert keys == ["TRELLO_API_KEY", "TRELLO_API_TOKEN"]
    ovh = store.get_tool_expected_params("ovh_sms.tool_ovh_sms_send")
    assert {"key": "OVH_ENDPOINT", "default": "ovh-eu"} in ovh


def test_getenv_modules_unchanged():
    keys = [
        p["key"]
        for p in get_tools_store().get_tool_expected_params("notion.tool_notion_search")
    ]
    assert keys == ["NOTION_API_TOKEN"]
