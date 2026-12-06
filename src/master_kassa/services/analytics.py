from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal

from sqlalchemy import and_, func, select

from master_kassa.codifier.catalog import Catalog
from master_kassa.db.models import Approval, EstimateLine, Notification, PaymentOp, RefundOp, WorkOrder, utc
from master_kassa.db.session import Sessions
from master_kassa.domain.money import rub
from master_kassa.domain.states import ConsentType, LineStatus, OperationStatus, OrderStatus, Purpose
from master_kassa.services.extra_work import DRAFT
from master_kassa.services.payment_observation import provider_time
from master_kassa.services.unpaid import find_unpaid

BUSINESS_TIME = timezone(timedelta(hours=3), "MSK")
ZERO = Decimal("0.00")
DETAIL_LIMIT = 20
ORDER_STATUSES = {
    OrderStatus.ACCEPTED: "Принят", OrderStatus.DIAGNOSTICS_PAID: "Диагностика оплачена",
    OrderStatus.ESTIMATE_CONFIRMED: "Смета согласована", OrderStatus.IN_PROGRESS: "В работе",
    OrderStatus.DONE: "Работы завершены", OrderStatus.PAID: "Оплачен", OrderStatus.CLOSED: "Закрыт",
}


@dataclass(frozen=True)
class Period:
    start: date
    end: date

    @property
    def bounds(self) -> tuple[datetime, datetime]:
        start = datetime.combine(self.start, time.min, BUSINESS_TIME).astimezone(UTC)
        end = datetime.combine(self.end, time.min, BUSINESS_TIME).astimezone(UTC)
        return start, end

    @property
    def label(self) -> str:
        last_day = self.end - timedelta(days=1)
        if self.start == last_day:
            return self.start.strftime("%d.%m.%Y")
        return f"{self.start:%d.%m.%Y} — {last_day:%d.%m.%Y}"


@dataclass(frozen=True)
class Report:
    data: dict
    text: str
    metrics: dict[str, str] | None = None


def within(column, period: Period):
    start, end = period.bounds
    return and_(column >= start, column < end)


def money(value: Decimal) -> str:
    return f"{value:.2f}".replace(".", ",") + " ₽"


def label(value: str) -> str:
    return " ".join(value.split())[:250]


def details(title: str, rows: list[str]) -> str:
    lines = [title, *rows[:DETAIL_LIMIT]]
    if len(rows) > DETAIL_LIMIT:
        lines.append(f"Ещё записей: {len(rows) - DETAIL_LIMIT}. Уточните период или фильтр.")
    return "\n".join(lines)


def decision(approval: Approval) -> str:
    raw = approval.details.get("classification") or approval.details.get("decision")
    if raw in ("no", "declined"):
        return "declined"
    if raw in (None, "yes", "limit", "approved"):
        return "approved"
    return "partial" if raw == "partial" else "inconclusive"


