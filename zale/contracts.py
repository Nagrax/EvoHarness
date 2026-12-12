"""Structural types for product boundaries. Adapters keep their own implementations."""
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy.orm import Session

from zale.ports import TransportResult


class IdentityResolver(Protocol):
    def __call__(self, session: Session, actor: Any, *, org_id: str, space_id: str,
                 assignment_id: str, expected_revision: int | None = None,
                 now: datetime | None = None) -> Any: ...


class SourceReader(Protocol):
    def __call__(self, session: Session, ref: str, *, org_id: str,
                 space_id: str, owner_scope: str) -> dict: ...


class WorkService(Protocol):
    def create_work_item(self, *, tenant: str, owner: str, title: str, goal: str,
                         acceptance: list, org_id: str, space_id: str, principal: dict) -> dict: ...


class KnowledgeService(Protocol):
    def __call__(self, session: Session, *, index: dict, claim_id: str,
                 offset: int = 0, limit: int = 4000) -> dict: ...


class TransportAdapter(Protocol):
    def reply_text(self, message_id: str, text: str, idempotency_key: str,
                   reply_in_thread: bool) -> TransportResult: ...


class CandidateEvaluator(Protocol):
    """Evaluate a frozen case. An unavailable result carries no score."""
    def __call__(self, bundle: dict, *, case: dict, protocol: dict) -> dict: ...
