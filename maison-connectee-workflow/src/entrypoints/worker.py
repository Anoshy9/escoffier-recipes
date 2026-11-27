"""Worker Mistral Workflows — maison connectée (Auvers-sur-Oise).

Enregistre les workflows `releve-energie-maison` et
`regulation-radiateurs-maison` et démarre le worker.
LE déploiement géré Mistral construit l'image depuis ce dépôt et le worker
s'authentifie via le token de service-account monté par la plateforme
(MISTRAL_SA_TOKEN_PATH).
"""

import asyncio
import sys
from pathlib import Path

# /app/src sur sys.path pour importer le package `workflows` du projet.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mistralai.workflows as workflows  # noqa: E402

from workflows.regulation import RegulationRadiateursWorkflow  # noqa: E402
from workflows.releve import ReleveEnergieWorkflow  # noqa: E402


async def main() -> None:
    await workflows.run_worker([ReleveEnergieWorkflow, RegulationRadiateursWorkflow])


if __name__ == "__main__":
    asyncio.run(main())
