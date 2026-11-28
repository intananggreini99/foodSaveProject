"""Halaman Laporan: ringkasan operasional, ekspor PDF/XLSX, dan email (pekerja laporan)."""

from datetime import date
from uuid import UUID
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from app.core.deps import CurrentUser, Db, Manager
from app.core.security import now
from app.models import DailyOperation, EmailAttempt, EmailDelivery, PredictionResult, ReportExport
from app.schemas import ReportRequest
from app.services.common import app_file as storage_file
from app.services.common import owned, restaurant_settings, serialize

router = APIRouter(tags=["Ringkasan dan permintaan laporan"])


@router.get("/reports/summary")
def report_summary(
    db: Db, user: CurrentUser, starts_on: date, ends_on: date, waste_category: str | None = None
):
    if ends_on < starts_on:
        raise HTTPException(422, "Tanggal akhir harus setelah tanggal mulai.")
    query = select(DailyOperation).where(
        DailyOperation.restaurant_id == user.restaurant_id,
        DailyOperation.operation_date >= starts_on,
        DailyOperation.operation_date <= ends_on,
    )
    if waste_category:
        query = query.where(DailyOperation.waste_category == waste_category)
    sub = query.subquery()
    total, count_actual, total_actual, mean_actual, portions = db.execute(
        select(
            func.count(),
            func.count(sub.c.actual_waste_kg),
            func.sum(sub.c.actual_waste_kg),
            func.avg(sub.c.actual_waste_kg),
            func.sum(sub.c.meals_prepared),
        )
    ).one()
    cost = restaurant_settings(db, user).ingredient_cost_per_kg
    grouped = db.execute(
        select(sub.c.waste_category, func.count(), func.sum(sub.c.actual_waste_kg)).group_by(
            sub.c.waste_category
        )
    ).all()
    # Pasangan aktual vs prediksi tersimpan terakhir per input (dibuat sebelum hari itu).
    pred_sub = (
        select(
            PredictionResult.daily_operation_id,
            func.max(PredictionResult.created_at).label("latest"),
        )
        .where(PredictionResult.restaurant_id == user.restaurant_id)
        .group_by(PredictionResult.daily_operation_id)
        .subquery()
    )
    paired = db.execute(
        select(sub.c.actual_waste_kg, PredictionResult.predicted_waste_kg)
        .join(pred_sub, pred_sub.c.daily_operation_id == sub.c.id)
        .join(
            PredictionResult,
            (PredictionResult.daily_operation_id == pred_sub.c.daily_operation_id)
            & (PredictionResult.created_at == pred_sub.c.latest),
        )
        .where(sub.c.actual_waste_kg.is_not(None))
    ).all()
    errors = [abs(a - p) for a, p in paired]
    return {
        "starts_on": starts_on,
        "ends_on": ends_on,
        "operation_count": total,
        "actual_recorded_count": count_actual,
        "actual_missing_count": total - count_actual,
        "total_actual_waste_kg": total_actual,
        "average_actual_waste_kg": mean_actual,
        "total_portions": portions or 0,
        "estimated_actual_waste_cost": total_actual * cost if total_actual is not None else None,
        "cost_basis": "Harga bahan per kg pada pengaturan saat laporan diminta; bukan biaya historis akuntansi.",
        "prediction_pairs": len(errors),
        "prediction_mae_kg": (sum(errors) / len(errors)) if errors else None,
        "prediction_note": "MAE dari prediksi yang disimpan sebelum limbah aktual dicatat.",
        "by_category": [
            {"category": category, "operation_count": n, "actual_waste_kg": kg}
            for category, n, kg in grouped
        ],
    }


# ---------- Draf email laporan (subjek + pesan singkat otomatis, bisa diedit user) ----------

BULAN = ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus", "September", "Oktober", "November", "Desember"]
KATEGORI = {"meat": "daging", "vegetables": "sayur", "dairy": "susu", "grains": "biji-bijian"}


def angka(value, digits=1):
    text = f"{float(value):,.{digits}f}"
    return text.replace(",", "_").replace(".", ",").replace("_", ".")


def rupiah(value):
    return "Rp" + f"{float(value):,.0f}".replace(",", ".")


def tanggal(value, with_year=True):
    return f"{value.day} {BULAN[value.month - 1]}" + (f" {value.year}" if with_year else "")


