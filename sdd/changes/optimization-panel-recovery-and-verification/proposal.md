# Recuperación del panel y Verification de run

## Por qué

Un fallo de recogida puede consumir rondas de reparación. Un panel parcial puede relanzar revisores con un PASS utilizable si se verifica la identidad de sus entradas. El flujo completo de run puede ejecutar dos veces los mismos comandos globales. Fuente de alcance y aceptación: `SDD-TOOLKIT-OPTIMIZATION-AUDIT.md`, revisión auditada `b368609e10ad900a202865e02a2c5bfdc4c50cb5`.

## Alcance

Aplicar las tres correcciones por orden. Reutilizar la clasificación, el plan, los gates y el lifecycle existentes. Mantener la independencia de los revisores, la cobertura de pruebas y la integridad de los receipts.

## Requisitos

### R1 — Diagnóstico operativo y recuperación de auto

Como responsable de una ejecución de auto, quiero distinguir incidentes operativos de hallazgos con referente para reservar la escalera Sonnet→Opus a reparaciones de código.

1. CUANDO un receipt incluya slots indisponibles, EL SISTEMA DEBERÁ devolver una clase operativa estable y los slots afectados, conservar el gate FAIL y preservar cada hallazgo válido con su referente. En un resultado mixto recuperará primero los slots pendientes. Un fallo puramente operativo consumirá cero invocaciones de implementador y cero hitos.
2. CUANDO falte el envelope del fork, EL SISTEMA DEBERÁ comparar STATE y receipt con lo observado antes de invocar el CLI y validar feature, fase, alcance, revisión y evidencia de intento o transición antes de atribuir un resultado al intento. Un resultado histórico compatible llevará procedencia explícita. Un PASS nuevo válido con hitos pendientes se recuperará por el lifecycle canónico y validará su sufijo.
3. SI el CLI devuelve una denegación, cuota, timeout o fallo de arranque, EL SISTEMA DEBERÁ conservar el diagnóstico original. Si persiste el mismo fallo sin cambio de condiciones, registrará causa y comando de reanudación mediante BLOCKED. La regresión cubrirá receipts operativos, mixtos y semánticos, estados o receipts obsoletos y un CLI simulado.

### R2 — Recuperación exacta de slots del panel

Como coordinador de un panel parcial, quiero lanzar solo los slots pendientes cuando las entradas de la revisión original y actual tengan identidad verificable.

1. CUANDO `--plan --carry` y `--collect --carry` recuperen un panel, EL SISTEMA DEBERÁ seleccionar el receipt por fase o sección y aplicar el mismo predicado de reutilización. Un panel de cuatro revisores y tres PASS autenticados con entradas idénticas pedirá un lanzamiento; el gate seguirá exigiendo los cuatro resultados válidos. Con cuatro slots indisponibles pedirá cuatro lanzamientos.
2. CUANDO se recojan resultados, EL SISTEMA DEBERÁ comprobar de nuevo repo y worktree, HEAD, huella de árbol, sección o fase, alcance, archivos y rango aplicables, referents, lens, definición, política y origen. Un cambio o una identidad ambigua invalidará conservadoramente el carry. Evidencia ausente, IDs duplicados y resultados no aplicables o manipulados seguirán sujetos al gate. Los IDs frescos conservarán su vínculo con un solo orquestador.
3. CUANDO se persista el receipt, EL SISTEMA DEBERÁ hacerlo de forma atómica y conservar ID y procedencia del PASS recuperado. Los receipts antiguos conservarán su contrato de certificación. El carry nuevo exigirá procedencia autenticada y el adaptador Codex mantendrá su contrato vigente.

### R3 — Ejecutor único de Verification

Como responsable de run, quiero que el coordinador ejecute Verification una vez por selección aplicable y que QA conserve sus pruebas específicas independientes.

1. CUANDO run completo tenga Verification pendiente, o se seleccione explícitamente esa sección o tarea, EL SISTEMA DEBERÁ ejecutar una vez cada comando global seleccionado en el árbol pertinente, con timeout y evidencia de comando, salida, SHA, árbol, alcance y resultado. Una selección parcial ajena a Verification ejecutará solo lo solicitado. El coordinador marcará las tareas según la evidencia y conservará los gates de tarea y sección.
2. CUANDO QA necesite una prueba específica o justifique repetir un comando por duda o por cambio de entradas, EL SISTEMA DEBERÁ permitirlo. Fallos, omisiones, timeouts, tareas manuales y cambios relevantes seguirán sujetos a sus verificaciones. La regresión instrumentada cubrirá selección completa, parcial y explícita, comandos distintos, cambios revertidos, fallo y timeout y pruebas adicionales de QA.

## Pruebas de aceptación

- Ampliar `tests/test_sdd_auto_outcome.py`, `tests/test_reviewer_results.py`, `tests/test_run_gate.py`, `tests/test_panel_receipt.py`, `tests/test_panel_collect.py` y la paridad. Verificar el contrato de selección de secciones que usa el runner externo.
- Reproducir con entradas saneadas equivalentes a `fc9dd688`, `c6004c66`, `dc2550b5`, `92e47f7d`, un fork sin envelope y Verification instrumentada. Comparar contra la revisión auditada los lanzamientos, comandos, rondas, bloqueos y latencia local; exigir igual cobertura y cero certificaciones adicionales sin evidencia válida.
- Ejecutar `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -v` y `PYTHONDONTWRITEBYTECODE=1 python3 scripts/validate_toolkit.py all`. Registrar `READY_FOR_PR` por la ruta canónica tras el panel oficial y sus verificaciones.

## Fuera de alcance

Otras optimizaciones del informe, caché entre entornos, cambios en consumidores o plugins instalados, medición de proveedor y publicación o fusión.

## Specs afectadas

- `sdd/specs/reviewer-parity.md`
- `sdd/specs/lifecycle-states.md`
- `sdd/specs/ship-and-review-contract.md`
