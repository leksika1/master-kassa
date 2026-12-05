from dataclasses import dataclass
from datetime import datetime

from master_kassa.db.models import Approval, WorkOrder, utc


@dataclass(frozen=True)
class HumanAction:
    actor: int
    message_id: int
    event_key: str
    text: str


def recorded(approval: Approval | None, order: WorkOrder, at: datetime) -> bool:
    return bool(
        approval and approval.work_order_id == order.id and approval.actor_tg_id > 0
        and approval.tg_message_id > 0 and approval.raw_text.strip()
        and utc(approval.created_at) <= at
        and (approval.valid_until is None or at < utc(approval.valid_until))
    )


def from_action(order, action, kind, purpose, amount, **details) -> Approval:
    if action.actor <= 0 or action.message_id <= 0 or not action.event_key or not action.text.strip():
        raise ValueError("Не удалось записать подтверждение.")
    return Approval(
        work_order_id=order.id, type=kind, purpose=purpose, amount=amount, details=details,
        actor_tg_id=action.actor, tg_message_id=action.message_id, event_key=action.event_key,
        raw_text=action.text,
    )
