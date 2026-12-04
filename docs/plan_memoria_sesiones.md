# Plan: memoria entre sesiones (rama `fix/memoria-sesiones`)

- **Fecha de aprobación:** 2026-12-02
- **Rama:** `fix/memoria-sesiones` (desde `main` en `79d22b1`)
- **Estado:** aprobado por Benjamin, con las decisiones y ajustes de la sección 9. La implementación se hace en una sesión nueva.

Contexto: Chronnos olvida lo que el usuario le cuenta entre sesiones y no sabe quién es su usuario. En las pruebas en vivo:

- al cerrar con Ctrl+C no consolidaba;
- las respuestas en streaming no se registraban;
- la consulta de memoria vencía su plazo de 2 s y se descartaba entera;
- el nombre del perfil estaba vacío (Informe F4-P4) y respondió «Eres Chronnos»;
- no había forma de guardar reglas permanentes;
- la consolidación guardó un error del reconocimiento de voz («Proyecto Juego de Águila») y Chronnos dijo haberlo borrado sin tener una herramienta para hacerlo.

---

## 1. Diagnóstico (causa raíz en el código)

| # | Síntoma | Causa raíz verificada |
|---|---|---|
| a | Ctrl+C no consolida | `_manejar_sigint` (main.py) hace `os._exit(0)` sin consolidar. Además, **la consolidación al cerrar no funciona en ningún camino**, tampoco en el apagado por voz: `apagar_sistema` y `except KeyboardInterrupt` pasan `obtener_resumen_sesion()`, que devuelve un **dict de telemetría** y no el texto de la conversación, a `consolidar_sesion_cognitiva`. `.strip()` lanza `AttributeError` y un `except: pass` lo oculta. Hoy solo se consolida tras 5 min de inactividad (idle worker). |
| b | Las respuestas en streaming no llegan a `_turnos_pendientes` | `notificar_actividad()` solo se llama en main.py cuando la respuesta es `str`. Además, con barge-in, `hablar_stream` deja de consumir el generador sin cerrarlo, así que su `finally` (que escribe el historial) se ejecuta tarde. |
| c | `_obtener_memoria_con_timeout` (2 s) descarta toda la memoria | Cada turno repite trabajo pesado. `cargar_perfil()` e `inicializar_seguridad()` **vuelven a descifrar la clave maestra con DPAPI en cada llamada**. `_calcular_embedding()` llama a `inicializar_rag()`, que hace CREATE TABLE y **recorre todos los hechos (migración)** antes de calcular el embedding. El modelo de embeddings se carga bloqueando el arranque, y el primer `encode` es lento. |
| c2 | La memoria solo le llega a Gemini | `bloque_memoria` solo va en el `system_instruction` de Gemini. SambaNova, OpenRouter, GitHub Models, Cohere, HF y Cloudflare usan `_armar_prompt_sistema_actualizado()` **sin memoria**. |
| d | «Eres Chronnos» | El nombre está vacío y el prompt no aclara que el usuario y Chronnos son personas distintas. Error adicional: `PERFIL_DEFAULT.copy()` es una copia superficial, así que `actualizar_perfil` **modifica el diccionario por defecto global**. |
| e | Sin reglas permanentes | No existe ninguna estructura ni herramienta para guardarlas. |
| f | Afirmó haber borrado algo | No existía ninguna herramienta de borrado. `_AFIRMACIONES_ACCION` no reconoce «olvidé», «lo borré de mi memoria», «lo recordaré» ni «anoté». |
| 6 | La consolidación gasta cuota de la ruta COMPLEJA | El prompt de extracción empieza con «**Analiza**…», y `analizar_complejidad()` lo clasifica COMPLEJO (3.6/3.8/hydrogen, 20 peticiones por día). Además, en `llamar_api_gemini`, una lista de un solo elemento hace que se envíe **el historial de la conversación en lugar del prompt de extracción**, con el prompt de sistema de Chronnos. Por eso el JSON salía vacío o inválido. |

