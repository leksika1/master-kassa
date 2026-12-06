from collections import Counter, deque
from contextlib import contextmanager
from time import monotonic


class RequestLimitError(ValueError):
    pass


class ExpensiveRequests:
    """One shared limit per business in the polling process."""

    def __init__(self, *, per_user=6, per_business=60, parallel=4, seconds=60):
        self.per_user, self.per_business, self.parallel, self.seconds = per_user, per_business, parallel, seconds
        self.recent = deque()
        self.by_user: Counter[int] = Counter()
        self.running = 0

    @contextmanager
    def admit(self, actor: int):
        now = monotonic()
        while self.recent and self.recent[0][0] <= now - self.seconds:
            _, previous_actor = self.recent.popleft()
            self.by_user[previous_actor] -= 1
            if self.by_user[previous_actor] == 0:
                del self.by_user[previous_actor]
        if self.by_user[actor] >= self.per_user or len(self.recent) >= self.per_business:
            raise RequestLimitError("Запросы приходят слишком часто. Попробуйте через минуту.")
        if self.running >= self.parallel:
            raise RequestLimitError("Сейчас обрабатывается слишком много запросов. Попробуйте чуть позже.")
        self.recent.append((now, actor))
        self.by_user[actor] += 1
        self.running += 1
        try:
            yield
        finally:
            self.running -= 1
