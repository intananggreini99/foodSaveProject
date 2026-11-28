"""Enkripsi sandi SMTP AUTH milik user (Fernet: AES-128-CBC + HMAC-SHA256).

Kunci diambil dari SMTP_SECRET_KEY bila diisi; bila kosong, dibuat sekali di
APP_STORAGE_PATH/secrets/smtp.key (volume yang sama dipakai API dan pekerja laporan).
Sandi tidak pernah dikembalikan oleh API dan tidak pernah ditulis ke log.
"""

import os
import tempfile

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings

KEY_FILE = "secrets/smtp.key"


class SecretUnavailable(ValueError):
    """Sandi tersimpan tidak bisa dibuka (kunci hilang atau berubah)."""


def _key_path():
    return get_settings().app_storage_path.resolve() / KEY_FILE


def _key(create: bool) -> bytes:
    configured = get_settings().smtp_secret_key.get_secret_value().strip()
    if configured:
        return configured.encode()
    path = _key_path()
    if not path.exists():
        if not create:
            raise SecretUnavailable("Kunci enkripsi sandi SMTP belum ada.")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Tulis ke file sementara lalu tautkan: dua proses API yang bersamaan
        # tidak akan pernah membaca kunci setengah jadi.
        fd, temp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(Fernet.generate_key())
            os.chmod(temp, 0o600)
            try:
                os.link(temp, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(temp)
    return path.read_bytes().strip()


def encrypt(text: str) -> str:
    return Fernet(_key(create=True)).encrypt(text.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return Fernet(_key(create=False)).decrypt(token.encode()).decode()
    except (InvalidToken, ValueError) as exc:
        raise SecretUnavailable(
            "Sandi SMTP tersimpan tidak dapat dibuka (kunci enkripsi berubah). "
            "Simpan ulang sandi aplikasi di panel akun."
        ) from exc
