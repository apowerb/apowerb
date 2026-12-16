# Extraction de comptes rendus : anthropic/claude-sonnet-5-5

- Séparation : `eval` (12 réunions : m01, m03, m05, m07, m08, m10, m11, m13, m15, m17, m19, m20), 3 passage(s) chacune.
- Date du run : 2026-12-16. Prompt : v3.

| Mesure | Résultat | Seuil |
|---|---|---|
| Rappel des éléments principaux | 84.0 % | ≥ 85 % |
| Précision | 87.0 % | ≥ 80 % |
| Pièges déclenchés | 20.0 % | ≤ 10 % |
| Bon responsable (actions retrouvées) | 100.0 % | ≥ 90 % |
| Latence p95 par réunion | 8.96 s | < 15 s |

Pour mémoire : rappel des éléments mineurs 70.8 %, bonne échéance 100.0 %, jalons retrouvés 100.0 % (0.0833 jalon(s) en trop par réunion), JSON invalide 0.0 %, doublons ignorés 0.
Coût : 1686 tokens en entrée et 683 en sortie par réunion, 0.010205 $ (grille litellm).

**Verdict : NO-GO** (échecs : recall_principal, trap_rate)