---

## 2. Cambios por archivo

### main.py
- **`_cerrar_memoria_sesion(motivo)`**: una sola ejecución aunque se llame varias veces (bandera + lock). La usan `apagar_sistema`, `_manejar_sigint` y `except KeyboardInterrupt`. Orden:
  1. `volcar_buffer_a_sqlite` (local y rápido).
  2. Tomar una copia de los turnos pendientes y **persistirla cifrada antes de llamar al LLM**.
  3. Si hay turnos pendientes, Chronnos dice **«Guardando lo que hablamos...»** para que no parezca colgado. Si el TTS falla, el aviso sale solo por consola y no bloquea el cierre.
  4. Consolidar con un **plazo máximo de 15 s** (hilo con `join(timeout)`). El plazo cuenta solo la consolidación, no el aviso hablado.
  5. Si sale bien, borrar la copia persistida.
  6. `cerrar_sesion`, `limpiar_buffer`, `pygame.mixer.quit()`.
- **Segundo Ctrl+C** durante el cierre: salida inmediata. Los turnos ya quedaron persistidos y se consolidan en el próximo arranque.
- Después de `hablar_stream(respuesta)`: **cerrar el generador explícitamente**, para que su `finally` registre el turno aunque haya habido barge-in. Si el generador sigue ejecutándose en el hilo sintetizador (`ValueError`), se registra el error en el log en vez de ignorarlo.
- Arranque: la parte de base de datos y FTS se inicializa de forma síncrona; el modelo de embeddings se carga y precalienta en un hilo daemon (`inicializar_rag_en_segundo_plano()`), sin bloquear «Sistemas en línea».
- El adaptador de consolidación usa `generar_texto_ligero` (ver cerebro.py).

### rag_memoria.py
- Separar `inicializar_rag()` en `_inicializar_almacen()` (tablas, migración, FTS; una sola vez) y `_cargar_modelo()`. `inicializar_rag()` conserva su comportamiento y su firma. `_calcular_embedding` usa el modelo ya cargado y solo lo carga si es `None`.
- `inicializar_rag_en_segundo_plano()`: almacén síncrono; carga del modelo y un `encode` de calentamiento en un hilo daemon.
- `_turnos_pendientes` protegido con lock. `tomar_turnos_pendientes()` devuelve una copia y, si la consolidación sale bien, se retiran solo los turnos consumidos. Hoy el `clear()` borra los turnos que llegan durante la consolidación.
- Persistencia de los pendientes en `.chronnos/consolidacion_pendiente.json` (cifrado con `guardar_json_cifrado`). El idle worker lo procesa primero al arrancar.
- Idle worker con su ciclo extraído en una función testeable (`_ciclo_idle(ahora)`) con reloj inyectable.
- **`bloque_perfil_y_reglas()`**: no usa embeddings, se cachea en RAM y la caché se invalida en cada escritura del perfil.
- **`formatear_memoria_para_prompt(consulta)`** mantiene su firma, pero ahora devuelve solo los recuerdos del RAG y **excluye los hechos de confianza baja**. El perfil y las reglas pasan a `bloque_perfil_y_reglas()`.
- **`bloque_memoria_rapido(consulta)`**: solo búsqueda léxica FTS5 (milisegundos). Es el respaldo cuando el canal semántico vence su plazo.
- `PERFIL_DEFAULT` siempre con `copy.deepcopy`. Al cargar, se combina con los valores por defecto para que los perfiles antiguos reciban las claves nuevas.
- Funciones nuevas: `recordar_dato(...)`, `listar_memoria()`, `olvidar_elemento(...)`, `aplicar_olvidos(...)` (ver secciones 3 y 5).
- Consolidación reescrita (sección 5). Nunca sobrescribe un campo del perfil que haya fijado el usuario (`_origen == "usuario"`). Solo rellena campos vacíos.

