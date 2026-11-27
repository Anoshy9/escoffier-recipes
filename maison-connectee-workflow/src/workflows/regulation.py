"""Workflow « regulation-radiateurs-maison » (Auvers-sur-Oise).

Régulation des radiateurs par hystérésis : allume les deux prises de
radiateurs si la température la plus froide des sondes passe sous le seuil
bas (6 °C par défaut), les éteint si elle repasse au-dessus du seuil haut
(10 °C par défaut). Entre les deux seuils : aucune action (bande
d'hystérésis, pas de clignotement). Silencieux en cas de succès ; chaque
commutation réelle (ou erreur) est consignée dans le CSV
`regulation-radiateurs.csv` de la library « maison-connectee ».

Sondes de température (toutes intérieures) : salle d'eau, porte d'entrée,
porte-fenêtre, capteur de fuite d'eau. La plus froide pilote la décision
(protection maximale contre le gel, choix de Frédéric, 27/11/2026).

Prises de radiateurs : « Plug - Radiateur entrée » et « Radiateur Côté
Cave » (les deux, même décision).

Chaîne de jetons : identique à releve-energie-maison (app OAuth « Vibe »,
scopes r:devices:* + x:devices:*, access 24 h, refresh 30 j à usage unique,
persistance IMMÉDIATE après chaque refresh).

Comportements clés :
- lecture GET /v1/devices/{id}/status (horodatages inclus) pour ignorer
  une sonde muette depuis plus de STALE_MAX_HEURES ;
- si aucune sonde fraîche : ligne ERREUR, aucune commutation ;
- commutation POST /v1/devices/{id}/commands (capability switch), envoyée
  seulement si l'état actuel de la prise diffère de la cible ;
- jamais de trou silencieux : erreur = ligne ERREUR dans le CSV.

Attention sandbox : imports non déterministes (httpx, os, json, modules
d'I/O) uniquement dans le corps de l'activité, jamais en tête de module.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import mistralai.workflows as workflows
from pydantic import BaseModel

CSV_DOC = "regulation-radiateurs.csv"
CSV_HEADER = "horodatage;temp_min_c;action;detail"
TOKENS_DOC = "smartthings-tokens.json"
CREDENTIALS_DOC = "smartthings-credentials.json"

# Sondes de température intérieures (label SmartThings -> deviceId).
SONDES_TEMPERATURE: dict[str, str] = {
    "salle-deau": "b7182938-893a-4fd7-b4a3-7c6998985093",
    "porte-entree": "b2c95140-10ed-419c-bc61-71fbd4d54c1b",
    "porte-fenetre": "3608c108-c011-4796-a088-1a6538972b29",
    "capteur-fuite": "1f546890-2ea2-41e5-9a93-06eaf5fa15b1",
}

# Prises de radiateurs (label SmartThings -> deviceId).
PRISES_RADIATEURS: dict[str, str] = {
    "radiateur-entree": "8a79713b-4b66-4dca-bd13-3f1c9aca32e1",
    "radiateur-cote-cave": "cd9ea9f3-ceef-46e4-9cc6-3871958012eb",
}

SEUIL_BAS_DEFAUT = 6.0
SEUIL_HAUT_DEFAUT = 10.0
STALE_MAX_HEURES = 12.0
NB_ESSAIS = 3


class RegulationInput(BaseModel):
    """Entrée du workflow. ``source`` : traçabilité uniquement."""

    source: str = "schedule"


class RegulationResult(BaseModel):
    statut: str
    horodatage: str
    temp_min_c: float | None = None
    sonde_froide: str | None = None
    action: str | None = None
    detail: str | None = None


def _utcnow_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _motif(exc: Exception) -> str:
    """Motif court, sans point-virgule ni retour ligne, pour le CSV."""
    texte = f"{type(exc).__name__}: {exc}"
    texte = texte.replace(";", ",").replace("\n", " ").replace("\r", " ")
    return texte[:120]


def decision_hysteresis(temp_min: float, seuil_bas: float, seuil_haut: float) -> str | None:
    """Cible des radiateurs : « on » sous le seuil bas, « off » au-dessus
    du seuil haut, None dans la bande d'hystérésis (aucune action)."""
    if temp_min < seuil_bas:
        return "on"
    if temp_min > seuil_haut:
        return "off"
    return None


