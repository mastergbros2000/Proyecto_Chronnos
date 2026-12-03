# Informe: memoria entre sesiones (rama `fix/memoria-sesiones`)

| Campo | Valor |
|---|---|
| Fecha del informe | 2026-12-02 21:59:24 (actualizado con la corrección de tandas el mismo día) |
| Rama | `fix/memoria-sesiones` (desde `main` en `79d22b1`) |
| Plan aprobado | [`docs/plan_memoria_sesiones.md`](../plan_memoria_sesiones.md) (commit `a8c6b53`) |
| Alcance | 7 commits, 8 archivos, +2.855 / −248 líneas (incluye pruebas y el plan), más un commit de corrección (sección 9) |
| Estado | Implementado y con todas las pruebas de nivel 1 en verde. **Falta la prueba manual con micrófono** (sección 7). |

---

## 1. Resumen

Chronnos olvidaba entre sesiones lo que el usuario le contaba y no sabía quién era su usuario. La revisión del código encontró que la consolidación al cerrar **no funcionaba en ningún camino de cierre** (ni siquiera en el apagado por voz), que las respuestas en streaming nunca llegaban a la consolidación, que la memoria solo se le daba a Gemini y se descartaba entera cuando el RAG tardaba más de 2 s, y que la consolidación gastaba cuota de la ruta COMPLEJA enviando, además, el historial en lugar del prompt de extracción.

Después de esta rama:

- La sesión se consolida al cerrar por Ctrl+C, por voz o por cierre normal, con un aviso hablado y un plazo de 15 s. Si el LLM no responde, lo conversado queda cifrado en disco y se consolida al arrancar la sesión siguiente.
- El usuario puede decirle a Chronnos su nombre, sus preferencias y reglas permanentes. Se guardan al instante en el perfil cifrado y van **siempre** en el prompt de **todos** los proveedores, sin depender del RAG.
- El usuario puede preguntar qué recuerda Chronnos y pedirle olvidar algo. El borrado solo ocurre si el usuario lo confirma con su propia frase; el modelo no puede decidirlo.
- La consolidación usa la ruta RÁPIDA de Gemini con el prompt exacto, solo guarda lo que el usuario dijo (con cita literal como evidencia) y marca como «no confirmado» lo dudoso, que no se usa como verdad.

---

## 2. Problemas y causa raíz

