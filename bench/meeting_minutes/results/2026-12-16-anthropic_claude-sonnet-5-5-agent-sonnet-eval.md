# Extraction de comptes rendus : anthropic/claude-sonnet-5-5 via l'agent apowerb « meeting_minutes_sonnet »

- Séparation : `eval` (12 réunions : m01, m03, m05, m07, m08, m10, m11, m13, m15, m17, m19, m20), 3 passage(s) chacune.
- Date du run : 2026-12-16. Prompt : v3.
- Même prompt que le modèle seul, envoyé par `POST /api/adk/run_sse` à un agent sans outils. Les réglages de l'agent (raisonnement, instructions ajoutées par apowerb, température) sont ceux du produit.

| Mesure | Résultat | Seuil |
|---|---|---|
| Rappel des éléments principaux | 84.0 % | ≥ 85 % |
| Précision | 87.8 % | ≥ 80 % |
| Pièges déclenchés | 13.3 % | ≤ 10 % |
| Bon responsable (actions retrouvées) | 100.0 % | ≥ 90 % |
| Latence p95 par réunion | 8.67 s | < 15 s |

Pour mémoire : rappel des éléments mineurs 66.7 %, bonne échéance 100.0 %, jalons retrouvés 100.0 % (0.0278 jalon(s) en trop par réunion), JSON invalide 0.0 %, doublons ignorés 1.
Coût : 8025 tokens en entrée et 764 en sortie par réunion (dont 509 de raisonnement), 0.023695 $ (grille litellm).

**Verdict : NO-GO** (échecs : recall_principal, trap_rate)
