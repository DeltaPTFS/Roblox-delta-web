import enum
from datetime import datetime, timezone
from sqlalchemy import BigInteger, LargeBinary, Boolean, DateTime, Enum, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship
from .database import Base


def now(): return datetime.now(timezone.utc)


class Status(str, enum.Enum): ACTIVE="ACTIVE"; SUSPENDED="SUSPENDED"; DISABLED="DISABLED"
class Tier(str, enum.Enum): MEMBER="SKYMILES MEMBER"; SILVER="SILVER MEDALLION"; GOLD="GOLD MEDALLION"; PLATINUM="PLATINUM MEDALLION"; DIAMOND="DIAMOND MEDALLION"
class FlightStatus(str, enum.Enum): SCHEDULED="SCHEDULED"; DELAYED="DELAYED"; CANCELLED="CANCELLED"; COMPLETED="COMPLETED"


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    roblox_user_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    roblox_username: Mapped[str] = mapped_column(String(64))
    roblox_display_name: Mapped[str] = mapped_column(String(64))
    roblox_avatar_url: Mapped[str | None] = mapped_column(Text)
    roblox_group_role: Mapped[str | None] = mapped_column(String(100))
    roblox_group_rank: Mapped[int] = mapped_column(Integer, default=0)
    discord_user_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    discord_username: Mapped[str] = mapped_column(String(64))
    discord_display_name: Mapped[str] = mapped_column(String(64))
    discord_avatar_url: Mapped[str | None] = mapped_column(Text)
    discord_role_ids: Mapped[list] = mapped_column(JSON, default=list)
    theme_preference: Mapped[str] = mapped_column(String(10), default="system")
    tutorial_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    skymiles_number: Mapped[str] = mapped_column(String(16), unique=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    miles_balance: Mapped[int] = mapped_column(BigInteger, default=0)
    lifetime_miles: Mapped[int] = mapped_column(BigInteger, default=0)
    medallion_qualifying_points: Mapped[int] = mapped_column(BigInteger, default=0)
    segments_flown: Mapped[int] = mapped_column(Integer, default=0)
    tier: Mapped[Tier] = mapped_column(Enum(Tier), default=Tier.MEMBER)
    medallion_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    account_status: Mapped[Status] = mapped_column(Enum(Status), default=Status.ACTIVE)
    restriction_reason: Mapped[str | None] = mapped_column(Text)
    restricted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    permanent_ban: Mapped[bool] = mapped_column(Boolean, default=False)
    roblox_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    discord_verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class TierConfig(Base):
    __tablename__ = "tier_config"
    id: Mapped[int] = mapped_column(primary_key=True)
    tier: Mapped[Tier] = mapped_column(Enum(Tier), unique=True)
    miles_threshold: Mapped[int] = mapped_column(BigInteger)
    mqp_threshold: Mapped[int] = mapped_column(BigInteger, default=0)
    segments_threshold: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str] = mapped_column(Text, default="")
    benefits: Mapped[list] = mapped_column(JSON, default=list)
    enrollment_cost: Mapped[int] = mapped_column(BigInteger, default=0)


