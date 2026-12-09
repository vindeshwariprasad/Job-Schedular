from auth import create_access_token, get_current_user, hash_password, verify_password
from db.models.user import User
from db.session import get_db
from errors import ErrorCode, api_error
from fastapi import APIRouter, Depends, status
from schemas.auth import Token, UserLogin, UserRegister, UserResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/auth", tags=["auth"])

# Auth rate limiting is now handled by RateLimitMiddleware in main.py.
# Per-IP sliding window (AUTH_RATE_LIMIT/AUTH_RATE_WINDOW) applies to
# /auth/login and /auth/register automatically via middleware.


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

    user = User(
        username=payload.username,
        email=payload.email,
        hashed_password=hash_password(payload.password),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    access_token = create_access_token(data={"sub": str(user.id)})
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

    if not user or not verify_password(payload.password, user.hashed_password):
        raise api_error(ErrorCode.INVALID_CREDENTIALS, status_code=status.HTTP_401_UNAUTHORIZED)

    access_token = create_access_token(data={"sub": str(user.id)})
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
