import re
from dataclasses import dataclass
from datetime import date, timedelta

from master_kassa.services.analytics import Period

MONTHS = (
    r"январ[ьяе]", r"феврал[ьяе]", r"март[ае]?", r"апрел[ьяе]", r"ма[йяе]", r"июн[ьяе]",
    r"июл[ьяе]", r"август[ае]?", r"сентябр[ьяе]", r"октябр[ьяе]", r"ноябр[ьяе]", r"декабр[ьяе]",
)
MONTH = re.compile(rf"\b({'|'.join(MONTHS)})\b(?:\s+(\d{{4}})\b)?")
MONTH_DAY = re.compile(r"\b(?:(?:с|со)\s+(\d{1,2})\s+(?:по|до)\s+)?(\d{1,2})\s*$")
DATE = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})\b")
PURPOSES = {
    "diagnostics": r"\bдиагностик\w*\b",
    "extra": r"\bдоп[ .-]*работ\w*\b",
    "final": r"\b(?:итогов\w*|основн\w*)\s+(?:ремонт|оплат|работ|счет)\w*\b",
}
REVENUE = re.compile(r"\b(?:выручк\w*|средн\w*\s+чек\w*|сколько\s+принес\w*)\b")
WEEK = re.compile(r"\b(?:за неделю|последни\w*\s+семь\s+дней)\b")
CALENDAR_WEEK = re.compile(r"\b(прошл\w*|предыдущ\w*|эт\w*|текущ\w*)\s+недел\w*\b")
LAST_DAYS = re.compile(r"\b(?:за\s+)?последни\w*\s+(\d{1,4})\s+(?:день|дня|дней)\b")
YEAR = re.compile(r"\b(?:за|в)\s+(\d{4})\s+год\w*\b")
DAY = timedelta(days=1)


def _month(year: int, month: int) -> Period:
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return Period(start, end)


def _date(value: str) -> date:
    if "." in value:
        day, month, year = map(int, value.split("."))
        return date(year, month, day)
    return date.fromisoformat(value)


def _period(text: str, today: date) -> Period | None:
    dates = [_date(match[0]) for match in DATE.finditer(text)]
    if dates:
        if len(dates) > 2 or dates[0] > dates[-1]:
            raise ValueError("Ambiguous report dates")
        return Period(dates[0], dates[-1] + DAY)

    months = list(MONTH.finditer(text))
    if len(months) > 1:
        raise ValueError("Specify one report month")
    if months:
        match = months[0]
        month = next(number for number, pattern in enumerate(MONTHS, 1) if re.fullmatch(pattern, match[1]))
        year = int(match[2]) if match[2] else today.year - (month > today.month)
        prefix = text[:match.start()]
        if day := MONTH_DAY.search(prefix):
            if not day[1] and re.search(r"\b(?:с|со|до|по)\s*$", prefix[:day.start()]):
                raise ValueError("Missing one report date")
            start, last = int(day[1] or day[2]), int(day[2])
            if start > last:
                raise ValueError("Report dates are reversed")
            return Period(date(year, month, start), date(year, month, last) + DAY)
        return _month(year, month)

    if match := YEAR.search(text):
        year = int(match[1])
        return Period(date(year, 1, 1), date(year + 1, 1, 1))
    if re.search(r"\b(?:прошл\w*|предыдущ\w*)\s+месяц\w*\b", text):
        last = today.replace(day=1) - DAY
        return _month(last.year, last.month)
    if re.search(r"\b(?:эт\w*|текущ\w*)\s+месяц\w*\b", text):
        return _month(today.year, today.month)
    if match := LAST_DAYS.search(text):
        return Period(today + DAY - timedelta(days=int(match[1])), today + DAY)
    if match := CALENDAR_WEEK.search(text):
        monday = today - timedelta(days=today.weekday())
        if match[1].startswith(("прошл", "предыдущ")):
            return Period(monday - timedelta(days=7), monday)
        return Period(monday, monday + timedelta(days=7))
    if WEEK.search(text):
        return Period(today - timedelta(days=6), today + DAY)
    if re.search(r"\bвчера\b", text):
        return Period(today - DAY, today)
    if re.search(r"\bсегодня\b", text):
        return Period(today, today + DAY)
    return None


@dataclass(frozen=True)
class OwnerScope:
    period: Period | None
    purpose: str | None
    revenue: bool

    @classmethod
    def from_question(cls, question: str, today: date) -> "OwnerScope":
        text = question.casefold().replace("ё", "е")
        purposes = [purpose for purpose, pattern in PURPOSES.items() if re.search(pattern, text)]
        if len(purposes) > 1:
            raise ValueError("Specify one payment purpose")
        return cls(_period(text, today), next(iter(purposes), None), bool(REVENUE.search(text)))

    def allows(self, name: str, values: dict) -> bool:
        if self.revenue and name != "revenue":
            return False
        if self.period is not None and (values.get("start"), values.get("end")) != (
            self.period.start, self.period.end,
        ):
            return False
        if self.purpose is None:
            return True
        if name == "extra_work":
            return self.purpose == "extra"
        return values.get("purpose") == self.purpose