class Transaction(Base):
    __tablename__ = "transactions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(50))
    description: Mapped[str] = mapped_column(String(255))
    reference: Mapped[str | None] = mapped_column(String(100))
    miles_change: Mapped[int] = mapped_column(BigInteger)
    balance_before: Mapped[int] = mapped_column(BigInteger)
    balance_after: Mapped[int] = mapped_column(BigInteger)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Reward(Base):
    __tablename__ = "rewards"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text)
    image_url: Mapped[str | None] = mapped_column(Text)
    miles_cost: Mapped[int] = mapped_column(BigInteger)
    quantity: Mapped[int | None] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Redemption(Base):
    __tablename__ = "redemptions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    reward_id: Mapped[int] = mapped_column(ForeignKey("rewards.id"))
    miles_cost: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(30), default="FULFILMENT_PENDING")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    staff_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    target_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(60))
    old_value: Mapped[dict | None] = mapped_column(JSON)
    new_value: Mapped[dict | None] = mapped_column(JSON)
    reason: Mapped[str] = mapped_column(Text)
    security_metadata: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class WebSession(Base):
    __tablename__ = "web_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Flight(Base):
    __tablename__ = "flights"
    id: Mapped[int] = mapped_column(primary_key=True)
    discord_event_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    flight_number: Mapped[str] = mapped_column(String(20), default="DAL 0000")
    hosted_by_discord_id: Mapped[str | None] = mapped_column(String(32))
    departure_airport: Mapped[str] = mapped_column(String(8), default="TBA")
    destination_airport: Mapped[str] = mapped_column(String(8), default="TBA")
    aircraft: Mapped[str | None] = mapped_column(String(100))
    gate: Mapped[str | None] = mapped_column(String(30))
    roblox_game_url: Mapped[str | None] = mapped_column(Text)
    miles_reward: Mapped[int] = mapped_column(BigInteger, default=0)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    location: Mapped[str] = mapped_column(String(160), default="To be announced")
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    image_url: Mapped[str | None] = mapped_column(Text)
    status: Mapped[FlightStatus] = mapped_column(Enum(FlightStatus), default=FlightStatus.SCHEDULED)
    status_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Booking(Base):
    __tablename__ = "bookings"
    id: Mapped[int] = mapped_column(primary_key=True)
    flight_id: Mapped[int] = mapped_column(ForeignKey("flights.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    amenities: Mapped[list] = mapped_column(JSON, default=list)
    confirmation_number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    seat: Mapped[str | None] = mapped_column(String(20))
    cabin: Mapped[str | None] = mapped_column(String(40))
    carry_on: Mapped[str | None] = mapped_column(String(80))
    checked_bags: Mapped[str | None] = mapped_column(String(80))
    miles_used: Mapped[int] = mapped_column(BigInteger, default=0)
    miles_refunded: Mapped[int] = mapped_column(BigInteger, default=0)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attendance_status: Mapped[str] = mapped_column(String(30), default="PENDING")
    status: Mapped[str] = mapped_column(String(30), default="CONFIRMED")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    __table_args__ = (
        UniqueConstraint("flight_id", "user_id", name="uq_booking_flight_user"),
    )


class Feedback(Base):
    __tablename__ = "feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    website_rating: Mapped[int] = mapped_column(Integer)
    community_rating: Mapped[int] = mapped_column(Integer)
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class AnonymousFeedback(Base):
    __tablename__ = "anonymous_feedback"
    id: Mapped[int] = mapped_column(primary_key=True)
    website_rating: Mapped[int] = mapped_column(Integer)
    community_rating: Mapped[int] = mapped_column(Integer)
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class ModerationAction(Base):
    __tablename__ = "moderation_actions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    moderator_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    flight_id: Mapped[int | None] = mapped_column(ForeignKey("flights.id"), index=True)
    action: Mapped[str] = mapped_column(String(40), index=True)
    reason: Mapped[str] = mapped_column(Text)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class NotificationLog(Base):
    __tablename__ = "notification_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    flight_id: Mapped[int | None] = mapped_column(ForeignKey("flights.id"), index=True)
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"), index=True)
    notification_type: Mapped[str] = mapped_column(String(50), index=True)
    event_key: Mapped[str] = mapped_column(String(160), unique=True)
    delivery_status: Mapped[str] = mapped_column(String(30))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class SheetSyncEvent(Base):
    """Durable, retryable events mirrored through the Delta Main Bot.

    The event key and deterministic id make delivery idempotent across process
    restarts.  Payloads are immutable snapshots, so Google Sheets can never
    become an input to an authoritative website balance calculation.
    """
    __tablename__ = "sheet_sync_events"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_key: Mapped[str] = mapped_column(String(180), unique=True, index=True)
    event_type: Mapped[str] = mapped_column(String(40), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class CommunityForm(Base):
    """Form definitions are not coupled to SkyMiles enrollment."""
    __tablename__ = "community_forms"
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(90), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(180))
    description: Mapped[str] = mapped_column(Text, default="")
    questions: Mapped[list] = mapped_column(JSON, default=list)
    allowed_roles: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="DRAFT")
    is_flight_form: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by_discord_id: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class CommunityFormResponse(Base):
    __tablename__ = "community_form_responses"
    id: Mapped[int] = mapped_column(primary_key=True)
    submission_key: Mapped[str] = mapped_column(String(64), unique=True)
    form_id: Mapped[int] = mapped_column(ForeignKey("community_forms.id"), index=True)
    flight_id: Mapped[int | None] = mapped_column(ForeignKey("flights.id"), nullable=True, index=True)
    discord_user_id: Mapped[str] = mapped_column(String(32), index=True)
    discord_display_name: Mapped[str] = mapped_column(String(100))
    answers: Mapped[dict] = mapped_column(JSON, default=dict)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class CrewDeliveryEvent(Base):
    """Durable outbound notifications from the website to the Crew Discord bot."""
    __tablename__ = "crew_delivery_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_key: Mapped[str] = mapped_column(String(180), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(30), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(15), default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class SiteGalleryImage(Base):
    """Permanent uploaded homepage roleplay photographs."""
    __tablename__ = "site_gallery_images"
    slug: Mapped[str] = mapped_column(String(50), primary_key=True)
    mime_type: Mapped[str] = mapped_column(String(24))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class SiteAnnouncement(Base):
    """One durable, owner-controlled banner for non-Forms website pages."""
    __tablename__ = "site_announcements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    message: Mapped[str] = mapped_column(String(220), default="", nullable=False)
    tone: Mapped[str] = mapped_column(String(20), default="UPDATE", nullable=False)
    link_label: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    link_path: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class CommunityNewsArticle(Base):
    """Durable long-form news written by ownership; distinct from 220-char banner."""
    __tablename__ = "community_news_articles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(180), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    published: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now, nullable=False)