class Analytics:
    def __init__(self, sessions: Sessions, business_id: int, catalog: Catalog):
        self.sessions, self.business_id = sessions, business_id
        self.categories = {code: item.category for code, item in catalog.by_code.items()}

    async def work_orders(self, period: Period, status: OrderStatus | None = None) -> Report:
        query = select(WorkOrder.id, WorkOrder.status).where(
            WorkOrder.business_id == self.business_id, within(WorkOrder.created_at, period),
        ).order_by(WorkOrder.id)
        if status is not None:
            query = query.where(WorkOrder.status == status)
        async with self.sessions() as session:
            rows = (await session.execute(query)).all()
        counts = dict(Counter(row.status for row in rows))
        return Report(
            {"count": len(rows), "by_status": counts,
             "orders": [{"order_id": row.id, "status": row.status} for row in rows[:DETAIL_LIMIT]]},
            details(f"Заказы, открытые за период {period.label}: {len(rows)}.",
                    [f"№{row.id} · {ORDER_STATUSES.get(row.status, row.status)}" for row in rows]),
        )

    async def extra_work(self, period: Period, status: Literal["approved", "declined"]) -> Report:
        statuses = (LineStatus.APPROVED, LineStatus.DONE) if status == "approved" else (LineStatus.DECLINED,)
        evidence_types = (ConsentType.CLIENT_EXTRA, ConsentType.CLIENT_LIMIT)
        if status == "approved":
            evidence_types += (DRAFT,)
        async with self.sessions() as session:
            lines = (await session.execute(select(EstimateLine, Approval).join_from(
                EstimateLine, WorkOrder, EstimateLine.work_order_id == WorkOrder.id,
            ).join(
                Approval, and_(Approval.id == EstimateLine.approval_id, Approval.work_order_id == WorkOrder.id),
            ).where(
                WorkOrder.business_id == self.business_id, EstimateLine.kind == "extra",
                EstimateLine.status.in_(statuses),
            ).order_by(EstimateLine.id))).all()
            responses = list(await session.scalars(select(Approval).join(WorkOrder).where(
                WorkOrder.business_id == self.business_id, Approval.purpose == Purpose.EXTRA,
                Approval.type.in_(evidence_types),
            ).order_by(Approval.created_at, Approval.id)))
        evidence = {(row.work_order_id, row.id): row for row in responses}
        responses_by_master = {}
        for row in responses:
            master_id = row.details.get("master_approval_id")
            outcome = decision(row)
            if row.type == DRAFT or type(master_id) is not int or outcome not in (status, "partial"):
                continue
            if outcome == "approved" and (
                row.details.get("derived_from") or row.details.get("retry_of")
                or (row.details.get("offer_version") is not None and not row.details.get("mode"))
            ):
                # Legacy drafts have no acceptance pointer. A reply that led to a new offer has no payment mode.
                continue
            responses_by_master.setdefault((row.work_order_id, master_id, outcome), row)
        start, end = period.bounds
        selected = []
        for line, linked in lines:
            key = (line.work_order_id, linked.id)
            response = responses_by_master.get((*key, status))
            if status == "approved":
                draft = evidence.get((line.work_order_id, linked.details.get("draft_id")))
                if draft is not None and draft.type == DRAFT:
                    consent = evidence.get((line.work_order_id, draft.details.get("accepted_consent_id")))
                    if consent is not None and consent.details.get("master_approval_id") == linked.id:
                        response = consent
            else:
                response = response or responses_by_master.get((*key, "partial"))
                if response is None and linked.type == ConsentType.CLIENT_EXTRA and decision(linked) == status:
                    response = linked
                if response is None:
                    continue
            recorded_at = (response or linked).created_at
            if response is not None and decision(response) == "partial":
                recorded_at = provider_time(response.details.get("confirmed_at")) or recorded_at
            if not start <= utc(recorded_at) < end:
                continue
            amount = line.total
            name = label(line.name)
            if response is not None and decision(response) == "partial":
                kept = next((item["quantity"] for item in response.details.get("selection", [])
                             if item["line_id"] == line.id), None)
                if kept is not None:
                    amount -= rub(line.unit_price * Decimal(kept))
                    if amount <= ZERO:
                        continue
                    name += " (объём сокращён)"
            selected.append({"order_id": line.work_order_id, "name": name, "amount_rub": amount})
        total = sum((row["amount_rub"] for row in selected), ZERO)
        description = "Согласованные" if status == "approved" else "Отклонённые"
        return Report(
            {"count": len(selected), "total_rub": total, "lines": selected[:DETAIL_LIMIT]},
            details(f"{description} допработы за период {period.label}: {len(selected)} на {money(total)}.",
                    [f"Заказ №{row['order_id']} · {row['name']} · {money(row['amount_rub'])}" for row in selected]),
        )

    async def consents(self, period: Period, outcome: Literal["approved", "declined"] | None = None) -> Report:
        async with self.sessions() as session:
            found = list(await session.scalars(select(Approval).join(WorkOrder).where(
                WorkOrder.business_id == self.business_id, within(Approval.created_at, period),
                Approval.type.in_(tuple(ConsentType)),
            ).order_by(Approval.created_at, Approval.id)))
        rows = [row for row in found if decision(row) in ("approved", "declined")
                and (outcome is None or decision(row) == outcome)]
        counts = dict(Counter(decision(row) for row in rows))
        titles = {"approved": "согласие", "declined": "отказ"}
        consent_types = {
            ConsentType.MASTER_ESTIMATE: "смета", ConsentType.CLIENT_PAYMENT: "оплата",
            ConsentType.CLIENT_LIMIT: "лимит", ConsentType.CLIENT_EXTRA: "допработы", ConsentType.OWNER_REFUND: "возврат",
        }
        return Report(
            {"count": len(rows), "by_outcome": counts, "decisions": [
                {"order_id": row.work_order_id, "type": row.type, "outcome": decision(row)}
                for row in rows[:DETAIL_LIMIT]
            ]},
            details(f"Решения за период {period.label}: {len(rows)}. "
                    f"Согласий: {counts.get('approved', 0)}, отказов: {counts.get('declined', 0)}.",
                    [f"Заказ №{row.work_order_id} · {consent_types.get(row.type, row.type)} · {titles[decision(row)]}"
                     for row in rows]),
        )

    async def unpaid(self, older_than_days: int, at: datetime) -> Report:
        debts = await find_unpaid(self.sessions, self.business_id, at - timedelta(days=older_than_days), at)
        orders: dict[int, dict] = {}
        titles = {Purpose.DIAGNOSTICS: "Диагностика", Purpose.FINAL: "Ремонт", Purpose.EXTRA: "Допработы"}
        states = {"expired": "срок истёк", "active": "действует", "canceled": "отменена",
                  "not_issued": "не выставлена", "unverified": "статус уточняется", "unavailable": "нет ссылки"}
        for debt in debts:
            row = orders.setdefault(debt.order_id, {
                "order_id": debt.order_id, "client": label(debt.client), "amount_rub": ZERO, "obligations": [],
            })
            row["amount_rub"] += debt.amount
            row["obligations"].append({"purpose": debt.purpose, "amount_rub": debt.amount,
                                       "link_status": debt.link_status, "link_expires_at": debt.link_expires_at})
        total = sum((row["amount_rub"] for row in orders.values()), ZERO)
        summary = f"Долги старше {older_than_days} дн.: {len(orders)} заказов на {money(total)}."
        lines = []
        for row in orders.values():
            links = []
            for item in row["obligations"]:
                expires = item["link_expires_at"]
                deadline = f" (до {expires.astimezone(BUSINESS_TIME):%d.%m.%Y %H:%M} МСК)" if expires else ""
                links.append(f"{titles[item['purpose']]} {money(item['amount_rub'])}, "
                             f"ссылка: {states[item['link_status']]}{deadline}")
            lines.append(f"Заказ №{row['order_id']} · {row['client']} · {money(row['amount_rub'])}. "
                         + " / ".join(links))
        text = details(summary, lines)
        return Report(
            {"count": len(orders), "older_than_days": older_than_days, "total_rub": total,
             "orders": list(orders.values())[:DETAIL_LIMIT]},
            text, {"total_debt": summary, "debtors_and_link_statuses": text},
        )

    async def refunds_by_reason(self, period: Period) -> Report:
        async with self.sessions() as session:
            rows = (await session.execute(select(RefundOp.amount, Approval.details, RefundOp.result)
                .join(WorkOrder, RefundOp.work_order_id == WorkOrder.id)
                .join(Approval, and_(RefundOp.approval_id == Approval.id, Approval.work_order_id == WorkOrder.id))
                .where(WorkOrder.business_id == self.business_id,
                       RefundOp.status == OperationStatus.SUCCEEDED, within(RefundOp.created_at, period)))).all()
        groups: dict[str, list[Decimal]] = defaultdict(list)
        for amount, approval, result in rows:
            reason = approval.get("reason")
            if not reason and type(approval.get("claim_id")) is not int:
                reason = approval.get("description") or (result or {}).get("description")
            groups[label(reason) if isinstance(reason, str) and reason.strip() else "Причина не указана"].append(amount)
        result = [{"reason": reason, "count": len(values), "amount_rub": sum(values, ZERO)}
                  for reason, values in sorted(groups.items())]
        total = sum((row.amount for row in rows), ZERO)
        return Report(
            {"count": len(rows), "total_rub": total, "reasons": result[:DETAIL_LIMIT]},
            details(f"Завершённые возвраты, созданные за период {period.label}: {len(rows)} на {money(total)}.",
                    [f"{row['reason']} · {row['count']} · {money(row['amount_rub'])}" for row in result]),
        )

    async def revenue(
        self, period: Period, purpose: Purpose | None = None,
        group_by: Literal["category", "master"] | None = None, category: str | None = None,
    ) -> Report:
        query = select(PaymentOp.id, PaymentOp.amount, PaymentOp.provider_paid_at, WorkOrder.master_tg_id).join_from(
            PaymentOp, WorkOrder, PaymentOp.work_order_id == WorkOrder.id,
        ).where(
            WorkOrder.business_id == self.business_id, PaymentOp.status == OperationStatus.SUCCEEDED,
            within(func.coalesce(PaymentOp.provider_paid_at, PaymentOp.reconciled_at), period),
        )
        if purpose is not None:
            query = query.where(PaymentOp.purpose == purpose)
        if group_by == "category" or category is not None:
            query = query.add_columns(EstimateLine.code, EstimateLine.total).outerjoin(EstimateLine, and_(
                EstimateLine.work_order_id == PaymentOp.work_order_id,
                EstimateLine.approval_id == PaymentOp.master_approval_id,
            ))
        async with self.sessions() as session:
            rows = (await session.execute(query.order_by(PaymentOp.id))).all()
        provider_rows = [row for row in rows if row.provider_paid_at is not None]
        reconciled_rows = [row for row in rows if row.provider_paid_at is None]
        buckets = {}
        summaries = []
        metrics = {}
        purpose_labels = {Purpose.DIAGNOSTICS: " за диагностику", Purpose.EXTRA: " за допработы",
                          Purpose.FINAL: " за ремонт"}
        scope = purpose_labels.get(purpose, "") + (f" · {category}" if category else "")
        for key, title, bucket in (
            ("provider", f"Оплаты{scope} по времени оплаты в ЮKassa за период {period.label}", provider_rows),
            ("reconciliation", f"Оплаты{scope}, подтверждённые при сверке за период {period.label}", reconciled_rows),
        ):
            if not bucket and (rows or key == "reconciliation"):
                continue
            values = self._revenue_values(bucket, group_by, category)
            count, total, average = values["count"], values["total_rub"], values["average_check_rub"]
            buckets[key] = {**values, "groups": values["groups"][:DETAIL_LIMIT]}
            total_text = f"{title}: {money(total)}. Число оплат: {count}."
            if average is None:
                average_text = "Средний чек недоступен."
            else:
                average_text = f"Средний чек: {money(average)}."
            metrics[f"{key}_total_and_count"] = total_text
            metrics[f"{key}_average_check"] = f"{title}. {average_text}"
            groups_text = [
                f"{'Мастер ' if group_by == 'master' else ''}{row['group']} · {money(row['amount_rub'])}"
                for row in values["groups"]
            ]
            summary = details(f"{total_text} {average_text}", groups_text)
            if groups_text:
                metrics[f"{key}_breakdown"] = summary
            summaries.append(summary)
        text = "\n".join(summaries)
        return Report({"by_time": buckets}, text, {"summary": text, **metrics})

    def _revenue_values(self, rows, group_by, category) -> dict:
        groups: dict[str | int, Decimal] = defaultdict(lambda: ZERO)
        amounts: dict[int, Decimal] = defaultdict(lambda: ZERO)
        for row in rows:
            if group_by == "category" or category is not None:
                # Deleted catalog items and legacy payments still appear under an uncategorized label.
                name = self.categories.get(row.code, "Без категории")
                if category is not None and name != category:
                    continue
                amount = row.total if row.total is not None else row.amount
            else:
                name, amount = "Без категории", row.amount
            if group_by:
                groups[row.master_tg_id if group_by == "master" else name] += amount
            amounts[row.id] += amount
        count, total = len(amounts), sum(amounts.values(), ZERO)
        average = rub(total / count) if count else None
        breakdown = [{"group": key, "amount_rub": amount} for key, amount in sorted(groups.items())]
        return {"count": count, "total_rub": total, "average_check_rub": average, "groups": breakdown}

    async def voice_to_payment_link(self, period: Period) -> Report:
        async with self.sessions() as session:
            rows = (await session.execute(select(WorkOrder.voice_received_at, WorkOrder.voice_link_logged_at).where(
                WorkOrder.business_id == self.business_id, within(WorkOrder.voice_link_logged_at, period),
                WorkOrder.voice_received_at.is_not(None), WorkOrder.voice_link_logged_at >= WorkOrder.voice_received_at,
            ))).all()
        elapsed = sum((utc(sent) - utc(received) for received, sent in rows), timedelta())
        seconds = Decimal(elapsed.days * 86400 + elapsed.seconds) + Decimal(elapsed.microseconds).scaleb(-6)
        average = rub(seconds / len(rows)) if rows else None
        text = f"Среднее время от голоса до ссылки: {average} с." if average is not None else "Замеров пока нет."
        return Report({"count": len(rows), "average_seconds": average},
                      f"Голос → платёжная ссылка за период {period.label}. Замеров: {len(rows)}. {text}")

    async def unpaid_reminders(self, period: Period) -> Report:
        async with self.sessions() as session:
            rows = (await session.execute(select(Notification.kind, Notification.delivered_at).join(WorkOrder).where(
                WorkOrder.business_id == self.business_id, within(Notification.created_at, period),
                Notification.kind.in_(("reminder", "overdue")),
            ))).all()
        reminders = sum(kind == "reminder" for kind, _ in rows)
        waiting = sum(delivered is None for _, delivered in rows)
        return Report(
            {"client_reminders": reminders, "master_alerts": len(rows) - reminders, "waiting": waiting},
            f"За период {period.label} в очередь поставлено напоминаний клиентам: {reminders}. "
            f"Уведомлений мастерам: {len(rows) - reminders}. Сейчас в очереди: {waiting}.",
        )
