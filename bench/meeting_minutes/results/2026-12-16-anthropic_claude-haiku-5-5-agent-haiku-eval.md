# Extraction de comptes rendus : anthropic/claude-haiku-5-5 via l'agent apowerb « agent2 »

- Séparation : `eval` (12 réunions : m01, m03, m05, m07, m08, m10, m11, m13, m15, m17, m19, m20), 3 passage(s) chacune.
- Date du run : 2026-12-16. Prompt : v3.
- Même prompt que le modèle seul, envoyé par `POST /api/adk/run_sse` à un agent sans outils. Les réglages de l'agent (raisonnement, instructions ajoutées par apowerb, température) sont ceux du produit.

| Mesure | Résultat | Seuil |
|---|---|---|
| Rappel des éléments principaux | 88.0 % | ≥ 85 % |
| Précision | 63.4 % | ≥ 80 % |
| Pièges déclenchés | 20.0 % | ≤ 10 % |
| Bon responsable (actions retrouvées) | 100.0 % | ≥ 90 % |
| Latence p95 par réunion | 16.49 s | < 15 s |

Pour mémoire : rappel des éléments mineurs 70.8 %, bonne échéance 100.0 %, jalons retrouvés 100.0 % (0.2222 jalon(s) en trop par réunion), JSON invalide 0.0 %, doublons ignorés 0.
Coût : 8025 tokens en entrée et 1993 en sortie par réunion (dont 1627 de raisonnement), 0.001799 $ (grille litellm).

**Verdict : NO-GO** (échecs : precision, trap_rate, p95_latency_s)