| # | Síntoma observado | Causa raíz en el código |
|---|---|---|
| a | Ctrl+C no consolidaba | `_manejar_sigint` hacía `os._exit(0)` sin consolidar. Además, `apagar_sistema` y `except KeyboardInterrupt` pasaban `obtener_resumen_sesion()` (un **dict de telemetría**, no la conversación) a `consolidar_sesion_cognitiva`; `.strip()` lanzaba `AttributeError` y un `except: pass` lo ocultaba. Solo se consolidaba tras 5 min de inactividad. |
| a2 | Turnos perdidos | El idle worker hacía `_turnos_pendientes.clear()` tras consolidar: se perdían los turnos llegados durante la consolidación. Tras un fallo del LLM reintentaba cada 30 s (gasto de cuota). |
| b | Las respuestas en streaming no se recordaban | `notificar_actividad()` solo se llamaba en `main.py` cuando la respuesta era `str`. Con barge-in, el generador no se cerraba y su `finally` (que escribe el historial) se ejecutaba tarde o no se ejecutaba (`_generador_con_historial` registraba fuera de un `finally`). |
| c | El RAG pasaba de 2 s y se descartaba toda la memoria | En **cada** consulta: `inicializar_seguridad()` volvía a descifrar la clave con DPAPI; `_calcular_embedding()` llamaba a `inicializar_rag()`, que repetía `CREATE TABLE` y recorría **todos** los hechos para la migración. El modelo se cargaba bloqueando el arranque. Al vencer el plazo, `_obtener_memoria_con_timeout` devolvía `""`, perfil incluido. El canal semántico tragaba errores con `except Exception: pass`. |
| c2 | La memoria solo llegaba a Gemini | El bloque de memoria se añadía solo al `system_instruction` de Gemini; SambaNova, OpenRouter, GitHub Models, Cohere, Hugging Face y Cloudflare usaban `_armar_prompt_sistema_actualizado()` sin memoria. |
| d | «Eres Chronnos» al preguntar «¿quién soy?» | Nombre vacío en el perfil y ninguna línea del prompt aclaraba que el usuario es otra persona. Defectos adicionales: `PERFIL_DEFAULT.copy()` era una copia superficial y `actualizar_perfil` modificaba el valor por defecto global; y si el perfil no se podía leer, la siguiente escritura lo **sobrescribía** con el perfil por defecto (perdiendo nombre y datos). Esto último es una explicación posible del «nombre restaurado a ''» del Informe F4-P4, pero **no se verificó** sobre los datos reales (no se abrió `.chronnos`, por regla del proyecto). |
| e | No había reglas permanentes | No existía estructura ni herramienta para guardarlas. |
| f | Guardó un error de voz como hecho y dijo haberlo borrado | La consolidación guardaba todo lo que proponía el modelo, sin contrastarlo con lo que el usuario dijo. No existía herramienta de borrado, y la verificación de acciones imitadas no reconocía «lo olvidé» o «lo recordaré». |
| 6 | La consolidación gastaba cuota COMPLEJA | El prompt empezaba por «**Analiza**», y `analizar_complejidad()` lo clasificaba COMPLEJO (3.6/3.8/hydrogen, 20 peticiones al día). Además, `generar_con_respaldo([prompt], None)` en Gemini, con una lista de un elemento, enviaba **el historial de la conversación** en lugar del prompt, con el prompt de sistema de Chronnos: el JSON salía vacío o inválido. |

---

## 3. Soluciones por commit

| Commit | Qué resuelve | Cambios principales |
|---|---|---|
| `a8c6b53` | Plan | `docs/plan_memoria_sesiones.md` con las decisiones de Benjamin. |
| `276f184` | a, a2, b | Nuevo `cierre_sesion.py`: cierre único (bandera + lock) con orden volcar → persistir pendientes cifrados **antes** del LLM → aviso «Guardando lo que hablamos...» (acotado a 8 s) → consolidar (plazo 15 s) → cerrar; segundo Ctrl+C = salida inmediata. `rag_memoria.py`: cola con lock, `tomar`/`retirar` solo lo consumido, `consolidacion_pendiente.json` cifrado, recuperación al arrancar, `_ciclo_idle` con reloj inyectable y espera de 300 s tras un fallo. `cerebro.py`: registro del texto entregado en el `finally` del streaming y de la ruta conversacional. `main.py`: los tres caminos de cierre usan el cierre único; se cierra el generador tras `hablar_stream`. |
| `1e2adfc` | c | `inicializar_seguridad()` sale de inmediato con la clave cargada. `_inicializar_almacen()` una sola vez; modelo cargado y precalentado en un hilo (`inicializar_rag_en_segundo_plano`). `bloque_memoria_rapido()` (FTS5, sin embeddings) como respaldo cuando el RAG vence el plazo o falla. El canal semántico registra su fallo. Corrección de `PERFIL_DEFAULT` (copia profunda). |
| `7f2188b` | c2, d, e | Perfil con `reglas_permanentes`, `preferencias.personales`, `olvidos` y `_origen`, completados en perfiles antiguos; caché en RAM; perfil ilegible apartado como `.corrupto_<fecha>.json` en vez de sobrescrito. `recordar_dato_usuario`: regla y preferencia guardan la **frase literal** del usuario sin la palabra de activación; nombre, trato y dato exigen ≥60 % de coincidencia con la frase real. `_armar_prompt_sistema_actualizado` añade `[USUARIO]` + `[REGLAS PERMANENTES]` + recuerdos del turno para **todos** los proveedores. Regla 9 del prompt. Respuesta directa sin segunda petición al LLM. |
| `73a1f03` | f (borrado) | `listar_memoria` (numerado) y `olvidar_hecho`, que **nunca borra**: deja un olvido pendiente (60 s) y pregunta. `_enrutar_olvido_pendiente` clasifica la frase siguiente del usuario **antes del LLM** y solo esa frase autoriza el borrado. DELETE real del hecho y lista de olvidos por texto completo (mínimo 12 caracteres). Regla 10 del prompt. «Ya lo olvidé» sin herramienta se detecta como imitación. |
| `0e83b07` | 6, f (hechos falsos) | `generar_texto_ligero`: ruta RÁPIDA de Gemini y después el orden RÁPIDO de la cascada, exactamente [sistema, usuario], sin historial. Columnas `confianza` y `evidencia` (cifrada). Consolidación nueva: solo lo que dijo el usuario, evidencia literal validada, `alta` solo si el modelo dice alta **y** (2+ menciones o afirmación explícita sobre sí mismo); los de `baja` no se inyectan; un `baja` que reaparece pasa a `alta`; el perfil no pisa lo fijado por el usuario. |
| `fe4af37` | Pruebas | Pruebas de extremo a extremo y de turno completo; mapa casos del plan → pruebas. |

