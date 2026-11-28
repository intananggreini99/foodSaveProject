"""Email laporan lewat SMTP AUTH memakai akun email user yang login.

Sebagian tes memakai server SMTP sungguhan (aiosmtpd) yang meniru Gmail: STARTTLS wajib,
login AUTH wajib setelah TLS, dan sertifikat TLS diverifikasi dengan CA uji.
"""

from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.policy import default as email_policy
import ipaddress
import socket
import ssl
from uuid import UUID

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, LoginPassword
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest
from sqlalchemy import select

from app import schemas
from app.core.config import get_settings
from app.models import EmailDelivery, UserSmtpAccount
from app.services import credentials
import app.services.mail as mail
from app.workers.report_worker import process_one

OWNER = "owner@example.test"
APP_PASSWORD = "abcd efgh ijkl mnop"


# ---------- Server SMTP AUTH + STARTTLS untuk tes ----------------------------------


def make_certificate(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    moment = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(moment - timedelta(minutes=5))
        .not_valid_after(moment + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / "smtp.crt", folder / "smtp.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


class Inbox:
    def __init__(self):
        self.messages = []

    async def handle_DATA(self, server, session, envelope):
        self.messages.append({
            "login": session.auth_data.login.decode() if session.auth_data else None,
            "mail_from": envelope.mail_from,
            "rcpt_tos": envelope.rcpt_tos,
            "message": message_from_bytes(envelope.content, policy=email_policy),
        })
        return "250 Pesan diterima"


@pytest.fixture
def smtp_server(tmp_path, monkeypatch):
    cert_path, key_path = make_certificate(tmp_path)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert_path, key_path)

    def authenticator(server, session, envelope, mechanism, auth_data):
        ok = isinstance(auth_data, LoginPassword) and auth_data.login.decode() == OWNER and auth_data.password.decode() == APP_PASSWORD
        return AuthResult(success=ok, handled=False, auth_data=auth_data if ok else None)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    inbox = Inbox()
    controller = Controller(
        inbox, hostname="127.0.0.1", port=port, server_hostname="localhost", tls_context=server_tls,
        require_starttls=True, auth_required=True, auth_require_tls=True, authenticator=authenticator,
    )
    controller.start()
    monkeypatch.setattr(schemas, "SMTP_PORTS", {*schemas.SMTP_PORTS, port})
    monkeypatch.setattr(mail, "ALLOWED_PORTS", {*mail.ALLOWED_PORTS, port})
    monkeypatch.setattr(mail, "tls_context", lambda: ssl.create_default_context(cafile=str(cert_path)))
    monkeypatch.setattr(get_settings(), "smtp_timeout_seconds", 5)
    inbox.port = port
    yield inbox
    controller.stop()


@pytest.fixture
def enabled_mail(monkeypatch):
    monkeypatch.setattr(get_settings(), "mail_backend", "smtp")


def connect_sender(client, port, password=APP_PASSWORD):
    return client.put(
        "/api/v1/email-sender",
        json={"host": "localhost", "port": port, "security": "starttls", "password": password},
    )


@pytest.fixture
def ready_sender(client, owner, enabled_mail, monkeypatch):
    """Akun pengirim terverifikasi tanpa server SMTP (untuk tes antrean)."""
    import app.routers.email_sender as router

    monkeypatch.setattr(router, "verify_account", lambda account, password: None)
    response = client.put("/api/v1/email-sender", json={"password": APP_PASSWORD})
    assert response.status_code == 200 and response.json()["verified"] is True, response.text
    return response.json()


def create_export(client, **extra):
    body = {
        "starts_on": "2026-11-01",
        "ends_on": "2026-11-30",
        "period_type": "monthly",
        "file_format": "pdf",
        "email_recipient": "manager@example.test",
        "email_subject": "Laporan uji SMTP",
        "email_message": "Tinjau laporan terlampir.",
        **extra,
    }
    response = client.post("/api/v1/report-exports", json=body)
    assert response.status_code == 201, response.text
    assert response.json()["generation_status"] == "ready" and response.json()["email_status"] == "pending"
    return response.json()


# ---------- Pengiriman lewat SMTP AUTH sungguhan -----------------------------------


def test_report_sent_from_login_email_through_smtp_auth(client, owner, enabled_mail, smtp_server, factory, operation_payload):
    operation = client.post("/api/v1/daily-operations", json={**operation_payload, "actual_waste_kg": 42.5})
    assert operation.status_code == 201, operation.text
    saved = connect_sender(client, smtp_server.port)
    assert saved.status_code == 200, saved.text
    sender = saved.json()
    assert sender["verified"] is True and sender["sender_email"] == OWNER and sender["username"] == OWNER
    assert "password" not in sender and "password_encrypted" not in sender

    draft = client.get("/api/v1/reports/email-draft", params={"starts_on": "2026-11-01", "ends_on": "2026-11-30"}).json()
    assert draft["sender_email"] == OWNER and draft["subject"] == "Laporan limbah Restoran Uji – November 2026"
    assert "1 hari operasional, 1 hari sudah ditimbang" in draft["message"]
    assert "Total limbah 42,5 kg" in draft["message"] and "Pemilik Uji" in draft["message"]

    note = draft["message"].replace("Mohon ditinjau.", "Mohon ditinjau sebelum rapat Senin.")
    export = create_export(client, email_recipient="pemilik.restoran@contoh.test", email_subject=draft["subject"], email_message=note)
    with factory() as db:
        assert process_one(db) is True

    assert len(smtp_server.messages) == 1
    received = smtp_server.messages[0]
    message = received["message"]
    assert received["login"] == OWNER and received["mail_from"] == OWNER
    assert received["rcpt_tos"] == ["pemilik.restoran@contoh.test"]
    assert message["From"].addresses[0].addr_spec == OWNER and message["From"].addresses[0].display_name == "Pemilik Uji"
    assert message["To"] == "pemilik.restoran@contoh.test" and message["Subject"] == draft["subject"]
    assert "Mohon ditinjau sebelum rapat Senin." in message.get_body(("plain",)).get_content()
    attachments = list(message.iter_attachments())
    assert len(attachments) == 1 and attachments[0].get_content().startswith(b"%PDF-")

    history = client.get(f"/api/v1/report-exports/{export['id']}/email").json()
    assert history["email_status"] == "sent" and history["delivery"]["transport"] == "smtp"
    assert history["delivery"]["sender_email"] == OWNER and history["attempts"][0]["success"] is True


def test_wrong_app_password_blocks_sending(client, owner, enabled_mail, smtp_server, factory):
    saved = connect_sender(client, smtp_server.port, password="sandi-login-biasa")
    assert saved.status_code == 200
    assert saved.json()["verified"] is False and "Login SMTP ditolak" in saved.json()["last_error"]
    response = client.post("/api/v1/report-exports", json={
        "starts_on": "2026-11-01", "ends_on": "2026-11-30", "file_format": "pdf", "email_recipient": "manager@example.test"})
    assert response.status_code == 409 and "belum terverifikasi" in response.json()["detail"]
    assert client.get("/api/v1/report-exports").json() == []  # file tidak dibuat
    fixed = connect_sender(client, smtp_server.port)
    assert fixed.json()["verified"] is True and fixed.json()["last_error"] is None


def test_password_revoked_after_queueing_fails_without_retry(client, owner, enabled_mail, smtp_server, factory):
    assert connect_sender(client, smtp_server.port).json()["verified"] is True
    export = create_export(client)
    with factory() as db:
        account = db.scalar(select(UserSmtpAccount))
        account.password_encrypted = credentials.encrypt("sandi-dicabut")
        db.commit()
        assert process_one(db) is True
    history = client.get(f"/api/v1/report-exports/{export['id']}/email").json()
    assert history["email_status"] == "failed" and history["delivery"]["attempts"] == 1
    assert "Login SMTP ditolak" in history["delivery"]["last_error"] and smtp_server.messages == []
    sender = client.get("/api/v1/email-sender").json()
    assert sender["verified"] is False and "Login SMTP ditolak" in sender["last_error"]


# ---------- Pengaturan pengirim -----------------------------------------------------


def test_gmail_defaults_and_password_stored_encrypted(client, owner, enabled_mail, factory, monkeypatch):
    import app.routers.email_sender as router

    seen = {}
    monkeypatch.setattr(router, "verify_account", lambda account, password: seen.update(host=account.host, port=account.port, security=account.security, username=account.username, password=password))
    saved = client.put("/api/v1/email-sender", json={"password": APP_PASSWORD})
    assert saved.status_code == 200, saved.text
    assert seen == {"host": "smtp.gmail.com", "port": 587, "security": "starttls", "username": OWNER, "password": "abcdefghijklmnop"}
    with factory() as db:
        stored = db.scalar(select(UserSmtpAccount)).password_encrypted
    assert "abcd" not in stored and credentials.decrypt(stored) == "abcdefghijklmnop"
    # Ubah port tanpa mengirim sandi lagi: sandi lama tetap dipakai.
    again = client.put("/api/v1/email-sender", json={"port": 465, "security": "ssl"})
    assert again.status_code == 200 and seen["password"] == "abcdefghijklmnop" and seen["port"] == 465
    assert client.delete("/api/v1/email-sender").status_code == 204
    assert client.get("/api/v1/email-sender").json()["configured"] is False


def test_sender_must_be_login_email_and_encrypted_outside_laptop(client, owner, enabled_mail):
    other = client.put("/api/v1/email-sender", json={"username": "orang.lain@gmail.com", "password": APP_PASSWORD})
    assert other.status_code == 422 and OWNER in other.json()["detail"]
    plain = client.put("/api/v1/email-sender", json={"security": "none", "password": APP_PASSWORD})
    assert plain.status_code == 422
    odd_port = client.put("/api/v1/email-sender", json={"port": 8080, "password": APP_PASSWORD})
    assert odd_port.status_code == 422
    first = client.put("/api/v1/email-sender", json={})
    assert first.status_code == 422 and "sandi aplikasi" in first.json()["detail"]


def test_report_email_requires_sender_and_enabled_mail(client, owner, monkeypatch):
    body = {"starts_on": "2026-11-01", "ends_on": "2026-11-30", "file_format": "pdf", "email_recipient": "manager@example.test"}
    disabled = client.post("/api/v1/report-exports", json=body)
    assert disabled.status_code == 503
    monkeypatch.setattr(get_settings(), "mail_backend", "smtp")
    missing = client.post("/api/v1/report-exports", json=body)
    assert missing.status_code == 409 and OWNER in missing.json()["detail"]
    without_email = client.post("/api/v1/report-exports", json={k: v for k, v in body.items() if k != "email_recipient"})
    assert without_email.status_code == 201 and without_email.json()["email_status"] == "not_requested"


def test_empty_subject_and_message_use_automatic_draft(client, ready_sender):
    export = create_export(client, email_subject=None, email_message=None)
    assert export["email_subject"] == "Laporan limbah Restoran Uji – November 2026"
    assert export["email_message"].startswith("Halo,") and "Belum ada data operasional" in export["email_message"]


# ---------- Antrean, retry, dan isolasi -------------------------------------------


def test_email_outbox_message_attachment_and_idempotency(client, ready_sender, factory, monkeypatch):
    import app.workers.report_worker as worker

    sent = []
    monkeypatch.setattr(worker, "send_message", lambda message, account: sent.append((message, account.username)))
    export = create_export(client)
    with factory() as db:
        assert process_one(db) is True
    history = client.get(f"/api/v1/report-exports/{export['id']}/email").json()
    assert history["email_status"] == "sent" and history["delivery"]["attempts"] == 1
    assert len(sent) == 1 and sent[0][0]["To"] == "manager@example.test" and sent[0][1] == OWNER
    assert sent[0][0]["Message-ID"] == history["delivery"]["message_id"]
    assert client.post(f"/api/v1/report-exports/{export['id']}/email/retry").json()["status"] == "sent"
    with factory() as db:
        assert process_one(db) is False
    assert len(sent) == 1


def test_network_failure_retries_without_losing_history(client, ready_sender, factory, monkeypatch):
    import app.workers.report_worker as worker

    def offline(message, account):
        raise TimeoutError("SMTP uji tidak merespons.")

    monkeypatch.setattr(worker, "send_message", offline)
    export = create_export(client)
    with factory() as db:
        assert process_one(db)
    history = client.get(f"/api/v1/report-exports/{export['id']}/email").json()
    assert history["delivery"]["status"] == "pending" and history["delivery"]["attempts"] == 1
    assert history["attempts"][0]["success"] is False and "tidak merespons" in history["delivery"]["last_error"]
    assert client.post(f"/api/v1/report-exports/{export['id']}/email/retry").status_code == 200
    monkeypatch.setattr(worker, "send_message", lambda message, account: None)
    with factory() as db:
        assert process_one(db)
    history = client.get(f"/api/v1/report-exports/{export['id']}/email").json()
    assert history["email_status"] == "sent" and len(history["attempts"]) == 2


def test_exhausted_retries_can_be_manually_resumed(client, ready_sender, factory, monkeypatch):
    import app.workers.report_worker as worker

    def offline(message, account):
        raise ConnectionRefusedError()

    monkeypatch.setattr(worker, "send_message", offline)
    export = create_export(client)
    for _ in range(3):
        with factory() as db:
            delivery = db.scalar(select(EmailDelivery).where(EmailDelivery.report_export_id == UUID(export["id"])))
            delivery.next_attempt_at = datetime.now(timezone.utc)
            db.commit()
            assert process_one(db)
    history = client.get(f"/api/v1/report-exports/{export['id']}/email").json()
    assert history["email_status"] == "failed" and history["delivery"]["attempts"] == 3
    retry = client.post(f"/api/v1/report-exports/{export['id']}/email/retry").json()
    assert retry["status"] == "pending" and retry["max_attempts"] == 6 and retry["attempts"] == 3
    monkeypatch.setattr(worker, "send_message", lambda message, account: None)
    with factory() as db:
        assert process_one(db)
    assert len(client.get(f"/api/v1/report-exports/{export['id']}/email").json()["attempts"]) == 4


def test_email_subject_rejects_header_injection(client, owner):
    response = client.post("/api/v1/report-exports", json={
        "starts_on": "2026-11-01", "ends_on": "2026-11-30", "file_format": "pdf",
        "email_recipient": "manager@example.test", "email_subject": "Subjek\r\nBcc: other@example.test"})
    assert response.status_code == 422


def test_email_history_sender_and_retry_are_isolated_per_restaurant(client, ready_sender):
    from fastapi.testclient import TestClient
    from app.main import app
    from tests.conftest import register

    export = create_export(client)
    with TestClient(app) as other:
        register(other, "email-other@example.test", "Restoran Lain")
        assert other.get(f"/api/v1/report-exports/{export['id']}/email").status_code == 404
        assert other.post(f"/api/v1/report-exports/{export['id']}/email/retry").status_code == 404
        assert other.get("/api/v1/email-sender").json()["configured"] is False


def test_disabled_mail_never_opens_smtp_connection(client, owner, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Tidak boleh membuka koneksi SMTP.")

    monkeypatch.setattr(mail.smtplib, "SMTP", forbidden)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", forbidden)
    response = client.post("/api/v1/report-exports", json={
        "starts_on": "2026-11-01", "ends_on": "2026-11-30", "file_format": "pdf", "email_recipient": "manager@example.test"})
    assert response.status_code == 503
