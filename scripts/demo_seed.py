import argparse
import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from master_kassa.codifier import load_catalog
from master_kassa.db.models import Base, Notification, WorkOrder
from master_kassa.db.session import connect
from master_kassa.domain.states import Purpose
from master_kassa.llm.parser import EstimateParser
from master_kassa.mcp.fake import FakeYooKassaMCP
from master_kassa.rules.consent import HumanAction
from master_kassa.rules.guard import RulesGuard
from master_kassa.services.billing import Billing
from master_kassa.services.orders import Orders, bootstrap
from master_kassa.workers.poller import Poller


async def notification(sessions, order_id, kind):
    async with sessions() as session:
        return await session.scalar(select(Notification).where(
            Notification.work_order_id == order_id, Notification.kind == kind,
        ))


async def main(codifier, save_card, fail_card):
    catalog = load_catalog(codifier)
    config = SimpleNamespace(codifier_path=codifier, business_key="demo", owner_tg_ids=[303], master_tg_ids=[101])
    engine, sessions = connect("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        business = await bootstrap(sessions, config, catalog)
        fake = FakeYooKassaMCP()
        guard = RulesGuard(sessions, fake)
        orders = Orders(sessions, business.id, catalog, EstimateParser())
        billing = Billing(orders, guard)
        poller = Poller(sessions, guard, business.id)

        def click(actor, number, text):
            return HumanAction(actor, number, f"demo:{number}", text)

        order = await orders.create(101, "Демо", "demo@example.invalid", "Демонстрационный заказ")
        await orders.bind(order.order_token, 202)
        await billing.accept_checkout(order.id, click(202, 1, "Согласен получать ссылки"))
        diagnostic = await billing.diagnostics_ready(order.id, click(101, 2, "Диагностика готова"))
        await billing.set_limit(order.id, click(202, 3, "Лимит 3000 ₽"), Decimal("3000"))
        fake.pay(diagnostic["id"], save_card=save_card)
        await poller.tick()
        repair = next(item for item in catalog.items if not item.diagnostics)
        revision, _, _ = await orders.propose_transcript(order.id, 101, repair.synonyms[0])
        await orders.confirm(order.id, revision, click(101, 4, "Подтвердить смету"))
        await orders.begin_work(order.id, 101)
        result = await billing.finish_work(order.id, click(101, 5, "Работы готовы"))
        if save_card:
            offer = await notification(sessions, order.id, "final_offer")
            if fail_card:
                fake.cancel_next.add("create_payment")
            await billing.choose_checkout(order.id, click(202, 6, "Согласен на списание"),
                                          Purpose.FINAL, "card", card=offer.data["card"])
            if fail_card:
                await poller.tick()
                failure = await notification(sessions, order.id, "payment_failed_client")
                print("Списание отменено. Клиент подтвердил новый счёт.")
                result = await billing.choose_checkout(
                    order.id, click(202, 7, "Новый счёт"), Purpose.FINAL, "invoice",
                    retry_of=failure.data["operation_id"],
                )
        if result is not None:
            fake.pay(result["id"])
        await poller.tick()
        async with sessions() as session:
            final = await session.get(WorkOrder, order.id)
            receipts = list(await session.scalars(select(Notification).where(
                Notification.work_order_id == order.id, Notification.kind == "paid_client",
            ).order_by(Notification.id)))
            if final.status != "paid" or len(receipts) != 2:
                raise RuntimeError("Demo checkout was not reconciled")
            print(f"{catalog.business.name}, заказ №{order.id}")
            for receipt in receipts:
                label = "за диагностику" if receipt.data["purpose"] == "diagnostics" else "за ремонт"
                print(f"Оплачено {label} {receipt.data['amount']} ₽. Чек №{receipt.data['fiscal']}.")
        await orders.close(order.id, 101)
        print("Заказ закрыт.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Полный демонстрационный сценарий без токенов")
    parser.add_argument("--codifier", type=Path, default=Path("codifiers/auto_service.yaml"))
    variants = parser.add_mutually_exclusive_group()
    variants.add_argument("--no-save-card", action="store_true")
    variants.add_argument("--fail-card", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.codifier, not args.no_save_card, args.fail_card))
