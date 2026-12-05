import os
import random
import secrets
import string
import time
import logging
import httpx
from datetime import datetime, date, timedelta, timezone
from typing import Optional, List
from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel
from src.infrastructure.supabase import supabase_client
from src.infrastructure.supabase.auth import get_current_user, get_current_user_role
from src.infrastructure.zkteco.tunnel_client import activate_member
from src.domain.member.schemas import GroupPaymentAdminRequest

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin"])

class CreateMemberRequest(BaseModel):
    fullName: str
    email: Optional[str] = None
    phone: Optional[str] = None
    plan: str
    paymentMethod: str
    amount: float
    start_date: Optional[str] = None   # YYYY-MM-DD; si no se envía, usa hoy
    end_date: Optional[str] = None     # YYYY-MM-DD; si no se envía, se calcula por plan
    initial_days_used: Optional[int] = None
    splits: Optional[list[dict]] = None

@router.post("/admin/members/create")
async def create_member(
    data: CreateMemberRequest,
    authorization: Optional[str] = Header(None)
):
    # Validar rol de super_admin o receptionist
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos suficientes para realizar esta acción"
        )
        
    has_real_email = bool(data.email and data.email.strip())

    if not has_real_email:
        if not data.phone or not data.phone.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Si no se proporciona correo, el teléfono es obligatorio"
            )
        member_email = f"sin-correo-{secrets.token_hex(4)}@platinumcenter.local"
    else:
        member_email = data.email.strip()

    try:
        # Generar contraseña temporal segura
        temp_password = "".join(random.choices(string.ascii_letters + string.digits, k=10)) + "Plat*2026"
        
        # 1. Crear el usuario en Supabase Auth
        auth_res = supabase_client.auth.admin.create_user({
            "email": member_email,
            "password": temp_password,
            "email_confirm": True,
            "user_metadata": {
                "full_name": data.fullName,
                "role": "member"
            }
        })
        
        if not auth_res or not auth_res.user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se pudo crear el usuario en Supabase Auth"
            )
            
        user_id = auth_res.user.id
        
        # 2. Crear/Upsert el perfil
        profile_res = supabase_client.table("profiles").upsert({
            "id": user_id,
            "full_name": data.fullName,
            "email": member_email,
            "has_real_email": has_real_email,
            "phone": data.phone,
            "role": "member",
            "created_at": datetime.utcnow().isoformat()
        }).execute()
        
        if not profile_res.data:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se pudo crear el perfil del usuario"
            )
            
        # start_date: usa el enviado por el admin, o hoy si no viene
        if data.start_date:
            try:
                start_date = date.fromisoformat(data.start_date)
            except ValueError:
                raise HTTPException(status_code=400, detail="start_date inválido, usa formato YYYY-MM-DD")
        else:
            start_date = date.today()

        # end_date: usa el enviado por el admin, o calcula por plan
        if data.end_date:
            try:
                end_date = date.fromisoformat(data.end_date)
            except ValueError:
                raise HTTPException(status_code=400, detail="end_date inválido, usa formato YYYY-MM-DD")
        else:
            if data.plan == '1_day':
                end_date = start_date + timedelta(days=1)
            elif data.plan == '15_days':
                end_date = start_date + timedelta(days=30)
            elif data.plan == '1_month':
                end_date = start_date + timedelta(days=30)
            elif data.plan == '1_year':
                end_date = start_date + timedelta(days=365)
            else:
                end_date = start_date + timedelta(days=30)

        start_date_str = start_date.isoformat()
        end_date_str = end_date.isoformat()
        
        # 3. Registrar el miembro
        member_res = supabase_client.table("members").insert({
            "profile_id": user_id,
            "status": "active",
            "plan": data.plan,
            "start_date": start_date_str,
            "end_date": end_date_str,
            "renewal_reminder_sent": False,
            "expiration_day_notified": False
        }).execute()
        
        if not member_res.data:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se pudo registrar la membresía del usuario"
            )
            
        member_data = member_res.data[0]
        
        # Validar split payment si viene
        if data.splits:
            if len(data.splits) < 2:
                raise HTTPException(status_code=400, detail="Un pago dividido requiere al menos 2 métodos")
            splits_total = sum(float(s.get("amount", 0)) for s in data.splits)
            if abs(splits_total - data.amount) > 1:
                raise HTTPException(status_code=400, detail=f"La suma de los pagos divididos ({splits_total}) no coincide con el total ({data.amount})")
            if data.paymentMethod != 'mixed':
                data.paymentMethod = 'mixed'

        # 4. Registrar el pago
        payment_res = supabase_client.table("payments").insert({
            "member_id": member_data["id"],
            "amount": data.amount,
            "method": data.paymentMethod,
            "plan": data.plan,
            "status": "confirmed",
            "plan_start_date": start_date_str,
            "plan_end_date": end_date_str
        }).execute()
        
        # 4.5 Insertar splits si aplica
        if data.splits and payment_res.data:
            payment_id = payment_res.data[0]["id"]
            splits_to_insert = []
            for s in data.splits:
                splits_to_insert.append({
                    "payment_id": payment_id,
                    "method": s["method"],
                    "amount": float(s["amount"])
                })
            supabase_client.table("payment_splits").insert(splits_to_insert).execute()
        
        # 5. Si es plan 15_days, registrar pase diario
        if data.plan == '15_days' and payment_res.data:
            days_used = data.initial_days_used if data.initial_days_used is not None else 0
            if days_used < 0 or days_used > 15:
                raise HTTPException(status_code=400, detail="initial_days_used no puede ser negativo ni mayor a 15")

            # Cerrar cualquier day_pass activo anterior para este member_id
            supabase_client.table("member_day_passes")\
                .update({"status": "exhausted"})\
                .eq("member_id", member_data["id"])\
                .eq("status", "active")\
                .execute()

            supabase_client.table("member_day_passes").insert({
                "member_id": member_data["id"],
                "payment_id": payment_res.data[0]["id"],
                "days_total": 15,
                "days_used": days_used,
                "valid_from": start_date_str,
                "valid_until": end_date_str,
                "status": "active"
            }).execute()
            
        # Generar link de activación y enviar bienvenida solo si hay correo real
        if has_real_email:
            try:
                link_res = supabase_client.auth.admin.generate_link({
                    "type": "recovery",
                    "email": member_email
                })
                recovery_link = link_res.properties.action_link
            except Exception as e:
                print(f"[ADMIN] No se pudo generar link de activación: {str(e)}")
                recovery_link = None

            # Enviar email de bienvenida
            import httpx
            try:
                async with httpx.AsyncClient() as client:
                    await client.post(
                        f"{os.getenv('SUPABASE_URL')}/functions/v1/send-notification",
                        headers={
                            "Authorization": f"Bearer {os.getenv('SUPABASE_SECRET_KEY')}",
                            "Content-Type": "application/json"
                        },
                        json={
                            "type": "WELCOME_NEW_MEMBER",
                            "member_email": member_email,
                            "member_name": data.fullName,
                            "recovery_link": recovery_link,
                            "plan": data.plan
                        },
                        timeout=10.0
                    )
            except Exception as e:
                print(f"[ADMIN] Error al enviar email de bienvenida: {str(e)}")

        return member_data
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al registrar miembro en el servidor: {str(e)}"
        )

class AssignChipRequest(BaseModel):
    member_id: str
    card_no: str
    full_name: str
    zkteco_user_id: Optional[str] = None
    sn: Optional[str] = None
    zkteco_person_id: Optional[str] = None

