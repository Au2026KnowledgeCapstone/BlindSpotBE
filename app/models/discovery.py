"""Environment-scoped application discovery maps and private screenshots."""
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.mixins import Identity, Timestamp


class EnvironmentDiscovery(Identity, Timestamp, Base):
    __tablename__ = "environment_discoveries"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','finished','failed','cancelled','interrupted','stale')",
            name="ck_environment_discoveries_status",
        ),
        UniqueConstraint("request_id", name="uq_environment_discoveries_request_id"),
        {"schema": "blindspot"},
    )

    project_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("public.projects.id", ondelete="CASCADE"), index=True)
    environment_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("public.environments.id", ondelete="CASCADE"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    request_id: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default="queued")
    progress: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    usage: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    application_map: Mapped[dict | None] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DiscoveryEvidence(Identity, Timestamp, Base):
    __tablename__ = "discovery_evidence"
    __table_args__ = (
        UniqueConstraint("environment_discovery_id", "sha256", name="uq_discovery_evidence_sha"),
        {"schema": "blindspot"},
    )

    environment_discovery_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("blindspot.environment_discoveries.id", ondelete="CASCADE"), index=True,
    )
    project_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("public.projects.id", ondelete="CASCADE"), index=True)
    environment_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), ForeignKey("public.environments.id", ondelete="CASCADE"), index=True)
    storage_key: Mapped[str] = mapped_column(Text, unique=True)
    media_type: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text)
    step_index: Mapped[int | None] = mapped_column(Integer)