### Decisiones de Benjamin aplicadas

1. Borrado con `DELETE` real + lista de olvidos.
2. Hechos de baja confianza: se guardan pero no se inyectan.
3. El nombre se dice por voz (no se escribió nada en `.chronnos`).
4. Plazo de 15 s y aviso «Guardando lo que hablamos...» (solo si hay algo que consolidar).
5. Informe solo en Markdown.

Ajustes: **A** (frase literal en regla y preferencia; 60 % solo en nombre y dato) y **B** (olvidos por texto completo, con prueba específica).

### Desviaciones respecto del plan (y por qué)

| Desviación | Motivo |
|---|---|
| Módulo nuevo `cierre_sesion.py` (el plan ponía la lógica en `main.py`) | `main.py` ejecuta todo al importarse y no se puede probar; en `main.py` queda solo un envoltorio. |
| Corrección de `PERFIL_DEFAULT` en el commit 3 en vez del 4 | Las pruebas del commit 3 escriben el perfil y la copia superficial contaminaba las siguientes. |
| Regla y preferencia exigen al menos 3 palabras en la frase literal | Si el usuario responde «sí, guárdala», la frase literal no contiene la regla y se guardaría basura. |
| Tope de 20 preferencias | El plan no lo fijaba; sin tope, el bloque fijo del prompt crecería sin límite. |
| `indexar_hecho_detallado` nueva; `indexar_hecho` conserva su firma | Regla 2 de CLAUDE.md (no cambiar firmas existentes). |
| Regla 9 en el commit 4 y regla 10 en el 5 | Que el prompt no mencione herramientas que aún no existían en ese commit. |
| Idle worker: espera de 300 s tras un fallo | Antes reintentaba cada 30 s y gastaba cuota con el LLM caído. |
| `generar_texto_ligero` no usa Hugging Face | Decisión de implementación, no del plan: es el último de la cascada y su modelo (Llama 3.2 3B, `max_tokens=600`) es el menos fiable para devolver el JSON completo; hay 5 proveedores antes. Se puede añadir si la prueba real lo justifica. |

---

## 4. Pruebas y verificación

### 4.1 Pruebas automáticas de nivel 1 (sin red)

| Suite | Resultado | Cómo se ejecutó |
|---|---|---|
| `pruebas/pruebas_memoria.py` (nueva) | **157/157 OK** tras el commit de corrección (142/142 OK en 54,6 s antes de él) | `.\venv\Scripts\python.exe pruebas\pruebas_memoria.py`, después del último commit. Usa una carpeta temporal con su **propia** clave maestra (DPAPI real); LLM, embeddings y reloj simulados. |
| `pruebas/pruebas_cuota.py` | **65/65 OK** | Tras cada uno de los commits 2 a 7. |
| `pruebas/pruebas_guardado.py --nivel 1` | **229/229 OK** | Tras cada uno de los commits 2 a 7. Se añadieron al espacio AST los nombres nuevos que usan las funciones extraídas (`_registrar_turno_conversacional`, `HERRAMIENTAS_MEMORIA`, `_RESPALDO_RECORDAR`, `_RESPALDO_OLVIDAR`). |
| `py_compile` | OK | Todos los archivos tocados, en cada commit. |

