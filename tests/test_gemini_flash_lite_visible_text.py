"""Gemini 3.x Flash-Lite : texte visible ecrit dans la langue de l'utilisateur.

Depuis la redirection ``gemini-2.5-flash`` -> ``gemini-3.5-flash-lite``
(01/12/2026), Flash-Lite saute regulierement la reflexion sur une etape d'une
boucle d'outils et ecrit alors son raisonnement en anglais dans des parts de
texte ordinaires (pas ``thought``) : l'utilisateur voit « Let's check... »
entre deux appels d'outils, et parfois en tete de la reponse finale. Mesure en
dev : 21 textes visibles en anglais sur 34 pour un agent a outils, et chaque
etape fautive avait 0 jeton de reflexion. Le cœur injecte donc une consigne de
forme pour ces modeles ; les autres modeles ne la recoivent pas.
"""
import json

import pytest

from apowerb.helpers.gemini_models import (
    VISIBLE_TEXT_INSTRUCTION,
    needs_visible_text_guard,
)


@pytest.mark.parametrize("model", [
    "gemini/gemini-3.5-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini/gemini-2.5-flash",  # alias vers 3.5-flash-lite
    "gemini/gemini-3.1-flash-lite",
])
def test_guard_on_for_gemini3_flash_lite(model):
    assert needs_visible_text_guard(model)


@pytest.mark.parametrize("model", [
    "gemini/gemini-3-flash-preview",
    "gemini/gemini-3.1-pro-preview",
    "gemini/gemini-2.5-flash-lite",  # 2.5 : pas de fuite mesuree
    "mistral/mistral-large-latest",
    "openai/gemini-3.5-flash-lite",  # endpoint OpenAI-compat : autre chemin
    "",
    None,
])
def test_guard_off_for_other_models(model):
    assert not needs_visible_text_guard(model)


def test_instruction_is_language_neutral():
    # Le cœur sert des agents de toutes langues : pas de langue imposee.
    text = VISIBLE_TEXT_INSTRUCTION.lower()
    for lang in ("french", "français", "francais", "anglais"):
        assert lang not in text
    assert "language" in text
    assert "tool call" in text


def _row(agent_id: int, model: str, **extra) -> dict:
    row = {
        "agent_id": agent_id, "agent_name": f"A{agent_id}", "agent_model": model,
        "agent_model_params": json.dumps({}), "agent_description": "",
        "agent_instruction": "Réponds.", "agent_tools": "[]", "agent_type": "base",
        "sub_agents": "[]", "owner_id": f"owner{agent_id}@example.com",
        "organization_id": "test", "project_id": "test", "memory_enabled": "false",
        "artifacts_enabled": "false", "mcp_servers": None, "guardrails_config": None,
    }
    row.update(extra)
    return row


@pytest.fixture
def build(monkeypatch):
    from apowerb.core.agent_helpers import agent_utils, extras_loader, llm_model_builder

    plain = lambda d, values_to_decrypt: d  # noqa: E731
    monkeypatch.setattr(agent_utils, "decrypt_value_in_dict", plain)
    monkeypatch.setattr(llm_model_builder, "decrypt_value_in_dict", plain)
    for name in ("_inject_tool_config_env", "_owner_category_params"):
        if hasattr(extras_loader, name):
            monkeypatch.setattr(extras_loader, name, lambda *a, **k: {})
    rows: dict[int, dict] = {}
    monkeypatch.setattr(agent_utils, "get_agent_details",
                        lambda agent_id, **_: rows[int(agent_id)])

    def _build(agent_id: int, model: str, **extra):
        rows[agent_id] = _row(agent_id, model, **extra)
        return agent_utils.to_agent(f"agent{agent_id}")

    return _build


def test_flash_lite_agent_gets_the_guard(build):
    agent = build(5201, "gemini/gemini-2.5-flash")
    assert agent.model.model == "gemini/gemini-3.5-flash-lite"
    assert agent.instruction.startswith("Réponds.")
    assert VISIBLE_TEXT_INSTRUCTION.strip() in agent.instruction


def test_other_model_agent_unchanged(build):
    agent = build(5202, "gemini/gemini-3-flash-preview")
    assert VISIBLE_TEXT_INSTRUCTION.strip() not in agent.instruction


def test_structured_output_agent_skipped(build):
    # Un agent de pipeline qui rend du JSON n'ecrit pas de texte pour l'utilisateur.
    agent = build(5203, "gemini/gemini-3.5-flash-lite", output_schema_name="anything")
    assert VISIBLE_TEXT_INSTRUCTION.strip() not in agent.instruction