### seguridad_memoria.py
- `inicializar_seguridad()` sale de inmediato si `_FERNET` ya está cargado, sin volver a llamar a DPAPI. La firma no cambia.

### cerebro.py
- **Herramientas nuevas**, registradas en los tres puntos: lista `tools` de Gemini, `_convertir_herramientas_a_json()` y `_ejecutar_herramienta_individual()`. No se modifica ningún esquema existente.
  - `recordar_dato_usuario(tipo, contenido)`, con `tipo` ∈ `nombre | trato | preferencia | regla | dato`.
  - `listar_memoria()`.
  - `olvidar_hecho(referencia)`: la referencia es «regla 2» o «dato 3» según la última lista, o una descripción en texto.
- **`recordar_dato_usuario`: de dónde sale el texto guardado** (ajuste A):
  - `regla` y `preferencia`: se guarda la **frase literal del usuario de ese turno** (`_frase_usuario_actual`), sin la palabra de activación y sin relleno inicial («Chronnos,», «oye»). No se guarda la paráfrasis del modelo. La limpieza usa una expresión regular propia en cerebro.py, equivalente a `VARIANTES_CRONOS` (sin importar main.py). Máximo 200 caracteres; si la frase es más larga, no se guarda y se pide decirla más corta.
  - `nombre`, `trato` y `dato`: se usa `contenido` del modelo **solo si al menos el 60 % de sus raíces de palabras (≥ 4 letras, sin tildes) aparecen en `_frase_usuario_actual`**. Si no, la herramienta responde «No lo guardé: no coincide con lo que dijiste».
  - `nombre`, `trato`, `preferencia` y `regla` se guardan en el perfil cifrado y marcan `_origen = "usuario"`. `dato` va a `hechos_cognitivos` con confianza alta e importancia 4,5.
- **Olvido con confirmación** (mismo criterio que el descarte de cambios):
  1. `olvidar_hecho` **no borra nada**. Resuelve la referencia (por número de la última lista o por la mejor coincidencia en hechos, reglas y preferencias), deja un **borrado pendiente en RAM durante 60 s** y responde: «¿Quieres que olvide «…»? Di sí o no.».
  2. `_enrutar_olvido_pendiente(comando)` se ejecuta en `procesar_respuesta` **antes del LLM**, junto al enrutado del guardado pendiente. Clasifica la frase real del usuario con código:
     - **sí**: llama a `autorizar_olvido_por_usuario()` (un solo uso, con TTL) y luego a `olvidar_elemento()`.
     - **no**: cancela el borrado.
     - **otra cosa**: cancela el pendiente y la frase sigue su camino normal.
  3. Si el modelo intenta confirmar el borrado por su cuenta, se rechaza.
- **Respuesta directa:** si todas las llamadas de una respuesta del modelo son herramientas de memoria, el resultado se entrega tal cual, sin una segunda llamada al LLM en el ReAct.
- **Imitación de acciones:**
  - `recordar_dato_usuario` se agrega a `_RESPALDO_GUARDAR` y `olvidar_hecho` a `_RESPALDO_BORRAR`.
  - Nuevos patrones: «olvidé», «he olvidado», «lo borré de mi memoria» → `{olvidar_hecho}`; «lo recordaré», «anoté», «lo he anotado» → `{recordar_dato_usuario}`.
