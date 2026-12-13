from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, EmailStr, Field, validator


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8)
    firstName: str
    lastName: str
    institution: str

    @validator("password")
    @classmethod
    def validatePassword(cls, passwordValue: str) -> str:
        # validatePassword
        if not any(char.isalpha() for char in passwordValue) or not any(char.isdigit() for char in passwordValue):
            raise ValueError("Password must contain at least one letter and one number")
        return passwordValue

    @validator("email")
    @classmethod
    def validateEmailDomain(cls, emailValue: str) -> str:
        # validateEmailDomain
        forbiddenDomains = ["tempmail.com", "mailinator.com", "10minutemail.com"]
        domain = emailValue.split("@")[-1]
        if domain in forbiddenDomains:
            raise ValueError("Email domain is not allowed")
        return emailValue


class UserOut(BaseModel):
    id: int
    email: EmailStr
    role: str
    isActive: bool
    firstName: str
    lastName: Optional[str] = None
    institution: Optional[str] = None
    phone: Optional[str] = None
    position: Optional[str] = None
    country: Optional[str] = None
    city: Optional[str] = None
    postalCode: Optional[str] = None
    isVerified: bool = False
    # When the account was made
    createdAt: Optional[datetime] = None
    # What the user may do: their roles' and their groups' roles' permissions
    permissions: List[str] = []
    isSystemAdmin: bool = False

    class Config:
        orm_mode = True


class AdminUserOut(BaseModel):
    id: int
    email: EmailStr
    firstName: str
    lastName: Optional[str] = None
    institution: Optional[str] = None
    role: str
    isActive: bool
    isVerified: bool
    roleIds: List[int] = []
    groupIds: List[int] = []

    class Config:
        orm_mode = True


class AdminUserUpdate(BaseModel):
    isActive: Optional[bool] = None
    roleIds: Optional[List[int]] = None
    groupIds: Optional[List[int]] = None


class AdminSetPassword(BaseModel):
    """A new password an administrator gives an account."""
    password: str = Field(..., min_length=8)

    @validator("password")
    @classmethod
    def validatePassword(cls, passwordValue: str) -> str:
        if not any(char.isalpha() for char in passwordValue) or not any(char.isdigit() for char in passwordValue):
            raise ValueError("Password must contain at least one letter and one number")
        return passwordValue


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ChangePasswordRequest(BaseModel):
    currentPassword: str = Field(..., min_length=1)
    newPassword: str = Field(..., min_length=8)

    @validator("newPassword")
    @classmethod
    def validateNewPassword(cls, passwordValue: str) -> str:
        if not any(char.isalpha() for char in passwordValue) or not any(char.isdigit() for char in passwordValue):
            raise ValueError("Password must contain at least one letter and one number")
        return passwordValue


class LoginResponse(BaseModel):
    accessToken: str
    refreshToken: str
    tokenType: str


class SignupResponse(BaseModel):
    message: str
    userId: int


class ErrorResponse(BaseModel):
    detail: str


class ResendCodeRequest(BaseModel):
    email: EmailStr


class UserResponse(BaseModel):
    email: str
    firstName: str
    lastName: str
    institution: Optional[str] = None
    phone: Optional[str] = None
    position: Optional[str] = None
    country: Optional[str] = None
    city: Optional[str] = None
    postalCode: Optional[str] = None

    class Config:
        orm_mode = True


class UserUpdate(BaseModel):
    firstName: Optional[str] = None
    lastName: Optional[str] = None
    institution: Optional[str] = None
    phone: Optional[str] = None
    position: Optional[str] = None
    country: Optional[str] = None
    city: Optional[str] = None
    postalCode: Optional[str] = None


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    password: str = Field(..., min_length=8)

    @validator("password")
    @classmethod
    def validatePassword(cls, passwordValue: str) -> str:
        if not any(char.isalpha() for char in passwordValue) or not any(char.isdigit() for char in passwordValue):
            raise ValueError("Password must contain at least one letter and one number")
        return passwordValue

