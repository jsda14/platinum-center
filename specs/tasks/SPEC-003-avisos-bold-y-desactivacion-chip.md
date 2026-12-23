# SPEC-003 — Avisos de vencimiento tras pago Bold y desactivación de chip

Aprobada por el arquitecto en chat (2026-12-23), con ejecución y despliegue sin pausas por bloque.

## Archivos autorizados
- backend-cloud/src/api/routes/bold.py
- backend-cloud/src/api/routes/webhooks.py
- backend-cloud/src/api/routes/cron.py

## Causa raíz
1. Los pagos por Bold no reiniciaban `renewal_reminder_sent` ni `expiration_day_notified`.
2. `invoke_send_notification` ocultaba los fallos y el aviso quedaba marcado como enviado.
3. pg_cron marca `expired` a medianoche (Bogotá), antes de `/admin/expire-members`, que solo veía `active`.

## Cambios
1. Bold reinicia ambas banderas al activar.
2. La bandera solo se marca si el envío responde 200; la respuesta del cron incluye `failed`.
3. `expire-members` desactiva también a los `expired` cuyo `end_date` fue ayer.

## Validación
Prueba con Supabase simulado. Pendiente validación en producción.

## Fuera de alcance
- Chips de miembros vencidos antes de ayer.
- Pagos Bold sobre un plan vigente (no quedan programados).
