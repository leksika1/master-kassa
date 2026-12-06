from decimal import Decimal

import pytest

from master_kassa.bot.order_card import render_order_card


@pytest.mark.parametrize(("options", "expected", "labels"), [
    ({}, "Заказ №3 открыт. Диагностика — 1 800 ₽", ["Согласен получать ссылки на оплату"]),
    ({"ready": True}, "Диагностика готова — 1 800 ₽", ["Согласен получать ссылки на оплату"]),
    ({"consented": True}, "Ссылки на оплату — согласие получено", ["3 000 ₽", "Спрашивать каждый раз"]),
    ({"consented": True, "limit": Decimal(3000)}, "Лимит допработ: 3 000 ₽", ["✓ 3 000 ₽"]),
    ({"consented": True, "limit": Decimal(0)}, "Каждую допработу согласуем отдельно",
     ["✓ Спрашивать каждый раз"]),
    ({"consented": True, "limit": Decimal('2500.50'), "custom": True}, "Лимит допработ: 2 500,50 ₽", ["✓ Своя сумма"]),
    ({"consented": True, "ready": True, "link": "https://example.invalid/pay", "operation_id": 8},
     "Диагностика готова", ["Оплатить диагностику — 1 800 ₽"]),
    ({"consented": True, "ready": True, "link": "https://example.invalid/pay", "operation_id": 8, "fake": True},
     "Диагностика готова", ["Оплатить в демо"]),
    ({"consented": True, "ready": True, "retry_id": 8}, "Оплата диагностики отменена", ["Новая ссылка"]),
    ({"paid": True, "consented": True}, "Диагностика оплачена ✓", ["Своя сумма"]),
    ({"paid": True, "consented": True, "editable": False}, "Диагностика оплачена ✓", []),
])
def test_order_card_states(options, expected, labels):
    card = render_order_card(3, Decimal(1800), **options)
    assert expected in card.text and len(card.text) <= 400
    buttons = [button for row in (card.markup.inline_keyboard if card.markup else []) for button in row]
    assert all(label in {button.text for button in buttons} for label in labels)
    if not labels:
        assert not buttons
    if options.get("consented"):
        assert all(button.callback_data != "mk:join:3:" for button in buttons)
    if options.get("link") and not options.get("fake"):
        assert any(button.url == options["link"] for button in buttons)