def period_label(starts_on, ends_on):
    next_day = date.fromordinal(ends_on.toordinal() + 1)
    if starts_on.day == 1 and next_day.day == 1 and (starts_on.year, starts_on.month) == (ends_on.year, ends_on.month):
        return f"{BULAN[starts_on.month - 1]} {starts_on.year}"
    if starts_on == ends_on:
        return tanggal(starts_on)
    if (starts_on.year, starts_on.month) == (ends_on.year, ends_on.month):
        return f"{starts_on.day}–{tanggal(ends_on)}"
    return f"{tanggal(starts_on, starts_on.year != ends_on.year)} – {tanggal(ends_on)}"


def category_label(value):
    return KATEGORI.get((value or "").lower(), value or "tanpa kategori")


def email_draft(db, user, starts_on, ends_on, waste_category=None, file_format="pdf"):
    """Subjek dan pesan singkat berisi ringkasan laporan; user boleh mengubahnya sebelum kirim."""
    from app.models import Restaurant

    restaurant = db.get(Restaurant, user.restaurant_id)
    summary = report_summary(db, user, starts_on, ends_on, waste_category)
    settings = restaurant_settings(db, user)
    period = period_label(starts_on, ends_on)
    scope = f" (kategori {category_label(waste_category)})" if waste_category else ""
    lines = []
    if summary["operation_count"] == 0:
        lines.append("- Belum ada data operasional pada periode ini.")
    else:
        missing = summary["actual_missing_count"]
        lines.append(
            f"- {summary['operation_count']} hari operasional, {summary['actual_recorded_count']} hari sudah ditimbang"
            + (f" ({missing} belum)" if missing else "")
        )
        total = summary["total_actual_waste_kg"]
        if total is None:
            lines.append("- Limbah aktual belum ditimbang pada periode ini.")
        else:
            lines.append(f"- Total limbah {angka(total)} kg, rata-rata {angka(summary['average_actual_waste_kg'])} kg per hari")
            if settings.ingredient_cost_per_kg > 0:
                lines.append(f"- Perkiraan biaya limbah {rupiah(summary['estimated_actual_waste_cost'])} (harga bahan {rupiah(settings.ingredient_cost_per_kg)}/kg)")
            groups = [item for item in summary["by_category"] if item["actual_waste_kg"]]
            if groups and not waste_category:
                top = max(groups, key=lambda item: item["actual_waste_kg"])
                share = float(top["actual_waste_kg"]) / float(total) * 100 if total else 0
                lines.append(f"- Kategori terbesar: {category_label(top['category'])} ({angka(share, 0)}% dari total)")
            high = db.scalar(
                select(func.count()).where(
                    DailyOperation.restaurant_id == user.restaurant_id,
                    DailyOperation.operation_date >= starts_on,
                    DailyOperation.operation_date <= ends_on,
                    DailyOperation.actual_waste_kg > settings.warning_max_kg,
                    *([DailyOperation.waste_category == waste_category] if waste_category else []),
                )
            )
            lines.append(f"- {high} hari melewati batas Waspada ({angka(settings.warning_max_kg)} kg)")
        if summary["prediction_mae_kg"] is not None:
            lines.append(f"- Prediksi model rata-rata meleset ±{angka(summary['prediction_mae_kg'])} kg")
    attachment = "PDF" if file_format == "pdf" else "Excel"
    message = (
        f"Halo,\n\nTerlampir laporan limbah makanan {restaurant.name} periode {period}{scope}.\n\n"
        "Ringkasan singkat:\n" + "\n".join(lines) + "\n\n"
        f"Rincian harian ada di file {attachment} terlampir. Mohon ditinjau.\n\nSalam,\n{user.name}\n{restaurant.name}"
    )
    return {
        "sender_name": user.name,
        "sender_email": user.email,
        "subject": f"Laporan limbah {restaurant.name} – {period}"[:200],
        "message": message[:4000],
    }


@router.get("/reports/email-draft")
def report_email_draft(
    db: Db,
    user: CurrentUser,
    starts_on: date,
    ends_on: date,
    waste_category: str | None = None,
    file_format: str = Query("pdf", pattern="^(pdf|xlsx)$"),
):
    if ends_on < starts_on:
        raise HTTPException(422, "Tanggal akhir harus setelah tanggal mulai.")
    return email_draft(db, user, starts_on, ends_on, waste_category, file_format)


