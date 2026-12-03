from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import get_session
from dependencies import get_current_user, require_admin, verify_csrf_token
from enums import UserStatus
from models import SessionDB, UserDB
from schemas import UserCreate, UserLogin, UserResponse
from security import (
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_session_token,
    verify_password,
)
from utils import find_user_for_update, revoke_user_sessions, transition_user_status

router = APIRouter(prefix="/auth", tags=["Authentication"])


@router.get("/csrf")
def get_csrf_token(
    response: Response,
    current_user: Annotated[UserDB, Depends(get_current_user)],
    session_token: Annotated[str | None, Cookie()] = None,
):
    if not session_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized."
        )

    csrf_token = generate_csrf_token(session_token)

    # Prevent caching of the CSRF token response.
    response.headers["Cache-Control"] = "no-store"

    return {"csrf_token": csrf_token}

@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED
)
def register_user(
    user: UserCreate,
    session: Annotated[Session, Depends(get_session)]
):
    statement = select(UserDB).where(UserDB.email == user.email)
    existing_user = session.scalar(statement)
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"User of email {user.email} already exists in database."
        )

    user_db = UserDB(
        email = user.email,
        hashed_password = hash_password(user.password),
        status = UserStatus.PENDING,
        is_admin = False
    )
    session.add(user_db)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"User of email {user.email} already exists in database."
        )
    session.refresh(user_db)

    return user_db

@router.get(
        "/admin/users/pending", 
        dependencies = [Depends(require_admin)], 
        response_model=list[UserResponse]
        )
def list_inactive_users(session: Annotated[Session, Depends(get_session)]):
    # we use == here rather than .is_(), because we're comparing enum values 
    # rather than checking a boolean condition.
    statement = select(UserDB).where(UserDB.status == UserStatus.PENDING)
    users = session.execute(statement).scalars().all()
    return users

@router.patch("/admin/users/{user_id}/approve",
              dependencies=[
                Depends(require_admin),
                Depends(verify_csrf_token)
            ])
def approve_user(user_id: int,
                 session: Annotated[Session, Depends(get_session)],
                 response: Response):
    transition_user_status(
        user_id=user_id, 
        session=session, 
        expected_status=UserStatus.PENDING, 
        new_status=UserStatus.ACTIVE
    )
    session.commit()

    response.headers["HX-Trigger"] = "userStatusChanged"

    return {"message": f"User of id {user_id} is active."}

@router.patch("/admin/users/{user_id}/reject",
              dependencies=[
                Depends(require_admin),
                Depends(verify_csrf_token)
            ])
def reject_user(user_id: int,
                session: Annotated[Session, Depends(get_session)],
                response: Response):
    transition_user_status(
        user_id=user_id, 
        session=session, 
        expected_status=UserStatus.PENDING, 
        new_status=UserStatus.REJECTED
    )
    session.commit()

    response.headers["HX-Trigger"] = "userStatusChanged"

    return {"message": f"User of id {user_id} is rejected."}

@router.patch("/admin/users/{user_id}/reconsider",
              dependencies=[
                Depends(require_admin),
                Depends(verify_csrf_token)
            ])
def reconsider_user(user_id: int,
                    session: Annotated[Session, Depends(get_session)],
                    response: Response):
    transition_user_status(
        user_id=user_id,
        session=session,
        expected_status=UserStatus.REJECTED,
        new_status=UserStatus.PENDING
    )
    session.commit()
    
    response.headers["HX-Trigger"] = "userStatusChanged"
    
    return {"message": f"User of id {user_id} has been returned to pending status."}

@router.patch("/admin/users/{user_id}/suspend",
              dependencies=[
                  Depends(require_admin),
                  Depends(verify_csrf_token)
              ])
