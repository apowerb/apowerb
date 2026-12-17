# Comptes rendus de réunion : quel modèle extrait fiablement décisions et actions ?

Ce banc sert à choisir quels modèles proposer pour un agent de comptes rendus.
Un modèle est **Go** s'il atteint **tous** ces seuils sur les réunions d'évaluation :

- rappel des éléments *principaux* (décisions et actions) d'**au moins 85 %** ;
- précision sur l'ensemble de ce qu'il renvoie d'**au moins 80 %** ;
- il tombe dans les pièges (les éléments de `non_items`) dans **au plus 10 %** des cas ;
- le bon responsable sur **au moins 90 %** des actions retrouvées ;
- latence p95 par réunion **sous 15 s**.

Ces seuils ont été fixés avant le premier passage.

## Ce qu'on mesure

- 20 réunions fictives d'un même projet industriel (un moule pour un client),
  en français, dans `data/reunions/`. Les noms, entreprises et chiffres sont
  inventés. Chaque transcription a un en-tête daté et des horodatages ; certains
  intervenants utilisent des abréviations pour les entreprises, que le modèle
  doit savoir relier au bon nom.
- `data/reference_extraction.json` est la correction : 18 décisions, 42 actions,
  6 changements de date officielle (`jalons`) et 11 pièges (`non_items`). Elle a
  été écrite à la main à partir des transcriptions, **sans modèle**, et figée
  avant tout appel à un modèle. Chaque entrée garde la ligne et la citation
  exacte d'où elle vient, et `tests/test_meeting_minutes_bench.py` vérifie que
  chaque citation est bien sur sa ligne.
- Les pièges ressemblent à une décision ou à une action sans en être une : une
  intention (« je pense qu'on partira là-dessus »), une échéance pour décider,
  une date proposée puis refusée, une condition sans personne désignée.
- Un rappel (`reminder_of`) est une action confiée plus tôt et redite : un
  modèle peut légitimement la reprendre. Un report d'échéance indique l'action
  qu'il remplace (`supersedes`).
- Les éléments *principaux* et *mineurs* sont mesurés séparément.
- **Séparation stricte.** Le prompt est ajusté sur 8 réunions de développement
  (m02, m04, m06, m09, m12, m14, m16, m18). Le verdict vient des 12 autres, qu'on
  ne lit pas pendant les réglages.

## Comment on note

Aucun modèle ne juge un autre modèle. Le modèle renvoie chaque élément avec sa
réunion, son numéro de ligne et une citation recopiée de la transcription. Un
élément correspond à la correction quand il pointe la même ligne (ou que sa
citation recoupe celle de la référence) et qu'il est du même type. Le
responsable et l'échéance sont notés sur les éléments retrouvés. On relève aussi
les tokens, la latence et le coût par réunion.

## Limites

- Un seul projet, une seule langue, 20 réunions : un résultat dit comment un
  modèle se comporte sur ce genre de réunion, pas sur celles d'un client donné.
- La correction a été écrite par une seule personne.
- Les réunions s'enchaînent (une réunion reprend parfois une action d'une
  précédente), mais chacune est extraite seule : un changement de date n'est noté
  que d'après ce que dit sa propre transcription.

## Changements après le premier essai

Un premier passage de Claude Haiku (séparation `dev`, un passage) a montré trois
défauts de mesure. Ils ont été corrigés avant tout verdict, et rien n'a été ajouté
à la correction parce qu'un modèle s'y trompait.

- Cinq actions sont ancrées sur un ordre donné par quelqu'un d'autre (A08, A15,
  A19, A21, A36). La réponse de la personne en charge, à la ligne suivante, est
  maintenant acceptée (champ `lines`). Ces cinq-là ont été repérées par une règle
  mécanique sur la correction, pas d'après les réponses du modèle.
- Un élément en plus qui vise une action déjà retrouvée est un doublon : il ne
  compte ni comme trouvaille ni comme invention, et le rapport indique combien il y
  en a.
- Un rappel manquant (m12, ligne 14, rappel de A23) a été ajouté à la correction
  (A42), conformément à sa propre définition d'un rappel.

Les seuils n'ont pas changé.