@router.post("/report-exports", status_code=201)
def request_export(body: ReportRequest, db: Db, user: Manager):
    from app.services.mail import ensure_sender_ready, queue_email
    from app.services.report_files import write_export

    data = body.model_dump()
    if body.email_recipient:
        # Pengirim = user login: pastikan akun SMTP AUTH-nya siap sebelum membuat file.
        ensure_sender_ready(db, user)
        if not body.email_subject or not body.email_message:
            draft = email_draft(db, user, body.starts_on, body.ends_on, body.waste_category, body.file_format)
            data["email_subject"] = body.email_subject or draft["subject"]
            data["email_message"] = body.email_message or draft["message"]
    row = ReportExport(
        restaurant_id=user.restaurant_id,
        created_by=user.id,
        **data,
        generation_status="requested",
        email_status="not_configured" if body.email_recipient else "not_requested",
    )
    db.add(row)
    db.flush()
    try:
        row.storage_key, row.file_name = write_export(db, row)
        row.generation_status = "ready"
        if row.email_recipient:
            queue_email(db, row, user)
    except SQLAlchemyError:
        file = storage_file(f"reports/{row.id}.{row.file_format}")
        if file.exists():
            file.unlink()
        raise
    except Exception:
        import logging

        logging.getLogger(__name__).exception("Pembuatan laporan gagal")
        # Tidak mengklaim file/email selesai apabila pembuatan file gagal.
        file = storage_file(f"reports/{row.id}.{row.file_format}")
        if file.exists():
            file.unlink()
        row.generation_status = "failed"
        if row.email_recipient:
            row.email_status = "failed"
    try:
        db.commit()
    except SQLAlchemyError:
        file = storage_file(f"reports/{row.id}.{row.file_format}")
        if file.exists():
            file.unlink()
        raise
    return serialize(row)


@router.get("/report-exports/{export_id}/email")
def email_history(export_id: UUID, db: Db, user: CurrentUser):
    export = owned(db, ReportExport, export_id, user)
    delivery = db.scalar(
        select(EmailDelivery).where(
            EmailDelivery.restaurant_id == user.restaurant_id,
            EmailDelivery.report_export_id == export.id,
        )
    )
    attempts = []
    if delivery:
        attempts = [
            serialize(row)
            for row in db.scalars(
                select(EmailAttempt)
                .where(
                    EmailAttempt.restaurant_id == user.restaurant_id,
                    EmailAttempt.email_delivery_id == delivery.id,
                )
                .order_by(EmailAttempt.attempt_number)
            ).all()
        ]
    return {
        "email_status": export.email_status,
        "delivery": serialize(delivery) if delivery else None,
        "attempts": attempts,
    }


@router.post("/report-exports/{export_id}/email/retry")
def retry_email(export_id: UUID, db: Db, user: Manager):
    from app.services.mail import queue_email

    # Worker mengunci delivery terlebih dahulu; jangan mengunci parent dulu.
    export = owned(db, ReportExport, export_id, user)
    delivery = queue_email(db, export, user)
    db.commit()
    return serialize(delivery)


@router.get("/report-exports")
def list_exports(
    db: Db, user: CurrentUser, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)
):
    return [
        serialize(row)
        for row in db.scalars(
            select(ReportExport)
            .where(ReportExport.restaurant_id == user.restaurant_id)
            .order_by(ReportExport.created_at.desc())
            .limit(limit)
            .offset(offset)
        ).all()
    ]


@router.get("/report-exports/{export_id}")
def read_export(export_id: UUID, db: Db, user: CurrentUser):
    return serialize(owned(db, ReportExport, export_id, user))


@router.get("/report-exports/{export_id}/file")
def download_export(export_id: UUID, db: Db, user: CurrentUser):
    row = owned(db, ReportExport, export_id, user)
    if row.generation_status != "ready" or not row.storage_key:
        raise HTTPException(409, "File belum dibuat oleh layanan ekspor.")
    path = storage_file(row.storage_key)
    if not path.is_file():
        raise HTTPException(404, "File laporan tidak ditemukan.")
    row.downloaded_at = now()
    db.commit()
    return FileResponse(path, filename=row.file_name)