def _extraire_temperature(payload: dict[str, Any]) -> tuple[float, datetime] | None:
    """(température °C, horodatage) depuis la réponse /status, sinon None.

    Accepte l'unité F (conversion) ; valeurs numériques ou chaînes.
    """
    main = payload.get("components", {}).get("main", {})
    mesure = main.get("temperatureMeasurement", {}).get("temperature", {})
    valeur = mesure.get("value")
    horodatage = mesure.get("timestamp")
    if valeur is None or not horodatage:
        return None
    try:
        temp = float(valeur)
    except (TypeError, ValueError):
        return None
    if (mesure.get("unit") or "C").upper() == "F":
        temp = (temp - 32.0) / 1.8
    try:
        moment = datetime.fromisoformat(str(horodatage).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return temp, moment


def _extraire_switch(payload: dict[str, Any]) -> str | None:
    """État du switch principal depuis la réponse /status, sinon None."""
    main = payload.get("components", {}).get("main", {})
    etat = main.get("switch", {}).get("switch", {}).get("value")
    return str(etat) if etat is not None else None


def _sanitiser_csv(csv_text: str) -> list[str]:
    """Lignes non vides du CSV ; l'en-tête est ajouté s'il est absent."""
    lignes = [l.strip() for l in (csv_text or "").splitlines() if l.strip()]
    if not lignes or not lignes[0].lower().startswith("horodatage"):
        lignes.insert(0, CSV_HEADER)
    return lignes


@workflows.activity(retry_policy_max_attempts=1)
async def regulator() -> dict[str, Any]:
    """Activité complète : chargement de l'état, lecture, décision, commutation.

    Pas de retry SDK (retry_policy_max_attempts=1) : un rejou relancerait
    la lecture avec des jetons d'entrée périmés si un refresh a eu lieu,
    ce qui casserait la chaîne du refresh token à usage unique. Les
    réessais réseau sont gérés dans la boucle interne, comme dans
    releve.py.
    """
    import json
    import os

    import httpx

    from workflows import smartthings as st
    from workflows import state_store

    horodatage = _utcnow_str()
    maintenant = datetime.now(timezone.utc)
    library_name = os.environ.get("MAISON_LIBRARY_NAME", "maison-connectee")
    seuil_bas = float(os.environ.get("MAISON_SEUIL_BAS", SEUIL_BAS_DEFAUT))
    seuil_haut = float(os.environ.get("MAISON_SEUIL_HAUT", SEUIL_HAUT_DEFAUT))
    stale_max = timedelta(hours=STALE_MAX_HEURES)

    async with httpx.AsyncClient(base_url=state_store.MISTRAL_API, timeout=60.0) as http:
        lib_id = await state_store.trouver_ou_creer_library(http, library_name)

        creds_brut = await state_store.lire_texte(http, lib_id, CREDENTIALS_DOC)
        if not creds_brut:
            raise RuntimeError(
                f"Document {CREDENTIALS_DOC} introuvable dans la library {library_name}"
            )
        creds = json.loads(creds_brut)
        client_id = creds["oauthClientId"]
        client_secret = creds["oauthClientSecret"]

        tokens_brut = await state_store.lire_texte(http, lib_id, TOKENS_DOC)
        if not tokens_brut:
            raise RuntimeError(
                f"Document {TOKENS_DOC} introuvable dans la library {library_name}"
            )
        tokens: dict[str, Any] = json.loads(tokens_brut)

        async def _persister_jetons() -> None:
            await state_store.ecrire_document(
                http, lib_id, TOKENS_DOC, json.dumps(tokens, indent=2).encode()
            )

        csv_texte = await state_store.lire_texte(http, lib_id, CSV_DOC, defaut="")

        def _ajouter_ligne(ligne: str) -> list[str]:
            lignes = _sanitiser_csv(csv_texte or "")
            if lignes[-1] != ligne:
                lignes.append(ligne)
            return lignes

        async with httpx.AsyncClient(base_url=st.ST_BASE, timeout=60.0) as st_http:

            async def _get_avec_refresh(chemin: str) -> dict[str, Any]:
                """GET avec refresh OAuth sur 401 + persistance immédiate."""
                nonlocal tokens
                derniere_erreur: Exception | None = None
                for essai in range(NB_ESSAIS):
                    resp = await st_http.get(
                        chemin,
                        headers={"Authorization": f"Bearer {tokens['access_token']}"},
                    )
                    if resp.status_code == 401:
                        try:
                            jetons = await st.rafraichir_jetons(
                                st_http, client_id, client_secret,
                                tokens["refresh_token"],
                            )
                        except Exception as exc:
                            raise RuntimeError(f"Refresh OAuth en échec: {_motif(exc)}")
                        tokens = {**tokens, **jetons, "obtained_at": horodatage}
                        await _persister_jetons()
                        print("Jetons SmartThings rafraîchis et persistés.")
                        continue
                    try:
                        resp.raise_for_status()
                        return resp.json()
                    except Exception as exc:
                        derniere_erreur = exc
                        if essai < NB_ESSAIS - 1:
                            import asyncio

                            await asyncio.sleep(2 ** essai)
                assert derniere_erreur is not None
                raise derniere_erreur

            async def _post_avec_refresh(chemin: str, corps: dict[str, Any]) -> None:
                """POST (commutation) avec refresh OAuth sur 401."""
                nonlocal tokens
                for essai in range(NB_ESSAIS):
                    resp = await st_http.post(
                        chemin,
                        headers={"Authorization": f"Bearer {tokens['access_token']}"},
                        json=corps,
                    )
                    if resp.status_code == 401:
                        try:
                            jetons = await st.rafraichir_jetons(
                                st_http, client_id, client_secret,
                                tokens["refresh_token"],
                            )
                        except Exception as exc:
                            raise RuntimeError(f"Refresh OAuth en échec: {_motif(exc)}")
                        tokens = {**tokens, **jetons, "obtained_at": horodatage}
                        await _persister_jetons()
                        continue
                    if 200 <= resp.status_code < 300:
                        return
                    try:
                        resp.raise_for_status()
                    except Exception as exc:
                        if essai < NB_ESSAIS - 1:
                            import asyncio

                            await asyncio.sleep(2 ** essai)
                            continue
                        raise
                raise RuntimeError("POST en échec après essais")

            # 1. Températures (la plus froide des sondes fraîches pilote).
            temperatures: dict[str, tuple[float, datetime]] = {}
            sondes_injoignables: list[str] = []
            for nom, device_id in SONDES_TEMPERATURE.items():
                try:
                    payload = await _get_avec_refresh(
                        f"/v1/devices/{device_id}/status"
                    )
                    extrait = _extraire_temperature(payload)
                    if extrait is None:
                        sondes_injoignables.append(nom)
                        continue
                    temperatures[nom] = extrait
                except Exception:
                    sondes_injoignables.append(nom)

            fraiches = {
                nom: (temp, moment)
                for nom, (temp, moment) in temperatures.items()
                if (maintenant - moment) <= stale_max
            }

            def _consigner(action: str, temp_txt: str, detail: str) -> dict[str, Any]:
                return {
                    "horodatage": horodatage,
                    "temp_min_c": temp_txt,
                    "action": action,
                    "detail": detail,
                }

            if not fraiches:
                motif = (
                    f"aucune sonde fraîche (muettes: "
                    f"{','.join(sorted(sondes_injoignables)) or 'toutes'})"
                )
                ligne = f"{horodatage};;ERREUR;{motif}"[:200]
                lignes = _ajouter_ligne(ligne)
                await state_store.ecrire_document(
                    http, lib_id, CSV_DOC, ("\n".join(lignes) + "\n").encode()
                )
                print(f"Régulation ERREUR: {ligne}")
                return {
                    "statut": "erreur",
                    "horodatage": horodatage,
                    "temp_min_c": None,
                    "sonde_froide": None,
                    "action": "ERREUR",
                    "detail": motif,
                }

            sonde_froide = min(fraiches, key=lambda n: fraiches[n][0])
            temp_min = fraiches[sonde_froide][0]
            cible = decision_hysteresis(temp_min, seuil_bas, seuil_haut)

            detail_sondes = (
                f"sonde={sonde_froide};muettes={','.join(sorted(sondes_injoignables)) or 'aucune'}"
            )

            if cible is None:
                # Bande d'hystérésis : silencieux, aucune ligne CSV.
                return {
                    "statut": "ok",
                    "horodatage": horodatage,
                    "temp_min_c": temp_min,
                    "sonde_froide": sonde_froide,
                    "action": "aucune",
                    "detail": detail_sondes,
                }

            # 2. Commuter uniquement les prises dont l'état diffère de la cible.
            commutes: list[str] = []
            erreurs: list[str] = []
            for nom, device_id in PRISES_RADIATEURS.items():
                etat: str | None = None
                try:
                    payload = await _get_avec_refresh(f"/v1/devices/{device_id}/status")
                    etat = _extraire_switch(payload)
                except Exception:
                    etat = None  # état inconnu : on tente quand même la commutation
                if etat == cible:
                    continue
                try:
                    await _post_avec_refresh(
                        f"/v1/devices/{device_id}/commands",
                        {"commands": [{"capability": "switch", "command": cible}]},
                    )
                    commutes.append(f"{nom}:{cible}")
                except Exception as exc:
                    erreurs.append(f"{nom}:{_motif(exc)}")

            action = cible if commutes else ("aucune" if not erreurs else "partielle")
            detail = ";".join(
                [detail_sondes]
                + ([f"commutes={','.join(commutes)}"] if commutes else [])
                + ([f"erreurs={','.join(erreurs)}"] if erreurs else [])
            )

            statut = "erreur" if erreurs and not commutes else "ok"

            # Ligne CSV : commutation réelle ou erreur, jamais les no-op.
            if commutes or erreurs:
                action_csv = cible if commutes else "ERREUR"
                ligne = f"{horodatage};{temp_min};{action_csv};{detail}"[:400]
                lignes = _ajouter_ligne(ligne)
                await state_store.ecrire_document(
                    http, lib_id, CSV_DOC, ("\n".join(lignes) + "\n").encode()
                )

            print(f"Régulation {statut}: temp_min={temp_min} ({sonde_froide}) cible={cible} commutes={commutes or 'aucune'} erreurs={erreurs or 'aucune'}")
            return {
                "statut": statut,
                "horodatage": horodatage,
                "temp_min_c": temp_min,
                "sonde_froide": sonde_froide,
                "action": action,
                "detail": detail,
            }


@workflows.workflow.define(
    name="regulation-radiateurs-maison",
    workflow_display_name="Régulation radiateurs maison",
    workflow_description=(
        "Hystérésis 6/10 °C sur la plus froide des sondes intérieures : "
        "allume les deux radiateurs sous 6 °C, les éteint au-dessus de 10 °C, "
        "aucune action entre les deux. Chaque commutation est consignée dans "
        "regulation-radiateurs.csv."
    ),
)
class RegulationRadiateursWorkflow:
    @workflows.workflow.entrypoint
    async def run(self, input: RegulationInput) -> RegulationResult:
        donnees = await regulator()
        return RegulationResult(**donnees)
