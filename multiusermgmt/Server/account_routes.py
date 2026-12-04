"""Account information: profile, balance, linked sign-in methods and the billing ledger."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from deps import CurrentUserDep, PoolDep
from schemas import AccountOut, BillingPage, BillingRecordOut, IdentityOut

router = APIRouter(prefix="/api/account", tags=["account"])


@router.get("")
async def get_account(user: CurrentUserDep, pool: PoolDep) -> AccountOut:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT u.id, u.email, u.email_verified_at, u.display_name, u.created_at, a.balance_cents, a.currency
                 FROM users u JOIN accounts a ON a.user_id = u.id WHERE u.id = %s""", (user.id,))
        row = await cur.fetchone()
        cur = await conn.execute(
            """SELECT provider, nickname, avatar_url, created_at, last_login_at FROM user_identities
                WHERE user_id = %s ORDER BY created_at""", (user.id,))
        identities = await cur.fetchall()
    return AccountOut(user_id=row["id"], email=row["email"], email_verified=row["email_verified_at"] is not None,
                      display_name=row["display_name"], balance_cents=row["balance_cents"],
                      currency=row["currency"].strip(), created_at=row["created_at"],
                      identities=[IdentityOut(**identity) for identity in identities])


@router.get("/billing")
async def get_billing(user: CurrentUserDep, pool: PoolDep,
                      limit: Annotated[int, Query(ge=1, le=100)] = 20,
                      before_id: Annotated[int | None, Query(ge=1)] = None) -> BillingPage:
    """Newest first; pass ``next_before_id`` back as ``before_id`` for the next page."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT id, kind, amount_cents, balance_after_cents, description, agent_id, created_at
                 FROM billing_records
                WHERE user_id = %s AND (%s::bigint IS NULL OR id < %s::bigint)
                ORDER BY id DESC LIMIT %s""", (user.id, before_id, before_id, limit + 1))
        rows = await cur.fetchall()
    page = rows[:limit]
    return BillingPage(items=[BillingRecordOut(**row) for row in page],
                       next_before_id=page[-1]["id"] if len(rows) > limit else None)
