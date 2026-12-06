import re
from datetime import datetime

from master_kassa.db.models import Business, now
from master_kassa.llm.owner_agent import OwnerAgent
from master_kassa.llm.owner_tools import OwnerTools
from master_kassa.services.analytics import BUSINESS_TIME, Analytics
from master_kassa.services.debtors import Debtors
from master_kassa.services.digest import UNPAID_DAYS, daily_digest
from master_kassa.services.orders import FlowError
from master_kassa.services.owner_mcp import OwnerMCP
from master_kassa.services.request_limits import ExpensiveRequests

MONEY_QUESTION = re.compile(
    r"\b(?:долг\w*|задолж\w*|должн\w*|должен|должна|должны|денег|деньг\w*|"
    r"оплат\w*|уплат\w*|неоплат\w*|недоплат\w*|нерасчет\w*|рассчита\w*|"
    r"выруч\w*|доход\w*|прибыл\w*|касс\w*|сумм\w*|заработ\w*|платеж\w*|чек\w*|счет\w*|"
    r"доп[ .-]*работ\w*|сколько\s+принес\w*)\b",
)


class OwnerQA:
    def __init__(self, analytics: Analytics, provider: OwnerMCP, agent: OwnerAgent | None,
                 *, expensive: ExpensiveRequests | None = None):
        self.analytics, self.provider, self.agent = analytics, provider, agent
        self.expensive = expensive if expensive is not None else ExpensiveRequests()
        self.debtors = Debtors(analytics.sessions, analytics.business_id, provider.guard)

    async def allowed(self, actor: int) -> bool:
        async with self.analytics.sessions() as session:
            business = await session.get(Business, self.analytics.business_id)
            return business is not None and actor in business.owner_tg_ids

    async def require_owner(self, actor: int) -> None:
        if not await self.allowed(actor):
            raise FlowError("Команда доступна владельцу.")

    async def answer(self, actor: int, question: str, *, at: datetime | None = None) -> str:
        await self.require_owner(actor)
        if self.agent is None:
            return "Ответы на свободные вопросы не настроены. Доступны команды /digest и /unpaid."
        question = question.strip()
        if not question or len(question) > 4000:
            raise FlowError("Пришлите один вопрос текстом или коротким голосовым сообщением.")
        at = at or now()
        return await self.agent.answer(
            question, at.astimezone(BUSINESS_TIME).date(), OwnerTools(self.analytics, self.provider, at),
        )

    async def digest(self, actor: int, *, at: datetime | None = None) -> str:
        await self.require_owner(actor)
        return await daily_digest(self.analytics, at or now())

    async def unpaid(self, actor: int, *, at: datetime | None = None) -> str:
        await self.require_owner(actor)
        return (await self.analytics.unpaid(UNPAID_DAYS, at or now())).text

    async def reminder_count(self, actor: int, question: str | None = None) -> int:
        if question is not None and not MONEY_QUESTION.search(question.casefold().replace("ё", "е")):
            return 0
        await self.require_owner(actor)
        return await self.debtors.count()
