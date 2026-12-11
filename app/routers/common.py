from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Generic, Optional, TypeVar

from fastapi import Query
from pydantic import BaseModel
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import AuditLog

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


class PageParams:
    def __init__(self, page: int = Query(1, ge=1), page_size: int = Query(25, ge=1, le=200)):
        self.page, self.page_size = page, page_size


def paginate(db: Session, q: Select, params: PageParams) -> tuple[list[Any], int]:
    total = db.scalar(select(func.count()).select_from(q.order_by(None).subquery())) or 0
    rows = db.scalars(q.offset((params.page - 1) * params.page_size).limit(params.page_size)).all()
    return rows, total


def audit(db: Session, actor: str, action: str, entity: str = "", entity_id: Optional[str] = None, **details) -> None:
    db.add(AuditLog(actor=actor, action=action, entity=entity, entity_id=entity_id, details=details))


def default_range(start: Optional[datetime], end: Optional[datetime], days: int = 7) -> tuple[datetime, datetime]:
    end = end or utcnow() + timedelta(minutes=1)
    start = start or end - timedelta(days=days)
    return start, end
