import re
from decimal import Decimal

from master_kassa.codifier.catalog import Item, normalize

NUMBER = re.compile(r"(?<![\w.+−-])[+−-]?\d+(?:[.,]\d+)?(?!\d)")
ONES = {
    "один": 1, "одна": 1, "одно": 1, "одну": 1,
    "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6,
    "семь": 7, "восемь": 8, "девять": 9,
}
TEENS = {
    "десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13,
    "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17,
    "восемнадцать": 18, "девятнадцать": 19,
}
TENS = {
    "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60,
    "семьдесят": 70, "восемьдесят": 80, "девяносто": 90,
}
HUNDREDS = {
    "сто": 100, "двести": 200, "триста": 300, "четыреста": 400, "пятьсот": 500,
    "шестьсот": 600, "семьсот": 700, "восемьсот": 800, "девятьсот": 900,
}
WORDS = {**ONES, **TEENS, **TENS, **HUNDREDS, "ноль": 0,
         "полтора": Decimal("1.5"), "полторы": Decimal("1.5")}
NUMBER_WORDS = "|".join(WORDS)
BELOW_HUNDRED = rf"(?:{'|'.join(TENS)})(?:\s+(?:{'|'.join(ONES)}))?|{'|'.join(TEENS | ONES)}"
SPOKEN = re.compile(
    rf"\b((?:{'|'.join(HUNDREDS)})(?:\s+(?:{BELOW_HUNDRED}))?|"
    rf"{BELOW_HUNDRED}|ноль|полтора|полторы)(\s+с\s+половиной)?\b"
)
# Keep decimal punctuation and the dot inside the linear-metre abbreviation.
CLAUSE = re.compile(
    rf"[;\n!?]|(?!(?<=\bп)\.(?=\s*м\b))(?:(?<!\d)[,.]|[,.](?!\d))|"
    rf"\s+и\s+(?!\s*(?:[+−\d-]|(?:пол\w*|{NUMBER_WORDS})\b))",
    re.IGNORECASE,
)
AMBIGUOUS = re.compile(
    r"\b(?:несколько|около|примерно|пар[ауые]|пол|поллитра|половин\w*|дюжин\w*|"
    r"десятк\w*|\w+надцат\w*|\w+дцат\w*|сорок[а]?|\w+десят\w*|"
    r"ста|\w+сот\w*|тысяч\w*|минус)\b"
)
UNIT_FORMS = {
    "л": r"л|литр(?:а|ов|у|ом|е)?",
    "кг": r"кг|килограмм(?:а|ов)?",
    "н/ч": r"н\s*/\s*ч|(?:нормо[ -]?)?час(?:а|ов)?",
    "м²": r"м[²2]|квадрат(?:а|ов)?|квадратн(?:ый|ых|ые)\s+метр(?:а|ов)?|метр(?:а|ов)?",
    "п.м.": r"п\.?\s*м\.?|погонн(?:ый|ых|ые)\s+метр(?:а|ов)?|метр(?:а|ов)?",
    "шт": r"шт|штук(?:а|и|у)?",
    "комплект": r"комплект(?:а|ов)?",
    "ось": r"ось|оси|осей",
    "услуга": r"услуг(?:а|и|у)?",
    "рейс": r"рейс(?:а|ов)?",
}


def requested_quantity(
    text: str, unit: str, *, implicit: Decimal | None = None, exact: bool = False,
) -> Decimal | None:
    text = text.casefold().replace("ё", "е")
    numbers = [*NUMBER.finditer(text), *SPOKEN.finditer(text)]
    if len(numbers) != 1:
        return implicit if not numbers and not AMBIGUOUS.search(text) and not any(c.isdigit() for c in text) else None
    match = numbers[0]
    before, after = text[:match.start()], text[match.end():].strip()
    if AMBIGUOUS.search(before + " " + after) or re.search(r"\b(?:до|от|свыше|меньше|больше)\s*$", before):
        return None
    units = UNIT_FORMS.get(unit.casefold(), re.escape(unit.casefold()))
    if exact:
        if before.strip() not in {"", "x", "х", "×"} or (after and not re.fullmatch(units, after)):
            return None
    elif after and not re.match(rf"(?:{units})(?=$|[\s.!?,;])", after):
        return None
    if match.re is SPOKEN:
        quantity = sum(WORDS[word] for word in match[1].split())
        return Decimal(quantity) + (Decimal("0.5") if match[2] else Decimal(0))
    return Decimal(match[0].replace(",", ".").replace("−", "-"))


def term_pattern(term: str) -> str:
    return r"(?<!\w)" + r"[\W_]+".join(re.escape(word) for word in normalize(term).split()) + r"(?!\w)"


def item_pattern(item: Item) -> re.Pattern[str]:
    terms = [term_pattern(term) for term in sorted([item.name, *item.synonyms], key=len, reverse=True)]
    terms.append(rf"(?<!\w){re.escape(item.code.lower())}(?!\w)")
    return re.compile("|".join(terms))


def matches_offline(text: str, item: Item) -> bool:
    for match in item_pattern(item).finditer(text):
        if match.start() == 0 or match.end() == len(text):
            remainder = text[:match.start()] + text[match.end():]
            if requested_quantity(remainder, item.unit, exact=True) is not None:
                return True
    return False


def estimate_quantity(transcript: str, source: str, item: Item) -> Decimal | None:
    phrase = f" {normalize(source)} "
    text = transcript.casefold().replace("ё", "е")
    pattern = item_pattern(item)
    matching = [part for part in CLAUSE.split(text) if phrase in f" {normalize(part)} " and pattern.search(part)]
    if len(matching) != 1:
        return None
    quantity = requested_quantity(pattern.sub(" ", matching[0]), item.unit, implicit=Decimal(1))
    return item.checked_quantity(quantity) if quantity is not None else None
