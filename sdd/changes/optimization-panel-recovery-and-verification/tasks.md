# Tareas de recuperación del panel y Verification

## 1. Diagnóstico operativo <!-- hard -->

- [x] 1.1 Separar diagnóstico y hallazgos en `scripts/sdd_auto_outcome.py` y `skills/reviewer-panel/reviewer_plan.py`. Probar FAIL operativo, mixto y semántico con `tests/test_sdd_auto_outcome.py`, `tests/test_reviewer_results.py` y los fixtures saneados `fc9dd688` y `c6004c66`. [R1]
- [x] 1.2 Validar fase, scope, revisión e intento antes de recuperar evidencia desde disco en `scripts/sdd_auto_outcome.py` y `scripts/sdd_lifecycle.py`. Probar fork sin envelope, STATE y receipts obsoletos, permiso, cuota, timeout y recuperación canónica de un PASS nuevo. [R1]
- [x] 1.3 Alinear `skills/auto/SKILL.md` y `skills/review/SKILL.md` con los dos canales. Verificar el contrato que consume `team-official-reviews`, cero implementadores e hitos en un fallo operativo, BLOCKED si persiste y el tope de dos reparaciones semánticas. [R1]

## 2. Carry exacto por sección o feature <!-- hard -->

- [ ] 2.1 Vincular `--plan --carry` y `--collect --carry` a una identidad verificable y al mismo predicado en `scripts/reviewer_panel.py`, `scripts/panel_collect.py`, `scripts/worktree_fingerprint.py` y `skills/reviewer-panel/reviewer_plan.py`. Persistir atómicamente el receipt con la procedencia original. [R2]
- [ ] 2.2 Validar en `tests/test_run_gate.py`, `tests/test_panel_receipt.py`, `tests/test_panel_collect.py` y `tests/test_reviewer_parity.py` el replay `dc2550b5` y `92e47f7d`, un lanzamiento con tres PASS autenticados, los cuatro lanzamientos sin PASS y la invalidación al cambiar una entrada, duplicar IDs o faltar procedencia. [R2]
- [ ] 2.3 Alinear `skills/run/SKILL.md`, `skills/review/SKILL.md`, `skills/auto/SKILL.md` y `skills/reviewer-panel/SKILL.md` con la recuperación exacta. Verificar el gate completo, el FAIL pendiente y las rutas legacy y Codex. [R1, R2]

## 3. Verification a cargo del coordinador

- [ ] 3.1 Ejecutar los comandos seleccionados con timeout y evidencia efectiva en `scripts/sdd_run_verification.py`. Probar el flujo completo, parcial y explícito, comandos distintos, cambios revertidos, fallo y timeout con el runner instrumentado. [R3]
- [ ] 3.2 Alinear `skills/tasks/SKILL.md`, `skills/run/SKILL.md`, `skills/auto/SKILL.md`, `templates/tasks-template.md` y `agents/sdd-qa.md`. Probar que se preservan la selección del runner externo, los manuales, los receipts y las pruebas específicas adicionales de QA. [R3]
- [ ] 3.3 Sincronizar la versión de fuente en `.claude-plugin/plugin.json` y `.codex-plugin/plugin.json`. Comprobar el empaquetado del script con el validador del toolkit. [R1, R2, R3]
- [ ] 3.4 Ejecutar el replay pareado de los fixtures de las secciones 1–3 contra `b368609`. Registrar lanzamientos, comandos, rondas, bloqueos y latencia local con cobertura constante y cero certificaciones adicionales sin evidencia válida. [R1, R2, R3]

## 4. Verification

- [ ] 4.1 Ejecutar `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -v` desde el worktree de implementación. [R1, R2, R3]
- [ ] 4.2 Ejecutar `python3 scripts/validate_toolkit.py all` con `PYTHONDONTWRITEBYTECODE=1` desde el worktree de implementación. [R1, R2, R3]

## Implementation Notes

- Sección 1. Los fixtures saneados de `fc9dd688` y `c6004c66` verifican la separación de canales. El gate vinculó los receipts nuevos al intento y al worktree. El fork simulado cubrió evidencia obsoleta, fallos operativos, BLOCKED y recuperación canónica. Pasaron 113 pruebas focalizadas y la comprobación del contrato de cuota y revisión que consume `team-official-reviews`.

- Reparación 1 de la sección 1. Se validó el PASS del intento con su panel y evidencia, y se vinculó la recuperación canónica al receipt y a la revisión. El replay cubrió la sustitución del receipt antes del hito, métricas pendientes, cambios de tareas ajenos a la anotación, hallazgos fuera de alcance, cuota sin envelope y un fallo mixto que conserva el comando de reanudación. El coordinador simulado repitió la revisión, registró BLOCKED y ejecutó cero implementadores e hitos. Pasaron 300 pruebas focalizadas.

