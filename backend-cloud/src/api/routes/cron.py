import os
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional
from fastapi import APIRouter, Header, HTTPException, status
from src.infrastructure.supabase import supabase_client
from src.infrastructure.zkteco.tunnel_client import activate_member, deactivate_member

logger = logging.getLogger(__name__)

router = APIRouter(tags=["cron"])

@router.post("/admin/expire-members")
async def expire_members(
    x_cron_secret: Optional[str] = Header(None, alias="X-Cron-Secret")
):
    """
    Job diario para expirar membresías cuya end_date sea menor a la fecha actual.
    """
    cron_secret = os.getenv("CRON_SECRET")
    
    if not cron_secret:
        logger.error("[EXPIRE_JOB] CRON_SECRET no está configurado en las variables de entorno.")
        raise HTTPException(status_code=500, detail="Configuración incompleta")
        
    if not x_cron_secret or x_cron_secret != cron_secret:
        logger.warning("[EXPIRE_JOB] Intento de acceso no autorizado (secret incorrecto).")
        raise HTTPException(status_code=401, detail="No autorizado")

    # Fecha actual ajustada a Bogotá (UTC-5)
    bogota_tz = timezone(timedelta(hours=-5))
    today = datetime.now(bogota_tz).date()
    today_str = today.isoformat()
    yesterday_str = (today - timedelta(days=1)).isoformat()
    
    logger.info(f"[EXPIRE_JOB] Buscando membresías activas vencidas (end_date < {today_str})")

    try:
        # 1. Buscar los que cumplen el criterio
        res = supabase_client.table("members")\
            .select("id, card_no, zkteco_user_id, profile_id")\
            .eq("status", "active")\
            .lt("end_date", today_str)\
            .execute()

        members_to_expire = res.data or []

        # El pg_cron 'check-expired-members' de Supabase corre cada hora y a
        # medianoche (Bogotá) ya deja en 'expired' a los que vencieron ayer,
        # antes de que corra este job. Sin esta segunda consulta nunca se les
        # desactiva el chip.
        already_res = supabase_client.table("members")\
            .select("id, card_no, zkteco_user_id, profile_id")\
            .eq("status", "expired")\
            .eq("end_date", yesterday_str)\
            .execute()
        already_expired = already_res.data or []
        members_to_deactivate = members_to_expire + already_expired

        if not members_to_deactivate:
            logger.info("[EXPIRE_JOB] No hay membresías para expirar hoy.")
            return {"expired_count": 0, "member_ids": []}

        member_ids = [m["id"] for m in members_to_deactivate]
        logger.info(f"[EXPIRE_JOB] Encontradas {len(member_ids)} membresías a expirar: {member_ids}")

        # 2. Actualizar status a 'expired' de forma masiva
        expired_count = 0
        if members_to_expire:
            update_res = supabase_client.table("members")\
                .update({"status": "expired"})\
                .in_("id", [m["id"] for m in members_to_expire])\
                .execute()
            expired_count = len(update_res.data) if update_res.data else 0
        logger.info(f"[EXPIRE_JOB] Éxito. {expired_count} membresías expiradas.")

        # 3. Desactivar el chip en ZKBioSecurity para cada uno. Este paso NO
        # existía -- la expiración por fecha solo tocaba la base de datos,
        # así que el chip se quedaba activo indefinidamente: el sistema
        # mostraba "vencido" pero la puerta seguía abriendo con normalidad.
        # (El único camino que sí desactivaba el chip era el de agotar días
        # consumibles dentro de /access-event en zkteco.py -- este cron, que
        # expira por FECHA, nunca pasaba por ahí.)
        deactivation_errors = []
        for m in members_to_deactivate:
            if not m.get("card_no"):
                continue
            full_name = "Miembro"
            profile_id = m.get("profile_id")
            if profile_id:
                profile_res = supabase_client.table("profiles")\
                    .select("full_name")\
                    .eq("id", profile_id)\
                    .execute()
                if profile_res.data:
                    full_name = profile_res.data[0].get("full_name", "Miembro")
            try:
                await deactivate_member(
                    member_id=m["id"],
                    zkteco_user_id=m.get("zkteco_user_id"),
                    full_name=full_name,
                    card_no=m.get("card_no", "")
                )
            except Exception as e:
                logger.error(f"[EXPIRE_JOB] No se pudo desactivar el chip de {m['id']}: {e}")
                deactivation_errors.append(m["id"])

        return {
            "expired_count": expired_count,
            "member_ids": member_ids,
            "deactivation_errors": deactivation_errors
        }
        
    except Exception as e:
        logger.error(f"[EXPIRE_JOB] Error en job de expiración: {str(e)}")
        raise HTTPException(status_code=500, detail="Error interno ejecutando expiración")


from src.api.routes.webhooks import invoke_send_notification

