import asyncio
import functools
import secrets

from auth import get_current_user, hash_password, token_for, verify_password
from db.models.user import User
from db.session import get_db
from errors import ErrorCode, api_error
from fastapi import APIRouter, Depends, status
from schemas.auth import Token, UserLogin, UserRegister, UserResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/auth", tags=["auth"])


@functools.lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """A real bcrypt hash of a random secret; nobody's password matches it."""
    return hash_password(secrets.token_urlsafe(32))

# Auth rate limiting is now handled by RateLimitMiddleware in main.py.
# Per-IP sliding window (AUTH_RATE_LIMIT/AUTH_RATE_WINDOW) applies to
# /auth/login and /auth/register automatically via middleware.
#
# bcrypt is deliberately slow (~200ms of CPU per hash). Called directly inside
# an async handler it would freeze this process's event loop, stalling EVERY
# other request while it hashes (measured: other endpoints' p99 rose to 2-3.6s
# during a burst of sign-ups). So hashing runs in a worker thread; bcrypt
# releases the GIL, so hashes also run in parallel.


@router.post(
    "/register",
    response_model=Token,
    summary="Register a new user",
    description="Create a new user account and return a JWT access token. "
    "Username must be 3-30 alphanumeric characters. "
    "Password requires at least one uppercase letter, one lowercase letter, and one digit.",
)
async def register(
    payload: UserRegister,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(User).where(User.username == payload.username))
    if result.scalar_one_or_none():
        raise api_error(ErrorCode.USERNAME_TAKEN, status_code=status.HTTP_409_CONFLICT)

    result = await db.execute(select(User).where(User.email == payload.email))
    if result.scalar_one_or_none():
        raise api_error(ErrorCode.EMAIL_TAKEN, status_code=status.HTTP_409_CONFLICT)

    hashed = await asyncio.to_thread(hash_password, payload.password)
    user = User(
        username=payload.username,
        email=payload.email,
        hashed_password=hashed,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    access_token = token_for(user)
    return Token(
        access_token=access_token,
        user=UserResponse.model_validate(user),
    )


@router.post(
    "/login",
    response_model=Token,
    summary="Log in",
    description="Authenticate with username and password. Returns a JWT access token valid for 24 hours.",
)
async def login(
    payload: UserLogin,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(User).where(User.username == payload.username))
    user = result.scalar_one_or_none()

    # Always run one bcrypt check, even for an unknown username (against a
    # dummy hash): otherwise "no such user" answered instantly while "wrong
    # password" took ~200ms, and the timing revealed which usernames exist.
    hashed = user.hashed_password if user else _dummy_hash()
    password_ok = await asyncio.to_thread(verify_password, payload.password, hashed)
    if not user or not password_ok:
        raise api_error(ErrorCode.INVALID_CREDENTIALS, status_code=status.HTTP_401_UNAUTHORIZED)

    access_token = token_for(user)
    return Token(
        access_token=access_token,
        user=UserResponse.model_validate(user),
    )


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Get current user",
    description="Return the profile of the currently authenticated user.",
)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Log out everywhere",
    description="Revoke every token issued to the current user (all devices). "
    "Any request with an older token gets 401 INVALID_TOKEN.",
)
async def logout(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    current_user.token_version = (current_user.token_version or 0) + 1
    await db.commit()
