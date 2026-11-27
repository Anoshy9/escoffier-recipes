# Maison connectée — Relevé d'énergie (Mistral Workflow)

Workflow Mistral qui relève chaque jour le compteur d'énergie de la maison
d'Auvers-sur-Oise via l'app SmartThings « Vibe » (OAuth, lecture seule) et
ajoute une ligne au CSV `releves-energie.csv`. **Silencieux** : aucune
notification en cas de succès ; une ligne `ERREUR` est consignée en cas
d'échec.

Depuis le 27/11/2026, le worker enregistre aussi le workflow
`regulation-radiateurs-maison` (voir plus bas) : hystérésis 6/10 °C sur
la plus froide des sondes intérieures, commutation des deux prises de
radiateurs (nécessite le scope `x:devices:*` sur l'app « Vibe »).

## Architecture

- **Déploiement géré** : Mistral Cloud construit l'image depuis ce dépôt et
  exécute le worker (authentification par service-account, aucun secret
  dans le code).
- **État durable** : le contenu du worker est sans état. Jetons SmartThings et
  CSV vivent dans une library Mistral « maison-connectee » (documents
  `smartthings-credentials.json`, `smartthings-tokens.json`,
  `releves-energie.csv`, `regulation-radiateurs.csv`), via l'API REST
  Libraries.
- **Chaîne de jetons** : access token 24 h ; refresh token 30 jours, renouvelé
  à chaque usage (usage unique). Après chaque refresh, le workflow
  **persiste immédiatement** les nouveaux jetons, sans quoi la chaîne casse.

## Format CSV

```
horodatage;kwh_cumules;watts
2026-10-27T12:17:02Z;9286.933;268.024
2026-10-28T08:00:00Z;ERREUR;<motif court>
```

Horodatage UTC ISO 8601 (Z), valeurs brutes sans unité.

## Régulation radiateurs (`regulation-radiateurs-maison`)

Règle validée par Frédéric le 27/11/2026 :

- **Référence** : la plus froide des quatre sondes intérieures (salle
  d'eau, porte d'entrée, porte-fenêtre, capteur de fuite d'eau),
  protection maximale contre le gel.
- **Seuil bas** : sous 6 °C → allumer les deux radiateurs.
- **Seuil haut** : au-dessus de 10 °C → éteindre les deux radiateurs.
- **Entre 6 et 10 °C** : aucune action (bande d'hystérésis, pas de
  clignotement).
- **Prises pilotées** : « Plug - Radiateur entrée » et
  « Radiateur Côté Cave » ; la commutation n'est envoyée que si l'état
  actuel diffère de la cible.
- **Sondes muettes** : une sonde sans relevé depuis plus de 12 h est
  ignorée ; si aucune sonde n'est fraîche, ligne `ERREUR` et aucune
  commutation (échec visible, jamais d'action à l'aveugle).
- **Journal** : chaque commutation réelle (ou erreur) est consignée dans
  `regulation-radiateurs.csv` (`horodatage;temp_min_c;action;detail`) ;
  les passages sans action restent silencieux.

La lecture reste possible avec `r:devices:*`, mais la commutation exige
le scope `x:devices:*` sur l'app « Vibe » (autorisation à refaire une
fois après ajout du scope).

## Réparation manuelle (chaîne cassée)

1. Si le refresh token meurt (`invalid_grant`) : régénérer le couple
   client/secret sur le portail développeur SmartThings
   (POST /v1/apps/{appId}/oauth/generate **avec** body clientName/scope/
   redirectUris/grantTypes), puis reprendre le flux d'autorisation
   (code via l'URL d'autorisation + échange) et mettre à jour
   `smartthings-tokens.json` et `smartthings-credentials.json` dans la
   library.
2. Le document le plus récent fait foi (les doublons
   momentanés sont nettoyés au passage suivant).

## Variables d'environnement (toutes optionnelles)

- `MAISON_LIBRARY_NAME` (défaut `maison-connectee`)
- `MAISON_ENERGY_DEVICE_ID` (défaut : le compteur d'énergie d'Auvers-sur-Oise)
- `MAISON_SEUIL_BAS` (défaut `6`, °C, régulation radiateurs)
- `MAISON_SEUIL_HAUT` (défaut `10`, °C, régulation radiateurs)