def suspend_user(user_id: int,
                 session: Annotated[Session, Depends(get_session)],
                 response: Response):
    transition_user_status(
        user_id=user_id,
        session=session,
        expected_status=UserStatus.ACTIVE,
        new_status=UserStatus.SUSPENDED
    )
    revoke_user_sessions(user_id=user_id, session=session)
    session.commit()

    response.headers["HX-Trigger"] = "userStatusChanged"
        
    return {"message": f"User of id {user_id} is suspended."}

@router.post("/login")
def login_user(
    credentials: UserLogin,
    response: Response,
    session: Annotated[Session, Depends(get_session)]
):
    statement = select(UserDB).where(UserDB.email == credentials.email)
    user = session.scalar(statement)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password."
        )
    
    # Preserve the password hash that we are about to verify.
    # Refreshing the ORM object later may overwrite user.hashed_password.
    original_hashed_password = user.hashed_password

    # Verify the password before acquiring the row lock because
    # password verification is computationally expensive.
    # This minimizes the time we hold the database lock.
    if not verify_password(credentials.password, original_hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password."
        )

    # Acquire a pessimistic row lock and refresh the ORM object.
    # Another transaction may have modified the user's account
    # while we were verifying the password.
    locked_user = find_user_for_update(user_id=user.id, session=session)
    # At this point:
        # - PostgreSQL has acquired a row lock.
        # - SQLAlchemy has refreshed the user's attributes.
        # - A concurrent suspension request must wait until our transaction ends 
        # if it hasn't already acquired the lock.
    # Remember that user and locked_user will refer to the same ORM object in this SQLAlchemy session.
    
    # Revalidate the credentials after acquiring the lock.
    # Compare against the original values, not the original ORM
    # object, because user and locked_user reference the same object.
    if (
        original_hashed_password != locked_user.hashed_password
        or credentials.email != locked_user.email
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password."
        )
    if locked_user.status != UserStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid email or password."
        )
    session_token = generate_session_token()
    token_hash = hash_session_token(session_token)
    csrf_token = generate_csrf_token(session_token)
    csrf_token_hash = hash_session_token(csrf_token)
    expires_at = datetime.now(UTC) + timedelta(hours=24)
    session_db = SessionDB(
        user_id = locked_user.id,
        token_hash = token_hash,
        expires_at = expires_at,
        csrf_token_hash = csrf_token_hash
    )
    session.add(session_db)

    # Persist the new session and release the user row lock.
    # Do not release the lock before session creation is committed,
    # otherwise suspension could revoke sessions before this new
    # session is persisted.
    session.commit()

    response.set_cookie(
        key="session_token", # Cookie name
        value=session_token, # Raw random session token
        httponly=True, # Prevent JavaScript from reading it
        # HttpOnly does not prevent CSRF attacks, so we'll need separate CSRF protection 
        # before exposing authenticated patient-modifying routes.
        secure=False, # to send only over HTTPS - must be True in production
        samesite="lax", # Reduce some cross-site request risks
        max_age=86400, # Expire after 24 hours
        path="/" # Make cookie available to application routes
    )
    return {"message": "Credentials valid"}

@router.get("/me", response_model=UserResponse)
def get_me(
    current_user: Annotated[UserDB, Depends(get_current_user)]
):
    return current_user

@router.post("/logout",
            dependencies=[Depends(verify_csrf_token)])
def logout_user(
    response: Response,
    session: Annotated[Session, Depends(get_session)],
    session_token: Annotated[str | None, Cookie()] = None,
):
    if session_token:
        token_hash = hash_session_token(session_token)
        statement = select(SessionDB).where(SessionDB.token_hash == token_hash)
        record = session.scalar(statement)

        if record is not None:
            # deleting the database record is what invalidates the session on the server
            # and server-side invalidation is the essential security measure
            session.delete(record)
            session.commit()

    # deleting the cookie tells the browser to stop sending the token
    response.delete_cookie(key="session_token", path="/")
    response.headers["HX-Redirect"] = "/ui/login"
        
    return {"message": "Logged out successfully"}
