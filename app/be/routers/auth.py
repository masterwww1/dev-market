"""Authentication API for B2Bmarket."""
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy import func

from config import get_settings
from be.database import get_db
from be.models.user import User
from be.models.vendor import Vendor
from be.schemas.auth import (
    LoginRequest,
    LoginResponse,
    RegisterRequest,
    RefreshTokenRequest,
    RefreshTokenResponse,
    VerifyTokenRequest,
    VerifyTokenResponse,
)
from be.utils.jwt import create_access_token, create_refresh_token, verify_token, decode_token_without_verification
from be.utils.password import verify_password, generate_salt, hash_password

router = APIRouter(prefix="/auth", tags=["Authentication"])
log = logging.getLogger(__name__)
settings = get_settings()


def _build_user_payload(user: User, db: Session) -> dict:
    user_data = {"id": user.id, "email": user.email, "role": user.role or "buyer"}
    vendor = db.query(Vendor).filter(func.lower(Vendor.email) == user.email.lower()).first()
    if vendor is not None:
        user_data["vendor_id"] = vendor.id
    return user_data


def _build_login_response(user: User, db: Session, salt: str) -> LoginResponse:
    token_payload = {
        "sub": user.email,
        "user_id": user.id,
        "source": "EMAIL",
    }
    access_token = create_access_token(token_payload, salt)
    refresh_token = create_refresh_token(token_payload, salt)
    return LoginResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="Bearer",
        expires_in=900,
        user=_build_user_payload(user, db),
    )


@router.post("/register", response_model=LoginResponse, status_code=status.HTTP_201_CREATED)
def register(body: RegisterRequest, db: Session = Depends(get_db)) -> LoginResponse:
    """
    Register a new buyer account and immediately return auth tokens.
    """
    try:
        log.info(f"📝 Registration attempt for email: {body.email}")

        existing_user = (
            db.query(User)
            .filter(func.lower(User.email) == body.email.lower())
            .first()
        )
        if existing_user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists",
            )

        salt = generate_salt()
        user = User(
            email=body.email.lower(),
            password_hash=hash_password(body.password),
            salt=salt,
            role="buyer",
            status="ACTIVE",
            active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        log.info(f"✅ Registration successful for email: {body.email}, user_id: {user.id}")
        return _build_login_response(user, db, salt)
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        log.error(
            f"❌ Unexpected error during registration: {type(exc).__name__}: {str(exc)}",
            exc_info=True,
        )
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Registration error: {str(exc)}" if settings.DEBUG else "An error occurred during registration",
        )


@router.post("/login", response_model=LoginResponse, status_code=status.HTTP_200_OK)
def login(body: LoginRequest, db: Session = Depends(get_db)) -> LoginResponse:
    """
    Login with email and password.
    Returns JWT access token and refresh token.
    """
    try:
        log.info(f"🔐 Login attempt for email: {body.email}")
        
        # Get user from database
        try:
            user = (
                db.query(User)
                .filter(func.lower(User.email) == body.email.lower())
                .first()
            )
            log.debug(f"User query completed. Found: {user is not None}")
        except Exception as db_error:
            log.error(
                f"❌ Database query error during login: {type(db_error).__name__}: {str(db_error)}",
                exc_info=True
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Database error: {str(db_error)}" if settings.DEBUG else "Database connection error",
            )

        if not user:
            log.warning(f"⚠️ Login failed: User not found for email: {body.email}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials",
            )

        # Check if user is active
        if not user.active:
            log.warning(f"⚠️ Login failed: Account disabled for email: {body.email}")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Account is disabled",
            )

        # Check user status
        if user.status and user.status not in ("ACTIVE", "VERIFIED"):
            log.warning(f"⚠️ Login failed: Account not verified for email: {body.email}, status: {user.status}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Account not verified",
            )

        # Verify password
        try:
            password_valid = verify_password(body.password, user.password_hash)
            if not password_valid:
                log.warning(f"⚠️ Login failed: Invalid password for email: {body.email}")
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid credentials",
                )
        except HTTPException:
            raise
        except Exception as pwd_error:
            log.error(f"❌ Password verification error: {type(pwd_error).__name__}: {str(pwd_error)}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Password verification error",
            )

        # Generate new salt and update user
        try:
            salt = generate_salt()
            user.salt = salt
            db.add(user)
            db.commit()
            db.refresh(user)
        except Exception as db_update_error:
            log.error(f"❌ Database update error: {type(db_update_error).__name__}: {str(db_update_error)}", exc_info=True)
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to update user",
            )

        # Create tokens
        try:
            response = _build_login_response(user, db, salt)
        except Exception as token_error:
            log.error(f"❌ Token creation error: {type(token_error).__name__}: {str(token_error)}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create tokens",
            )

        log.info(f"✅ Login successful for email: {body.email}, user_id: {user.id}")
        return response
    except HTTPException:
        # Re-raise HTTP exceptions (they're already logged)
        raise
    except Exception as e:
        # Catch any other unexpected errors
        log.error(
            f"❌ Unexpected error during login: {type(e).__name__}: {str(e)}",
            exc_info=True
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Login error: {str(e)}" if settings.DEBUG else "An error occurred during login",
        )