@router.post("/admin/assign-chip")
async def assign_chip(
    data: AssignChipRequest,
    authorization: Optional[str] = Header(None)
):
    """
    Asigna un chip a un miembro.
    1. Busca el usuario en ZKBioSecurity via Bridge
    2. Si existe: guarda zkteco_person_id y zkteco_user_id en members
    3. Si no existe: crea el usuario en ZKBioSecurity via Bridge
    4. Si el lookup al Bridge falla o el túnel no está disponible:
       - Guarda el comando 'activate' en pending_commands
       - Actualiza card_no y zkteco_user_id en members
       - Retorna {"status": "queued", "found_in_zkteco": false}
    """
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    # Validar que el card_no no esté asignado a otro miembro
    existing = supabase_client.table("members")\
        .select("id, profiles:profile_id(full_name)")\
        .eq("card_no", data.card_no)\
        .neq("id", data.member_id)\
        .execute()

    if existing.data:
        owner_profile = existing.data[0].get("profiles") or {}
        owner_name = owner_profile.get("full_name") or "otro miembro sin nombre registrado"
        raise HTTPException(
            status_code=400,
            detail=f"Este chip ya está asignado a {owner_name}"
        )

    member_res = supabase_client.table("members")\
        .select("zkteco_user_id, zkteco_person_id")\
        .eq("id", data.member_id)\
        .single()\
        .execute()
    
    existing_person_id = member_res.data.get("zkteco_person_id") if member_res.data else None
    existing_zkteco_user_id = member_res.data.get("zkteco_user_id") if member_res.data else None

    gym_tunnel_url = os.getenv("GYM_TUNNEL_URL")
    tunnel_secret = os.getenv("TUNNEL_SECRET")
    
    headers = {
        "Authorization": f"Bearer {tunnel_secret or ''}",
        "X-Tunnel-Secret": tunnel_secret or "",
        "Content-Type": "application/json"
    }

    zkteco_user_id = data.zkteco_user_id or existing_zkteco_user_id or str(int(time.time()))[-6:]
    person_id = None
    bridge_lookup_ok = False
    lookup = {"found": False}

    # 1. Intentar lookup al Bridge
    if gym_tunnel_url:
        try:
            async with httpx.AsyncClient() as client:
                lookup_resp = await client.get(
                    f"{gym_tunnel_url.rstrip('/')}/webhook/lookup-member?card_no={data.card_no}",
                    headers=headers,
                    timeout=10.0
                )
                if lookup_resp.status_code == 200:
                    lookup = lookup_resp.json()
                    bridge_lookup_ok = True
                else:
                    logger.warning(
                        "[ASSIGN-CHIP] Lookup al Bridge falló con status %s: %s",
                        lookup_resp.status_code,
                        lookup_resp.text
                    )
        except Exception as e:
            logger.warning("[ASSIGN-CHIP] Excepción al contactar Bridge: %s", str(e))
    else:
        logger.warning("[ASSIGN-CHIP] GYM_TUNNEL_URL no configurado")

    # 2. Si el lookup al Bridge falló -> guardar activate en pending_commands + actualizar card_no en members
    if not bridge_lookup_ok:
        logger.info("[ASSIGN-CHIP] Bridge no disponible. Guardando activate en pending_commands para miembro %s", data.member_id)
        try:
            supabase_client.table("pending_commands").insert({
                "member_id": data.member_id,
                "action": "activate",
                "card_no": data.card_no,
                "zkteco_user_id": zkteco_user_id,
                "full_name": data.full_name,
                "sn": data.sn or "PLATINUM001",
                "status": "pending",
                "zkteco_person_id": existing_person_id or None
            }).execute()
        except Exception as err:
            logger.error("[ASSIGN-CHIP] Error al insertar en pending_commands: %s", err)

        try:
            supabase_client.table("members")\
                .update({
                    "card_no": data.card_no,
                    "zkteco_user_id": zkteco_user_id
                })\
                .eq("id", data.member_id)\
                .execute()
        except Exception as err:
            logger.error("[ASSIGN-CHIP] Error al actualizar card_no en members: %s", err)

        return {
            "status": "queued",
            "found_in_zkteco": False,
            "zkteco_user_id": zkteco_user_id,
            "zkteco_person_id": None
        }

    # 3. Si el lookup al Bridge respondió:
    if lookup.get("found"):
        # Ya existe en ZKBioSecurity — guardar IDs en Supabase
        person_id = lookup.get("person_id")
        zkteco_user_id = lookup.get("zkteco_user_id") or zkteco_user_id

        update_data = {
            "card_no": data.card_no,
            "zkteco_user_id": zkteco_user_id
        }
        if person_id:
            update_data["zkteco_person_id"] = person_id

        supabase_client.table("members")\
            .update(update_data)\
            .eq("id", data.member_id)\
            .execute()

        return {
            "status": "ok",
            "found_in_zkteco": True,
            "zkteco_user_id": zkteco_user_id,
            "zkteco_person_id": person_id
        }
    else:
        # No existe en ZKBioSecurity — crear vía activate_member (maneja su propio fallback a pending_commands)
        # Si no existe en ZKBio, pasar person_id="" para que Bridge cree persona nueva
        # (distinto de None que significaría "lookup falló, abortar")
        activated = await activate_member(
            member_id=data.member_id,
            card_no=data.card_no,
            zkteco_user_id=zkteco_user_id,
            full_name=data.full_name,
            sn=data.sn,
            person_id=existing_person_id or ""
        )

        update_data = {
            "card_no": data.card_no,
            "zkteco_user_id": zkteco_user_id
        }
        supabase_client.table("members")\
            .update(update_data)\
            .eq("id", data.member_id)\
            .execute()

        return {
            "status": "ok" if activated else "queued",
            "found_in_zkteco": False,
            "zkteco_user_id": zkteco_user_id,
            "zkteco_person_id": None
        }

class ReactivateChipRequest(BaseModel):
    member_id: str

@router.post("/admin/reactivate-chip")
async def reactivate_chip(
    data: ReactivateChipRequest,
    authorization: Optional[str] = Header(None)
):
    # Validar rol de super_admin o receptionist
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos suficientes para realizar esta acción"
        )
        
    try:
        # 1. Buscar card_no, zkteco_user_id, profile_id en la tabla members
        member_res = supabase_client.table("members")\
            .select("card_no, zkteco_user_id, profile_id")\
            .eq("id", data.member_id)\
            .execute()
            
        if not member_res.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Miembro no encontrado"
            )
            
        member_data = member_res.data[0]
        card_no = member_data.get("card_no")
        zkteco_user_id = member_data.get("zkteco_user_id")
        profile_id = member_data.get("profile_id")
        
        if not card_no:
            return {"status": "no_chip", "message": "Sin chip asignado"}
            
        if not zkteco_user_id:
            return {"status": "no_chip", "message": "Sin PIN físico asignado"}
            
        # Buscar el nombre en profiles
        profile_res = supabase_client.table("profiles").select("full_name").eq("id", profile_id).execute()
        full_name = profile_res.data[0]["full_name"] if profile_res.data else "Miembro"
        
        # 2. Llamar a tunnel_client.activate_member(...)
        success = await activate_member(
            member_id=data.member_id,
            card_no=card_no,
            zkteco_user_id=zkteco_user_id,
            full_name=full_name
        )
        
        if success:
            return {"status": "queued"}
        else:
            return {"status": "tunnel_unavailable"}
            
    except HTTPException as he:
        raise he
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error en la reactivación de chip: {str(e)}"
        )


class UpdateMemberRequest(BaseModel):
    status: Optional[str] = None
    plan: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    card_no: Optional[str] = None
    zkteco_user_id: Optional[str] = None
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None


class RegisterPaymentRequest(BaseModel):
    amount: float
    method: str
    plan: str
    profile_id: Optional[str] = None
    start_date: Optional[str] = None   # YYYY-MM-DD; sobreescribe la lógica de renovación
    end_date: Optional[str] = None     # YYYY-MM-DD; sobreescribe el cálculo automático
    initial_days_used: Optional[int] = None
    splits: Optional[list[dict]] = None


@router.put("/admin/members/{member_id}")
async def update_member(
    member_id: str,
    data: UpdateMemberRequest,
    authorization: Optional[str] = Header(None)
):
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    # Obtener profile_id del miembro
    member_res = supabase_client.table("members")\
        .select("profile_id")\
        .eq("id", member_id)\
        .execute()
    
    if not member_res.data:
        raise HTTPException(status_code=404, detail="Miembro no encontrado")
    
    profile_id = member_res.data[0].get("profile_id")
    
    # Actualizar members
    member_updates = {}
    if data.status is not None: member_updates["status"] = data.status
    if data.plan is not None: member_updates["plan"] = data.plan
    if data.start_date is not None: member_updates["start_date"] = data.start_date
    if data.end_date is not None:
        member_updates["end_date"] = data.end_date
        member_updates["renewal_reminder_sent"] = False
        member_updates["expiration_day_notified"] = False
        # Si el admin corrige el end_date a mano a una fecha futura y no mandó
        # status explícito, reactivar — si no, queda con fechas futuras pero
        # status="expired" de un vencimiento anterior, mostrando "VENCIDO" en
        # el detalle del miembro aunque ya esté al día. Si el nuevo end_date
        # sigue en el pasado, no se toca el status (data.status manda si vino).
        if data.status is None:
            try:
                bogota_tz = timezone(timedelta(hours=-5))
                today_bogota = datetime.now(bogota_tz).date()
                if date.fromisoformat(data.end_date) >= today_bogota:
                    member_updates["status"] = "active"
            except ValueError:
                pass
    if data.card_no is not None: member_updates["card_no"] = data.card_no
    if data.zkteco_user_id is not None: member_updates["zkteco_user_id"] = data.zkteco_user_id
    
    if member_updates:
        member_updates["updated_at"] = datetime.now(timezone.utc).isoformat()
        supabase_client.table("members").update(member_updates).eq("id", member_id).execute()
    
    # Actualizar profiles si hay datos de perfil
    profile_updates = {}
    if data.full_name is not None: profile_updates["full_name"] = data.full_name
    if data.email is not None: profile_updates["email"] = data.email
    if data.phone is not None: profile_updates["phone"] = data.phone
    
    if profile_updates and profile_id:
        supabase_client.table("profiles").update(profile_updates).eq("id", profile_id).execute()
    
    return {"status": "ok"}


@router.put("/admin/members/{member_id}/suspend")
async def suspend_member(
    member_id: str,
    authorization: Optional[str] = Header(None)
):
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")
    
    supabase_client.table("members")\
        .update({"status": "suspended", "updated_at": datetime.now(timezone.utc).isoformat()})\
        .eq("id", member_id)\
        .execute()
    
    return {"status": "ok"}


@router.get("/admin/payments")
async def get_payments(
    authorization: Optional[str] = Header(None),
    method: Optional[str] = None,
    date_from: Optional[str] = None,   # YYYY-MM-DD, hora local Bogotá
    date_to: Optional[str] = None,     # YYYY-MM-DD, hora local Bogotá
    page: int = 1,
    page_size: int = 50
):
    """
    Historial general de pagos con datos del miembro y perfil.

    Antes traía la tabla completa en cada carga (sin límite) y el filtro de
    método/fecha se hacía en el navegador. Ahora pagina y filtra en la query,
    mismo patrón que /admin/access-logs.
    """
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    if page < 1:
        page = 1
    if page_size < 1 or page_size > 200:
        page_size = 50

    try:
        query = supabase_client.table("payments").select(
            "*, members(id, profiles:profile_id(full_name, email)), payment_splits(method, amount)",
            count="exact"
        )

        if method:
            query = query.eq("method", method)

        bogota_tz = timezone(timedelta(hours=-5))
        if date_from:
            start_bogota = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=bogota_tz)
            query = query.gte("payment_date", start_bogota.astimezone(timezone.utc).isoformat())
        if date_to:
            end_bogota = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=bogota_tz) + timedelta(days=1) - timedelta(seconds=1)
            query = query.lte("payment_date", end_bogota.astimezone(timezone.utc).isoformat())

        offset = (page - 1) * page_size
        query = query.order("payment_date", desc=True).range(offset, offset + page_size - 1)

        res = query.execute()

        return {
            "payments": res.data or [],
            "total": res.count or 0,
            "page": page,
            "page_size": page_size
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[ADMIN] Error al obtener pagos: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener pagos: {str(e)}"
        )


@router.get("/admin/members")
async def get_members(
    without_chip: bool = False,
    search: Optional[str] = None,
    status_filter: Optional[str] = None,
    page: Optional[int] = None,
    page_size: int = 50,
    authorization: Optional[str] = Header(None)
):
    """
    Listado de miembros con perfil.

    Dos modos, según si se manda `page`:
      - Sin `page` (compatibilidad hacia atrás): devuelve TODO el listado sin
        paginar, igual que antes — lo sigue usando el selector de pago grupal,
        que necesita ver/buscar entre todos los miembros a la vez.
      - Con `page`: pagina y filtra en la base de datos (search por nombre,
        email o chip; status_filter por estado, o 'no_chip' para activos sin
        chip asignado). La usa la vista de listado de Gestión de Miembros,
        que antes traía la tabla completa y filtraba en el navegador.
    """
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    try:
        if page is None:
            query = supabase_client.table("members")\
                .select("*, profiles:profile_id(full_name, email, phone)")

            if without_chip:
                query = query.is_("card_no", "null").eq("status", "active")

            res = query.order("created_at", desc=True).execute()

            return {"members": res.data or []}

        if page < 1:
            page = 1
        if page_size < 1 or page_size > 200:
            page_size = 50

        query = supabase_client.table("members").select(
            "*, profiles:profile_id(full_name, email, phone)",
            count="exact"
        )

        if status_filter == "no_chip":
            query = query.is_("card_no", "null").eq("status", "active")
        elif status_filter:
            query = query.eq("status", status_filter)

        if search and search.strip():
            term = f"%{search.strip()}%"
            # members no tiene nombre/email propios (viven en profiles), así que
            # primero se resuelven los perfiles que matchean y se combinan con
            # el filtro directo por card_no en una sola query a members.
            profile_matches = supabase_client.table("profiles")\
                .select("id")\
                .or_(f"full_name.ilike.{term},email.ilike.{term}")\
                .limit(500)\
                .execute()
            profile_ids = [p["id"] for p in (profile_matches.data or [])]

            if profile_ids:
                ids_str = ",".join(profile_ids)
                query = query.or_(f"card_no.ilike.{term},profile_id.in.({ids_str})")
            else:
                query = query.ilike("card_no", term)

        offset = (page - 1) * page_size
        query = query.order("created_at", desc=True).range(offset, offset + page_size - 1)

        res = query.execute()

        # Conteo de "sin chip" independiente de la paginación/filtro actual,
        # para que el badge en la UI no dependa de qué página esté cargada.
        no_chip_res = supabase_client.table("members")\
            .select("id", count="exact")\
            .is_("card_no", "null")\
            .eq("status", "active")\
            .limit(1)\
            .execute()

        return {
            "members": res.data or [],
            "total": res.count or 0,
            "page": page,
            "page_size": page_size,
            "without_chip_count": no_chip_res.count or 0
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[ADMIN] Error al obtener miembros: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener miembros: {str(e)}"
        )


@router.get("/admin/members/search")
async def search_members_and_profiles(
    q: str,
    authorization: Optional[str] = Header(None)
):
    """
    Busca miembros y perfiles por nombre o email.
    Incluye perfiles sin membresía asociada (member_id será null).
    """
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    if not q or len(q.strip()) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El término de búsqueda debe tener al menos 2 caracteres"
        )

    try:
        # Buscar en profiles por full_name o email
        query_term = f"%{q}%"
        profiles_res = supabase_client.table("profiles")\
            .select("id, full_name, email, phone")\
            .or_(f"full_name.ilike.{query_term},email.ilike.{query_term}")\
            .limit(50)\
            .execute()

        # Buscar también por número de chip (card_no), independiente del nombre/email.
        # Hay miembros sin correo (pagan en efectivo, nunca registran email) donde buscar
        # solo por nombre puede ser ambiguo — el chip es el identificador inequívoco.
        card_match_members_res = supabase_client.table("members")\
            .select("id, profile_id, status, plan, card_no, zkteco_user_id, end_date")\
            .ilike("card_no", query_term)\
            .limit(50)\
            .execute()
        card_match_members = card_match_members_res.data or []

        profile_ids = {p.get("id") for p in (profiles_res.data or [])}
        # Perfiles encontrados por chip que no vinieron ya por nombre/email
        extra_profile_ids = {m["profile_id"] for m in card_match_members if m.get("profile_id") not in profile_ids}

        profiles_data = list(profiles_res.data or [])
        if extra_profile_ids:
            extra_profiles_res = supabase_client.table("profiles")\
                .select("id, full_name, email, phone")\
                .in_("id", list(extra_profile_ids))\
                .execute()
            profiles_data.extend(extra_profiles_res.data or [])

        if not profiles_data:
            return {"results": []}

        # Traer todos los miembros asociados a estos perfiles en una sola consulta
        # (antes: 1 query por perfil dentro de un loop — N+1 y lento en la búsqueda)
        all_profile_ids = [p.get("id") for p in profiles_data]
        members_res = supabase_client.table("members")\
            .select("id, profile_id, status, plan, card_no, zkteco_user_id, end_date")\
            .in_("profile_id", all_profile_ids)\
            .execute()

        members_by_profile = {m["profile_id"]: m for m in (members_res.data or [])}

        results = []
        for profile in profiles_data:
            profile_id = profile.get("id")
            member_data = members_by_profile.get(profile_id)

            results.append({
                "profile_id": profile_id,
                "full_name": profile.get("full_name"),
                "email": profile.get("email"),
                "phone": profile.get("phone"),
                "member_id": member_data.get("id") if member_data else None,
                "member_status": member_data.get("status") if member_data else None,
                "member_plan": member_data.get("plan") if member_data else None,
                "card_no": member_data.get("card_no") if member_data else None,
                "end_date": member_data.get("end_date") if member_data else None
            })

        return {"results": results}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[ADMIN] Error al buscar miembros/perfiles: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al buscar: {str(e)}"
        )


@router.get("/admin/members/{member_id}")
async def get_member_detail(
    member_id: str,
    authorization: Optional[str] = Header(None)
):
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")
    
    # member + profile
    member_res = supabase_client.table("members")\
        .select("*, profiles:profile_id(full_name, email, phone)")\
        .eq("id", member_id)\
        .execute()
    
    if not member_res.data:
        raise HTTPException(status_code=404, detail="Miembro no encontrado")
    
    member = member_res.data[0]
    
    # payments
    payments_res = supabase_client.table("payments")\
        .select("id, amount, method, plan, status, payment_date, plan_start_date, plan_end_date, payment_splits(method, amount)")\
        .eq("member_id", member_id)\
        .order("payment_date", desc=True)\
        .execute()
    
    # day_pass más reciente
    day_pass_res = supabase_client.table("member_day_passes")\
        .select("id, days_used, days_total, status, valid_from, valid_until")\
        .eq("member_id", member_id)\
        .order("created_at", desc=True)\
        .limit(1)\
        .execute()
    
    dp = day_pass_res.data[0] if day_pass_res.data else None

    return {
        "member": member,
        "payments": payments_res.data or [],
        "day_pass": dp,
        "dayPass": dp
    }


@router.post("/admin/members/{member_id}/payments")
async def register_payment(
    member_id: str,
    data: RegisterPaymentRequest,
    authorization: Optional[str] = Header(None)
):
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    admin_user = get_current_user(authorization)
    admin_user_id = admin_user["id"] if admin_user else None

    # Si no hay member_id en la URL pero sí profile_id, reutilizar el miembro
    # existente para ese perfil si ya hay uno, o crearlo si no existe.
    # (Evita duplicados cuando el miembro ya tiene una fila "members" creada
    # previamente, por ejemplo por un intento de pago con Bold.)
    actual_member_id = member_id
    if member_id == "new" and data.profile_id:
        try:
            existing_res = supabase_client.table("members")\
                .select("id")\
                .eq("profile_id", data.profile_id)\
                .limit(1)\
                .execute()

            if existing_res.data:
                actual_member_id = existing_res.data[0]["id"]
                logger.info(f"[ADMIN] Reutilizando miembro existente para profile_id={data.profile_id}: {actual_member_id}")
            else:
                logger.info(f"[ADMIN] Creando miembro para profile_id={data.profile_id}")
                member_create_res = supabase_client.table("members").insert({
                    "profile_id": data.profile_id,
                    "status": "active"
                }).execute()

                if not member_create_res.data:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="No se pudo crear el miembro automáticamente"
                    )

                actual_member_id = member_create_res.data[0].get("id")
                logger.info(f"[ADMIN] Miembro creado exitosamente: {actual_member_id}")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[ADMIN] Error al crear/reutilizar miembro: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error al crear miembro: {str(e)}"
            )

    # 1. Obtener duración del plan
    plan_res = supabase_client.table("plans")\
        .select("duration_days, slug")\
        .eq("slug", data.plan)\
        .execute()

    if not plan_res.data:
        # Fallback si se envía el UUID en lugar del slug
        plan_res = supabase_client.table("plans")\
            .select("duration_days, slug")\
            .eq("id", data.plan)\
            .execute()

    if not plan_res.data:
        raise HTTPException(status_code=404, detail=f"Plan '{data.plan}' no encontrado")

    plan_info = plan_res.data[0]
    duration_days = plan_info.get("duration_days") or 30
    plan_slug = plan_info.get("slug") or data.plan

    # 2. Obtener estado actual del miembro
    member_res = supabase_client.table("members")\
        .select("status, end_date, plan")\
        .eq("id", actual_member_id)\
        .execute()

    if not member_res.data:
        raise HTTPException(status_code=404, detail="Miembro no encontrado")

    member = member_res.data[0]
    
    # 3. Calcular fechas
    bogota_tz = timezone(timedelta(hours=-5))
    now = datetime.now(bogota_tz)

    # Si el admin envió fechas manuales, usarlas directamente
    if data.start_date or data.end_date:
        try:
            start_date = date.fromisoformat(data.start_date).isoformat() if data.start_date else now.date().isoformat()
            end_date = date.fromisoformat(data.end_date).isoformat() if data.end_date else (date.fromisoformat(start_date) + timedelta(days=duration_days)).isoformat()
        except ValueError:
            raise HTTPException(status_code=400, detail="Formato de fecha inválido, usa YYYY-MM-DD")
    elif member.get("status") == "active" and member.get("end_date"):
        # Renovación anticipada / plan programado: empieza desde donde
        # termina el plan actual — pase a ser el MISMO plan (renovar otro
        # mes) o uno DISTINTO (ej. tiene 15_days activo y paga semestral de
        # una vez para que entre en vigencia cuando se le acabe el actual).
        # Esto queda marcado como activación futura (is_future_activation)
        # y el plan nuevo no se aplica todavía — sigue corriendo con el plan
        # viejo mientras tanto. El swap real pasa en uno de dos lugares:
        # - por fecha: el cron activate_scheduled_memberships (cron.py)
        # - por agotar días consumibles antes de esa fecha: el check de
        #   pago programado dentro de /access-event (zkteco.py), que aplica
        #   el pago pendiente apenas se agota el pase de 15_days en vez de
        #   esperar a que llegue la fecha.
        #
        # Si el end_date guardado ya quedó en el pasado (ej. status="active"
        # desatrasado porque el cron de expiración no ha corrido todavía, o
        # se corrigió a mano), sumarle los días desde ahí produce un "mes
        # nuevo" que ya casi está vencido de entrada. En ese caso se calcula
        # igual que a alguien sin membresía activa: desde hoy.
        try:
            current_end = datetime.fromisoformat(member["end_date"])
            if current_end.tzinfo is None:
                current_end = current_end.replace(tzinfo=bogota_tz)
            if current_end.date() >= now.date():
                start_date = current_end.date().isoformat()
                end_date = (current_end + timedelta(days=duration_days)).date().isoformat()
            else:
                start_date = now.date().isoformat()
                end_date = (now + timedelta(days=duration_days)).date().isoformat()
        except Exception:
            start_date = now.date().isoformat()
            end_date = (now + timedelta(days=duration_days)).date().isoformat()
    else:
        start_date = now.date().isoformat()
        end_date = (now + timedelta(days=duration_days)).date().isoformat()
    
    # 3.5 Determinar si la activación es futura
    bogota_today = now.date()
    is_future_activation = date.fromisoformat(start_date) > bogota_today

    current_status = member.get("status")
    current_end_date = member.get("end_date")
    has_ongoing_access = bool(
        is_future_activation and current_status == "active" and current_end_date and
        date.fromisoformat(current_end_date) >= bogota_today
    )

    # 3.6 Guardia: no permitir un segundo pago programado mientras hay uno pendiente
    if is_future_activation:
        pending_res = supabase_client.table("payments")\
            .select("id, plan_start_date")\
            .eq("member_id", actual_member_id)\
            .eq("activation_applied", False)\
            .execute()
        if pending_res.data:
            pending = pending_res.data[0]
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Ya existe un pago con activación programada pendiente para este miembro "
                    f"(inicia {pending['plan_start_date']}). Espera a que se aplique o corrígelo "
                    f"manualmente antes de registrar uno nuevo."
                )
            )

    # Validar split payment si viene
    if data.splits:
        if len(data.splits) < 2:
            raise HTTPException(status_code=400, detail="Un pago dividido requiere al menos 2 métodos")
        splits_total = sum(float(s.get("amount", 0)) for s in data.splits)
        if abs(splits_total - data.amount) > 1:
            raise HTTPException(status_code=400, detail="La suma de los métodos no coincide con el monto total")
        for s in data.splits:
            if s.get("method") not in ("cash", "nequi", "daviplata", "other"):
                raise HTTPException(status_code=400, detail=f"Método inválido en split: {s.get('method')}")

    # 4. Registrar pago
    payment_res = supabase_client.table("payments").insert({
        "member_id": actual_member_id,
        "amount": data.amount,
        "method": "mixed" if data.splits else data.method,
        "plan": plan_slug,
        "status": "confirmed",
        "registered_by": admin_user_id,
        "plan_start_date": start_date,
        "plan_end_date": end_date,
        "activation_applied": not is_future_activation
    }).execute()

    if not payment_res.data:
        raise HTTPException(status_code=500, detail="Error al registrar pago en base de datos")

    payment = payment_res.data[0]

    # Insertar el detalle del split si aplica
    if data.splits:
        supabase_client.table("payment_splits").insert([
            {
                "payment_id": payment["id"],
                "method": s["method"],
                "amount": s["amount"]
            }
            for s in data.splits
        ]).execute()

    # 5. Actualizar member — SOLO si la activación NO es futura
    if not is_future_activation:
        supabase_client.table("members").update({
            "status": "active",
            "plan": plan_slug,
            "start_date": start_date,
            "end_date": end_date,
            "updated_at": now.isoformat(),
            "renewal_reminder_sent": False,
            "expiration_day_notified": False
        }).eq("id", actual_member_id).execute()

    # 6. Si plan 15_days: cerrar day_passes previos + crear nuevo — SOLO si not is_future_activation
    if not is_future_activation and plan_slug == "15_days":
        valid_until = (now + timedelta(days=30)).date().isoformat()
        days_used = data.initial_days_used if data.initial_days_used is not None else 0
        if days_used < 0 or days_used > 15:
            raise HTTPException(status_code=400, detail="initial_days_used no puede ser negativo ni mayor a 15")

        supabase_client.table("member_day_passes")\
            .update({"status": "exhausted"})\
            .eq("member_id", actual_member_id)\
            .eq("status", "active")\
            .execute()

        supabase_client.table("member_day_passes").insert({
            "member_id": actual_member_id,
            "payment_id": payment["id"],
            "days_total": 15,
            "days_used": days_used,
            "valid_from": start_date,
            "valid_until": valid_until,
            "status": "active"
        }).execute()
    elif not is_future_activation and plan_slug != "15_days":
        # Cambio de plan DESDE 15_days hacia otro plan: cerrar cualquier
        # day_pass que haya quedado activo, para que no quede flotando un
        # pase "active" que pueda reactivarse solo si el plan se revierte
        # más adelante. zkteco.py solo mira el day_pass cuando members.plan
        # == "15_days", así que esto es un cierre defensivo, no estrictamente
        # necesario para el bug de hoy, pero evita que quede un cabo suelto.
        supabase_client.table("member_day_passes")\
            .update({"status": "exhausted"})\
            .eq("member_id", actual_member_id)\
            .eq("status", "active")\
            .execute()

    # 7. Reactivar chip (no bloqueante) — SOLO si la activación NO es futura
    if not is_future_activation:
        try:
            member_full = supabase_client.table("members")\
                .select("card_no, zkteco_user_id, profile_id")\
                .eq("id", actual_member_id)\
                .execute()
            
            if member_full.data and member_full.data[0].get("card_no"):
                m = member_full.data[0]
                profile = supabase_client.table("profiles")\
                    .select("full_name")\
                    .eq("id", m["profile_id"])\
                    .execute()
                full_name = profile.data[0]["full_name"] if profile.data else "Miembro"
                
                await activate_member(
                    member_id=actual_member_id,
                    card_no=m["card_no"],
                    zkteco_user_id=m["zkteco_user_id"],
                    full_name=full_name
                )
        except Exception as e:
            logger.warning(f"[PAYMENT] No se pudo reactivar chip: {e}")
    
    return {
        "status": "ok",
        "payment_id": payment["id"],
        "plan_start_date": start_date,
        "plan_end_date": end_date,
        "is_future_activation": is_future_activation,
        "current_access_active": has_ongoing_access,
        "current_access_until": member.get("end_date") if has_ongoing_access else None
    }


class UpdateScheduledPaymentRequest(BaseModel):
    start_date: str   # YYYY-MM-DD, obligatorio
    end_date: str     # YYYY-MM-DD, obligatorio


@router.put("/admin/payments/{payment_id}/schedule")
async def update_scheduled_payment(
    payment_id: str,
    data: UpdateScheduledPaymentRequest,
    authorization: Optional[str] = Header(None)
):
    """
    Permite corregir las fechas de un pago con activación programada
    (activation_applied=false) ANTES de que el cron lo aplique. No se puede
    editar un pago ya aplicado — para eso hay que corregir `members` directo.
    """
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    payment_res = supabase_client.table("payments")\
        .select("id, activation_applied")\
        .eq("id", payment_id)\
        .execute()

    if not payment_res.data:
        raise HTTPException(status_code=404, detail="Pago no encontrado")

    if payment_res.data[0].get("activation_applied") is True:
        raise HTTPException(
            status_code=400,
            detail="Este pago ya fue aplicado (la membresía ya está activa). No se puede editar su fecha programada."
        )

    try:
        new_start = date.fromisoformat(data.start_date)
        new_end = date.fromisoformat(data.end_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Formato de fecha inválido, usa YYYY-MM-DD")

    if new_end <= new_start:
        raise HTTPException(status_code=400, detail="La fecha de vencimiento debe ser posterior a la fecha de inicio")

    bogota_tz = timezone(timedelta(hours=-5))
    bogota_today = datetime.now(bogota_tz).date()
    if new_start <= bogota_today:
        raise HTTPException(
            status_code=400,
            detail="La nueva fecha de inicio debe seguir siendo futura. Si ya debe iniciar hoy, corrige el pago manualmente con el arquitecto."
        )

    supabase_client.table("payments").update({
        "plan_start_date": new_start.isoformat(),
        "plan_end_date": new_end.isoformat()
    }).eq("id", payment_id).execute()


class CorrectAppliedPaymentRequest(BaseModel):
    plan: str                      # slug o id del plan correcto
    amount: Optional[float] = None # si también se cobró mal, corrige el monto


@router.put("/admin/payments/{payment_id}/correct-plan")
async def correct_applied_payment_plan(
    payment_id: str,
    data: CorrectAppliedPaymentRequest,
    authorization: Optional[str] = Header(None)
):
    """
    Corrige el PLAN de un pago que ya se aplicó (ej. el admin seleccionó
    "1_month" por error cuando el cliente pagó "15_days"). No existía
    ninguna forma de arreglar esto -- /schedule explícitamente rechaza
    pagos ya aplicados, y no hay otro endpoint que toque payments.plan.

    Solo corrige el pago que es AHORITA el plan vigente del miembro (misma
    plan_start_date que members.start_date) -- si ya hay un pago posterior
    que lo reemplazó, se rechaza con un mensaje claro en vez de pisar un
    estado que ya avanzó.

    Mantiene la MISMA fecha de inicio (el día real que se registró el
    pago) y recalcula el fin según la duración del plan correcto. Ajusta
    member_day_passes: cierra el pase viejo si se sale de "15_days", crea
    uno nuevo si se entra a "15_days".
    """
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    payment_res = supabase_client.table("payments")\
        .select("id, member_id, plan, amount, plan_start_date, plan_end_date, activation_applied")\
        .eq("id", payment_id)\
        .execute()

    if not payment_res.data:
        raise HTTPException(status_code=404, detail="Pago no encontrado")

    payment = payment_res.data[0]

    if payment.get("activation_applied") is not True:
        raise HTTPException(
            status_code=400,
            detail="Este pago todavía no se aplicó (sigue programado) -- usa PUT /admin/payments/{id}/schedule para corregirlo."
        )

    old_plan_slug = payment.get("plan")
    member_id = payment["member_id"]

    # Resolver el plan nuevo (slug o uuid, igual que en register_payment)
    plan_res = supabase_client.table("plans")\
        .select("duration_days, slug")\
        .eq("slug", data.plan)\
        .execute()
    if not plan_res.data:
        plan_res = supabase_client.table("plans")\
            .select("duration_days, slug")\
            .eq("id", data.plan)\
            .execute()
    if not plan_res.data:
        raise HTTPException(status_code=404, detail=f"Plan '{data.plan}' no encontrado")

    plan_info = plan_res.data[0]
    new_duration_days = plan_info.get("duration_days") or 30
    new_plan_slug = plan_info.get("slug") or data.plan

    if new_plan_slug == old_plan_slug:
        raise HTTPException(status_code=400, detail="El plan corregido es igual al que ya tiene -- no hay nada que cambiar")

    # Guardia: este pago debe seguir siendo el plan VIGENTE del miembro.
    # Si members.start_date ya no coincide con el de este pago, algo más
    # reciente lo reemplazó -- no se debe pisar ese estado a ciegas.
    member_res = supabase_client.table("members")\
        .select("plan, status, start_date, end_date, card_no, zkteco_user_id, profile_id")\
        .eq("id", member_id)\
        .execute()
    if not member_res.data:
        raise HTTPException(status_code=404, detail="Miembro no encontrado")
    member = member_res.data[0]

    if member.get("plan") != old_plan_slug or member.get("start_date") != payment.get("plan_start_date"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Este pago ya no refleja el plan vigente del miembro (algo más "
                "reciente lo reemplazó desde entonces) -- corregirlo ahora pisaría "
                "ese estado. Si de verdad hay que arreglarlo, hazlo manualmente en "
                "la base de datos con cuidado, no con este endpoint."
            )
        )

    # Recalcular fechas: MISMA fecha de inicio, nueva duración
    new_start_date = payment["plan_start_date"]
    new_end_date = (date.fromisoformat(new_start_date) + timedelta(days=new_duration_days)).isoformat()

    bogota_tz = timezone(timedelta(hours=-5))
    now = datetime.now(bogota_tz)

    update_payment = {"plan": new_plan_slug, "plan_end_date": new_end_date}
    if data.amount is not None:
        update_payment["amount"] = data.amount
    supabase_client.table("payments").update(update_payment).eq("id", payment_id).execute()

    supabase_client.table("members").update({
        "plan": new_plan_slug,
        "end_date": new_end_date,
        "updated_at": now.isoformat()
    }).eq("id", member_id).execute()

    if old_plan_slug == "15_days" and new_plan_slug != "15_days":
        # Salió de 15_days: cerrar el day_pass que había quedado de este pago
        supabase_client.table("member_day_passes")\
            .update({"status": "exhausted"})\
            .eq("member_id", member_id)\
            .eq("payment_id", payment_id)\
            .eq("status", "active")\
            .execute()
    elif old_plan_slug != "15_days" and new_plan_slug == "15_days":
        # Entró a 15_days: crear el day_pass que debió crearse desde el inicio
        supabase_client.table("member_day_passes").insert({
            "member_id": member_id,
            "payment_id": payment_id,
            "days_total": 15,
            "days_used": 0,
            "valid_from": new_start_date,
            "valid_until": new_end_date,
            "status": "active"
        }).execute()

    return {
        "status": "ok",
        "payment_id": payment_id,
        "old_plan": old_plan_slug,
        "new_plan": new_plan_slug,
        "plan_start_date": new_start_date,
        "plan_end_date": new_end_date
    }

    return {"status": "ok", "plan_start_date": new_start.isoformat(), "plan_end_date": new_end.isoformat()}


@router.post("/admin/members/group-payment")
async def register_group_payment(
    data: GroupPaymentAdminRequest,
    authorization: Optional[str] = Header(None)
):
    """Registra un pago grupal manual y activa el plan mensual para todos los miembros incluidos."""
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    total_members = len(data.member_ids)
    if total_members < 2:
        raise HTTPException(status_code=400, detail="Un pago grupal requiere al menos 2 miembros")

    pricing_res = (
        supabase_client.table("plan_group_pricing")
        .select("price_per_person")
        .eq("active", True)
        .lte("min_members", total_members)
        .gte("max_members", total_members)
        .execute()
    )

    if not pricing_res.data:
        raise HTTPException(status_code=400, detail="No hay precio grupal configurado para esa cantidad de miembros")

    price_per_person = float(pricing_res.data[0]["price_per_person"])

    admin_user = get_current_user(authorization)
    admin_user_id = admin_user["id"] if admin_user else None

    bogota_tz = timezone(timedelta(hours=-5))
    now = datetime.now(bogota_tz)
    duration_days = 30

    plan_res = (
        supabase_client.table("plans")
        .select("duration_days, slug")
        .eq("slug", data.plan_slug)
        .execute()
    )
    if plan_res.data:
        duration_days = plan_res.data[0].get("duration_days") or 30

    for mid in data.member_ids:
        member_res = supabase_client.table("members").select("status, end_date").eq("id", mid).execute()
        member_info = member_res.data[0] if member_res.data else {}

        if member_info.get("status") == "active" and member_info.get("end_date"):
            # Mismo criterio que en register_payment: solo extender desde el
            # end_date guardado si ese plan todavía no venció.
            try:
                current_end = datetime.fromisoformat(member_info["end_date"])
                if current_end.tzinfo is None:
                    current_end = current_end.replace(tzinfo=bogota_tz)
                if current_end.date() >= now.date():
                    start_date = current_end.date().isoformat()
                    end_date = (current_end + timedelta(days=duration_days)).date().isoformat()
                else:
                    start_date = now.date().isoformat()
                    end_date = (now + timedelta(days=duration_days)).date().isoformat()
            except Exception:
                start_date = now.date().isoformat()
                end_date = (now + timedelta(days=duration_days)).date().isoformat()
        else:
            start_date = now.date().isoformat()
            end_date = (now + timedelta(days=duration_days)).date().isoformat()

        supabase_client.table("payments").insert({
            "member_id": mid,
            "amount": price_per_person,
            "method": data.method,
            "plan": data.plan_slug,
            "status": "confirmed",
            "registered_by": admin_user_id,
            "plan_start_date": start_date,
            "plan_end_date": end_date
        }).execute()

        supabase_client.table("members").update({
            "status": "active",
            "plan": data.plan_slug,
            "start_date": start_date,
            "end_date": end_date,
            "updated_at": now.isoformat(),
            "renewal_reminder_sent": False,
            "expiration_day_notified": False
        }).eq("id", mid).execute()

        try:
            member_full = (
                supabase_client.table("members")
                .select("card_no, zkteco_user_id, profile_id")
                .eq("id", mid)
                .execute()
            )
            if member_full.data and member_full.data[0].get("card_no"):
                m_item = member_full.data[0]
                prof = supabase_client.table("profiles").select("full_name").eq("id", m_item["profile_id"]).execute()
                fname = prof.data[0]["full_name"] if prof.data else "Miembro"
                await activate_member(
                    member_id=mid,
                    card_no=m_item["card_no"],
                    zkteco_user_id=m_item["zkteco_user_id"],
                    full_name=fname
                )
        except Exception as e:
            logger.warning(f"[GROUP PAYMENT] No se pudo reactivar chip para {mid}: {e}")

    return {
        "status": "ok",
        "total_members": total_members,
        "price_per_person": price_per_person,
        "total_amount": price_per_person * total_members
    }


# ----------------------------------------------------
# ADMIN PLANS
# ----------------------------------------------------
class PlanRequest(BaseModel):
    name: Optional[str] = None
    slug: Optional[str] = None
    price: Optional[float] = None
    duration: Optional[str] = None
    duration_days: Optional[int] = None
    description: Optional[str] = None
    active: Optional[bool] = None
    is_active: Optional[bool] = None


@router.get("/admin/plans")
async def get_plans(authorization: Optional[str] = Header(None)):
    """Devuelve todos los planes ordenados por precio ascendente para gestión administrativa."""
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permisos")
    
    try:
        res = supabase_client.table("plans")\
            .select("*")\
            .order("price", desc=False)\
            .execute()
        return {"plans": res.data or []}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[ADMIN] Error al consultar planes: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener planes: {str(e)}"
        )


@router.post("/admin/plans")
async def create_plan(data: PlanRequest, authorization: Optional[str] = Header(None)):
    """Crea un nuevo plan (solo super_admin)."""
    role = get_current_user_role(authorization)
    if role != "super_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permisos")
    
    try:
        plan_dict = {k: v for k, v in data.model_dump().items() if v is not None}
        if "is_active" in plan_dict and "active" not in plan_dict:
            plan_dict["active"] = plan_dict.pop("is_active")
        elif "is_active" in plan_dict:
            plan_dict.pop("is_active")
            
        res = supabase_client.table("plans").insert(plan_dict).execute()
        if not res.data:
            raise HTTPException(status_code=500, detail="Error al crear plan en base de datos")
        return {"plan": res.data[0]}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[ADMIN] Error al crear plan: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al crear plan: {str(e)}"
        )


@router.put("/admin/plans/{plan_id}")
async def update_plan(plan_id: str, data: PlanRequest, authorization: Optional[str] = Header(None)):
    """Actualiza un plan existente (solo super_admin)."""
    role = get_current_user_role(authorization)
    if role != "super_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permisos")
    
    try:
        plan_dict = {k: v for k, v in data.model_dump().items() if v is not None}
        if "is_active" in plan_dict and "active" not in plan_dict:
            plan_dict["active"] = plan_dict.pop("is_active")
        elif "is_active" in plan_dict:
            plan_dict.pop("is_active")
            
        res = supabase_client.table("plans").update(plan_dict).eq("id", plan_id).execute()
        return {"status": "ok", "plan": res.data[0] if res.data else None}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[ADMIN] Error al actualizar plan: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al actualizar plan: {str(e)}"
        )


# ----------------------------------------------------
# ADMIN GROUP PRICING
# ----------------------------------------------------
class GroupPricingRequest(BaseModel):
    min_members: Optional[int] = None
    max_members: Optional[int] = None
    price_per_person: Optional[float] = None
    active: Optional[bool] = None
    plan_slug: Optional[str] = None


@router.get("/admin/group-pricing")
async def get_group_pricing(authorization: Optional[str] = Header(None)):
    """Obtiene la configuración de precios grupales."""
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permisos")
    
    try:
        res = supabase_client.table("plan_group_pricing")\
            .select("*")\
            .order("min_members", desc=False)\
            .execute()
        return {"pricing": res.data or []}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[ADMIN] Error al consultar precios grupales: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener precios grupales: {str(e)}"
        )


@router.post("/admin/group-pricing")
async def create_group_pricing(data: GroupPricingRequest, authorization: Optional[str] = Header(None)):
    """Crea un nuevo rango de precio grupal (solo super_admin)."""
    role = get_current_user_role(authorization)
    if role != "super_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permisos")
    
    try:
        pricing_dict = {k: v for k, v in data.model_dump().items() if v is not None}
        if "plan_slug" in pricing_dict:
            plan_slug = pricing_dict.pop("plan_slug")
            if plan_slug:
                p_res = supabase_client.table("plans").select("id").eq("slug", plan_slug).execute()
                if p_res.data:
                    pricing_dict["plan_id"] = p_res.data[0]["id"]
        
        res = supabase_client.table("plan_group_pricing").insert(pricing_dict).execute()
        if not res.data:
            raise HTTPException(status_code=500, detail="Error al crear precio grupal")
        return {"pricing": res.data[0]}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[ADMIN] Error al crear precio grupal: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al crear precio grupal: {str(e)}"
        )


@router.put("/admin/group-pricing/{pricing_id}")
async def update_group_pricing(pricing_id: str, data: GroupPricingRequest, authorization: Optional[str] = Header(None)):
    """Actualiza un rango de precio grupal existente (solo super_admin)."""
    role = get_current_user_role(authorization)
    if role != "super_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permisos")
    
    try:
        updates = {k: v for k, v in data.model_dump().items() if v is not None}
        if "plan_slug" in updates:
            plan_slug = updates.pop("plan_slug")
            if plan_slug:
                p_res = supabase_client.table("plans").select("id").eq("slug", plan_slug).execute()
                if p_res.data:
                    updates["plan_id"] = p_res.data[0]["id"]

        res = supabase_client.table("plan_group_pricing")\
            .update(updates)\
            .eq("id", pricing_id)\
            .execute()
        return {"status": "ok", "pricing": res.data[0] if res.data else None}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[ADMIN] Error al actualizar precio grupal: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al actualizar precio grupal: {str(e)}"
        )


