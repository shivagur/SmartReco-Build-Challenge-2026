import logging
import os
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from .database import SessionLocal
from .models import BehaviorEvent, Recommendation, RecommendationDigest, RecommendationItem, User
from .recommendations import (
    MEANINGFUL_EVENTS,
    MIN_EVENTS_FOR_RECOMMENDATION,
    generate_recommendation,
    latest_recommendation,
    recommendation_refresh_due,
)

logger = logging.getLogger(__name__)
DIGEST_LOOKBACK_HOURS = int(os.getenv("DIGEST_LOOKBACK_HOURS", "24"))


def smtp_configured() -> bool:
    return bool(os.getenv("SMTP_HOST", "").strip() and os.getenv("SMTP_FROM", "").strip())


def digest_enabled() -> bool:
    return os.getenv("DIGEST_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}


def digest_hour() -> int:
    return int(os.getenv("DIGEST_HOUR", "15"))


def _active_users_for_digest() -> list[int]:
    since = datetime.utcnow() - timedelta(hours=DIGEST_LOOKBACK_HOURS)
    db = SessionLocal()
    try:
        rows = db.execute(
            select(BehaviorEvent.user_id, func.count(BehaviorEvent.id))
            .where(
                BehaviorEvent.created_at >= since,
                BehaviorEvent.event_type.in_(MEANINGFUL_EVENTS),
            )
            .group_by(BehaviorEvent.user_id)
            .having(func.count(BehaviorEvent.id) >= MIN_EVENTS_FOR_RECOMMENDATION)
        ).all()
        return [user_id for user_id, _count in rows]
    finally:
        db.close()


def _load_recommendation(recommendation_id: int) -> Recommendation | None:
    db = SessionLocal()
    try:
        return db.scalar(
            select(Recommendation)
            .where(Recommendation.id == recommendation_id)
            .options(selectinload(Recommendation.items).selectinload(RecommendationItem.product))
        )
    finally:
        db.close()


def _recommendation_for_digest(user_id: int) -> Recommendation | None:
    db = SessionLocal()
    try:
        should_refresh = recommendation_refresh_due(db, user_id)
    finally:
        db.close()
    if should_refresh:
        generated = generate_recommendation(user_id)
        return _load_recommendation(generated.id)

    db = SessionLocal()
    try:
        recommendation = latest_recommendation(db, user_id)
        if recommendation is None:
            return None
        recommendation_id = recommendation.id
    finally:
        db.close()
    return _load_recommendation(recommendation_id)


def _build_digest(user: User, recommendation) -> tuple[str, str]:
    subject = "Your SmartReco learning picks"
    lines = [
        f"Hi {user.email},",
        "",
        recommendation.narrative,
        "",
        "Recommended next steps:",
    ]
    for item in recommendation.items:
        lines.append(f"- {item.product.title}: {item.reason}")
    lines.extend(["", "Open SmartReco to continue from these recommendations."])
    return subject, "\n".join(lines)


def _send_email(to_email: str, subject: str, body: str) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    from_email = os.getenv("SMTP_FROM", "").strip()
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "").strip()
    use_tls = os.getenv("SMTP_TLS", "true").strip().lower() in {"1", "true", "yes", "on"}

    if not host or not from_email:
        raise RuntimeError("SMTP_HOST and SMTP_FROM are required for email delivery.")

    message = EmailMessage()
    message["From"] = from_email
    message["To"] = to_email
    message["Subject"] = subject
    message.set_content(body)

    with smtplib.SMTP(host, port, timeout=20) as smtp:
        if use_tls:
            smtp.starttls()
        if username:
            smtp.login(username, password)
        smtp.send_message(message)


def deliver_digest_for_user(user_id: int) -> RecommendationDigest | None:
    try:
        recommendation = _recommendation_for_digest(user_id)
    except Exception as exc:
        logger.exception("Digest recommendation generation failed for user %s", user_id)
        db = SessionLocal()
        try:
            digest = RecommendationDigest(
                user_id=user_id,
                channel="email",
                status="failed",
                subject="Your SmartReco learning picks",
                error=str(exc)[:2000],
            )
            db.add(digest)
            db.commit()
            db.refresh(digest)
            return digest
        finally:
            db.close()
    if recommendation is None:
        return None

    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user is None:
            return None
        subject, body = _build_digest(user, recommendation)
        digest = RecommendationDigest(
            user_id=user.id,
            recommendation_id=recommendation.id,
            channel="email",
            subject=subject,
            body=body,
        )
        db.add(digest)
        db.commit()
        db.refresh(digest)

        if not smtp_configured():
            digest.status = "skipped"
            digest.error = "SMTP is not configured; digest was generated and stored only."
        else:
            try:
                _send_email(user.email, subject, body)
                digest.status = "sent"
                digest.delivered_at = datetime.utcnow()
            except Exception as exc:
                logger.exception("Digest delivery failed for user %s", user_id)
                digest.status = "failed"
                digest.error = str(exc)[:2000]
        db.commit()
        db.refresh(digest)
        return digest
    finally:
        db.close()


def deliver_scheduled_digests() -> int:
    if not digest_enabled():
        return 0
    delivered = 0
    for user_id in _active_users_for_digest():
        try:
            if deliver_digest_for_user(user_id) is not None:
                delivered += 1
        except Exception:
            logger.exception("Scheduled digest failed for user %s", user_id)
    return delivered
