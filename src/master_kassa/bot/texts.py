from decimal import Decimal

START_CONSENT = (
    "За диагностику {amount} после её выполнения пришлём ссылку. "
    "На странице оплаты можно сохранить карту по желанию. "
    "После ремонта можем прислать итоговый счёт по заказу."
)
ACCEPT_CHECKOUT = "Согласен получать ссылки на оплату"
LIMIT_INSTRUCTIONS = (
    "Выберите общий лимит на выполненные допработы по этому заказу. "
    "В пределах лимита сервис сможет списать оплату с сохранённой карты. "
    "«Без лимита» разрешает допработы без верхней границы."
)
MANUAL_ESTIMATE = "Введите код и количество для каждой позиции с новой строки. Например: {example} 1"


def money(value) -> str:
    number = Decimal(value)
    places = 0 if number == number.to_integral_value() else 2
    return format(number, f",.{places}f").replace(",", " ").replace(".", ",") + " ₽"


def moneyless(value) -> str:
    return format(Decimal(value).normalize(), "f").replace(".", ",")