- `_armar_prompt_sistema_actualizado()` agrega `bloque_perfil_y_reglas()` y el bloque RAG del turno (variable de módulo que fija `procesar_respuesta`). Así **todos los proveedores** reciben la memoria y Gemini no la recibe duplicada.
- `_obtener_memoria_con_timeout`: si vence el plazo, devuelve `bloque_memoria_rapido(comando)` en vez de `""`.
- **`generar_texto_ligero(prompt, sistema, plazo_s)`** (función nueva; `generar_con_respaldo` no se toca):
  - Siempre usa la **ruta RÁPIDA** de Gemini (`cuota.ruta(complejo=False)`: 3.5-flash-lite y después 3.1-flash-lite) con `reservar(..., 0)`. Después prueba los proveedores que no son Gemini, en el orden RÁPIDO.
  - Envía exactamente un mensaje de sistema y uno de usuario: sin historial y sin herramientas. En Gemini usa `response_mime_type="application/json"`.
  - Reutiliza las penalizaciones y `_ejecutar_con_plazo`.

---

## 3. Estructuras de datos

| Dato | Ubicación | Cifrado |
|---|---|---|
| Nombre, trato | `perfil_usuario.json` → `identidad.nombre`, `identidad.trato` | Sí (Fernet + clave DPAPI, existente) |
| Preferencias | `perfil.preferencias.personales: [{id, texto, creado_en}]` (frase literal) | Sí |
| Reglas permanentes | `perfil.reglas_permanentes: [{id, texto, creada_en}]` (frase literal), máximo 10 de 200 caracteres | Sí |
| Origen de campos | `perfil._origen: {"identidad.nombre": "usuario", ...}` | Sí |
| Lista de olvidos | `perfil.olvidos: [{texto, creado_en}]` (ver sección 5.2) | Sí |
| Datos del usuario y hechos consolidados | `hechos_cognitivos` + columnas nuevas `confianza TEXT DEFAULT 'alta'` y `evidencia TEXT` (migración idempotente con `PRAGMA table_info` + `ALTER TABLE`) | `contenido` y `evidencia` cifrados |
| Turnos sin consolidar | `.chronnos/consolidacion_pendiente.json` | Sí |
| Borrado pendiente de confirmación | Solo en RAM, TTL 60 s | — |

---

## 4. Prompt del sistema

Agregados a `PROMPT_SISTEMA_BASE`:
- **9.** Si el usuario te da un dato personal, una preferencia o una regla permanente («cada vez que…», «de ahora en adelante…», «recuerda que…»), guárdalo con `recordar_dato_usuario`.
- **10.** Para «¿qué recuerdas de mí?» usa `listar_memoria`; para olvidar algo usa `olvidar_hecho`. Nunca afirmes que recordaste, guardaste, olvidaste o borraste un recuerdo si la herramienta no lo confirmó.

Bloque que siempre va en el prompt, en todos los proveedores (tope de unos 2.300 caracteres):
```
[USUARIO] Tú eres Chronnos; el usuario es otra persona.
- Nombre: <nombre>   (vacío -> «Aún no sabes su nombre: no lo inventes; si te lo dice, guárdalo con recordar_dato_usuario.»)
- Trato: <trato>
- Preferencias: <frases literales>
[REGLAS PERMANENTES DEL USUARIO] (cúmplelas siempre, salvo que contradigan las reglas 1-10)
- <frase literal 1>
- ...
[MEMORIA RELEVANTE (RAG)]   <- solo hechos de confianza alta; si el RAG vence su plazo, solo resultados FTS
```

---

## 5. Hechos falsos y olvidos

### 5.1 Consolidación
- El prompt nuevo no contiene palabras que activen la ruta COMPLEJA.
- Indica que el texto del usuario viene del reconocimiento de voz y puede tener errores.
- Pide extraer hechos **solo de lo que dijo el usuario**: nunca de las respuestas de Chronnos, de los resultados de herramientas ni de las acciones de Chronnos.
- Cada hecho debe traer `contenido`, `categoria`, `importancia`, `evidencia` (cita literal del usuario) y `confianza` (`alta`/`baja`).
- El texto de entrada se limita a unos 6.000 caracteres (los turnos más recientes).
- Validación por código:
  - Si la `evidencia` no aparece en los turnos del usuario (por raíces, ≥ 60 %), el hecho se **descarta**.
  - Un hecho queda en `alta` **solo si** el modelo dice `alta` **y además** se cumple una de dos condiciones:
    - el término distintivo aparece en 2 o más turnos del usuario, o
    - la evidencia es una afirmación explícita sobre sí mismo («me llamo», «mi … es/se llama», «soy», «trabajo en», «prefiero», «me gusta», «tengo»).
  - En cualquier otro caso queda en `baja`: **se guarda, pero no se inyecta en el prompt**, y aparece en `listar_memoria` como «no confirmado».
  - Si un hecho `baja` reaparece en una consolidación posterior (similitud > 0,85), el nuevo hecho queda en `alta`.