@router.post("/admin/send-expiration-reminders")
async def send_expiration_reminders(
    x_cron_secret: Optional[str] = Header(None, alias="X-Cron-Secret")
):
    """
    Job diario: envía recordatorios de vencimiento (2-3 días antes, día de vencimiento,
    y días de plan 15_days por agotarse).
    """
    cron_secret = os.getenv("CRON_SECRET_REMINDING")
    if not cron_secret:
        raise HTTPException(status_code=500, detail="Configuración incompleta")
    if not x_cron_secret or x_cron_secret != cron_secret:
        raise HTTPException(status_code=401, detail="No autorizado")

    bogota_tz = timezone(timedelta(hours=-5))
    today = datetime.now(bogota_tz).date()
    in_2_days = (today + timedelta(days=2)).isoformat()
    in_3_days = (today + timedelta(days=3)).isoformat()
    today_str = today.isoformat()

    results = {"reminder_2_3_days": 0, "expiration_today": 0, "day_pass_low": 0, "failed": 0}

    # 1. Recordatorio 2-3 días antes
    res = supabase_client.table("members")\
        .select("id, profile_id, end_date")\
        .eq("status", "active")\
        .eq("renewal_reminder_sent", False)\
        .gte("end_date", in_2_days)\
        .lte("end_date", in_3_days)\
        .execute()

    for m in (res.data or []):
        profile_res = supabase_client.table("profiles").select("email, full_name").eq("id", m["profile_id"]).execute()
        if profile_res.data and profile_res.data[0].get("email"):
            p = profile_res.data[0]
            days_remaining = (datetime.fromisoformat(m["end_date"]).date() - today).days
            try:
                sent = await invoke_send_notification({
                    'type': 'EXPIRATION_WARNING',
                    'member_email': p["email"],
                    'member_name': p.get("full_name") or "Miembro",
                    'days_remaining': days_remaining,
                    'end_date': m["end_date"]
                })
                if sent:
                    supabase_client.table("members").update({"renewal_reminder_sent": True}).eq("id", m["id"]).execute()
                    results["reminder_2_3_days"] += 1
                else:
                    results["failed"] += 1
            except Exception as e:
                logger.error(f"[EXPIRATION_REMINDERS] Error enviando recordatorio a {p['email']}: {e}")

    # 2. Aviso el día que vence
    res = supabase_client.table("members")\
        .select("id, profile_id, end_date")\
        .eq("status", "active")\
        .eq("expiration_day_notified", False)\
        .eq("end_date", today_str)\
        .execute()

    for m in (res.data or []):
        profile_res = supabase_client.table("profiles").select("email, full_name").eq("id", m["profile_id"]).execute()
        if profile_res.data and profile_res.data[0].get("email"):
            p = profile_res.data[0]
            try:
                sent = await invoke_send_notification({
                    'type': 'EXPIRATION_TODAY',
                    'member_email': p["email"],
                    'member_name': p.get("full_name") or "Miembro",
                    'end_date': m["end_date"]
                })
                if sent:
                    supabase_client.table("members").update({"expiration_day_notified": True}).eq("id", m["id"]).execute()
                    results["expiration_today"] += 1
                else:
                    results["failed"] += 1
            except Exception as e:
                logger.error(f"[EXPIRATION_REMINDERS] Error enviando aviso del día a {p['email']}: {e}")

    # 3. Plan 15_days con 2 días o menos de uso restante
    res = supabase_client.table("member_day_passes")\
        .select("id, member_id, days_total, days_used")\
        .eq("status", "active")\
        .eq("low_days_warning_sent", False)\
        .execute()

    for dp in (res.data or []):
        remaining = dp["days_total"] - dp["days_used"]
        if remaining <= 2:
            member_res = supabase_client.table("members").select("profile_id").eq("id", dp["member_id"]).execute()
            if not member_res.data:
                continue
            profile_id = member_res.data[0]["profile_id"]
            profile_res = supabase_client.table("profiles").select("email, full_name").eq("id", profile_id).execute()
            if profile_res.data and profile_res.data[0].get("email"):
                p = profile_res.data[0]
                try:
                    sent = await invoke_send_notification({
                        'type': 'DAY_PASS_LOW_WARNING',
                        'member_email': p["email"],
                        'member_name': p.get("full_name") or "Miembro",
                        'days_remaining': remaining,
                        'days_used': dp["days_used"],
                        'days_total': dp["days_total"]
                    })
                    if sent:
                        supabase_client.table("member_day_passes").update({"low_days_warning_sent": True}).eq("id", dp["id"]).execute()
                        results["day_pass_low"] += 1
                    else:
                        results["failed"] += 1
                except Exception as e:
                    logger.error(f"[EXPIRATION_REMINDERS] Error enviando aviso de días bajos: {e}")

    logger.info(f"[EXPIRATION_REMINDERS] Resultado: {results}")
    return results


