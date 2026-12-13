"""Data update coordinator for the EyeOnSaur integration."""

import asyncio
import logging
from asyncio import Task
from calendar import monthrange
from collections import Counter
from datetime import datetime, timedelta

from aiohttp import ClientResponseError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_registry import async_get
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util.dt import as_local
from homeassistant.util.dt import now as hass_now
from saur_client import (
    SaurApiError,
    SaurClient,
    SaurResponseContracts,
    SaurResponseDelivery,
    SaurResponseLastKnow,
    SaurResponseMonthly,
    SaurResponseWeekly,
)

from .device import Compteur, Compteurs, extract_compteurs_from_area
from .helpers.const import (
    DEV,
    DOMAIN,
    ENTRY_CLIENTID,
    ENTRY_COMPTEURID,
    ENTRY_LOGIN,
    ENTRY_PASS,
    ENTRY_TOKEN,
    POLLING_INTERVAL,
)
from .helpers.saur_db import SaurDatabaseHelper
from .models import (
    ConsumptionData,
    ConsumptionDatas,
    Contract,
    Contracts,
    ContratId,
    RelevePhysique,
    SaurData,
    SectionId,
    StrDate,
    TheoreticalConsumptionDatas,
)
from .recorder import SaurRecorder

# Configuration du logging
_LOGGER = logging.getLogger(__name__)


