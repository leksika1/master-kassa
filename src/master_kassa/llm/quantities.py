import re
from decimal import Decimal

from master_kassa.codifier.catalog import Item, normalize

NUMBER = re.compile(r"(?<![\w.+−-])[+−-]?\d+(?:[.,]\d+)?(?!\d)")
WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одно": 1, "одну": 1,
    "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6,
    "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
    "полтора": Decimal("1.5"), "полторы": Decimal("1.5"),
}
NUMBER_WORDS = "|".join(WORDS)
SPOKEN = re.compile(rf"\b({NUMBER_WORDS})(\s+с\s+половиной)?\b")
CLAUSE = re.compile(
    rf"[;\n!?]|(?<!\d)[,.]|[,.](?!\d)|\s+и\s+(?!\s*(?:[+−\d-]|(?:пол\w*|{NUMBER_WORDS})\b))"
)
AMBIGUOUS = re.compile(
    r"\b(?:несколько|около|примерно|пар[ауые]|пол|поллитра|половин\w*|дюжин\w*|"
    r"десятк\w*|двенадцать|одиннадцать|\w+надцать|\w+дцать|"
    r"сорок|\w+десят|сто|\w+сот|тысяч\w*)\b"
)
UNIT_FORMS = {
    "л": r"л|литр(?:а|ов|у|ом|е)?",
    "н/ч": r"н\s*/\s*ч|нормо[ -]?час(?:а|ов)?",
    "шт": r"шт|штук(?:а|и|у)?",
    "комплект": r"комплект(?:а|ов)?",
    "ось": r"ось|оси|осей",
    "услуга": r"услуг(?:а|и|у)?",
}


def requested_quantity(text: str, unit: str, *, implicit: Decimal | None = None) -> Decimal | None:
    text = text.casefold().replace("ё", "е")
    numbers = [*NUMBER.finditer(text), *SPOKEN.finditer(text)]
    if len(numbers) != 1:
        return implicit if not numbers and not AMBIGUOUS.search(text) and not any(c.isdigit() for c in text) else None
    match = numbers[0]
    before, after = text[:match.start()], text[match.end():].strip()
    if AMBIGUOUS.search(before + " " + after) or re.search(r"\b(?:до|от|свыше|меньше|больше)\s*$", before):
        return None
    units = UNIT_FORMS.get(unit.casefold(), re.escape(unit.casefold()))
    if after and not re.match(rf"(?:{units})(?=$|[\s.!?,;])", after):
        return None
    if match.re is SPOKEN:
        return Decimal(WORDS[match[1]]) + (Decimal("0.5") if match[2] else Decimal(0))
    return Decimal(match[0].replace(",", ".").replace("−", "-"))


def term_pattern(term: str) -> str:
    return r"(?<!\w)" + r"[\W_]+".join(re.escape(word) for word in normalize(term).split()) + r"(?!\w)"


def estimate_quantity(transcript: str, source: str, item: Item) -> Decimal | None:
    phrase = f" {normalize(source)} "
    text = transcript.casefold().replace("ё", "е")
    terms = [term_pattern(term) for term in sorted([item.name, *item.synonyms], key=len, reverse=True)]
    terms.append(rf"(?<!\w){re.escape(item.code.lower())}(?!\w)")
    pattern = re.compile("|".join(terms))
    matching = [part for part in CLAUSE.split(text) if phrase in f" {normalize(part)} " and pattern.search(part)]
    if len(matching) != 1:
        return None
    quantity = requested_quantity(pattern.sub(" ", matching[0]), item.unit, implicit=Decimal(1))
    return item.checked_quantity(quantity) if quantity is not None else None
