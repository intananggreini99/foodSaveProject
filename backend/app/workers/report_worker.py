"""Pekerja laporan: kirim email laporan dari outbox PostgreSQL (row lock, retry, riwayat).

Setiap email dikirim lewat SMTP AUTH memakai akun email user yang meminta laporan.
Jalankan: python -m app.workers.report_worker [--once]
"""

import argparse
from datetime import timedelta
import logging
import smtplib
import time
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from app.core.security import now
from app.core import database
from app.services.mail import SmtpProblem, build_message, describe_error, mail_enabled, send_message
from app.models import EmailAttempt, EmailDelivery, ReportExport, UserSmtpAccount

logger = logging.getLogger(__name__)


def process_one(db):
    delivery = db.scalar(
        select(EmailDelivery)
        .where(
            EmailDelivery.status == "pending",
            EmailDelivery.next_attempt_at <= now(),
            EmailDelivery.attempts < EmailDelivery.max_attempts,
        )
        .order_by(EmailDelivery.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if delivery is None:
        return False
    report = db.get(ReportExport, delivery.report_export_id)
    account = db.scalar(
        select(UserSmtpAccount).where(
            UserSmtpAccount.restaurant_id == delivery.restaurant_id,
            UserSmtpAccount.user_id == delivery.created_by,
        )
    )
    delivery.attempts += 1
    try:
        if report.restaurant_id != delivery.restaurant_id:
            raise SmtpProblem("Restoran pada antrean tidak sesuai.")
        if account is None:
            raise SmtpProblem("Email pengirim belum diatur. Atur SMTP di panel akun lalu kirim ulang.")
        message = build_message(db, report, delivery)
        send_message(message, account)
        delivery.status = "sent"
        delivery.sent_at = now()
        delivery.last_error = None
        report.email_status = "sent"
        account.last_error = None
        db.add(
            EmailAttempt(
                restaurant_id=delivery.restaurant_id,
                email_delivery_id=delivery.id,
                attempt_number=delivery.attempts,
                success=True,
            )
        )
    except SQLAlchemyError:
        raise
    except Exception as exc:  # noqa: BLE001 - semua kegagalan kirim dicatat di riwayat
        error, permanent = describe_error(exc, account)
        error = error[:500]
        logger.warning("Email %s gagal (%s)", delivery.id, type(exc).__name__)
        delivery.last_error = error
        exhausted = permanent or delivery.attempts >= delivery.max_attempts
        delivery.status = "failed" if exhausted else "pending"
        if account is not None and isinstance(exc, smtplib.SMTPAuthenticationError):
            # Sandi salah/dicabut: minta user memperbarui sebelum mengirim lagi.
            account.verified_at = None
            account.last_error = error
        delivery.next_attempt_at = now() + timedelta(
            seconds=60 * 2 ** min(delivery.attempts - 1, 5)
        )
        report.email_status = delivery.status
        db.add(
            EmailAttempt(
                restaurant_id=delivery.restaurant_id,
                email_delivery_id=delivery.id,
                attempt_number=delivery.attempts,
                success=False,
                error_message=error,
            )
        )
    db.commit()
    return True


def main(once=False):
    logging.basicConfig(level=logging.INFO)
    if not mail_enabled():
        raise SystemExit("MAIL_BACKEND harus smtp untuk menjalankan pekerja email.")
    while True:
        try:
            with database.SessionLocal() as db:
                processed = process_one(db)
        except Exception:
            logger.exception("Worker email gagal; transaksi di-rollback.")
            processed = False
        if once:
            return
        if not processed:
            time.sleep(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    main(parser.parse_args().once)