Evolución de `pruebas_memoria.py` por commit: 35 → 51 → 77 → 101 → 135 → 142, siempre con 0 fallos al cerrar cada commit.

Cobertura de los casos de la sección 7 del plan: **12/12**. El mapa caso → grupo de pruebas está en la cabecera del archivo. Incluye el caso 9 (ajuste B): olvidar «mi proyecto se llama Juego de Águila» oculta ese turno, pero **no** oculta «abre el juego de ajedrez» ni «quiero jugar al juego del proyecto de mi amigo».

### 4.2 Las pruebas detectan regresiones (mutaciones)

Se introdujeron tres defectos en memoria, sin tocar los archivos, y se volvió a correr la suite:

| Mutación | Pruebas que fallaron |
|---|---|
| Volver a inyectar los hechos de confianza baja | M-110 (1 fallo) |
| Forzar la ruta COMPLEJA en `cuota.ruta` | M-127, M-129, M-132, M-133, M-134 (5 fallos) |
| Permitir olvidos de 1 carácter (palabras sueltas) | M-100 (1 fallo) |

Resultado: **3/3 mutaciones detectadas**.

### 4.3 Errores encontrados durante la implementación y su solución

| Error | Causa | Solución |
|---|---|---|
| `pruebas_guardado` nivel 1: `NameError: _registrar_turno_conversacional` | Esa suite extrae funciones de `cerebro.py` por AST y no conocía el helper nuevo. | Añadir el helper y un `notificar_actividad` inerte a su espacio de nombres. |
| M-40 falló (1,61 s, con 0,8 s como límite) | Crear una BD **nueva** cuesta 1,14 a 2,03 s en este disco (medido en 3 rondas: `fsync` por sentencia `CREATE`). No afecta en uso real: la BD ya existe y esas sentencias no escriben. | Preparar el almacén antes de cronometrar; la prueba mide solo que el modelo no bloquee. |
| Pregunta de olvido repetida | Dos llamadas idénticas a `olvidar_hecho` en una misma respuesta preguntaban dos veces. | Añadir las herramientas de memoria a la deduplicación de llamadas idénticas; la prueba exige una sola pregunta. |
| Script de mutaciones sin salida | Consola cp1252 al canalizar desde bash (`UnicodeEncodeError` con «→»). | `PYTHONIOENCODING=utf-8`. Solo afecta al script auxiliar. |

---

## 5. Métricas

Solo valores medidos efectivamente; entre paréntesis, cómo se midieron.

| Métrica | Valor |
|---|---|
| Pruebas nuevas en verde | 157/157 (`pruebas_memoria.py`, commit de corrección; eran 142/142 antes) |
| Regresiones en suites existentes | 0 (65/65 cuota, 229/229 guardado nivel 1, tras cada commit) |
| Mutaciones detectadas por las pruebas | 3/3 (sección 4.2) |
| Llamadas a DPAPI en 5 invocaciones de `inicializar_seguridad` con la clave cargada | 0 (prueba M-36, contando llamadas a `_unprotect`) |
| Migración de hechos ejecutada al calcular 5 embeddings | 1 vez (M-38; antes del cambio se ejecutaba en cada llamada, según la lectura del código) |
| Retorno de `inicializar_rag_en_segundo_plano` con un modelo simulado de 1,2 s | 0,00 s (M-40, `time.monotonic`) |
| Tiempo hasta usar el respaldo cuando el RAG se cuelga (plazo de prueba 0,3 s) | 0,31 s (M-45) |
| Cierre con LLM colgado (plazo de prueba 0,4 s) | 0,41 s, turnos conservados (M-09) |
| Peticiones al LLM por «sí» a un olvido pendiente | 0 (M-142, contando llamadas al cliente falso) |
| Peticiones a modelos COMPLEJOS por consolidación | 0 (M-129, contador de `cuota_gemini` en carpeta temporal) |
| Tamaño máximo del bloque perfil + reglas con todo lleno | 2.158 caracteres, tope 2.300 (M-69) |
| Importación de `cerebro` | 6,5 s en caliente y 52,5 s la primera vez en frío (`Measure-Command`, una medición cada una) |

