"""Persistent daily request and token budget circuit breaker."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from edurage.db.models import DailyUsage


class BudgetExceededError(Exception):
    """Raised when daily request count or token budget has been exhausted."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class SqlAlchemyDailyBudgetRepository:
    """Track and enforce daily global request and token limits in PostgreSQL."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory

    @staticmethod
    def _today() -> date:
        return datetime.now(UTC).date()

    def get_today_usage(self) -> tuple[int, int]:
        today = self._today()
        with self.session_factory() as session:
            row = session.get(DailyUsage, today)
            if row is None:
                return 0, 0
            return int(row.request_count or 0), int(row.token_count or 0)

    def check_request_limit(self, daily_request_limit: int) -> None:
        if daily_request_limit <= 0:
            return
        requests, _ = self.get_today_usage()
        if requests >= daily_request_limit:
            raise BudgetExceededError(
                "daily_request_limit_exceeded",
                "今日全站问答请求次数已达上限，请明日再试。",
            )

    def check_token_budget(self, daily_token_budget: int) -> None:
        if daily_token_budget <= 0:
            return
        _, tokens = self.get_today_usage()
        if tokens >= daily_token_budget:
            raise BudgetExceededError(
                "daily_token_budget_exceeded",
                "今日模型 Token 预算已达上限，仅已缓存问题可继续回答。",
            )

    def record_usage(self, *, requests: int = 1, tokens: int = 0) -> None:
        """Atomically increment today's request and token counters."""

        req_delta = max(0, int(requests))
        tok_delta = max(0, int(tokens))
        if req_delta == 0 and tok_delta == 0:
            return
        today = self._today()
        now = datetime.now(UTC)
        with self.session_factory.begin() as session:
            bind = session.get_bind()
            dialect = bind.dialect.name if bind is not None else ""
            if dialect == "postgresql":
                stmt = (
                    pg_insert(DailyUsage)
                    .values(
                        usage_date=today,
                        request_count=req_delta,
                        token_count=tok_delta,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[DailyUsage.usage_date],
                        set_={
                            "request_count": DailyUsage.request_count + req_delta,
                            "token_count": DailyUsage.token_count + tok_delta,
                            "updated_at": now,
                        },
                    )
                )
                session.execute(stmt)
                return
            if dialect == "sqlite":
                stmt = (
                    sqlite_insert(DailyUsage)
                    .values(
                        usage_date=today,
                        request_count=req_delta,
                        token_count=tok_delta,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[DailyUsage.usage_date],
                        set_={
                            "request_count": DailyUsage.request_count + req_delta,
                            "token_count": DailyUsage.token_count + tok_delta,
                            "updated_at": now,
                        },
                    )
                )
                session.execute(stmt)
                return

            row = session.get(DailyUsage, today)
            if row is None:
                session.add(
                    DailyUsage(
                        usage_date=today,
                        request_count=req_delta,
                        token_count=tok_delta,
                        updated_at=now,
                    )
                )
            else:
                row.request_count = int(row.request_count or 0) + req_delta
                row.token_count = int(row.token_count or 0) + tok_delta
                row.updated_at = now
