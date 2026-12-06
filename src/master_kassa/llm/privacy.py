import re
import unicodedata
from datetime import date


REDACTED = "[redacted]"
EMAIL = re.compile(r"(?<![\w.+-])[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+", re.I)
PHONE = re.compile(r"(?<!\w)(?:\+?\d[ ().\-–—]*){9,19}\d(?!\w)")
CALENDAR_DATE = re.compile(r"\b(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}\.[0-9]{2}\.[0-9]{4})\b")
PERSONAL_DATA = (
    re.compile(r"(?<!\w)\d{3}-\d{3}-\d{3}[ -]\d{2}(?!\w)"),
    re.compile(r"(?<!\w)(?:t\.me/|@)[a-z\d_]{4,}\b", re.I),
    re.compile(r"(?<![A-Z\d])[A-HJ-NPR-Z\d]{10}\d{7}(?![A-Z\d])", re.I),
    re.compile(r"(?<!\w)[АВЕКМНОРСТУХABEKMHOPCTYX][ -]?\d{3}[ -]?[АВЕКМНОРСТУХABEKMHOPCTYX]{2}[ -]?\d{2,3}(?!\w)", re.I),
    re.compile(r"\b(?:telegram\s*id|tg\s*id|инн|снилс|паспорт|cvc|cvv|карта|card)"
               r"\s*[:№#]?\s*\**\d(?:[ -]?\d){2,19}\b", re.I),
    re.compile(r"\b(?:адрес(?: проживания)?|address)\s*:\s*[^;\n]+", re.I),
    re.compile(r"\b(?:(?i:фио|ф\.и\.о\.|меня зовут|моё имя|мое имя|my name is|имя клиента)\s*[:—-]?\s*)"
               r"[А-ЯЁA-Z][а-яёa-z-]+(?:\s+[А-ЯЁA-Z][а-яёa-z-]+){0,2}\b"),
    re.compile(r"\b[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+(?:ович|евич|овна|евна|ична)\b"),
    re.compile(r"\b[А-ЯЁ][а-яё-]+\s+[А-ЯЁ][а-яё-]+(?:ов|ова|ев|ева|ин|ина|ский|ская|енко)\b"),
)


def _redact_phones(value: str) -> str:
    parts = []
    start = 0
    for match in CALENDAR_DATE.finditer(value):
        token = match[0]
        try:
            if "." in token:
                day, month, year = map(int, token.split("."))
                date(year, month, day)
            else:
                date.fromisoformat(token)
        except ValueError:
            continue
        parts.extend((PHONE.sub(REDACTED, value[start:match.start()]), token))
        start = match.end()
    parts.append(PHONE.sub(REDACTED, value[start:]))
    return "".join(parts)


def redact_personal_data(value: str, known_values: tuple[str | None, ...] = ()) -> str:
    value = unicodedata.normalize("NFKC", value)
    value = "".join(character for character in value if unicodedata.category(character) != "Cf")
    for item in sorted((item for item in known_values if item), key=len, reverse=True):
        item = unicodedata.normalize("NFKC", item)
        value = re.sub(rf"(?<!\w){re.escape(item)}(?!\w)", REDACTED, value, flags=re.I)
    value = _redact_phones(EMAIL.sub(REDACTED, value))
    for pattern in PERSONAL_DATA:
        value = pattern.sub(REDACTED, value)
    return value