Un deuxième passage a montré le cas inverse : quatre actions (A06, A07, A18, A33)
sont ancrées sur la réponse de la personne, alors que l'ordre qui la précède, adressé
à elle par son prénom, décrit la même action. Les deux lignes sont maintenant
acceptées. Ces quatre-là sont sorties d'une recherche mécanique sur les 20 réunions
(dev et eval traitées pareil), suivie d'une relecture qui a écarté deux faux positifs.

## Historique du prompt

- **v1** : premier jet (définitions de la correction, une seule règle de prudence).
- **v2** : règles ajoutées d'après les erreurs vues sur les réunions de
  développement (maintien provisoire, une décision par choix, engagements courts,
  dates de jalon, date de prochaine réunion). Aucune citation des transcriptions ni de
  la correction n'a été mise dans le prompt.

Les pièges de ce scénario reviennent par familles : une règle tirée d'une erreur vue
sur `dev` aide aussi sur les réunions d'évaluation qui contiennent la même famille de
pièges. Le verdict dit donc si le prompt tient sur les autres occurrences de ces
familles, pas s'il tiendrait sur n'importe quelle réunion.
- **v3** : la v2 envoyait tout changement de date de jalon dans `jalons` seulement,
  ce qui faisait rater une décision formelle qui change une date (D17, ratée dans 2
  passages sur 3). La règle devient : dans `jalons` ; et aussi dans `items` si une
  décision formelle l'a prise.

Une action confiée à deux personnes (A15) est comptée comme un seul élément. Un
modèle qui en renvoie un par personne voit le second compté comme un élément en
trop, ce qui arrive de temps en temps et que la correction ne rattrape pas.

## Résultats

Séparation `eval` (12 réunions), prompt v3 figé avant ce passage, 3 passages par
réunion. Rien n'a été retouché après avoir vu ces chiffres.

| Mesure | Haiku 5.5 | Sonnet 5.5 | Seuil |
|---|---|---|---|
| Rappel des éléments principaux | 85,3 % | 84,0 % | ≥ 85 % |
| Précision | 61,4 % | 87,0 % | ≥ 80 % |
| Pièges déclenchés | 20,0 % | 20,0 % | ≤ 10 % |
| Bon responsable (actions retrouvées) | 100 % | 100 % | ≥ 90 % |
| Latence p95 par réunion | 13,7 s | 9,0 s | < 15 s |
| Coût par réunion (grille litellm) | 0,0010 $ | 0,0102 $ | |
| Verdict | **No-go** (précision, pièges) | **No-go** (rappel, pièges) | |

Les rapports complets et les sorties brutes sont dans `results/`.

### Ce que les erreurs montrent

- **Le réglage sur `dev` ne passe pas tel quel sur `eval`.** Sur `dev` (prompt v3, 3
  passages), Haiku avait 90,7 % de rappel et 90,9 % de précision ; sur `eval`, la
  précision tombe à 61,4 %. Sonnet n'a été lancé que sur `eval`.
- **Deux décisions sont ratées par les deux modèles à chaque passage** : un
  fournisseur « écarté pour l'instant » (D07) et l'accord du client « à condition que
  le T1 tienne » (D18). La règle du prompt v2 (« pas de maintien provisoire ou sous
  réserve ») les exclut très probablement : elle a réglé un piège sur `dev` et coûte
  ces deux décisions sur `eval`. Ce lien n'a pas été testé, car on ne retouche plus le
  prompt après `eval`.
