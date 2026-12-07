# BLOCKED — optimization-panel-recovery-and-verification

One entry per pending item (shared rule 5): `decision` needs a human before the change can move; `deferred` and `assumed` travel with the PR and are acknowledged by deleting them; `/sdd:archive` refuses to close while any entry remains.

## Revisión independiente del diseño pendiente

- **phase**: design
- **type**: deferred
- **what & why**: La skill sdd-toolkit:design exige un subagente nativo Codex con sandbox de solo lectura. Este entorno carece de una opción para imponer ese sandbox en el lanzamiento.
- **exact resume command**: /sdd:design optimization-panel-recovery-and-verification

## Sección 1 rechazada tras dos rondas de reparación

- **phase**: run
- **type**: decision
- **what & why**: El panel nativo completó los tres slots y registró FAIL en el receipt 13c7d3aa. La implementación fijó alcance y sesión antes del lanzamiento. El panel demostró que esa fijación impide certificar una sección que implementa cambios y que la recuperación aún puede confiar en un vínculo sustituible o promover un resultado explícitamente negativo. También quedaron abiertos el fallback de auto sin envelope, la recertificación con métricas pendientes y cinco fallos de contrato de las skills. El límite de dos rondas se agotó. Hace falta resolver cómo fijar el alcance de run en el handoff y mantener el vínculo de intento fuera del control del proceso delegado antes de reabrir la sección.
- **exact resume command**: /sdd:run optimization-panel-recovery-and-verification 1

## Tres decisiones de modelo de confianza abiertas tras la re-revisión del diseño

- **phase**: design
- **type**: decision
- **what & why**: La revisión independiente (Claude, solo lectura) y su única re-revisión devolvieron REVISE. Quedan abiertos el canal del vínculo de intento, la fuente de propiedad de archivos y rango por sección, y la frontera de confianza de los transcripts. Están en las preguntas abiertas de design.md con una propuesta recomendada. Bloquean la sección 1 y el carry de la sección 2.
- **exact resume command**: /sdd:design optimization-panel-recovery-and-verification

## Seccion 1: camino sin lanzador (ship/receipt) confia en par binding+receipt escribible

- **phase**: run
- **type**: decision
- **what & why**: Tras dos rondas (Sonnet, Opus) el panel de la seccion 1 (SHA bb35c3c) tiene QA PASS, architect FAIL low (DESIGN-CONFLICT) y security FAIL high. Persiste el mismo punto: fuera del canal del lanzador, ensure_panel_receipt verifica el binding contra el digest del propio receipt; ambos viven en <git-common-dir>/sdd/ y el proceso delegado puede reescribirlos, y el scope del binding no se recalcula desde git. Opciones: A) recalcular el scope desde git con expected_scope(base) y exigir igualdad con binding.scope; B) que el lanzador persista el digest fuera del estado escribible por el delegado y rechazar certificacion sin ese digest; C) documentar el residuo como desviacion de la decision 1.
- **exact resume command**: /sdd:run optimization-panel-recovery-and-verification 1
