import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import bcrypt
from db.models.user import User, UserRole, role_gte
from db.session import get_db
from errors import ErrorCode, api_error
from fastapi import Depends, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

SECRET_KEY = os.getenv("JWT_SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "JWT_SECRET_KEY environment variable is required. "
        "Set it in your .env file, e.g.: JWT_SECRET_KEY=your-random-secret-here"
    )
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24

security = HTTPBearer()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))


def create_access_token(data: dict) -> str:
    """Sign a token. Pass ``tv`` (the user's token_version) so it can be revoked."""
    to_encode = data.copy()
    expire = datetime.now(UTC) + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def token_for(user: User) -> str:
    """Access token for ``user``, stamped with its current token version."""
    return create_access_token(data={"sub": str(user.id), "tv": user.token_version or 0})


async def user_for_token(token: str, db: AsyncSession) -> User:
    """Validate a token and return its user, or raise 401.

    Checks the signature and expiry, that the user still exists, and that the
    token's version matches the user's current ``token_version``: logging out
    (or an admin revoke) bumps the version, so every older token stops working
    immediately. Tokens issued before versions existed count as version 0.
    """
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        raise api_error(ErrorCode.INVALID_TOKEN, status_code=status.HTTP_401_UNAUTHORIZED) from None
    if payload.get("sub") is None:
        raise api_error(ErrorCode.INVALID_TOKEN, status_code=status.HTTP_401_UNAUTHORIZED,
                        message="Invalid token: missing subject")
    try:
        user_id = int(payload["sub"])
        token_version = int(payload.get("tv", 0))
    except (TypeError, ValueError):
        raise api_error(ErrorCode.INVALID_TOKEN, status_code=status.HTTP_401_UNAUTHORIZED) from None

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise api_error(ErrorCode.USER_NOT_FOUND, status_code=status.HTTP_401_UNAUTHORIZED)
    if token_version != (user.token_version or 0):
        raise api_error(ErrorCode.INVALID_TOKEN, status_code=status.HTTP_401_UNAUTHORIZED,
                        message="Token has been revoked; please log in again")
    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    return await user_for_token(credentials.credentials, db)


def decode_token(token: str) -> int | None:
    """Decode a JWT token and return the user ID, or None if invalid."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        sub = payload.get("sub")
        if sub is None:
            return None
        return int(sub)
    except (JWTError, TypeError, ValueError):
        return None


def require_role(minimum_role: str | UserRole) -> Callable:
    """Return a FastAPI dependency that enforces a minimum role level.

    Usage::

        @router.get("/admin-only")
        async def admin_endpoint(
            current_user: User = Depends(require_role("ADMIN")),
        ):
            ...
    """

    async def _check(
        current_user: User = Depends(get_current_user),
    ) -> User:
        if not role_gte(current_user.role, minimum_role):
            raise api_error(
                ErrorCode.INSUFFICIENT_PERMISSIONS,
                status_code=status.HTTP_403_FORBIDDEN,
            )
        return current_user

    return _check


async def promote_admin_on_startup(db: AsyncSession) -> None:
    """Auto-promote the user matching ``ADMIN_EMAIL`` env var to ADMIN role.

    Called once during application startup.  If the user doesn't exist yet
    (they haven't registered), this is a no-op — the next restart will
    promote them.
    """
    from config import ADMIN_EMAIL
    from logging_config import get_logger

    logger = get_logger("auth.startup")

    if not ADMIN_EMAIL:
        return

    result = await db.execute(select(User).where(User.email == ADMIN_EMAIL))
    user = result.scalar_one_or_none()

    if user is None:
        logger.warning(
            "ADMIN_EMAIL=%s not found in database, skipping promotion",
            ADMIN_EMAIL,
        )
        return

    if user.role == UserRole.ADMIN.value:
        logger.info("User %s already has ADMIN role", ADMIN_EMAIL)
        return

    user.role = UserRole.ADMIN.value
    await db.commit()
    logger.info("Promoted user %s to ADMIN role", ADMIN_EMAIL)
