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
