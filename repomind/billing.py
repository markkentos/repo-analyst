"""Atomic reservations in integer USD microdollars. Unknown outcomes keep the hold."""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

from sqlalchemy import text

from repomind.access import digest, guest
from repomind.config import Settings
from repomind.errors import Problem
from repomind.jobs import Lease, owned
from repomind.store.db import Database
from repomind.store.schema import Reservation, Spend, now


def cost(settings: Settings, input_tokens: int, output_tokens: int, cached: int = 0) -> int:
    if min(input_tokens, output_tokens, cached) < 0 or cached > input_tokens:
        raise ValueError("Invalid token counts")
    amount = (
        Decimal(str(settings.input_price)) * (input_tokens - cached)
        + Decimal(str(settings.cached_price)) * cached
        + Decimal(str(settings.output_price)) * output_tokens
    )
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def microdollars(budget: float) -> int:
    """Convert a nonnegative operator limit without a binary floating-point rounding error."""
    return int(Decimal(str(budget)) * 1_000_000)


def enabled(settings: Settings) -> bool:
    return all(
        (
            settings.daily_budget,
            settings.session_budget,
            settings.run_budget,
            settings.price_date,
            settings.input_price,
            settings.output_price,
            settings.model_key,
            settings.cached_price <= settings.input_price,
        )
    )


def reserve(db: Database, lease: Lease, upper: int) -> str:
    settings = db.settings
    if not lease.session_id or not enabled(settings) or upper <= 0:
        raise Problem("PAYMENTS_DISABLED", "Платные вызовы отключены оператором.", 503)
    limits = {
        "day/" + now().date().isoformat(): settings.daily_budget,
        "guest/" + digest(lease.session_id): settings.session_budget,
        "run/" + digest(lease.id): settings.run_budget,
    }
    with db.transaction(write=True) as session:
        guest(session, lease.session_id, lock=True)
        owned(session, lease)
        for key in sorted(limits):
            session.execute(
                text(
                    "INSERT INTO spend (key, reserved, charged, updated_at) VALUES (:key, 0, 0, CURRENT_TIMESTAMP) "
                    "ON CONFLICT(key) DO NOTHING"
                ),
                {"key": key},
            )
            balance = session.get(Spend, key, with_for_update=True)
            assert balance
            if balance.charged + balance.reserved + upper > microdollars(limits[key]):
                raise Problem(
                    "BUDGET_EXHAUSTED",
                    "Лимит расходов не позволяет выполнить следующий вызов.",
                    429,
                )
            balance.reserved += upper
        payment = Reservation(
            operation=lease.id, keys=sorted(limits), status="reserved", amount=upper
        )
        session.add(payment)
        session.flush()
        return payment.id


def settle(db: Database, reservation_id: str, actual: int | None) -> None:
    with db.transaction(write=True) as session:
        payment = session.get(Reservation, reservation_id, with_for_update=True)
        if not payment:
            raise ValueError("Unknown reservation")
        if payment.status == "settled":
            if payment.actual != actual:
                raise ValueError("Conflicting settlement")
            return
        if actual is None:
            payment.status = "unknown"
            return
        if actual < 0:
            raise ValueError("Invalid settlement")
        for key in sorted(payment.keys):
            balance = session.get(Spend, key, with_for_update=True)
            assert balance and balance.reserved >= payment.amount
            balance.reserved -= payment.amount
            balance.charged += actual
        payment.status = "settled"
        payment.actual = actual
