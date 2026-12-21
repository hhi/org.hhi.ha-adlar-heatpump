"""Port van lib/shared/adaptive/price-threshold-mode-migration.ts (migratie v3.11.0: automatische prijsdrempels).

Bestaande apparaten houden de vaste drempels; nieuw gekoppelde apparaten krijgen de automatische. De vlag zorgt
dat de migratie per apparaat één keer loopt.
"""
from __future__ import annotations

from typing import Any

PRICE_THRESHOLD_MIGRATION_FLAG = "price_threshold_mode_migrated_v3_11_0"


async def migrate_price_threshold_mode(device: Any) -> bool:
    """In onInit, vóór de services starten. True als het apparaat op 'fixed' is gezet."""
    if device.get_store_value(PRICE_THRESHOLD_MIGRATION_FLAG):
        return False
    await device.set_settings({"price_threshold_mode": "fixed"})
    await device.set_store_value(PRICE_THRESHOLD_MIGRATION_FLAG, True)
    return True


async def use_auto_thresholds_for_new_device(device: Any) -> None:
    """In onAdded: een nieuw gekoppeld apparaat gebruikt de automatische drempels."""
    await device.set_settings({"price_threshold_mode": "auto"})
    await device.set_store_value(PRICE_THRESHOLD_MIGRATION_FLAG, True)
