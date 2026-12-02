"""Regles propres aux generations Gemini, partagees par le builder et le
wrapper litellm.

Deprecation Google (mail 04/11/2026) : le 01/12/2026 ``gemini-2.5-flash`` est
redirige d'office vers ``gemini-3.5-flash-lite``. On fait le renommage de notre
cote pour que litellm construise une requete Gemini 3 (thinkingLevel au lieu de
thinkingBudget) et que la grille tarifaire trouve la bonne ligne. L'alias est
toujours applique : ``gemini-2.5-flash`` est arrete, les agents et configs
enregistres sous l'ancien nom continuent donc de fonctionner.

A partir de Gemini 3.5 Flash-Lite / 3.6 Flash, ``temperature``, ``top_p`` et
``top_k`` sont ignores puis refuses (400) ; ``candidate_count`` n'existe plus.
"""
from typing import Any, Dict

_DEPRECATED_ALIASES = {
    "gemini-2.5-flash": "gemini-3.5-flash-lite",
}
_GEMINI3_DROPPED_PARAMS = ("temperature", "top_p", "top_k", "candidate_count")


def effective_gemini_model(model: str) -> str:
    """Nom reellement envoye : alias des modeles Gemini deprecies (match exact,
    prefixe ``gemini/`` conserve). Tout autre modele est rendu tel quel."""
    if not isinstance(model, str):
        return model
    prefix, _, name = model.rpartition("/")
    target = _DEPRECATED_ALIASES.get(name)
    if target is None or prefix not in ("", "gemini"):
        return model
    return f"{prefix}/{target}" if prefix else target


def is_gemini_3_or_newer(model: str) -> bool:
    """Meme test que litellm (``"gemini-3" in model``), applique au nom effectif."""
    return isinstance(model, str) and "gemini-3" in effective_gemini_model(model)


def drop_gemini3_sampling_params(kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Applique l'alias a ``kwargs["model"]`` et retire les parametres
    d'echantillonnage que Gemini 3.x ignore ou refuse. NO-OP pour les autres
    modeles ; ne leve jamais (tourne sur chaque completion)."""
    model = kwargs.get("model")
    if not isinstance(model, str):
        return kwargs
    kwargs["model"] = effective_gemini_model(model)
    if is_gemini_3_or_newer(kwargs["model"]):
        for param in _GEMINI3_DROPPED_PARAMS:
            kwargs.pop(param, None)
    return kwargs


# Gemini 3.x Flash-Lite saute souvent la reflexion sur une etape d'une boucle
# d'outils et ecrit alors son raisonnement, en anglais, dans des parts de texte
# ordinaires : l'utilisateur voit « Let's check... » entre deux appels d'outils,
# parfois en tete de la reponse finale. Mesure en dev le 02/12/2026 : chaque
# etape fautive avait 0 jeton de reflexion ; les signatures de pensee, elles,
# faisaient bien l'aller-retour. Une consigne de forme ramene ces textes a zero.
VISIBLE_TEXT_INSTRUCTION = """

## Visible text (strict)
Everything you write is shown to the user as it is, including any text written between two tool calls.
- Write every word in the language of the user's messages (before the first message, the language of these instructions). Never switch language for notes or explanations.
- Do not write your reasoning, plan or progress notes ("Let's check...", "Now I will...", "Wait..."): chain the tool calls with no text in between, then write the answer once, at the end.
"""


def needs_visible_text_guard(model: Any) -> bool:
    """Vrai pour Gemini 3.x Flash-Lite appele en direct (prefixe ``gemini/`` ou
    nom nu), alias compris : ``gemini-2.5-flash`` y est redirige."""
    if not isinstance(model, str):
        return False
    effective = effective_gemini_model(model)
    prefix, _, name = effective.rpartition("/")
    return prefix in ("", "gemini") and "flash-lite" in name and is_gemini_3_or_newer(name)
