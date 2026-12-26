from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_db
from app.models import User, UserRole
from app.schemas import ActorInfo
from app.security import create_access_token, get_password_hash

router = APIRouter(prefix="/api/eval", tags=["eval"])

_MAX_SEEDED_PASSWORD_BYTES = 72


def _validate_eval_password(password: str) -> str:
    if not isinstance(password, str) or not password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty eval password")
    if len(password.encode("utf-8")) > _MAX_SEEDED_PASSWORD_BYTES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Eval password too long")
    return password


async def _ensure_actor(db: AsyncSession, *, role: UserRole, email: str, password: str) -> User:
    password = _validate_eval_password(password)
    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if user:
        # Keep eval deterministic: ensure role/password match expected actor.
        user.role = role
        user.hashed_password = get_password_hash(password)
        user.is_active = True
    else:
        user = User(email=email, hashed_password=get_password_hash(password), role=role, is_active=True)
        db.add(user)
    await db.flush()
    return user


@router.post("/actors", response_model=list[ActorInfo])
async def create_eval_actors(db: Annotated[AsyncSession, Depends(get_db)]) -> list[ActorInfo]:
    if not settings.eval_mode:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    actors_spec = [
        (UserRole.customer, "eval-customer@example.com", "evalpass123"),
        (UserRole.restaurant, "eval-restaurant@example.com", "evalpass123"),
        (UserRole.rider, "eval-rider@example.com", "evalpass123"),
        (UserRole.admin, "eval-admin@example.com", "evalpass123"),
    ]

    out: list[ActorInfo] = []
    for role, email, password in actors_spec:
        user = await _ensure_actor(db, role=role, email=email, password=password)
        token = create_access_token({"sub": str(user.id), "role": role.value})
        out.append(ActorInfo(role=role.value, email=email, password=password, token=token, user_id=user.id))

    await db.commit()
    return out
