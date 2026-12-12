from datetime import datetime
from typing import ClassVar

from sqlalchemy import Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from zale.clock import utcnow
from zale.models import Base


class ExternalConnection(Base):
    __tablename__ = "external_connections"
    __table_args__ = (
        UniqueConstraint("org_id", "subject", "provider", "upstream_connection_id"),
        Index("ix_connection_org_subject", "org_id", "subject"),
    )
    connection_id: Mapped[str] = mapped_column(primary_key=True)
    org_id: Mapped[str] = mapped_column(default="")
    subject: Mapped[str]
    provider: Mapped[str]
    toolkit_slug: Mapped[str]
    auth_config_id: Mapped[str]
    upstream_connection_id: Mapped[str]
    user_id: Mapped[str]
    identity_label: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="pending")
    revision: Mapped[int] = mapped_column(default=1)
    secret_id: Mapped[str]
    secret_revision: Mapped[int]
    scopes_json: Mapped[str] = mapped_column(default="[]")
    last_error: Mapped[str] = mapped_column(default="")
    last_synced_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
    lock_version: Mapped[int] = mapped_column(default=1)
    __mapper_args__: ClassVar[dict] = {"version_id_col": lock_version}


class ExternalImport(Base):
    __tablename__ = "external_imports"
    decision_id: Mapped[str] = mapped_column(primary_key=True)
    connection_id: Mapped[str]
    payload_hash: Mapped[str]
    import_state: Mapped[str]
    source_ref: Mapped[str] = mapped_column(default="")
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)
