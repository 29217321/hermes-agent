"""Account balance and the billing ledger. Call inside an open transaction."""

from __future__ import annotations

import uuid

from psycopg import AsyncConnection

from config import Settings


class InsufficientBalance(Exception):
    """The debit would take the balance below zero."""


async def apply_ledger_entry(
    conn: AsyncConnection,
    user_id: uuid.UUID,
    amount_cents: int,
    kind: str,
    description: str,
    agent_id: uuid.UUID | None = None,
) -> int:
    """Credit (positive) or debit (negative) the balance and record it; returns the new balance."""
    cur = await conn.execute(
        """UPDATE accounts SET balance_cents = balance_cents + %(amount)s, updated_at = now()
            WHERE user_id = %(user_id)s AND balance_cents + %(amount)s >= 0
        RETURNING balance_cents""",
        {"amount": amount_cents, "user_id": user_id},
    )
    row = await cur.fetchone()
    if row is None:
        raise InsufficientBalance()
    await conn.execute(
        """INSERT INTO billing_records (user_id, kind, amount_cents, balance_after_cents, description, agent_id)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (user_id, kind, amount_cents, row["balance_cents"], description, agent_id),
    )
    return row["balance_cents"]


async def open_account(conn: AsyncConnection, settings: Settings, user_id: uuid.UUID) -> None:
    await conn.execute("INSERT INTO accounts (user_id, currency) VALUES (%s, %s)", (user_id, settings.currency))


async def grant_signup_bonus(conn: AsyncConnection, settings: Settings, user_id: uuid.UUID) -> None:
    if settings.signup_bonus_cents > 0:
        await apply_ledger_entry(conn, user_id, settings.signup_bonus_cents, "signup_bonus", "新用户注册赠送额度")
