import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class UserRegister(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "example": {
            "username": "johndoe",
            "email": "john@example.com",
            "password": "SecurePass1",
        }
    })

    username: str = Field(..., min_length=3, max_length=30, pattern=r"^[a-zA-Z0-9_]+$")
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def password_complexity(cls, v: str) -> str:
        if not re.search(r"[A-Z]", v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not re.search(r"[a-z]", v):
            raise ValueError("Password must contain at least one lowercase letter")
        if not re.search(r"\d", v):
            raise ValueError("Password must contain at least one digit")
        return v


class UserLogin(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "example": {"username": "johndoe", "password": "SecurePass1"}
    })

    username: str
    password: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: str
    role: str = "USER"
    created_at: datetime


class RoleUpdate(BaseModel):
    model_config = ConfigDict(json_schema_extra={
        "example": {"role": "ADMIN"}
    })

    role: str = Field(..., pattern=r"^(ADMIN|USER|VIEWER)$")


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse
