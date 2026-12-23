import os
from fastapi import APIRouter, Header, HTTPException, Request, status
from src.infrastructure.supabase import supabase_client
from datetime import datetime, date
import httpx

from src.infrastructure.zkteco.tunnel_client import deactivate_member

async def invoke_send_notification(payload: dict) -> bool:
    """
    Devuelve False si el envío falló, para que quien llama no marque el aviso
    como enviado. Un correo placeholder se omite a propósito y cuenta como True.
    """
    member_email = payload.get("member_email", "") or ""
    if member_email.endswith("@platinumcenter.local"):
        print(f"[EDGE FUNCTION] Envío omitido: correo placeholder ({member_email})")
        return True

    supabase_url = os.getenv("SUPABASE_URL")
    service_key = os.getenv("SUPABASE_SECRET_KEY")
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{supabase_url}/functions/v1/send-notification",
                headers={
                    "Authorization": f"Bearer {service_key}",
                    "Content-Type": "application/json"
                },
                json=payload,
                timeout=10.0
            )
            print(f"[EDGE FUNCTION] Response: {response.status_code} - {response.text}")
            return response.status_code == 200
    except Exception as e:
        print(f"[EDGE FUNCTION] Error: {repr(e)}")
        return False

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

@router.post("/member-status")
async def member_status_webhook(
    request: Request,
    x_supabase_webhook_secret: str = Header(None)
):
    # Verify secret header
    expected_secret = os.getenv("SUPABASE_WEBHOOK_SECRET")
    if expected_secret and x_supabase_webhook_secret != expected_secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autorizado: Firma o secreto inválido"
        )
        
    payload = await request.json()
    record = payload.get("record") or {}
    
    status_val = record.get("status")
    end_date_str = record.get("end_date")
    profile_id = record.get("profile_id")
    
    if not status_val or not profile_id:
        return {"status": "skipped", "reason": "Faltan datos requeridos en el registro"}
        
    # Calculate days remaining
    days_remaining = 0
    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str[:10], "%Y-%m-%d").date()
            days_remaining = (end_date - date.today()).days
        except Exception:
            pass
            
    print(f"[WEBHOOK] status_val: {status_val}")
    print(f"[WEBHOOK] days_remaining: {days_remaining}")
    print(f"[WEBHOOK] end_date_str: {end_date_str}")
    print(f"[WEBHOOK] profile_id: {profile_id}")
    print(f"[WEBHOOK] Condición email: {status_val == 'active' and 0 < days_remaining <= 3}")

    if status_val == "expired":
        member_id = record.get("id")
        if member_id:
            try:
                member_res = supabase_client.table("members").select("*").eq("id", member_id).execute()
                if member_res.data:
                    m_data = member_res.data[0]
                    zkteco_user_id = m_data.get("zkteco_user_id")
                    sn = m_data.get("sn")
                    
                    if zkteco_user_id:
                        full_name = "Miembro"
                        p_res = supabase_client.table("profiles").select("full_name").eq("id", profile_id).execute()
                        if p_res.data:
                            full_name = p_res.data[0].get("full_name", "Miembro")
                            
                        await deactivate_member(
                            member_id=member_id,
                            zkteco_user_id=zkteco_user_id,
                            full_name=full_name,
                            sn=sn,
                            card_no=m_data.get("card_no", "")
                        )
            except Exception as z_err:
                print(f"[ZKTeco] Error al desactivar miembro expirado: {str(z_err)}")
        return {"status": "expired_processed"}

    # Nota: el envío del correo EXPIRATION_WARNING se movió al cron diario
    # /admin/send-expiration-reminders (cron.py), que tiene control de banderas
    # para evitar reenvíos duplicados. Este webhook ya no envía ese correo.

    return {"status": "ok", "message": "Procesado sin envío de email"}
