from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class SupportAskRequest(BaseModel):
    order_id: UUID
    question: str = Field(min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    order_id: str
    delay_reason: str
    answer: str
    facts: dict[str, Any]
