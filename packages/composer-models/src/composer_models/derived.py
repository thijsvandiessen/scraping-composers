from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, utcnow


class DerivedState(Base):
    """What silver's derived rows were last computed from: at most one row.

    ``fingerprint`` identifies the rows the derivation passes read and the code
    that read them (``composer_warehouse.freshness``). While it still matches,
    running the passes again would give the same result. No row means the
    derived state is unknown or half-written. Silver only: gold never fills it.
    """

    __tablename__ = "derived_state"

    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    derived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