- `perfil_updates` solo rellena campos vacíos o que no fijó el usuario.

### 5.2 Lista de olvidos (ajuste B)
- Al confirmar un olvido de un hecho: `DELETE` en `hechos_cognitivos` y en el índice FTS en RAM, y se agregan a `perfil.olvidos` **el texto completo del hecho y su `evidencia`** (si la tiene), cada uno como una entrada separada.
- El filtro compara **la cadena completa normalizada** (minúsculas, sin tildes, espacios colapsados) como subcadena del turno. **Nunca compara por palabras sueltas.** Se ignoran las entradas de menos de 12 caracteres.
- Se aplica al poblar el FTS al arrancar y al recuperar resultados de la fuente `turno`. La tabla `turnos` no se modifica.
- Nota: el `contenido` de un hecho suele estar en tercera persona («El usuario…») y casi nunca aparece literal en un turno. Por eso también se guarda la `evidencia` (cita literal), que es la que de verdad oculta el turno original.

---

## 6. Cuota de Gemini

| Operación | Peticiones a Gemini |
|---|---|
| Consolidación (inactividad, cierre, pendiente al arrancar) | 1, ruta RÁPIDA |
| `recordar_dato_usuario`, `listar_memoria`, `olvidar_hecho` | 0 adicionales (respuesta directa); solo la del turno normal |
| Confirmación «sí/no» de un olvido | 0 (no usa LLM) |

Nada de esto usa la ruta COMPLEJA.

---

## 7. Pruebas

### Nivel 1: `pruebas/pruebas_memoria.py`, sin red
Mismo estilo que `pruebas_cuota.py`.
- Usa un `.chronnos` y una clave maestra en una carpeta temporal (monkeypatch de las rutas): no toca los datos reales.
- Embeddings falsos y deterministas (sin torch), LLM simulado y reloj simulado.

Casos:
1. Cierre por Ctrl+C, por voz y normal: consolida exactamente una vez, con el aviso «Guardando lo que hablamos...» solo si hay pendientes.
2. Si el LLM falla o vence el plazo de 15 s, los pendientes quedan persistidos y se consolidan en el siguiente arranque.
3. Turnos que llegan durante una consolidación no se pierden.
4. Streaming consumido a medias (barge-in) y cerrado: se registra el texto que se alcanzó a entregar.
5. Timeout del canal semántico: el prompt igual contiene el perfil, las reglas y el resultado FTS.
6. El perfil y las reglas aparecen en el prompt de todos los proveedores (formato OpenAI y Gemini).
7. `recordar_dato_usuario`:
   - `regla` y `preferencia` guardan la frase literal sin la palabra de activación;
   - `nombre` y `dato` se rechazan si no coinciden con la frase;
   - tope de 10 reglas y límite de 200 caracteres.
8. Olvido: sí, no, otra frase, TTL vencido y el modelo intentando autoconfirmar (se rechaza).
9. **Olvidar un hecho no esconde turnos que solo comparten una palabra** (p. ej., olvidar «mi proyecto se llama Juego de Águila» no oculta «abre el juego de ajedrez»). Tampoco se ocultan entradas de menos de 12 caracteres.
10. Consolidación: descarte por evidencia ausente, clasificación alta/baja, promoción de baja a alta, sin sobrescribir el nombre fijado por el usuario, y los hechos `baja` no se inyectan.
11. `generar_texto_ligero` nunca usa la ruta COMPLEJA y envía el prompt sin historial.
12. `PERFIL_DEFAULT` no se modifica después de `actualizar_perfil`.