class SaurCoordinator(DataUpdateCoordinator[SaurData]):
    """Data update coordinator for the EyeOnSaur integration."""

    UPDATE_DEBOUNCE = POLLING_INTERVAL

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        db_helper: SaurDatabaseHelper,
        recorder: SaurRecorder,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="EyeOnSaur Coordinator",
            update_interval=POLLING_INTERVAL,
            always_update=True,
        )
        self.hass = hass
        self.entry = entry
        self.client = SaurClient(
            login=self.entry.data[ENTRY_LOGIN],
            password=self.entry.data[ENTRY_PASS],
            unique_id=self.entry.data[ENTRY_COMPTEURID],
            token=self.entry.data[ENTRY_TOKEN],
            clientId=self.entry.data[ENTRY_CLIENTID],
            dev_mode=DEV,
        )
        self.db_helper = db_helper
        self.recorder = recorder
        self._cached_data: SaurData = SaurData(
            saurClientId=self.entry.data[ENTRY_CLIENTID],
            compteurs=Compteurs([]),
            contracts=Contracts([]),
        )
        self._last_update_time: datetime = datetime.min

        # Vrai une fois les entités créées : l'injection devient possible
        self._entities_ready = False
        self._background_tasks: list[Task[None]] = []

    async def async_shutdown(self) -> None:
        """
        Arrête le coordinateur et ferme la session aiohttp."""
        _LOGGER.debug("Arrêt du coordinateur")
        for task in self._background_tasks:
            task.cancel()
        if self.client:
            await self.client.close_session()
        await super().async_shutdown()

    async def async_config_entry_first_refresh(self) -> None:
        """Handle the first refresh."""

        _LOGGER.debug("🔥🔥 async_config_entry_first_refresh 🔥🔥")
        await self.db_helper.async_init_db()

        response_contrats: SaurResponseContracts = (
            await self.client.get_contracts()
        )
        if response_contrats is None:
            raise HomeAssistantError(
                "Impossible de récupérer les contrats depuis l'API SAUR."
            )
        _LOGGER.debug("🔥🔥 response_contrats %s 🔥🔥", response_contrats)
        _update_token_in_config_entry(self.hass, self.entry, self.client)

        # Extraction des contrats
        clients = response_contrats.get("clients", [])
        if not clients:
            raise HomeAssistantError(
                "Aucun client trouvé dans la réponse des contrats."
            )

        contracts: list[Contract] = [
            Contract(
                contract_id=ContratId(client.get("clientId", "")),
                contract_name=client.get("contractName", ""),
                isContractTerminated=False,  # TODO
            )
            for client in clients
        ]

        compteurs: Compteurs = extract_compteurs_from_area(response_contrats)
        for compteur in compteurs:
            _LOGGER.debug(" J'AI UN COMPTEUR : %s", compteur)

        self._cached_data = SaurData(
            saurClientId=self._cached_data.saurClientId,
            compteurs=compteurs,
            contracts=Contracts(contracts),
        )
        # Update With delivery points AND Last
        self._cached_data = await self.update_compteurs_with_delivery_points(
            self._cached_data
        )

        _LOGGER.debug("🔥🔥 self._cached_data %s 🔥🔥", self._cached_data)

        # now: datetime = (
        #     datetime.now(UTC) - timedelta(days=1) - timedelta(hours=10)
        # )

        device_registry = dr.async_get(self.hass)  # MODIF
        # Créer une tâche pour chaque compteur
        for compteur in self._cached_data.compteurs:
            if compteur.isContractTerminated:
                continue

            # Créer un device pour le compteur
            device_info = DeviceInfo(
                identifiers={(DOMAIN, compteur.contractId)},
                name=f"Contrat {compteur.contractName} ({compteur.contractId})",
                manufacturer="EyeOnSaur",
                model="Contrat",
                entry_type=DeviceEntryType.SERVICE,
                serial_number=compteur.clientId,
                configuration_url="https://mon-espace.saurclient.fr/",
            )

            # Enregistrer le device dans le device registry
            device_registry.async_get_or_create(
                config_entry_id=self.entry.entry_id,
                **device_info,  # MODIFclientId
            )

            task = self.hass.async_create_task(
                self._async_backfill_months(compteur)
            )
            self._background_tasks.append(task)
        # await asyncio.gather(*self._background_tasks)
        await super().async_config_entry_first_refresh()

    async def async_inject_all_historical_data(self) -> None:
        """Injecte les données historiques pour tous les compteurs.

        Doit être appelé APRÈS la création des entités (async_forward_entry_setups),
        car l'injection nécessite que les entités existent dans le registre HA.
        """
        # Attendre que les tâches de fond (fetch + store SQLite) soient terminées
        if self._background_tasks:
            _LOGGER.debug(
                "Attente de %d tâches de fond avant injection...",
                len(self._background_tasks),
            )
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
            self._background_tasks.clear()
        self._entities_ready = True

        for compteur in self._cached_data.compteurs:
            if compteur.isContractTerminated:
                continue

            all_consumptions: TheoreticalConsumptionDatas = (
                await self.db_helper.async_get_all_consumptions_with_absolute(
                    compteur.sectionId
                )
            )
            if all_consumptions:
                _LOGGER.debug(
                    "Injection des données historiques pour %s (%d entrées)",
                    compteur.sectionId,
                    len(all_consumptions),
                )
                await self._async_inject_historical_data(
                    all_consumptions, compteur
                )

    async def _async_update_data(self) -> SaurData:
        """Fetch data from the API and update the database."""
        _LOGGER.debug(
            "🔥🔥🔥🔥 _async_update_data 🔥🔥🔥🔥",
        )
        now: datetime = datetime.now()

        if (
            self._last_update_time is not None
            and (now - self._last_update_time) < self.UPDATE_DEBOUNCE
        ):
            _LOGGER.debug(
                "Debouncing _async_update_data. Returning cached data."
            )
            return self._cached_data

        self._last_update_time = now

        errors: list[SaurApiError] = []
        for compteur in self._cached_data.compteurs:
            # Récupérer et stocker les données hebdomadaires
            await self._async_fetch_and_store_weekly_data(compteur=compteur)
            # Récupérer l'ancre (dernier relevé physique)
            try:
                await self._async_apifetch_lastknown_data(compteur)
            except SaurApiError as err:
                _LOGGER.warning(
                    "Relevé indisponible pour %s: %s", compteur.sectionId, err
                )
                errors.append(err)

        if errors and len(errors) == len(self._cached_data.compteurs):
            self._last_update_time = datetime.min
            raise UpdateFailed(str(errors[0])) from errors[0]

        if self._entities_ready:
            await self.async_inject_all_historical_data()

        return self._cached_data

    async def _async_fetch_and_store_weekly_data(
        self, compteur: Compteur
    ) -> None:
        """Récupère les données hebdomadaires et les stocke dans
        la base de données."""
        # La SAUR corrige les valeurs plusieurs jours après coup
        now: datetime = hass_now() - timedelta(days=7)
        try:
            weekly_data: SaurResponseWeekly = (
                await self.client.get_weekly_data(
                    now.year,
                    now.month,
                    now.day,
                    compteur.sectionId,
                )
            )
            if weekly_data and weekly_data.get("consumptions"):
                # Transformer les données hebdomadaires en ConsumptionDatas
                consumptiondatas = ConsumptionDatas(
                    [
                        ConsumptionData(
                            startDate=item["startDate"],
                            value=item["value"],
                            rangeType=item["rangeType"],
                        )
                        for item in weekly_data["consumptions"]
                    ]
                )

                # Écrire les données dans la base de données
                await self.db_helper.async_write_consumptions(
                    consumptiondatas, SectionId(compteur.sectionId)
                )
                _LOGGER.debug(
                    "🔥🔥 Données hebdomadaires stockées dans la base"
                    "de données pour %s 🔥🔥",
                    compteur.sectionId,
                )
            else:
                _LOGGER.debug(
                    "Aucune donnée hebdomadaire à stocker pour %s",
                    compteur.sectionId,
                )
        except Exception as e:
            _LOGGER.error(
                "Erreur lors de la récupération des données hebdomadaires"
                f"pour {compteur.sectionId}: {e}"
            )

    async def _async_apifetch_lastknown_data(self, compteur: Compteur) -> None:
        """Fetch the last known data from the API."""
        lastknown_data: SaurResponseLastKnow = (
            await self.client.get_lastknown_data(compteur.sectionId)
        )
        _LOGGER.debug(
            "🔥🔥 _async_apifetch_lastknown_data %s 🔥🔥",
            lastknown_data,
        )

        if lastknown_data and "readingDate" in lastknown_data:
            releve_physique = RelevePhysique(
                date=StrDate(str(lastknown_data.get("readingDate"))),
                valeur=lastknown_data.get("indexValue", 0.0),
            )
            await self.db_helper.async_update_anchor(
                releve_physique, compteur.sectionId
            )

            # Mise à jour directe de l'attribut
            self.updateRelevePhysique(compteur, releve_physique)
            # self.cached_data.releve_physique = releve_physique

    async def _async_apifetch_and_sqlstore_monthly_data(
        self, year: int, month: int, section_id: SectionId
    ) -> None:
        """Récupère et stocke les données mensuelles."""
        try:
            monthly_data: SaurResponseMonthly = (
                await self.client.get_monthly_data(year, month, section_id)
            )
        except (ClientResponseError, SaurApiError):
            _LOGGER.warning(
                "Données SAUR indisponibles pour %s-%02d", year, month
            )
            return
        if not monthly_data:
            return
        consumptiondatas: ConsumptionDatas = ConsumptionDatas(
            [
                ConsumptionData(
                    startDate=item["startDate"],
                    value=item["value"],
                    rangeType=item["rangeType"],
                )
                for item in monthly_data["consumptions"]
            ]
        )
        await self.db_helper.async_write_consumptions(
            consumptiondatas, section_id
        )

    async def _async_backfill_months(self, compteur: Compteur) -> None:
        """Récupère les mois incomplets depuis le dernier relevé physique.

        Les deux derniers mois sont toujours relus : leurs valeurs peuvent
        encore être corrigées par la SAUR.
        """
        known_days = Counter(
            consumption.date[:7]
            for consumption in (
                await self.db_helper.async_get_all_consumptions_with_absolute(
                    compteur.sectionId
                )
            )
        )
        today = hass_now()
        current = today.year * 12 + today.month - 1
        try:
            start = as_local(
                datetime.fromisoformat(compteur.releve_physique.date)
            )
            first = start.year * 12 + start.month - 1
        except ValueError:  # relevé physique indisponible
            first = current - 1
        # Au plus 3 ans d'historique, et toujours les deux derniers mois
        first = min(max(first, current - 36), current - 1)

        for index in range(first, current + 1):
            year, month = index // 12, index % 12 + 1
            is_complete = (
                known_days[f"{year}-{month:02d}"] >= monthrange(year, month)[1]
            )
            if is_complete and index < current - 1:
                continue
            await self._async_apifetch_and_sqlstore_monthly_data(
                year, month, compteur.sectionId
            )

    async def _async_inject_historical_data(
        self,
        all_consumptions: TheoreticalConsumptionDatas,
        compteur: Compteur,
    ) -> None:
        """Injecte les données historiques dans le recorder."""
        if not all_consumptions:
            return

        # Accéder à l'enregistrement des entités
        entity_registry = async_get(self.hass)

        # Récupérer l'entité via l'ID unique
        entity_entry = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{compteur.serial_number}_water_statistics"
        )

        if entity_entry:
            # Entité trouvée
            _LOGGER.debug(
                "_async_inject_historical_data : Entité trouvée : %s",
                entity_entry,
            )
        else:
            # Entité non trouvée
            _LOGGER.warning(
                "_async_inject_historical_data : Entité non trouvée pour %s. "
                "L'injection des données historiques est ignorée.",
                f"{compteur.serial_number}_water_statistics",
            )
            return

        # default_section_id = f"{compteur.sectionId}"
        # entity_entry = f"{compteur.serial_number}"
        for a_consumption in all_consumptions:
            date_formatted = datetime.fromisoformat(a_consumption.date)
            _LOGGER.debug(
                "🔥🔥 all_consumptions compteur.sectionId: %s %s %s 🔥🔥",
                compteur.sectionId,
                date_formatted,
                a_consumption.indexValue,
            )
            await self.recorder.async_inject_historical_data(
                entity_entry,
                date_formatted,
                a_consumption.indexValue,
            )

    def updateRelevePhysique(
        self, compteur: Compteur, releve_physique: RelevePhysique
    ) -> None:
        """
        Met à jour le relevé physique d'un compteur dans self.cached_data.
        """
        for i, c in enumerate(self._cached_data.compteurs):
            if c.sectionId == compteur.sectionId:
                self._cached_data.compteurs[i] = Compteur(
                    sectionId=c.sectionId,
                    clientReference=c.clientReference,
                    clientId=c.clientId,
                    contractName=c.contractName,
                    contractId=c.contractId,
                    isContractTerminated=c.isContractTerminated,
                    date_installation=c.date_installation,
                    pairingTechnologyCode=c.pairingTechnologyCode,
                    releve_physique=releve_physique,  # Update
                    manufacturer=c.manufacturer,
                    model=c.model,
                    serial_number=c.serial_number,
                )
                return  # Met à jour et sort de la fonction

        print(f"Compteur non trouvé dans le cache: {compteur.sectionId}")

    async def update_compteurs_with_delivery_points(
        self, saur_data: SaurData
    ) -> SaurData:
        """
        Met à jour les données des compteurs avec les informations
        des points de livraison.
        """
        compteurs = saur_data.compteurs
        for compteur in compteurs:
            _LOGGER.debug(" J'AI UN COMPTEUR : %s", compteur)

        # 1. Lancer toutes les requêtes DELIVERY en parallèle
        delivery_tasks = [
            async_get_delivery_data(self.client, compteur.sectionId)
            for compteur in compteurs
        ]
        delivery_results = await asyncio.gather(
            *delivery_tasks, return_exceptions=True
        )

        # 2. Lancer toutes les requêtes LAST en parallèle
        last_tasks = [
            async_get_last_data(self.client, compteur.sectionId)
            for compteur in compteurs
        ]
        last_results = await asyncio.gather(
            *last_tasks, return_exceptions=True
        )

        # 3. Mettre à jour les compteurs avec les données DELIVERY et LAST
        updated_compteurs: list[Compteur] = []
        for i, compteur in enumerate(compteurs):
            delivery_data = delivery_results[i]
            last_data = last_results[i]

            if isinstance(delivery_data, Exception):
                _LOGGER.error(
                    "Erreur lors de la mise à jour du compteur %s avec les "
                    "données DELIVERY: %s. Utilisation des anciennes données.",
                    compteur.sectionId,
                    delivery_data,
                )
            else:
                compteur.update_delivery(delivery_data)

            if isinstance(last_data, Exception):
                _LOGGER.error(
                    "Erreur lors de la mise à jour du compteur %s avec les "
                    "données LAST: %s. Utilisation des anciennes données.",
                    compteur.sectionId,
                    last_data,
                )
            else:
                compteur.update_last(last_data)

            updated_compteurs.append(compteur)

        # 4. Créer une nouvelle instance de SaurData avec la liste mise à jour
        new_base_data = SaurData(
            saurClientId=saur_data.saurClientId,
            compteurs=Compteurs(updated_compteurs),
            contracts=saur_data.contracts,
        )
        return new_base_data