# ----------------------------------------------------
# ADMIN COMMUNICATIONS
# ----------------------------------------------------
@router.get("/admin/communications")
async def get_communications(authorization: Optional[str] = Header(None)):
    """Historial de comunicados enviados con el perfil del emisor."""
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sin permisos")
    
    try:
        res = supabase_client.table("communications")\
            .select("*, sent_by_profile:profiles!communications_sent_by_fkey(full_name)")\
            .order("sent_at", desc=True)\
            .execute()
        return {"communications": res.data or []}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("[ADMIN] Error al consultar comunicaciones: %s", str(e), exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al obtener comunicaciones: {str(e)}"
        )


class UpdateDayPassRequest(BaseModel):
    days_used: int

@router.put("/admin/members/{member_id}/day-pass")
async def update_member_day_pass(
    member_id: str,
    data: UpdateDayPassRequest,
    authorization: Optional[str] = Header(None)
):
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    if data.days_used < 0:
        raise HTTPException(status_code=400, detail="days_used no puede ser negativo")

    day_pass_res = supabase_client.table("member_day_passes")\
        .select("id, days_total")\
        .eq("member_id", member_id)\
        .eq("status", "active")\
        .execute()

    if not day_pass_res.data:
        raise HTTPException(status_code=404, detail="No hay un day pass activo para este miembro")

    day_pass = day_pass_res.data[0]
    days_total = day_pass.get("days_total", 15)

    if data.days_used > days_total:
        raise HTTPException(status_code=400, detail=f"days_used no puede ser mayor a {days_total}")

    update_res = supabase_client.table("member_day_passes")\
        .update({"days_used": data.days_used})\
        .eq("id", day_pass["id"])\
        .execute()

    return {"status": "ok", "day_pass": update_res.data[0] if update_res.data else None}


@router.get("/admin/access-logs")
async def list_access_logs(
    authorization: Optional[str] = Header(None),
    card_no: Optional[str] = None,
    name: Optional[str] = None,
    event_type: Optional[str] = None,
    date_from: Optional[str] = None,   # YYYY-MM-DD
    date_to: Optional[str] = None,     # YYYY-MM-DD
    page: int = 1,
    page_size: int = 50
):
    """
    Vista de ingresos: muestra lo que el inBio reportó vía el Bridge, con filtros
    por card_no, nombre, tipo de evento y rango de fechas. Pensado para monitorear
    si la comunicación inBio <-> Bridge <-> app está funcionando (eventos 'unknown'
    son swipes que no matchearon con ningún miembro registrado en la app).
    """
    role = get_current_user_role(authorization)
    if role not in ["super_admin", "receptionist"]:
        raise HTTPException(status_code=403, detail="Sin permisos")

    if page < 1:
        page = 1
    if page_size < 1 or page_size > 200:
        page_size = 50

    query = supabase_client.table("access_logs").select(
        "id, member_id, card_no, event_type, timestamp, raw_payload, created_at",
        count="exact"
    )

    bogota_tz = timezone(timedelta(hours=-5))

    if card_no:
        query = query.eq("card_no", card_no)
    if event_type:
        query = query.eq("event_type", event_type)
    if date_from:
        start_bogota = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=bogota_tz)
        query = query.gte("timestamp", start_bogota.astimezone(timezone.utc).isoformat())
    if date_to:
        end_bogota = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=bogota_tz) + timedelta(days=1) - timedelta(seconds=1)
        query = query.lte("timestamp", end_bogota.astimezone(timezone.utc).isoformat())

    # El filtro por nombre no es una columna de access_logs (vive en profiles),
    # así que se resuelve primero a member_id's y se aplica ANTES de pedir el
    # conteo/paginación — si se filtrara después (en Python, sobre la página ya
    # recortada), total/range quedarían calculados sobre TODAS las filas sin
    # filtrar por nombre, dando una paginación que no corresponde a lo mostrado.
    if name and name.strip():
        name_term = f"%{name.strip()}%"
        profile_matches = supabase_client.table("profiles")\
            .select("id")\
            .ilike("full_name", name_term)\
            .limit(500)\
            .execute()
        profile_ids = [p["id"] for p in (profile_matches.data or [])]

        matching_member_ids: list = []
        if profile_ids:
            members_matches = supabase_client.table("members")\
                .select("id")\
                .in_("profile_id", profile_ids)\
                .execute()
            matching_member_ids = [m["id"] for m in (members_matches.data or [])]

        if not matching_member_ids:
            # Ningún miembro matchea ese nombre: nada que traer, y evita
            # mandar un .in_() vacío (que algunos backends interpretan raro).
            return {
                "status": "ok",
                "page": page,
                "page_size": page_size,
                "total": 0,
                "results": []
            }

        query = query.in_("member_id", matching_member_ids)

    offset = (page - 1) * page_size
    query = query.order("timestamp", desc=True).range(offset, offset + page_size - 1)

    res = query.execute()
    rows = res.data or []
    total = res.count or 0

    # Resolver nombres de los member_id presentes en esta página (una sola consulta)
    member_ids = list({r["member_id"] for r in rows if r.get("member_id")})
    names_by_member = {}
    if member_ids:
        members_res = supabase_client.table("members")\
            .select("id, profile_id")\
            .in_("id", member_ids)\
            .execute()
        profile_ids = [m["profile_id"] for m in (members_res.data or []) if m.get("profile_id")]
        profile_by_member = {m["id"]: m.get("profile_id") for m in (members_res.data or [])}
        names_by_profile = {}
        if profile_ids:
            profiles_res = supabase_client.table("profiles")\
                .select("id, full_name")\
                .in_("id", profile_ids)\
                .execute()
            names_by_profile = {p["id"]: p.get("full_name") for p in (profiles_res.data or [])}
        for mid, pid in profile_by_member.items():
            names_by_member[mid] = names_by_profile.get(pid, "Miembro")

    import json as _json

    def _parse_ts(val):
        try:
            return datetime.fromisoformat((val or "").replace("Z", "+00:00"))
        except Exception:
            return None

    DEDUP_WINDOW = timedelta(minutes=1)
    last_kept_ts_by_key: dict = {}

    results = []
    for r in rows:
        full_name = names_by_member.get(r.get("member_id"), "Desconocido")

        # Dedup: el inBio a veces dispara el mismo swipe dos veces en segundos.
        # Filas ya vienen ordenadas desc por timestamp, así que si la última
        # fila que dejamos pasar para esta card+evento quedó a menos de 1
        # minuto de esta, se descarta por ser el mismo swipe duplicado.
        dedup_key = (r.get("card_no"), r.get("event_type"))
        current_ts = _parse_ts(r.get("timestamp"))
        last_kept_ts = last_kept_ts_by_key.get(dedup_key)
        if current_ts and last_kept_ts and (last_kept_ts - current_ts) < DEDUP_WINDOW:
            continue
        if current_ts:
            last_kept_ts_by_key[dedup_key] = current_ts

        zkteco_user_id = None
        sn = None
        try:
            payload = _json.loads(r.get("raw_payload") or "{}")
            zkteco_user_id = payload.get("user_id")
            sn = payload.get("sn")
        except Exception:
            pass
        results.append({
            "id": r["id"],
            "member_id": r.get("member_id"),
            "full_name": full_name,
            "card_no": r.get("card_no"),
            "event_type": r.get("event_type"),
            "timestamp": r.get("timestamp"),
            "zkteco_user_id": zkteco_user_id,
            "sn": sn
        })

    return {
        "status": "ok",
        "page": page,
        "page_size": page_size,
        "total": total,
        "results": results
    }