### Verificación manual (PC de Benjamin)
1. «Chronnos, me llamo Benjamin».
2. «Cada vez que te pida música, ábrela en YouTube».
3. Ctrl+C: debe decir «Guardando lo que hablamos...» y cerrar en 15 s o menos.
4. Reabrir y preguntar «¿Quién soy?», «Pon música» y «¿Qué recuerdas de mí?».
5. «Olvida la regla de la música», contestar «sí», y verificar con «¿Qué recuerdas de mí?».

---

## 8. Orden de commits

1. Plan (`docs/plan_memoria_sesiones.md`).
2. Cierre y streaming (main.py, rag_memoria.py: pendientes con lock y persistencia).
3. Rendimiento, precalentamiento y respaldo FTS (seguridad_memoria.py, rag_memoria.py, cerebro.py).
4. Perfil, reglas, `recordar_dato_usuario` e inyección en todos los proveedores.
5. `listar_memoria`, `olvidar_hecho`, confirmación y lista de olvidos.
6. Consolidación nueva y `generar_texto_ligero` (ruta RÁPIDA).
7. Pruebas de nivel 1.
8. Informe `docs/informes/AAAA-MM-DD_memoria_sesiones.md`: resumen, problemas y causa raíz, soluciones con commits, resultados de pruebas y pendientes. Se incluye en el commit antes del merge.

Cada grupo termina con `py_compile` de los archivos tocados.

---

## 9. Decisiones de Benjamin (2026-12-02)

1. **Borrado:** opción A. `DELETE` real del hecho y lista de olvidos.
2. **Hechos de baja confianza:** se guardan, pero no se inyectan en el prompt.
3. **Nombre:** se dice por voz en la prueba manual (no se escribe en `.chronnos` a mano).
4. **Plazo al cerrar:** 15 s. Antes de consolidar, Chronnos dice «Guardando lo que hablamos...».
5. **Informe:** solo el Markdown en `docs/informes/`. Copilot genera el PDF desde ese archivo.

Ajustes:
- **A.** `regla` y `preferencia` guardan la frase literal del usuario (`_frase_usuario_actual`, sin la palabra de activación), no la paráfrasis del modelo. La validación del 60 % aplica solo a `nombre` y `dato`.
- **B.** La lista de olvidos filtra por el texto completo (mínimo 12 caracteres), nunca por palabras sueltas, y tiene una prueba específica (caso 9).

---

## 10. Riesgos

- **Cierre forzado:** un segundo Ctrl+C o el cierre de la ventana dentro de los 15 s corta la consolidación. Los pendientes ya están persistidos y se consolidan en el próximo arranque.
- **Primer turno tras arrancar:** si el modelo de embeddings aún no carga, solo llegan el perfil, las reglas y FTS. Un `recordar_dato_usuario(tipo="dato")` en ese momento puede tardar algunos segundos.
- **Validación del 60 %:** puede rechazar paráfrasis legítimas de `nombre` o `dato`. El umbral se ajusta con las pruebas.
- **Frase literal:** en reglas y preferencias puede incluir otras órdenes del mismo turno o errores del reconocimiento de voz. El usuario la escucha al confirmar y puede olvidarla.
- **Respaldos:** un hecho olvidado sigue en los 5 respaldos cifrados rotativos hasta que se renueven (unos 5 arranques).
- **Reglas en el prompt:** cada regla viene de una frase del usuario y queda por debajo de las reglas de seguridad 1-10.
- **Mensajes del código nuevo:** usa `print`, como el resto de los módulos. `eventos.py` (Fase 5 Parte 1) no existe todavía y no se adelanta.