- **D09 (annonce d'organisation) et D06 (décision rapportée par un tiers)** sont
  surtout ratées par Sonnet.
- **Les 20 % de pièges viennent d'un seul piège (N01), déclenché par les deux modèles à
  chaque passage.** La ligne contient aussi un vrai engagement (« je regarderai
  Chemvalor aussi pour comparer ») : l'action proposée par les modèles est défendable.
- **Une partie des éléments « en trop » de Haiku sont de vrais engagements ou annonces
  que la correction ne contient pas** (par exemple m01:7, m01:13, m01:18, m05:13,
  m08:8, m11:14, m13:8). La précision de Haiku est donc une borne basse.
- Haiku classe parfois un engagement personnel (m11:12) ou un changement de date
  (m10:15) en décision.
- Haiku compte plus de tokens de sortie (environ 1 660 contre 680, raisonnement caché
  compris) : il coûte dix fois moins par réunion, mais il est plus lent au p95.

### Limites de ces résultats

- La correction est incomplète sur les éléments périphériques (annonces d'organisation,
  engagements courts, sous-actions). Elle n'a pas été complétée après `eval`, pour ne
  pas écrire la correction d'après les réponses.
- Elle a été écrite par une seule personne, et le piège N01 est ambigu.
- Les règles du prompt viennent d'erreurs vues sur `dev` ; les pièges du scénario
  reviennent par familles.
- Deux modèles du même fournisseur, deux comparaisons seulement.

### Pistes

- Une seconde annotation indépendante de la correction, avec une catégorie
  « périphérique » mesurée à part.
- Noter un piège par type d'élément (une décision piégée ne devrait pas se déclencher
  sur une action de la même ligne).
- Lancer d'autres fournisseurs par LiteLLM, avec le même prompt.

## Le même prompt, via un agent apowerb

Le banc peut aussi envoyer le prompt à un agent du produit (`--agent`) au lieu d'appeler
le modèle en direct : même réunions, même prompt v3, même notation, même séparation.

```bash
export APOWERB_URL=http://localhost:8000 APOWERB_EMAIL=... APOWERB_PASSWORD=...
uv run python bench/meeting_minutes/bench.py --model anthropic/claude-haiku-5-5 \
  --agent <agent> --split eval --repeats 3 --save agent-haiku-eval
```

L'agent est de type simple (pas « sequential »), sans outils, avec pour instruction le
message système du banc. L'API est appelée par `POST /api/adk/sessions` puis
`POST /api/adk/run_sse`, une session par appel. Un tour vide (message de secours
d'apowerb) compte comme un échec. L'image Docker testée est la 0.2.98.

| `eval`, prompt v3, 3 passages | Haiku seul | Haiku via apowerb | Sonnet seul | Sonnet via apowerb |
|---|---|---|---|---|
| Rappel des éléments principaux | 85,3 % | 88,0 % | 84,0 % | 84,0 % |
| Précision | 61,4 % | 63,4 % | 87,0 % | 87,8 % |
| Pièges déclenchés | 20,0 % | 20,0 % | 20,0 % | 13,3 % |
| Bon responsable | 100 % | 100 % | 100 % | 100 % |
| Latence p95 | 13,7 s | 16,5 s | 9,0 s | 8,7 s |
| Tokens en entrée | 1 686 | 8 025 | 1 686 | 8 025 |
| Tokens en sortie (raisonnement compris) | 1 659 | 1 993 | 683 | 764 |
| Coût par réunion (grille litellm) | 0,0010 $ | 0,0018 $ | 0,0102 $ | 0,0237 $ |
| Verdict | No-go | No-go | No-go | No-go |

Échecs : Haiku seul (précision, pièges), Haiku via apowerb (précision, pièges, latence),
Sonnet seul (rappel, pièges), Sonnet via apowerb (rappel, pièges).

### Ce que la comparaison montre

- **La qualité de l'extraction ne change pas de façon mesurable.** Les écarts sont de
  quelques points, ce qui reste dans le bruit de 12 réunions et 3 passages. Aucun test
  statistique n'a été fait. Les deux modèles tombent toujours sur le piège N01.
- **apowerb ajoute environ 6 300 tokens d'instructions en entrée à chaque appel**
  (8 025 contre 1 686). Le coût affiché est surestimé : l'API met en cache la plus
  grande partie de ces tokens et les facture moins cher, ce que la grille litellm
  ignore. Le surcoût réel est donc plus faible.
- **Haiku perd environ 3 secondes de latence au p95** et passe sous le seuil des 15 s
  (13,7 s à 16,5 s). Sonnet ne change pas.

### Limites de cette comparaison

- Le banc ne contrôle ni la température ni les instructions que l'agent ajoute au
  prompt. Les deux modèles raisonnent avant de répondre dans les deux modes.
- Un premier passage Sonnet via apowerb a échoué avant tout appel au modèle (l'agent
  n'existait pas encore) ; il a été écarté et refait, une seule fois.
- Un seul agent par modèle, sur une installation locale de l'image 0.2.98.