@router.post("/admin/purge-access-logs")
async def purge_access_logs(
    x_cron_secret: Optional[str] = Header(None, alias="X-Cron-Secret")
):
    """
    Job de limpieza: borra de access_logs todo registro más viejo de 30 días,
    para mantener la vista de ingresos liviana.
    """
    cron_secret = os.getenv("CRON_SECRET")
    if not cron_secret:
        raise HTTPException(status_code=500, detail="Configuración incompleta")
    if not x_cron_secret or x_cron_secret != cron_secret:
        raise HTTPException(status_code=401, detail="No autorizado")

    bogota_tz = timezone(timedelta(hours=-5))
    cutoff = (datetime.now(bogota_tz) - timedelta(days=30)).isoformat()

    try:
        res = supabase_client.table("access_logs")\
            .delete()\
            .lt("timestamp", cutoff)\
            .execute()
        deleted_count = len(res.data) if res.data else 0
        logger.info(f"[PURGE_ACCESS_LOGS] {deleted_count} registros borrados (más viejos de {cutoff})")
        return {"status": "ok", "deleted_count": deleted_count, "cutoff": cutoff}
    except Exception as e:
        logger.error(f"[PURGE_ACCESS_LOGS] Error: {str(e)}")
        raise HTTPException(status_code=500, detail="Error interno purgando access_logs")

@router.post("/admin/activate-scheduled-memberships")
async def activate_scheduled_memberships(
    x_cron_secret: Optional[str] = Header(None, alias="X-Cron-Secret")
):
    """
    Job diario: aplica pagos con plan_start_date futuro cuya fecha ya llegó —
    activa members (status/plan/start_date/end_date) y reactiva el chip RFID.
    """
    cron_secret = os.getenv("CRON_SECRET")
    if not cron_secret:
        raise HTTPException(status_code=500, detail="Configuración incompleta")
    if not x_cron_secret or x_cron_secret != cron_secret:
        raise HTTPException(status_code=401, detail="No autorizado")

    bogota_tz = timezone(timedelta(hours=-5))
    today_str = datetime.now(bogota_tz).date().isoformat()

    # payments con activación pendiente cuya fecha ya llegó (<=, no ==, por si el
    # cron falló un día — se aplica igual en cuanto vuelva a correr)
    res = supabase_client.table("payments")\
        .select("id, member_id, plan, plan_start_date, plan_end_date")\
        .eq("activation_applied", False)\
        .lte("plan_start_date", today_str)\
        .execute()

    pending = res.data or []
    activated_count = 0
    errors = []

    for p in pending:
        try:
            supabase_client.table("members").update({
                "status": "active",
                "plan": p["plan"],
                "start_date": p["plan_start_date"],
                "end_date": p["plan_end_date"],
                "updated_at": datetime.now(bogota_tz).isoformat(),
                "renewal_reminder_sent": False,
                "expiration_day_notified": False
            }).eq("id", p["member_id"]).execute()

            if p["plan"] == "15_days":
                supabase_client.table("member_day_passes")\
                    .update({"status": "exhausted"})\
                    .eq("member_id", p["member_id"])\
                    .eq("status", "active")\
                    .execute()
                supabase_client.table("member_day_passes").insert({
                    "member_id": p["member_id"],
                    "payment_id": p["id"],
                    "days_total": 15,
                    "days_used": 0,
                    "valid_from": p["plan_start_date"],
                    "valid_until": p["plan_end_date"],
                    "status": "active"
                }).execute()
            else:
                # Cambio DESDE 15_days hacia otro plan: cerrar cualquier
                # day_pass que haya quedado activo, para que no quede
                # flotando un pase "active" que pueda revivir el contador
                # de días si el plan se revierte más adelante.
                supabase_client.table("member_day_passes")\
                    .update({"status": "exhausted"})\
                    .eq("member_id", p["member_id"])\
                    .eq("status", "active")\
                    .execute()

            # Reactivar chip (mismo patrón que register_payment paso 7)
            member_full = supabase_client.table("members")\
                .select("card_no, zkteco_user_id, profile_id")\
                .eq("id", p["member_id"])\
                .execute()
            if member_full.data and member_full.data[0].get("card_no"):
                m = member_full.data[0]
                profile = supabase_client.table("profiles")\
                    .select("full_name").eq("id", m["profile_id"]).execute()
                full_name = profile.data[0]["full_name"] if profile.data else "Miembro"
                await activate_member(
                    member_id=p["member_id"],
                    card_no=m["card_no"],
                    zkteco_user_id=m["zkteco_user_id"],
                    full_name=full_name
                )

            supabase_client.table("payments").update({"activation_applied": True}).eq("id", p["id"]).execute()
            activated_count += 1
        except Exception as e:
            logger.error(f"[SCHEDULED_ACTIVATION] Error activando payment {p['id']}: {e}")
            errors.append({"payment_id": p["id"], "error": str(e)})

    logger.info(f"[SCHEDULED_ACTIVATION] {activated_count} membresías activadas de {len(pending)} pendientes")
    return {"activated_count": activated_count, "pending_total": len(pending), "errors": errors}
