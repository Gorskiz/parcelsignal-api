"""User accounts: registration, password verification, and subscription state."""

from __future__ import annotations

import re
from pathlib import Path
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterator
from uuid import uuid4

import bcrypt
import psycopg

from . import db

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200
ACTIVE_SUBSCRIPTION_STATUSES = {"active", "trialing"}

_USERS_DDL = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    organization TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    stripe_customer_id TEXT,
    subscription_id TEXT,
    subscription_status TEXT NOT NULL DEFAULT 'none',
    subscription_amount_cents BIGINT,
    subscription_currency TEXT,
    subscription_current_period_end TEXT,
    subscription_cancel_at_period_end BIGINT NOT NULL DEFAULT 0
)
"""


class AccountValidationError(ValueError):
    """Raised when signup input fails validation."""


class DuplicateAccountError(ValueError):
    """Raised when an account already exists for the email."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@contextmanager
def _users_db() -> Iterator[Any]:
    # users is provisioned by the schema/migration; the idempotent DDL below
    # only bootstraps an otherwise-empty database.
    with db.connection() as con:
        con.execute(_USERS_DDL)
        if not con.execute("SELECT to_regclass(format('%I.account_emails', current_schema()))").fetchone()[0]:
            con.execute((Path(__file__).parent / "migrations/005_account_email.sql").read_text())
        yield con


def normalize_email(email: str) -> str:
    return email.strip().lower()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except ValueError:
        return False


def validate_signup(email: str, password: str) -> None:
    if not EMAIL_RE.match(normalize_email(email)):
        raise AccountValidationError("Enter a valid email address.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountValidationError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH or len(password.encode("utf-8")) > 72:
        raise AccountValidationError("Password is too long.")


def create_user(email: str, password: str, name: str = "", organization: str = "") -> dict[str, Any]:
    validate_signup(email, password)
    normalized = normalize_email(email)
    now = _now_iso()
    row = {
        "user_id": f"user_{uuid4().hex}",
        "email": normalized,
        "password_hash": hash_password(password),
        "name": name.strip()[:120],
        "organization": organization.strip()[:120],
        "created_at": now,
        "updated_at": now,
    }
    with _users_db() as con:
        try:
            con.execute(
                """
                INSERT INTO users (user_id, email, password_hash, name, organization, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (row["user_id"], row["email"], row["password_hash"], row["name"], row["organization"], now, now),
            )
        except psycopg.errors.UniqueViolation:
            raise DuplicateAccountError("An account already exists for this email. Sign in instead.") from None
    from . import account_email
    account_email.request_token(normalized, "verify")
    return get_user_by_email(normalized) or row


def get_user_by_email(email: str) -> dict[str, Any] | None:
    with _users_db() as con:
        row = con.execute("SELECT * FROM users WHERE email = %s", (normalize_email(email),)).fetchone()
        return dict(row) if row is not None else None


def get_user_by_customer_id(customer_id: str) -> dict[str, Any] | None:
    with _users_db() as con:
        row = con.execute("SELECT * FROM users WHERE stripe_customer_id = %s", (customer_id,)).fetchone()
        return dict(row) if row is not None else None


def authenticate(email: str, password: str) -> dict[str, Any] | None:
    user = get_user_by_email(email)
    if user is None or not verify_password(password, str(user["password_hash"])):
        return None
    return user


def set_stripe_customer(email: str, customer_id: str) -> None:
    with _users_db() as con:
        con.execute(
            "UPDATE users SET stripe_customer_id = %s, updated_at = %s WHERE email = %s",
            (customer_id, _now_iso(), normalize_email(email)),
        )


def apply_subscription_state(
    *,
    email: str | None = None,
    customer_id: str | None = None,
    subscription_id: str | None = None,
    status: str | None = None,
    amount_cents: int | None = None,
    currency: str | None = None,
    current_period_end: str | None = None,
    cancel_at_period_end: bool | None = None,
) -> bool:
    """Update subscription columns for the user matched by customer id or email.

    Returns True when a user row was updated.
    """

    assignments: list[str] = ["updated_at = %s"]
    params: list[Any] = [_now_iso()]
    if customer_id is not None:
        assignments.append("stripe_customer_id = %s")
        params.append(customer_id)
    if subscription_id is not None:
        assignments.append("subscription_id = %s")
        params.append(subscription_id)
    if status is not None:
        assignments.append("subscription_status = %s")
        params.append(status)
    if amount_cents is not None:
        assignments.append("subscription_amount_cents = %s")
        params.append(int(amount_cents))
    if currency is not None:
        assignments.append("subscription_currency = %s")
        params.append(currency)
    if current_period_end is not None:
        assignments.append("subscription_current_period_end = %s")
        params.append(current_period_end)
    if cancel_at_period_end is not None:
        assignments.append("subscription_cancel_at_period_end = %s")
        params.append(1 if cancel_at_period_end else 0)

    if email:
        where, target = "email = %s", normalize_email(email)
    elif customer_id:
        where, target = "stripe_customer_id = %s", customer_id
    else:
        return False
    params.append(target)

    with _users_db() as con:
        cur = con.execute(f"UPDATE users SET {', '.join(assignments)} WHERE {where}", tuple(params))
        return bool(cur.rowcount)


def subscription_payload(user: dict[str, Any]) -> dict[str, Any]:
    status = str(user.get("subscription_status") or "none")
    amount = user.get("subscription_amount_cents")
    return {
        "status": status,
        "active": status in ACTIVE_SUBSCRIPTION_STATUSES,
        "amount_cents": int(amount) if amount is not None else None,
        "currency": user.get("subscription_currency"),
        "current_period_end": user.get("subscription_current_period_end"),
        "cancel_at_period_end": bool(user.get("subscription_cancel_at_period_end")),
    }


def access_payload(user: dict[str, Any]) -> dict[str, Any]:
    """Effective workspace access without changing billing state."""
    from .owner_admin import access_for
    subscription = subscription_payload(user)
    if subscription['active']:
        return {'active': True, 'type': 'paid' if (subscription['amount_cents'] or 0) > 0 else 'trial', 'expires_at': subscription['current_period_end']}
    grant = access_for(user['user_id'])
    return {'active': bool(grant), 'type': 'free_beta' if grant else 'none', 'expires_at': grant['expires_at'] if grant else None}