def update_compteur(
    deliverypoints: SaurResponseDelivery,
    compteur_template: Compteur,
) -> Compteur:
    """Extrait les informations du compteur à partir du JSON
    deliverypoints et renvoie un objet Compteur."""

    meter = deliverypoints.get("meter", {})
    releve_physique = RelevePhysique(
        date=StrDate("1970-01-01T00:00:00"), valeur=0.0
    )

    compteur = Compteur(
        sectionId=deliverypoints.get("sectionSubscriptionId", "N/A"),
        clientReference=compteur_template.clientReference,
        clientId=compteur_template.clientId,
        contractName=compteur_template.contractName,
        contractId=compteur_template.contractId,
        isContractTerminated=compteur_template.isContractTerminated,
        date_installation=meter.get("installationDate", "1900-01-01T00:00:00"),
        pairingTechnologyCode=meter.get("pairingTechnologyCode", "N/A"),
        releve_physique=releve_physique,
        manufacturer=meter.get("meterBrandCode", None),
        model=meter.get("meterModelCode", None),
        serial_number=meter.get("trueRegistrationNumber", None),
    )
    return compteur


def _update_token_in_config_entry(
    hass: HomeAssistant, entry: ConfigEntry, client: SaurClient
) -> None:
    """Met à jour le token dans l'entrée de configuration si nécessaire."""
    if client.access_token != entry.data[ENTRY_TOKEN]:
        new_data = entry.data.copy()
        new_data[ENTRY_TOKEN] = client.access_token
        new_data[ENTRY_CLIENTID] = client.clientId
        hass.config_entries.async_update_entry(entry, data=new_data)


async def async_get_delivery_data(
    client: SaurClient, section_id: SectionId
) -> SaurResponseDelivery:
    """Récupère les données de l'endpoint DELIVERY pour un seul compteur."""
    try:
        if not (
            delivery_data := await client.get_deliverypoints_data(section_id)
        ):
            raise HomeAssistantError(
                f"Aucune donnée DELIVERY trouvée pour sectionId: {section_id}"
            )
        return delivery_data
    except Exception as e:
        raise HomeAssistantError(
            "Erreur lors de la récupération des données DELIVERY"
            f"pour {section_id}: {e}"
        )


async def async_get_last_data(
    client: SaurClient, section_id: SectionId
) -> SaurResponseLastKnow:
    """Récupère les données de l'endpoint LAST pour un seul compteur."""
    try:
        last_data: SaurResponseLastKnow = await client.get_lastknown_data(
            section_id
        )
        if last_data is None:
            raise HomeAssistantError(
                f"Aucune donnée LAST trouvée pour sectionId: {section_id}"
            )
        return last_data
    except Exception as e:
        raise HomeAssistantError(
            "Erreur lors de la récupération des données LAST pour"
            f"{section_id}: {e}"
        )
