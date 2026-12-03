import uuid
from datetime import datetime

from sqlalchemy import Boolean, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class User(Base):
    """Row created on first successful login (v17), or (v75) a vb2007.hu key's first use. The allowlist (v69: the `allowed_emails`
    table, managed on /users) decides who may log in; this table decides what they own and may do -- deliberately
    separate, since one is deployment config and the other is application state."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(Text, unique=True, index=True, nullable=False)
    # Nullable (v25): a row can exist before a successful `GET /user` -- e.g. a user who
    # logged in before this column existed, or whose upstream call has never once
    # succeeded. Refreshed on every login (services.users.get_or_create_user), same
    # reconciliation pattern as is_admin, but only when a fresh value was actually
    # fetched -- a flaky upstream call must never null out a previously known-good name.
    username: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    last_login_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    # v74: when the upstream status sync last found their vb2007.hu account suspended or deleted;
    # NULL once it's active again or they sign in. Beat's watched-job selection skips them meanwhile.
    upstream_unavailable_at: Mapped[datetime | None] = mapped_column(nullable=True)
