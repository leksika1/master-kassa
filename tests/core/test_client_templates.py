import re

import pytest

from master_kassa.bot.notifications import render_notice
from master_kassa.bot.texts import LIMIT_INSTRUCTIONS, extra_charge_text, extra_offer_text
from master_kassa.domain.states import Purpose


@pytest.mark.parametrize("text", [
    LIMIT_INSTRUCTIONS,
    render_notice(17, "diagnostics_offer", {"amount": "1800"}, False)[0],
    render_notice(17, "checkout", {
        "purpose": Purpose.DIAGNOSTICS, "amount": "1800", "url": "https://example.invalid/diag",
    }, False)[0],
    extra_charge_text("700", "280", "pending", "Течёт патрубок.", "<items>"),
    extra_charge_text("700", "280", "succeeded", "Течёт патрубок.", "<items>", fiscal="123"),
    extra_charge_text("700", "280", "canceled", "Течёт патрубок.", "<items>"),
    extra_offer_text("Мастер нашёл утечку.", "<items>", "Оплата после работ — 700 ₽.",
                     duration="около 30 минут", if_deferred="утечка может усилиться"),
    render_notice(17, "final_offer", {"amount": "8000", "card": "key", "last4": "1234"}, False)[0],
    render_notice(17, "checkout", {
        "purpose": Purpose.FINAL, "amount": "8000", "url": "https://example.invalid/final",
    }, False)[0],
    render_notice(17, "claim_resolution", {"claim_id": 21, "decision": "redo_without_refund"}, False)[0],
    render_notice(17, "claim_visit_time", {"time": "Завтра в 15:30"}, False)[0],
])
def test_client_template_style_without_item_list(text):
    text = text.replace("<items>", "")
    assert len(text) <= 400
    assert len(re.findall(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u20E3]", text)) <= 1
    assert "уважаемый" not in text.casefold()


def test_final_offer_lists_only_six_items_before_total():
    items = [{"name": f"Позиция {i}", "quantity": "1.5", "amount": "20.00"} for i in range(1, 9)]
    text, _ = render_notice(17, "final_offer", {
        "amount": "160", "card": "key", "last4": "1234", "items": items,
    }, False)
    lines = text.splitlines()
    assert lines[1:7] == [f"Позиция {i} × 1,5 = 20 ₽" for i in range(1, 7)]
    assert lines[7:] == ["и ещё 2 позиции", "К оплате за основной ремонт — 160 ₽.", "Списать с карты *1234?"]
