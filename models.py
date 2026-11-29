from datetime import date, datetime

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base
from enums import UserStatus


class PatientDB(Base):
    __tablename__ = "patients"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    first_name: Mapped[str] = mapped_column()
    last_name: Mapped[str] = mapped_column()
    birthdate: Mapped[date] = mapped_column()
    email: Mapped[str | None] = mapped_column(nullable=True)
    assessments: Mapped[list["AssessmentDB"]] = relationship(
        back_populates="patient",
        cascade="all, delete-orphan",
        passive_deletes=True
        )
    user: Mapped["UserDB | None"] = relationship(back_populates="patients")

# And there are actually two consequences of removing ForeignKey("patients.id"):
    # 1. SQLAlchemy won't automatically know how to join the tables. When configuring relationship(), it normally uses foreign key information to determine which columns connect the two models. Without it, you would generally get a NoForeignKeysError, unless you explicitly configure the join.
    # 2. PostgreSQL won't enforce referential integrity. Without a database foreign key constraint, it could accept an assessment with a patient_id that doesn't exist.
# So we need both:
    # - ForeignKey() for database integrity.
    # - relationship() for convenient navigation between Python objects.
# PostgreSQL doesn't provide an ALTER CONSTRAINT operation for changing an existing foreign key's ON DELETE behavior directly.
# Therefore, Alembic needs to drop the previous foreign key constraint and creates a new one in case of change.

class AssessmentDB(Base):
    __tablename__ = "assessments"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Notice that "patients.id" refers to the database table name
    # The two concepts have different responsibilities:
        # - ForeignKey() establishes a database-level relationship and enforces referential integrity.
        # - relationship() provides convenient navigation between related Python ORM objects.
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), nullable=False)
    assessment_date: Mapped[date] = mapped_column()
    score: Mapped[int] = mapped_column()
    patient: Mapped["PatientDB"] = relationship(back_populates="assessments")

class UserDB(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(unique=True)
    hashed_password: Mapped[str] = mapped_column()
    status: Mapped[UserStatus] = mapped_column(
        sa.Enum(
            UserStatus,
            name="user_status",
            values_callable=lambda enum_class: [
                member.value for member in enum_class],
            validate_strings=True
        ),
        # default=UserStatus.PENDING - SQLAlchemy supplies pending when no value is provided
        # Without a default or a separate backfill step, 
        # adding a NOT NULL column to a populated table would fail.
        default=UserStatus.PENDING,
        # server_default=UserStatus.PENDING.value 
        # PostgreSQL supplies the value when an INSERT omits the column
        server_default=UserStatus.PENDING.value,
        # nullable=False - PostgreSQL rejects NULL values
        nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        # default=False	SQLAlchemy supplies False when no value is provided
        # Without a default or a separate backfill step, adding a NOT NULL column to a populated table would fail.
        default=False,
        # server_default=sa.false()	PostgreSQL supplies False when an INSERT omits the column
        server_default=sa.false(),
        # nullable=False	PostgreSQL rejects NULL values
        nullable=False
    )
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false(), nullable=False)
    patients: Mapped[list["PatientDB"]] = relationship(back_populates="user")
    sessions: Mapped[list["SessionDB"]] = relationship(back_populates="user", passive_deletes=True)

class SessionDB(Base):
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    csrf_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user: Mapped["UserDB"] = relationship(back_populates="sessions")