**No medido (descripción cualitativa):**

- Latencia real del RAG con el modelo de embeddings real.
- Tiempo real de carga del modelo en segundo plano.
- Peticiones reales de Gemini ahorradas por día.
- Precisión de la clasificación alta/baja con conversaciones reales.

Por diseño: cada consolidación pasa de 1 petición COMPLEJA a 1 RÁPIDA, y guardar, listar u olvidar no añaden peticiones (respuesta directa). Esas cifras deben salir de la prueba manual y del uso real (el nivel 2 de `pruebas_guardado.py` ya muestra el gasto por modelo).

---

## 6. Entorno y hardware

| Elemento | Valor |
|---|---|
| CPU | AMD Ryzen 3 3250U with Radeon Graphics |
| RAM | 9,9 GB |
| Sistema | Windows 10 Home Single Language (compilación 19045) |
| Python | 3.13.5 (venv del proyecto) |
| Dependencias nuevas | Ninguna (`requirements.txt` sin cambios) |
| Datos reales | No se leyó ni modificó `.chronnos/`, `.env`, la clave maestra ni ningún `*.enc`. Las pruebas usan carpetas temporales `_prueba_chronnos_memoria_*`, que se borran al terminar (comprobado: 0 restantes). |

---

## 7. Resiliencia

| Situación | Comportamiento |
|---|---|
| LLM caído o lento al cerrar | Los turnos ya están cifrados en disco antes de llamar al LLM; tras 15 s se cierra igual y se consolidan al arrancar. |
| Segundo Ctrl+C o cierre de ventana durante el cierre | Salida inmediata; no se pierde nada (ya está en disco). La espera es en tramos de 0,2 s para que Ctrl+C se atienda en Windows. |
| TTS sin red al avisar | El aviso tiene un tope de 8 s; si falla, solo queda en consola. |
| RAG lento o sin modelo | Perfil y reglas siempre presentes y recuerdos por búsqueda léxica; el fallo queda registrado. |
| Perfil ilegible | Se aparta como `.corrupto_<fecha>.json`; no se sobrescribe. |
| Modelo que inventa datos | Nombre y dato se rechazan si no coinciden con la frase real; en la consolidación, sin evidencia en lo que dijo el usuario no se guarda nada. |
| Modelo que intenta borrar | No tiene cómo: solo la frase del usuario autoriza (un uso, 5 s); ante una negación o una frase larga, no se borra. |
| Cuota rápida de Gemini agotada | La consolidación pasa a otros proveedores; nunca a la ruta COMPLEJA (M-133). |

### Prueba manual pendiente (PC de Benjamin, con micrófono)

1. Ejecutar `.\venv\Scripts\python.exe main.py`. Debe decir «Sistemas en línea» **antes** de que aparezca «Modelo de embeddings listo en X s».
2. Decir: «Chronnos, me llamo Benjamín». Debe responder «Listo, a partir de ahora sé que te llamas Benjamín».
3. Decir: «Cada vez que te pida música, ábrela en YouTube». Debe responder «Listo, guardé la regla: …».
4. Contar algo en la conversación, por ejemplo: «mi perro se llama Rocky».
5. Pulsar Ctrl+C. Debe decir «Guardando lo que hablamos...» y cerrar en 15 s o menos; la consola muestra «Consolidación: N hechos…».
6. Volver a abrirlo y preguntar «¿Quién soy?», «Pon música» (debe usar YouTube) y «¿Qué recuerdas de mí?» (nombre, regla y el dato de Rocky).
7. Decir «Olvida la regla 1» y responder «sí». Comprobar con «¿Qué recuerdas de mí?» que ya no está.