@router.post("/refresh", response_model=RefreshTokenResponse, status_code=status.HTTP_200_OK)
def refresh_token(body: RefreshTokenRequest, db: Session = Depends(get_db)) -> RefreshTokenResponse:
    """
    Refresh access token using refresh token.
    """
    refresh_token_str = body.refresh_token

    if not refresh_token_str:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refresh token is required",
        )

    # Decode token without verification first to get user_id
    try:
        decoded = decode_token_without_verification(refresh_token_str)
    except HTTPException:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    # Check token type
    if decoded.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
        )

    # Get user from database
    user_id = decoded.get("user_id")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    if not user.active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is disabled",
        )

    # Verify token with user's salt
    try:
        verify_token(refresh_token_str, user.salt or "")
    except HTTPException:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )

    # Create new access token
    token_payload = {
        "sub": user.email,
        "user_id": user.id,
        "source": decoded.get("source", "EMAIL"),
    }
    new_access_token = create_access_token(token_payload, user.salt or "")

    return RefreshTokenResponse(
        access_token=new_access_token,
        token_type="Bearer",
        expires_in=900,
    )


@router.post("/verify", response_model=VerifyTokenResponse, status_code=status.HTTP_200_OK)
def verify_token_endpoint(body: VerifyTokenRequest, db: Session = Depends(get_db)) -> VerifyTokenResponse:
    """
    Verify access token and return user information.
    """
    token = body.token

    if not token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token is required",
        )

    # Decode token without verification first to get user_id
    try:
        decoded = decode_token_without_verification(token)
    except HTTPException:
        return VerifyTokenResponse(
            valid=False,
            user={},
            payload={},
        )

    # Check token type
    if decoded.get("type") != "access":
        return VerifyTokenResponse(
            valid=False,
            user={},
            payload={},
        )

    # Get user from database
    user_id = decoded.get("user_id")
    if not user_id:
        return VerifyTokenResponse(
            valid=False,
            user={},
            payload={},
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        return VerifyTokenResponse(
            valid=False,
            user={},
            payload={},
        )

    if not user.active:
        return VerifyTokenResponse(
            valid=False,
            user={},
            payload={},
        )

    # Verify token with user's salt
    try:
        verify_token(token, user.salt or "")
    except HTTPException:
        return VerifyTokenResponse(
            valid=False,
            user={},
            payload={},
        )

    return VerifyTokenResponse(
        valid=True,
        user=_build_user_payload(user, db),
        payload={
            "sub": decoded.get("sub"),
            "user_id": decoded.get("user_id"),
            "source": decoded.get("source", "EMAIL"),
        },
    )
