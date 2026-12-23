from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.user import User
from app.services.ai_support import ask_support
from app.services.auth import get_current_user

router = APIRouter(prefix="/api/support", tags=["support"])


class SupportAskRequest(BaseModel):
    order_id: str = Field(min_length=1)
    question: str = Field(min_length=1, max_length=500)


class SupportAskResponse(BaseModel):
    order_id: str
    answer: str
    delay_reason: str
    tools_used: list[str]
    model: str


@router.post("/ask", response_model=SupportAskResponse)
def support_ask_endpoint(
    payload: SupportAskRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SupportAskResponse:
    result = ask_support(db, payload.order_id, payload.question, current_user)
    return SupportAskResponse(**result)
