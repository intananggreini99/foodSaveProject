"""Email laporan lewat SMTP AUTH (RFC 4954) memakai akun email user yang login.

- Pengirim (From) selalu email login user; server, port, dan sandi aplikasi milik user
  itu sendiri (tabel user_smtp_accounts, sandi terenkripsi).
- Koneksi: STARTTLS (587), SSL/TLS langsung (465), atau tanpa enkripsi khusus Mailpit
  lokal. Sertifikat TLS server selalu diverifikasi.
- Pengiriman dilakukan pekerja laporan dari antrean PostgreSQL (retry + riwayat).
"""

from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from html import escape
import smtplib
import socket
import ssl

from fastapi import HTTPException
from sqlalchemy import select

from app.core.config import get_settings
from app.core.security import now
from app.models import EmailDelivery, Restaurant, User, UserSmtpAccount
from app.schemas import SMTP_LOCAL_HOSTS, SMTP_PORTS
from app.services import credentials
from app.services.common import app_file as storage_file

# Koneksi tanpa enkripsi hanya boleh ke server uji di laptop ini; hanya port SMTP umum
# (mencegah API dipakai mengetuk layanan lain di jaringan Docker).
LOCAL_HOSTS = SMTP_LOCAL_HOSTS
ALLOWED_PORTS = SMTP_PORTS


class SmtpProblem(Exception):
    def __init__(self, message: str, permanent: bool = True):
        super().__init__(message)
        self.message = message
        self.permanent = permanent


def mail_enabled():
    return get_settings().mail_backend == "smtp"


def tls_context():
    """Konteks TLS dengan verifikasi sertifikat (dipisah agar tes bisa memakai CA uji)."""
    return ssl.create_default_context()


def sender_account(db, user):
    return db.scalar(
        select(UserSmtpAccount).where(
            UserSmtpAccount.restaurant_id == user.restaurant_id, UserSmtpAccount.user_id == user.id
        )
    )


def ensure_sender_ready(db, user):
    if not mail_enabled():
        raise HTTPException(503, "Pengiriman email dimatikan di backend (MAIL_BACKEND=disabled).")
    account = sender_account(db, user)
    if account is None:
        raise HTTPException(
            409, f"Atur email pengirim ({user.email}) di panel akun sebelum mengirim laporan."
        )
    if account.username.lower() != user.email.lower():
        raise HTTPException(
            409, f"Email login Anda kini {user.email}. Simpan ulang email pengirim di panel akun."
        )
    if account.verified_at is None:
        detail = f" Kesalahan terakhir: {account.last_error}" if account.last_error else ""
        raise HTTPException(
            409, f"Email pengirim belum terverifikasi. Uji koneksi SMTP di panel akun.{detail}"
        )
    return account


def queue_email(db, report, user):
    """Masukkan laporan ke antrean email; pengirimnya user yang sedang login."""
    if not report.email_recipient:
        raise HTTPException(422, "Penerima email belum diisi.")
    if report.generation_status != "ready":
        raise HTTPException(409, "File laporan belum siap.")
    ensure_sender_ready(db, user)
    existing = db.scalar(
        select(EmailDelivery).where(EmailDelivery.report_export_id == report.id).with_for_update()
    )
    if existing:
        if existing.status == "sent":
            return existing
        # Kirim ulang memakai akun user yang menekan tombol (user login saat ini).
        existing.created_by = user.id
        existing.sender_email = user.email
        existing.transport = "smtp"
        if existing.status == "failed":
            existing.status = "pending"
            existing.max_attempts = existing.attempts + 3
            existing.next_attempt_at = now()
            existing.last_error = None
            report.email_status = "pending"
        else:
            existing.next_attempt_at = now()
        return existing
    domain = user.email.rsplit("@", 1)[-1]
    delivery = EmailDelivery(
        restaurant_id=report.restaurant_id,
        report_export_id=report.id,
        created_by=user.id,
        sender_email=user.email,
        transport="smtp",
        message_id=make_msgid(idstring=f"foodsave-{str(report.id)[:8]}", domain=domain),
        status="pending",
    )
    report.email_status = "pending"
    db.add(delivery)
    db.flush()
    return delivery


# ---------- Koneksi SMTP AUTH --------------------------------------------------------


def open_connection(account, password):
    """Buka koneksi, aktifkan TLS sesuai pengaturan, lalu login (SMTP AUTH)."""
    if account.port not in ALLOWED_PORTS:
        raise SmtpProblem(f"Port {account.port} tidak diizinkan. Gunakan 587, 465, 25, 2525, atau 1025 (Mailpit).")
    if account.security == "none" and account.host.lower() not in LOCAL_HOSTS:
        raise SmtpProblem("Koneksi tanpa enkripsi hanya untuk Mailpit lokal. Pilih STARTTLS atau SSL/TLS.")
    timeout = get_settings().smtp_timeout_seconds
    if account.security == "ssl":
        server = smtplib.SMTP_SSL(account.host, account.port, timeout=timeout, context=tls_context())
    else:
        server = smtplib.SMTP(account.host, account.port, timeout=timeout)
    try:
        server.ehlo()
        if account.security == "starttls":
            if not server.has_extn("starttls"):
                raise SmtpProblem(f"{account.host}:{account.port} tidak mendukung STARTTLS. Coba SSL/TLS di port 465.")
            server.starttls(context=tls_context())
            server.ehlo()
        if not server.has_extn("auth"):
            raise SmtpProblem(f"{account.host}:{account.port} tidak menawarkan SMTP AUTH (login). Periksa server dan port.")
        server.login(account.username, password)
    except BaseException:
        server.close()
        raise
    return server