- Reparación 2 de la sección 1. El lanzador fija la rama, el rango, los archivos y los referentes antes de iniciar el UUID de Claude. El gate comprueba el alcance y las invocaciones nativas antes de certificar. El replay cubrió el worktree de auto, la concurrencia tras validar el sufijo, la cuota en stderr, un hallazgo sobre un archivo eliminado, la recuperación de métricas en PR_OPEN y las decisiones que auto consume del CLI. La recertificación usa `record-review --metrics-only`, con receipt y sufijo válidos, y la invocación por defecto conserva el contrato anterior. Pasaron 131 pruebas focalizadas y 138 de lifecycle, CLI y despacho. Una colección terminada exige panel fresco hasta que D2 pueda verificar el carry.

- Reapertura sección 1
  - Decisión 1: `bind_attempt` guarda el vínculo en memoria; `binding_digest` (sha256) viaja por `SDD_AUTO_ATTEMPT_DIGEST` al gate y por `recover-review --binding-digest`. `attempt_binding(..., digest=)` rechaza un fichero que no coincida; `verified_attempt_panel(..., binding=)` usa el vínculo del lanzador y la raíz de transcripts del vínculo. El receipt guarda `binding_digest`; fuera de un canal del lanzador solo sirve como control de integridad.
  - Decisión 2: un vínculo `run` fija `base`, feature y sección sin `scope`. `bound_scope` calcula `base..HEAD` con al menos un commit; `verdict_from_disk` exige que HEAD descienda de la base y que receipt..HEAD toque solo `tasks.md` y métricas. `section_pass` admite la anotación, los checkboxes `[ ]`→`[x]` de la sección e Implementation Notes.
  - `write_receipt` escribe el receipt y la anotación en `--worktree`. Exige un único `## N.` antes de escribir; un PASS de sección registrado sin anotación devuelve FAIL.
  - `/sdd:auto <feature>`: `observe_feature` toma la instantánea previa y `feature_from_disk` recupera una transición verificada o un bloqueo con `SDD_AUTO_FEATURE_ATTEMPT`. La evidencia sin cambios vuelve como `historical_evidence` (`historical_lifecycle`).
  - `merge_disk` conserva BLOCKED/FAILED explícitos; evidencia de PASS o de recuperación en contra deja INCOMPLETE sin `recovery`.
  - `block_change` reduce título, why y resume a una línea. `attempt_blocks` exige un único campo de resume que `resolve_scope` resuelva a la feature, fase y sección vinculadas. `review_action` codifica las causas como JSON.
  - `review_action(verdict, root, scope, repairs, previous_key)`: la clave (clase, slots, motivo, HEAD) se guarda en `<git-common-dir>/sdd/panel-retry/`. Una repetición devuelve `block_operational`. Fase y resume se derivan del `ReviewScope`; `--review-repairs` acepta run.
  - `metrics_set_aside` aparta las métricas pendientes durante `mark_recertified` en `recover_review` y las restaura en cualquier salida; `record-review --metrics-only` las commitea.
  - `panel_collect`: `_blocks`/`_input` validan tipos y `_collect_guarded` convierte un registro malformado en un slot no disponible.
  - Un error estructurado conserva stderr en `stderr` y `reason`.
  - Gotcha: cinco pruebas de contrato de skills ya fallaban por la edición previa de auto/review. Se restauraron las frases exigidas sin tocar las pruebas.
  - `python3 -m unittest tests.test_sdd_auto_outcome tests.test_reviewer_results tests.test_panel_collect tests.test_run_gate tests.test_panel_receipt` · 137 OK. Lifecycle, CLI, despacho y contratos (13 módulos) · 269 OK, 1 omitida. `validate_toolkit.py all` · PASS.
- Reparación 1 (reapertura). Fuera del canal del lanzador (`ship`, `receipt`, `validate-ship`) `ensure_panel_receipt` fija la raíz de transcripts al `panel_collect.projects_dir()` nativo e ignora `binding["projects"]`, de modo que un par vínculo+receipt falsificado con transcripts ajenos se rechaza (prueba de regresión; la recuperación legítima sigue pasando). `attempt_blocks` exige que el campo resume sea idéntico a `resume_command(target)`; un sufijo inyectado deja el resultado sin recuperar. Se restauran la guía `--carry` interactiva de `skills/review/SKILL.md` y la pista `--carry` del error de receipt obsoleto, omitida solo para receipts de intento delegado.
- Reparación 2 (reapertura). Dentro de la sesión delegada (`SDD_AUTO_ATTEMPT` presente) `ensure_panel_receipt` ya no usa `projects_dir()`: verifica el vínculo solo con el digest del lanzador (`SDD_AUTO_ATTEMPT_DIGEST`) y toma como raíz de transcripts su `binding["projects"]`, cubierto por ese digest; redirigir `CLAUDE_CONFIG_DIR` en el proceso delegado no cambia la raíz (D1, decisión 1/3). `projects_dir()` queda reservado al canal sin lanzador (`ship`, `mark-local-verified`, `validate-ship`), donde el vínculo se verifica con el digest del receipt y su `projects` se ignora. Regresiones: vínculo cuyo `projects` apunta a transcripts falsificados rechazado fuera del canal; en sesión, `CLAUDE_CONFIG_DIR` redirigido a transcripts falsificados no certifica vía `ensure_panel_receipt` ni `record-review`, y la raíz del vínculo verificado acepta el legítimo. 10 módulos · 316 OK. `validate_toolkit.py all` · PASS.
