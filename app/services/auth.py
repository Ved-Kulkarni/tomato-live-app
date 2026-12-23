from collections.abc import Callable

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.rider import Rider
from app.models.user import User
from app.utils.errors import AppError
from app.utils.security import create_access_token, decode_access_token, hash_password, verify_password

bearer_scheme = HTTPBearer(auto_error=False)


def register_user(db: Session, email: str, password: str, role: str) -> tuple[User, str]:
    normalized_email = email.strip().lower()
    existing = db.scalar(select(User).where(User.email == normalized_email))
    if existing is not None:
        raise AppError(409, "EMAIL_EXISTS", "An account with this email already exists")

    user = User(
        email=normalized_email,
        password_hash=hash_password(password),
        role=role,
    )
    db.add(user)
    db.flush()
    if role == "rider":
        db.add(Rider(user_id=user.id, capacity=2))
    db.commit()
    db.refresh(user)

    token = create_access_token(user.id, user.role)
    return user, token


def login_user(db: Session, email: str, password: str) -> tuple[User, str]:
    normalized_email = email.strip().lower()
    user = db.scalar(select(User).where(User.email == normalized_email))
    if user is None or not verify_password(password, user.password_hash):
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password")

    token = create_access_token(user.id, user.role)
    return user, token


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise AppError(401, "UNAUTHORIZED", "Missing Bearer token")

    payload = decode_access_token(credentials.credentials)
    user = db.get(User, payload["sub"])
    if user is None:
        raise AppError(401, "UNAUTHORIZED", "User no longer exists")
    return user


def require_role(*allowed_roles: str) -> Callable[[User], User]:
    def checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise AppError(
                403,
                "FORBIDDEN",
                f"Role '{current_user.role}' cannot perform this action",
            )
        return current_user

    return checker
