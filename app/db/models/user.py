import enum

from db.base import Base
from sqlalchemy import Column, DateTime, Integer, String
from sqlalchemy.sql import func


class UserRole(enum.StrEnum):
    ADMIN = "ADMIN"
    USER = "USER"
    VIEWER = "VIEWER"


# Hierarchy level for role comparison (higher = more privilege)
_ROLE_LEVEL = {
    UserRole.VIEWER: 0,
    UserRole.USER: 1,
    UserRole.ADMIN: 2,
}


def role_gte(user_role: str | UserRole, minimum_role: str | UserRole) -> bool:
    """Return True if *user_role* is equal to or higher than *minimum_role*."""
    if isinstance(user_role, str):
        user_role = UserRole(user_role)
    if isinstance(minimum_role, str):
        minimum_role = UserRole(minimum_role)
    return _ROLE_LEVEL[user_role] >= _ROLE_LEVEL[minimum_role]


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String(150), unique=True, nullable=False)
    email = Column(String(255), unique=True, nullable=False)
    hashed_password = Column(String(255), nullable=False)
    role = Column(String(20), nullable=False, default=UserRole.USER.value)
    # Tokens carry the version they were issued with; bumping it (logout,
    # admin revoke) invalidates every token issued before.
    token_version = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