Anotar en la consola las líneas `[Cuota Gemini]` para medir el gasto real por modelo.

---

## 8. Pendientes y mejoras sugeridas (solo dentro de las fases activas)

1. **Prueba manual** de la sección 7 (micrófono, voz y cierre real): única verificación que falta.
2. ~~**Sesiones largas:** recorte a los últimos ~6.000 caracteres.~~ **Resuelto** en el commit de corrección (sección 9): consolidación por tandas.
3. **Primer «dato» antes de que cargue el modelo:** `recordar_dato_usuario(tipo="dato")` espera a que termine de cargar el modelo de embeddings (unos segundos, solo en el primer minuto tras arrancar).
4. **Respaldos:** un hecho olvidado sigue en los 5 respaldos cifrados rotativos hasta que se renueven (unos 5 arranques).
5. **Lista de olvidos:** crece sin tope (pocas entradas en la práctica) y también oculta del historial una re-mención futura del mismo texto completo. Es coherente con «olvidar», pero conviene saberlo.
6. **Frase literal:** si el usuario mezcla en la misma frase una regla y otra orden, la regla guardada incluye ambas. Se puede corregir pidiendo olvidarla y repitiéndola sola.
7. **Fase 5, Parte 1:** el código nuevo usa `print` como el resto de los módulos. Cuando exista `eventos.py`, el aviso de cierre y los mensajes de memoria deben pasar al bus.
8. Ajustar con datos reales el umbral del 60 % y la regla alta/baja (2+ menciones o afirmación explícita).

---

## 9. Corrección posterior: consolidación por tandas, y `olvidar_hecho` y la evidencia

### 9.1 Consolidación por tandas (sustituye al recorte de 6.000 caracteres)

| Campo | Detalle |
|---|---|
| Síntoma | Con un lote de turnos de más de ~6.000 caracteres (sesión larga o varias sesiones acumuladas en `consolidacion_pendiente.json`), `_recortar_conversacion` conservaba solo los últimos 6.000 caracteres. Lo anterior no llegaba al LLM y, al salir bien la consolidación, **se retiraba de la cola y del disco sin consolidar**: pérdida silenciosa. |
| Causa raíz | La consolidación trataba el lote entero como una sola petición con tope de tamaño, y el cierre retiraba `len(turnos)` turnos aunque solo se hubiera enviado una parte. |
| Solución | `rag_memoria.dividir_en_tandas()` agrupa los turnos (sin cortarlos ni reordenarlos) en tandas de ≤ 6.000 caracteres; un turno que por sí solo supera el límite forma su propia tanda, entera. `consolidar_sesion_cognitiva` conserva su firma y consolida **todas** las tandas en orden (se detiene en la primera que falla). `consolidar_turnos_pendientes` (idle worker) retira los turnos tanda a tanda. `CierreSesion` recibe `dividir=` (opcional; sin él, una sola tanda como antes) y aplica **un único plazo total de 15 s** a todas las tandas: tras cada tanda correcta retira sus turnos y actualiza `consolidacion_pendiente.json`; vencido el plazo no empieza otra, y lo que falta queda cifrado en disco para la próxima sesión. `main.py` pasa `dividir_en_tandas`. |
| Archivos | `rag_memoria.py`, `cierre_sesion.py`, `main.py`, `pruebas/pruebas_memoria.py` |

Se eliminó `_recortar_conversacion`: ya nada se descarta sin consolidar.

Detalle de la tanda en vuelo: si el plazo vence mientras una tanda está en la petición al LLM, esa tanda termina en su hilo (daemon) y se retira al acabar; si el proceso sale antes, sigue en disco y se consolida en el próximo arranque. En ningún caso se empieza una tanda nueva después del plazo.

### 9.2 `olvidar_hecho` y la columna `evidencia`

