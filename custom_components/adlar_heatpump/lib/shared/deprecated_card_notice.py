"""Port van lib/shared/deprecated-card-notice.ts: een eenmalige melding over een vervallen flowkaart (v3.13.1)."""
from __future__ import annotations

from typing import Any

SAVINGS_ABOVE_NOTICE_STORE_KEY = "savings_above_notice_shown"
SAVINGS_ABOVE_NOTICE_MESSAGE_KEY = "flow_notices.savings_above_deprecated"


async def notify_once(target: Any, store_key: str, message_key: str) -> bool:
    """Eén melding per device; de vlag wordt pas na een gelukte melding opgeslagen. True als er een melding kwam."""
    if target.get_store_value(store_key) is True:
        return False
    await target.homey.notifications.create_notification(
        {"excerpt": f"{target.get_name()}: {target.homey.__(message_key)}"})
    await target.set_store_value(store_key, True)
    return True
