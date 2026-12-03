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

# we need to distinguish three separate things:
# 1. PostgreSQL database that stores the actual persistent data like users table 
# - for example id=5, email=user@example.com, status=active
# 2. SQLAlchemy Session that manages database transactions and maintains an identity map
# - for example identity map: UserDB, primary_key=5 -> Python object
# 3. Python ORM object like user.id = 5, user.email = "user@example.com", user.status = UserStatus.ACTIVE
# 4. The important distinction is:
    # with_for_update() mechanism exercises at PostgreSQL level 
        # and its purpose is to controls concurrent access to the database row
        # and protects us against conflicting concurrent operations
    # populate_existing=True mechanism exercises at SQLAlchemy ORM level
        # and its purpose is to refreshes the attributes of an existing Python ORM object
        # and protects us against making decisions based on stale ORM attributes
# 5. with_for_update() in find_user_for_update 
# when you write: statement = select(UserDB).filter_by(id=user_id).with_for_update()
# SQLAlchemy constructs a statement equivalent to: SELECT * FROM users WHERE id = 5 FOR UPDATE;
# The lock is acquired when in find_user_for_update you execute this statement: user = session.scalar(statement).
# PostgreSQL locks the selected user row until the current transaction ends. This means that another transaction 
# attempting to update, delete or acquire a conflicting lock on the same row must normally wait.
# It is called pessimistic locking, because we anticipate a potential conflict 
# and acquire a lock before performing our critical operations.
# The problem is that there is a period of time between validating the user's status 
# in transition_user_status and committing the newly created session. 
# In case of suspend user endpoint after transition_user_status and before committing the session we use 
# revoke_user_sessions and delete all sessions that belong to user that we identified in find_user_for_update.
# Let's say - during this time the user creates a new session, what would be possible without the lock.
# If that happens we end with the session that the login endpoint, in which we also use find_user_for_update, 
# creates afterwards. This is a classic race condition. More specifically, 
# it is an example of a Time-of-Check to Time-of-Use (TOCTOU) problem.
# We check a condition, but that condition changes before we perform the operation that depends on it.
# Locking solves this problem because now we acquire a lock on the same user row 
# before validating the current account status and performing their critical database operations.
# we want to hold the lock for as little time as reasonably possible without compromising consistency.
# Notice something particularly important here: 
# we are locking a row in the users table to coordinate operations that also affect the sessions table.
# We deliberately use the user row as a common synchronization point. It is not the row lock itself 
# that universally prevents new sessions from being created. 
# It is the fact that both endpoints follow the same locking protocol.
# 6. with populate_existing=True
# imagine that we have implemented pessimistic locking correctly, but we haven't added populate_existing=True
# We still have another potential problem, because SQLAlchemy maintains an identity map within each ORM session,
# its purpose is to ensure that a particular database row is represented by the same Python object 
# within that session. However, there is an important consequence of this behavior. When SQLAlchemy 
# executes another SELECT query for an already loaded object, it does not necessarily overwrite the attributes 
# that are already loaded in that object. 
# Executing a new SQL query and refreshing an existing ORM object are not necessarily the same thing.
# How does this affect our login endpoint when we don't have with populate_existing=True ?
# In login endpoint we have:
# statement = select(UserDB).where(UserDB.email == credentials.email); user = session.scalar(statement)
# Suppose that at this moment: user.status == UserStatus.ACTIVE
# then you perform password verification: verify_password(credentials.password, original_hashed_password).
# While this is happening, an administrator suspends the user in a separate database transaction 
# and commits the change. We now have two different representations of the user's status:
    # PostgreSQL - Current database row: id = 5, status=suspended
    # SQLAlchemy - Previously loaded object: id = 5, status=active
# The database has changed, but the Python object has not automatically changed with it.
# What happens when we acquire the lock?
# we execute: locked_user = find_user_for_update(user_id=user.id, session=session)
# As we know, inside find_user_for_update, PostgreSQL executes SELECT * FROM users WHERE id = 5 FOR UPDATE;
# Under PostgreSQL's default READ COMMITTED isolation level, 
# the query can obtain the updated row containing the SUSPENDED status.
# However, without populate_existing=True, 
# SQLAlchemy may reuse the existing ORM object without refreshing its already loaded attributes.
# This is why we use: .execution_options(populate_existing=True)
# It instructs SQLAlchemy to refresh the existing ORM object's attributes using the query result, 
# even if the object is already present in the identity map.
# Acquiring a database lock does not automatically guarantee 
# that your Python object contains refreshed information. We need populate_existing=True for that.
# 7. Summary
# Mechanism                                     with_for_update()         populate_existing=True
# Acquires a database row lock                  Yes                         No
# Refreshes loaded ORM attributes               No by itself                Yes
# Coordinates concurrent transactions           Yes                         No
# Addresses stale identity map attributes       No                          Yes
# Holds protection until commit or rollback     Yes                         No
def find_user_for_update(user_id: int, session: Session) -> UserDB:
    """Retrieve a user and lock the row for modification."""
    statement = (
        select(UserDB)
        .filter_by(id=user_id)

        # Pessimistic locking:
        # Acquire a PostgreSQL row lock that prevents conflicting
        # modifications until the transaction is committed or rolled back.
        #
        # Both login and suspension endpoints acquire this lock before validating
        # the user's current status and modifying database records.
        # This prevents login from creating a new session after
        # suspension has already revoked the user's existing sessions.
        .with_for_update()

        # SQLAlchemy maintains an identity map within each ORM session.
        # If a user has already been loaded, another SELECT may reuse
        # the existing Python object without refreshing its attributes.
        # when you execute 2 or more queries on the object like SessionDB
        #
        # populate_existing=True forces SQLAlchemy to refresh the
        # existing ORM object using the query result.
        # this allows us to obtain the current committed information while acquiring the lock
        # and prevents us from a potential security issue
        #
        # This is particularly important during login: an administrator
        # may have suspended the user after our initial SELECT.
        # We must validate the refreshed account status after acquiring
        # the row lock, rather than relying on previously loaded data.
        .execution_options(populate_existing=True)
    )
    user = session.scalar(statement)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"User of id {user_id} not found."
        )
    return user

def revoke_user_sessions(user_id: int, session: Session) -> None:
    """Revoke all existing sessions belonging to a user."""
    statement = delete(SessionDB).where(SessionDB.user_id == user_id)
    session.execute(statement)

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