`olvidar_elemento("hecho", id)` ejecuta `DELETE FROM hechos_cognitivos WHERE id_hecho = ?`, que borra la **fila entera**, y con ella la columna `evidencia` (cifrada). No hizo falta corregir código; se añadió la prueba que lo demuestra (M-127 y M-128). La evidencia **sí** se guarda, a propósito, en la lista de olvidos del perfil (también cifrada), para que el turno original no vuelva a aparecer en las búsquedas del historial.

### 9.3 Pruebas nuevas

| Prueba | Qué comprueba |
|---|---|
| M-127 | Tras olvidar un hecho no queda su fila en la tabla ni su texto cifrado en la columna `evidencia`. |
| M-128 | Mismo resultado por la herramienta `olvidar_hecho` con pregunta y confirmación «sí». |
| M-145 a M-148 | División en tandas: cada tanda ≤ 6.000 caracteres (4 tandas, máximo 5.946, con 40 turnos); ningún turno se pierde ni se reordena; un turno enorme va solo y entero; casos vacío y corto. |
| M-149 a M-151 | 16.215 caracteres → 3 llamadas al LLM, todas OK; los 30 turnos llegan al LLM (30/30, también los más antiguos); se guardan hechos del primer y del último turno. |
| M-152 | Idle worker: si la 2.ª tanda falla, la 1.ª queda retirada y quedan 19 de 30 turnos pendientes. |
| M-153 a M-157 | Cierre con plazo total de 1 s y tandas de 0,45 s (60 turnos, 6 tandas): 3 tandas hechas, el resto pendiente; lo pendiente en disco coincide con la cola y está cifrado (sin texto en claro); consolidados + pendientes = 60 turnos en orden; en la sesión siguiente el idle worker consolida el resto: los 60 turnos se ven una sola vez (3+3 de 6 tandas), cola vacía y archivo borrado. |

Nota sobre M-151: el embedding simulado fusiona hechos parecidos (comportamiento normal de deduplicación), por eso la prueba usa textos con palabras distintas y comprueba el primer y el último dato, no el recuento total (8 hechos guardados de 30 turnos).

### 9.4 Verificación (nivel 1, sin red)

| Suite | Resultado | Cómo |
|---|---|---|
| `pruebas/pruebas_memoria.py` | **157/157 OK** | `PYTHONUTF8=1 .\venv\Scripts\python.exe pruebas\pruebas_memoria.py` (los tiempos de 0,45 s y 1 s son de prueba). |
| `pruebas/pruebas_cuota.py` | **65/65 OK** | `.\venv\Scripts\python.exe pruebas\pruebas_cuota.py` |
| `pruebas/pruebas_guardado.py --nivel 1` | **229/229 OK** | `.\venv\Scripts\python.exe pruebas\pruebas_guardado.py --nivel 1` |
| `py_compile` | OK | `rag_memoria.py`, `cierre_sesion.py`, `main.py`, `pruebas/pruebas_memoria.py` |

Las tres corridas son de la misma sesión, tras el último cambio. Errores durante la corrección: tres pruebas mías fallaron por defectos de la propia prueba (flujo de confirmación mal invocado, hechos fusionados por parecido y tiempos mal calibrados con el coste de indexar); se corrigieron sin tocar el código de producción.

### 9.5 Límites y prueba manual

- El plazo de 15 s es total: con una sesión muy larga, 1 tanda puede tardar varios segundos en la API real. No se midió el tiempo por tanda con Gemini real; solo con LLM simulado.
- Cada tanda extra es **una petición más** a la ruta RÁPIDA al cerrar (antes se descartaba el exceso). Con cuota agotada, la tanda falla y queda en disco.
- Prueba manual: tener una conversación de más de ~6.000 caracteres (unas 15-20 intervenciones largas), pulsar Ctrl+C y observar en consola cuántas llamadas «Consolidación» aparecen; si no alcanzan en 15 s, el siguiente arranque debe decir «N turnos de una sesión anterior pendientes de consolidar».