def verify_account(account, password):
    """Uji login SMTP AUTH tanpa mengirim email."""
    server = open_connection(account, password)
    try:
        server.quit()
    except smtplib.SMTPException:
        server.close()


def send_message(message, account):
    password = credentials.decrypt(account.password_encrypted)
    server = open_connection(account, password)
    try:
        refused = server.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
    finally:
        try:
            server.quit()
        except smtplib.SMTPException:
            server.close()


def _reply(exc):
    text = getattr(exc, "smtp_error", b"")
    text = text.decode(errors="replace") if isinstance(text, bytes) else str(text)
    return " ".join(text.split())[:180]


def describe_error(exc, account=None):
    """(pesan untuk user, permanen?) — permanen berarti tidak dicoba ulang otomatis."""
    where = f"{account.host}:{account.port}" if account else "server SMTP"
    if isinstance(exc, SmtpProblem):
        return exc.message, exc.permanent
    if isinstance(exc, credentials.SecretUnavailable):
        return str(exc), True
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        reply = _reply(exc)
        hint = " Gmail, Yahoo, dan iCloud memerlukan sandi aplikasi, bukan sandi login biasa."
        if "basic authentication is disabled" in reply.lower():
            hint = " Akun Microsoft (Outlook/Hotmail) tidak lagi menerima login SMTP dengan sandi; gunakan email lain."
        return f"Login SMTP ditolak ({exc.smtp_code}): periksa username dan sandi aplikasi.{hint} Balasan server: {reply}", True
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return f"Server menolak alamat pengirim {exc.sender}. Username SMTP harus akun email yang sama dengan email login. Balasan server: {_reply(exc)}", True
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return f"Alamat penerima ditolak server: {', '.join(exc.recipients)}.", True
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return f"{where} tidak mendukung perintah yang dibutuhkan (STARTTLS/AUTH).", True
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return f"{where} memutus koneksi. Periksa port dan jenis keamanan (587 = STARTTLS, 465 = SSL/TLS).", False
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"Server SMTP menjawab {exc.smtp_code}: {_reply(exc)}", exc.smtp_code >= 500
    if isinstance(exc, smtplib.SMTPException):
        return f"Percakapan SMTP dengan {where} gagal ({type(exc).__name__}).", False
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"Sertifikat TLS {where} tidak valid ({exc.verify_message}).", True
    if isinstance(exc, ssl.SSLError):
        return f"Koneksi aman (TLS) ke {where} gagal. Port 587 memakai STARTTLS, port 465 memakai SSL/TLS.", True
    if isinstance(exc, socket.gaierror):
        return f"Server SMTP {account.host if account else ''} tidak ditemukan. Periksa nama server dan koneksi internet.", False
    if isinstance(exc, ConnectionRefusedError):
        return f"{where} menolak koneksi. Periksa nama server dan port.", False
    if isinstance(exc, TimeoutError):
        return f"{where} tidak merespons dalam {get_settings().smtp_timeout_seconds} detik. Periksa koneksi internet, port, dan jenis keamanan.", False
    if isinstance(exc, OSError):
        return f"Tidak dapat terhubung ke {where} ({type(exc).__name__}).", False
    if isinstance(exc, ValueError):
        return str(exc), True
    return "Pengiriman gagal karena kesalahan tak terduga.", False


# ---------- Isi email ----------------------------------------------------------------


def build_message(db, report, delivery):
    restaurant = db.get(Restaurant, report.restaurant_id)
    sender = db.get(User, delivery.created_by)
    sender_email = delivery.sender_email or sender.email
    message = EmailMessage()
    message["From"] = formataddr((sender.name, sender_email))
    message["Reply-To"] = sender_email
    message["To"] = report.email_recipient
    message["Subject"] = (
        report.email_subject or f"Laporan FoodSave {report.starts_on} sampai {report.ends_on}"
    )
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = delivery.message_id
    message["X-FoodSave-Export-ID"] = str(report.id)
    note = (report.email_message or "Berikut laporan operasional restoran.").strip()
    footer = (
        f"Dikirim oleh {sender.name} ({sender_email}) melalui FoodSave · {restaurant.name}\n"
        f"Periode {report.starts_on} sampai {report.ends_on} · Lampiran: {report.file_name}"
    )
    message.set_content(f"{note}\n\n--\n{footer}\n")
    paragraphs = "".join(
        f"<p style=\"margin:0 0 12px\">{escape(block).replace(chr(10), '<br>')}</p>"
        for block in note.split("\n\n")
    )
    message.add_alternative(
        "<html><body style=\"font-family:Arial,sans-serif;font-size:14px;color:#1e2d28\">"
        f"{paragraphs}<hr style=\"border:0;border-top:1px solid #dce3df;margin:20px 0\">"
        f"<p style=\"font-size:12px;color:#64748b\">{escape(footer).replace(chr(10), '<br>')}</p>"
        "</body></html>",
        subtype="html",
    )
    path = storage_file(report.storage_key)
    if not path.is_file():
        raise SmtpProblem("File laporan tidak tersedia. Buat ulang laporan.", permanent=True)
    if path.stat().st_size > 10 * 1024 * 1024:
        raise SmtpProblem("Lampiran maksimal 10 MB.", permanent=True)
    subtype = (
        "pdf"
        if report.file_format == "pdf"
        else "vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    message.add_attachment(
        path.read_bytes(), maintype="application", subtype=subtype, filename=report.file_name
    )
    return message
