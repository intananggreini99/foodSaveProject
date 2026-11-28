"""Email pengirim laporan: akun SMTP AUTH milik user yang sedang login.

Laporan selalu dikirim dari email login user (From). User mengisi server, port, jenis
keamanan, username, dan sandi aplikasi email-nya; sandi disimpan terenkripsi dan
tidak pernah dikembalikan oleh API.
"""

from fastapi import APIRouter, HTTPException, Response

from app.core.deps import CurrentUser, Db
from app.core.security import now
from app.models import UserSmtpAccount
from app.schemas import SmtpAccountIn
from app.services import credentials
from app.services.mail import describe_error, mail_enabled, sender_account, verify_account

router = APIRouter(prefix="/email-sender", tags=["Email pengirim (SMTP AUTH)"])

# Sandi aplikasi Google ditampilkan dengan spasi (abcd efgh ijkl mnop); spasi bukan bagian sandi.
def clean_password(host, password):
    return password.replace(" ", "") if host.endswith("gmail.com") or host.endswith("googlemail.com") else password


def public(account, user):
    data = {
        "sender_email": user.email,
        "sender_name": user.name,
        "mail_enabled": mail_enabled(),
        "configured": account is not None,
        "verified": bool(account and account.verified_at),
    }
    if account is None:
        return data
    return {
        **data,
        "host": account.host,
        "port": account.port,
        "security": account.security,
        "username": account.username,
        "has_password": bool(account.password_encrypted),
        "verified_at": account.verified_at,
        "last_error": account.last_error,
        "updated_at": account.updated_at,
    }


def check(account):
    """Uji login SMTP AUTH (tanpa mengirim email) dan simpan hasilnya."""
    try:
        verify_account(account, credentials.decrypt(account.password_encrypted))
    except Exception as exc:  # noqa: BLE001 - hasil uji dilaporkan ke user
        account.verified_at = None
        account.last_error = describe_error(exc, account)[0][:500]
    else:
        account.verified_at = now()
        account.last_error = None


@router.get("")
def get_sender(db: Db, user: CurrentUser):
    return public(sender_account(db, user), user)


@router.put("")
def save_sender(body: SmtpAccountIn, db: Db, user: CurrentUser):
    username = (body.username or user.email).strip()
    if username.lower() != user.email.lower():
        raise HTTPException(
            422,
            f"Username SMTP harus email login Anda ({user.email}), karena laporan dikirim dari email itu.",
        )
    account = sender_account(db, user)
    if account is None and body.password is None:
        raise HTTPException(422, "Isi sandi aplikasi email untuk login SMTP.")
    if account is None:
        account = UserSmtpAccount(restaurant_id=user.restaurant_id, user_id=user.id)
        db.add(account)
    account.host = body.host
    account.port = body.port
    account.security = body.security
    account.username = username
    if body.password is not None:
        account.password_encrypted = credentials.encrypt(clean_password(body.host, body.password))
    account.updated_at = now()
    check(account)
    db.commit()
    return public(account, user)


@router.post("/test")
def test_sender(db: Db, user: CurrentUser):
    account = sender_account(db, user)
    if account is None:
        raise HTTPException(404, "Email pengirim belum diatur.")
    check(account)
    db.commit()
    return public(account, user)


@router.delete("", status_code=204)
def delete_sender(db: Db, user: CurrentUser):
    account = sender_account(db, user)
    if account is not None:
        db.delete(account)
        db.commit()
    return Response(status_code=204)
