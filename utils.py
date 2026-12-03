from fastapi import HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from models import AssessmentDB, PatientDB, SessionDB, UserDB, UserStatus

ALLOWED_STATUS_TRANSITIONS: dict[UserStatus, set[UserStatus]] = {
    UserStatus.PENDING: {UserStatus.ACTIVE, UserStatus.REJECTED},
    UserStatus.ACTIVE: {UserStatus.SUSPENDED},
    UserStatus.REJECTED: {UserStatus.PENDING},
    UserStatus.SUSPENDED: {UserStatus.ACTIVE},
}

def find_user_for_update(user_id: int, session: Session) -> UserDB:
    """Retrieve a user and lock the row for modification."""
    statement = (
        select(UserDB)
        .filter_by(id=user_id)

        # with_for_update() locks the selected row against conflicting modifications until the transaction ends
        # it resolves the potential concurrency issue
        # This is an example of pessimistic locking. 
        # We acquire a lock before modifying the data because we anticipate a potential conflict.
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    user = session.scalar(statement)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"User of id {user_id} not found."
        )
    return user

def transition_user_status(
        user_id: int, 
        session: Session,
        expected_status: UserStatus,
        new_status: UserStatus,
    ) -> UserDB:
    """Validate and change a user's account status without committing."""
    user = find_user_for_update(user_id, session)
    if user.status != expected_status:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot change user status from {user.status.value} "
                f"to {new_status.value}. "
                f"Expected status: {expected_status.value}."
            )
        )
    allowed_statuses = ALLOWED_STATUS_TRANSITIONS[user.status]
    if new_status not in allowed_statuses:
        allowed_statuses_str = ", ".join(sorted(member.value for member in allowed_statuses))
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot change user status from {user.status.value} "
                f"to {new_status.value}. "
                f"Allowed statuses: {allowed_statuses_str}."
            )
        )
    if new_status == UserStatus.SUSPENDED and user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"User of id {user_id} is admin. Administrator accounts cannot be suspended."
        )
    user.status = new_status
    return user

def get_users(session: Session, account_status: UserStatus | None = None) -> list[UserDB]:
    """Retrieve users with optional account status filtering."""
    statement = select(UserDB)
    if account_status is not None:
        # we use == here rather than .is_(), because we're comparing enum values 
        # rather than checking a boolean condition.
        # .is_() is primarily used for SQL identity comparisons, such as IS NULL or IS TRUE
        statement = statement.where(UserDB.status == account_status)
    statement = statement.order_by(UserDB.id)
    users = session.scalars(statement).all()
    return list(users)

def revoke_user_sessions(user_id: int, session: Session) -> None:
    """Revoke all existing sessions belonging to a user."""
    statement = delete(SessionDB).where(SessionDB.user_id == user_id)
    session.execute(statement)

def find_patient(
        session: Session,
        patient_id: int,
        current_user: UserDB,
) -> PatientDB:
    statement = select(PatientDB).where(
        PatientDB.user_id == current_user.id,
        PatientDB.id == patient_id)
    patient = session.execute(statement).scalar_one_or_none()
    if patient is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Patient of id: {patient_id} not found."
        )
    return patient

def find_assessment(
        session: Session,
        current_user: UserDB,
        patient_id: int,
        assessment_id: int,
) -> AssessmentDB:
    patient = find_patient(session, patient_id, current_user)
    statement = select(AssessmentDB).where(
        AssessmentDB.patient_id == patient.id,
        AssessmentDB.id == assessment_id
    )
    assessment = session.execute(statement).scalar_one_or_none()
    if assessment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Assessment of id: {assessment_id} for patient of id {patient_id} not found."
        )
    return assessment
