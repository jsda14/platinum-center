# Task Status — SPECs de tareas puntuales (sin Jira)

> Contador local de SPECs. El siguiente número a usar es el último `SPEC-XXX` de esta tabla + 1.
> Nunca se saltan números ni se reutilizan. Para el tracker de fases generales del proyecto, ver
> `specs/progress.md` — este archivo es solo para SPECs individuales generadas con la skill
> `sdd-spec-workflow`.

## Resumen

| SPEC | Nombre | Repo | Tipo | Estado | Rama |
|---|---|---|---|---|---|
| SPEC-001 | Pago manual con fecha de inicio futura (activación programada) | backend-cloud + frontend + supabase | Error + Feature | 🟢 DONE (mergeada a develop vía PR #18; pendiente deploy a Railway + alta en cron-job.org antes del 2026-12-10) | fix/SPEC-001-pago-manual-fecha-futura |
| SPEC-002 | Visibilidad y edición de vigencias (inicio/fin) y pagos programados | backend-cloud + frontend | Feature | 🟢 DONE (mergeada a develop vía PR #19) | feat/SPEC-002-visibilidad-vigencias-pagos |
| SPEC-003 | Avisos de vencimiento tras pago Bold y desactivación de chip | backend-cloud | Error | 🟣 IN REVIEW | main |

**Leyenda de estado:** 🔵 IN PROGRESS (SPEC redactada, pendiente aprobación o en ejecución) ·
🟣 IN REVIEW (código listo, commit hecho, pendiente validación funcional) ·
🟢 DONE (validado por el arquitecto) · 🔴 BLOCKED (esperando decisión del arquitecto)
