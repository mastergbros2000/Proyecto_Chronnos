# Plan: calidad de la memoria (rama `fix/memoria-calidad`)

- **Fecha:** 2026-12-04
- **Rama:** `fix/memoria-calidad` (desde `main` en `2908b23`, tag `memoria-sesiones`)
- **Estado:** PROPUESTO, pendiente de aprobación de Benjamin. Este documento no contiene código ni cambia el sistema. La implementación se hace después de aprobarlo.

Contexto: la rama anterior (`memoria-sesiones`) dejó la memoria entre sesiones funcionando, con 65 + 229 + 157 casos de nivel 1 en verde. En el uso real aparecieron ocho problemas de **calidad**: Chronnos no sabe corregir un dato, se pierde cuando hay varias coincidencias, olvida de uno en uno, adivina qué es «eso», guarda reglas con muletillas, habla de «El usuario», pierde el hilo de la conversación y a veces abre el navegador cuando se le habla de la memoria.

Principio rector (el mismo de la rama anterior): **lo que se guarda, se corrige o se borra lo decide el código a partir de la frase REAL del usuario, nunca la paráfrasis del modelo.** El modelo propone; el código verifica.

---

## 1. Diagnóstico (causa raíz verificada en el código actual)

| # | Síntoma | Causa raíz |
|---|---|---|
| 1 | No se puede corregir un dato | No existe herramienta de reemplazo. Con `recordar_dato_usuario` solo se añade un hecho nuevo y el viejo sigue ahí; con `olvidar_hecho` + `recordar_dato_usuario` hacen falta dos turnos y una confirmación. Además, `recordar_dato_usuario` valida con `cobertura_en_texto` (`UMBRAL_COBERTURA_FRASE = 0.6`, cerebro.py:328): exige que el 60 % de las **raíces** del texto del modelo estén en la frase **de ese turno**. Una corrección es elíptica y apoya en lo dicho antes. Ejemplo calculado con `cobertura_en_texto` (la raíz `tien` está en `_RAICES_NARRADOR` y no cuenta): si el usuario dice «no, son Moka y Cokoa» y el modelo escribe «Tienes dos gatos llamados Moka y Cokoa», las raíces del texto son `gato, llam, moka, coko` y la frase solo aporta `moka, coko`: 2/4 = 50 %, **se rechaza una corrección legítima**. Con «no, uno se llama Moka y la otra Cokoa» sí aporta `llam`: 3/4 = 75 % y pasa. Es decir, el resultado depende de cómo hable el usuario y no de si el dato es fiel. La validación mide «cuánto del texto del modelo está en la frase», y eso no distingue una corrección que usa contexto previo de un detalle inventado. |
| 2 | Pierde el hilo al desambiguar | `_resolver_referencia_olvido` devuelve «Hay más de una coincidencia: A, o B. Dime cuál» y **no guarda los candidatos**. El turno siguiente («la primera», «el 3», «ese») llega sin estado: `_RE_REFERENCIA_NUMERO` solo entiende «regla 2» o «dato 3» con el sustantivo, y «ese» no se resuelve. Además solo reconoce un empate exacto de cobertura (`puntuados[1][0] == puntuados[0][0]`). |
| 3 | Olvida de uno en uno | `_olvido_pendiente` es **un** `{tipo, id, texto}`. `_resolver_referencia_olvido` devuelve un único elemento y `_ejecutar_olvido_autorizado` borra uno. «Olvida todo lo de mis gatos» pide cuatro confirmaciones o devuelve «más de una coincidencia». |
| 4 | Adivina «eso/ese» | `olvidar_hecho("eso")` pasa por `util = ...` (sin palabras de orden) y compara «eso» contra todos los textos con `cobertura_en_texto`. Si «eso» no tiene raíz de 4+ letras, `raices` queda vacía y la función exige que **todas** las palabras estén en el texto, así que devuelve 0 y cae en «No encontré eso». Con otras palabras sueltas puede acertar por casualidad. No hay ningún registro de «de qué se habló en el turno anterior». |
| 5 | Reglas con muletillas, sin ampliar | Para `regla`/`preferencia` se guarda `_limpiar_frase_usuario(frase)`, que solo quita el relleno **inicial** («Chronnos, oye, por favor»). Se guardan tal cual «eh, pues recuerda que cuando te pida X haz Y, ¿vale?» y los tartamudeos del reconocimiento de voz. No hay forma de ampliar una regla: «súmale a esa regla...» crearía una regla distinta. Y `recordar_dato` responde «Listo, guardé la regla: <la regla entera>», que Chronnos lee en voz alta. |
| 6 | Dice «El usuario» | La plantilla de consolidación pide el hecho «en tercera persona» y Gemini escribe «El usuario tiene dos gatos». Eso se guarda tal cual, se lee en `listar_memoria` («Dato 1: El usuario tiene...») y se inyecta en el prompt como `[Hecho] El usuario ...`. `_formatear_bloque_usuario` ya dice «el usuario es otra persona», lo que refuerza que el modelo repita la fórmula. |
| 7 | El buffer de 8.000 caracteres pierde el contexto | Medido leyendo `memoria.py`: `TurnoConversacional.longitud_caracteres` = `len(texto)` + `len(json.dumps(herramientas))`. Un resultado de herramienta se cuenta **hasta 3 veces por vuelta**: (a) el turno `tool` guarda `texto = "[Resultado 'x']: <res>"` y además `herramientas=[{..., "resultado": <res>}]` (2×); (b) el turno final del asistente guarda otra vez `herramientas=pasos_resumen` con los mismos resultados (3×). Con resultados de hasta 800 caracteres, una sola vuelta con una herramienta consume 2.000–2.500 «caracteres» cuando el texto real es unos 800. Con 8.000 de tope, tras 3–4 vueltas con herramientas cada vuelta nueva expulsa 3–4 turnos (`pop(0)` en bucle, solo protege los 2 últimos). Se pierde primero lo más antiguo, que suele ser justo la conversación. Además `obtener_historial_formateado` manda **todo** el buffer a cada proveedor sin límite por tokens (`_max_tokens_estimados` no se usa). La consolidación no se ve afectada: usa `_turnos_pendientes`, que es independiente. |
| 8 | Abre el navegador al hablar de editar la memoria | Cada turno se envía con **todas las herramientas (decenas)** (lista fija en `procesar_respuesta` y `_convertir_herramientas_a_json()` para los demás proveedores). Frases como «edita mi memoria», «abre mi memoria» o «busca lo que sabes de mí» hacen que el modelo elija `navegar_a_url` o `escribir_y_buscar_web`. Tampoco hay un enrutador por intención antes del LLM para la memoria, salvo la confirmación del olvido pendiente. Y `_RESPALDO_ABRIR` acepta `navegar_a_url` como respaldo de «abrí», así que la verificación de acciones tampoco lo detecta. |

---

## 2. Decisiones de diseño

### 2.1 Un estado de diálogo de memoria único (puntos 2, 3, 4)

Se sustituye `_olvido_pendiente` (una sola tupla) por un **estado de diálogo** `_dialogo_memoria` en cerebro.py, con un único enrutador `_enrutar_dialogo_memoria(comando)` que corre **antes del LLM**, en el mismo lugar que hoy `_enrutar_olvido_pendiente`. Se conserva el nombre `_enrutar_olvido_pendiente` como alias, para no romper las pruebas existentes.

```
_dialogo_memoria = {
  "tipo":   "confirmar_olvido" | "elegir_candidato" | "confirmar_correccion",
  "accion": "olvidar" | "corregir" | "ampliar",
  "candidatos": [(tipo, id, texto), ...],   # lista ordenada y numerada
  "texto_nuevo": str | None,                # solo en corregir/ampliar
  "creado": float,                          # TTL = 60 s, como hoy
}
_ultimo_referente = {"elementos": [...], "creado": float, "turno": int}   # de qué se acaba de hablar
```

- **Quién autoriza:** igual que hoy, solo la frase REAL del usuario, clasificada por código. El modelo no tiene herramienta para confirmar. Se mantiene el «ante la duda gana el NO».
- **Resolución de elección** (`elegir_candidato`): entiende «la primera / el primero / la segunda / el 3 / el tres / la última / ese / esa / ese de...», más «las dos primeras» y «todos». Reutiliza `_NUMEROS_PALABRA` y añade ordinales. Un texto que **no** sea una elección se trata como en el olvido de hoy: se cancela el diálogo y la frase sigue su camino normal (nunca se queda colgado).
- **Numeración:** la lista numerada de los candidatos que Chronnos **dijo en voz alta** es la que se resuelve. No se recalcula, para que «el 3» sea el 3 que oyó el usuario aunque la memoria cambie en medio.
- **Máximo de candidatos dichos en voz alta:** 4; si hay más, se dicen los 3 mejores y «y N más; dime más detalle» (la voz no soporta listas largas).
- **Aviso de caducidad:** a los 60 s sin respuesta se cancela y se registra en el log, como hoy.

### 2.2 Referente («eso/ese») (punto 4)

`_ultimo_referente` se rellena cuando un turno **nombra con claridad** uno o varios elementos: después de `recordar_dato`, de corregir, de resolver una elección, y de un `listar_memoria` (todos los elementos listados, con su numeración).

- **«eso/ese/esa/lo/la» solo se resuelve** si hay un referente de **un único elemento**, con ≤ 2 turnos del usuario de antigüedad y ≤ 120 s.
- Si el referente son varios elementos (tras un `listar_memoria`) o no hay ninguno o caducó → Chronnos **pregunta**: «¿A cuál te refieres? Dime el número o con tus palabras.» No adivina, no ejecuta nada.
- Decisión: el referente lo calcula el **código** (no el modelo). El modelo recibe `referencia="eso"` y el código decide si hay referente. Así se evita que el modelo invente una referencia.
- **Riesgo:** un «eso» que se refiere a algo que no es de la memoria (p. ej. «olvida eso» tras hablar de una ventana). Mitigación: solo se considera referente de memoria si en los últimos 2 turnos hubo una herramienta de memoria; si no, se pregunta.

### 2.3 Corregir (punto 1): herramienta nueva `corregir_dato`

Es un **añadido**, no cambia ninguna firma ni esquema existente (CLAUDE.md, regla 2). Hay que registrarla en los cuatro sitios donde están `recordar_dato_usuario/listar_memoria/olvidar_hecho`: la lista de `types.GenerateContentConfig(tools=[...])`, `_convertir_herramientas_a_json()` (para SambaNova, OpenRouter, GitHub Models, Cohere, Cloudflare y HF), `HERRAMIENTAS_CON_EFECTO` / `HERRAMIENTAS_MEMORIA` y el despachador `_ejecutar_herramienta_individual`. Más la regla 11 del prompt y los conjuntos `_RESPALDO_*` (para que «lo corregí» solo sea legítimo si corrió la herramienta).

```
corregir_dato(referencia: str, contenido_nuevo: str, modo: str = "reemplazar")
   modo: "reemplazar" | "ampliar"       # «ampliar» es el punto 5 (reglas)
```

Qué hace, en este orden (todo en código):
1. **Resolver el elemento** a corregir con el mismo resolvedor que `olvidar_hecho` (número, texto, referente). Si hay varios → diálogo `elegir_candidato` con `accion="corregir"`. Si «eso» sin referente → pregunta (2.2).
2. **Verificar `contenido_nuevo`** con la validación nueva (2.4). Si no pasa, **no se guarda** y se le dice al usuario qué no se entendió, sin culpar: «No estoy segura de haber entendido el dato; repítemelo.»
3. **Aplicar el reemplazo en el sitio** (mismo `id`):
   - hecho: `UPDATE hechos_cognitivos` (contenido cifrado, nueva `evidencia` = la frase real del usuario, `confianza='alta'`, nuevo embedding con `_calcular_embedding`, re-sincronizar su fila FTS5). El id y la importancia se conservan.
   - regla / preferencia: se reemplaza el texto del elemento con ese `id` dentro del perfil (`_modificar_perfil`).
   - nombre / trato: `recordar_dato` ya sobrescribe.
4. **Registrar el texto viejo en `olvidos`** (`_agregar_olvido_en`) para que el RAG no devuelva, desde el historial, el turno que contenía el dato equivocado. **Cuidado:** hoy ese filtro oculta cualquier turno que contenga el texto completo; el turno de la corrección dice «no, uno se llama Moka...» y no contiene el texto viejo completo, así que no se oculta. La prueba lo comprueba.
5. **Confirmación hablada breve:** «Corregido: ahora dice <el texto nuevo, máximo ~12 palabras>.». Sin confirmación previa (una corrección explícita del usuario no la necesita), pero **reversible**: se guarda el valor anterior en `_ultimo_reemplazo` durante la sesión, para «deshaz eso». El «deshaz» es una **mejora opcional** (ver sección 6, riesgo R-1); si se aprueba, es un caso más del enrutador local.

**Decisión pendiente para Benjamin:** ¿corregir sin pedir confirmación (propuesto) o pedir un «¿lo cambio?» como en el olvido? Propuesta: sin confirmación si hay **un solo** candidato claro (diferencia ≥ 0,25 entre el primero y el segundo) y con diálogo de elección si no.

### 2.4 Validación nueva del 60 % (puntos 1 y 5)

Hoy `cobertura_en_texto(contenido, frase) ≥ 0,6` mide el texto del modelo contra **solo** la frase del turno. Se reemplaza, **solo para `corregir_dato` y `recordar_dato_usuario`** (tipos `nombre`, `trato`, `dato`), por `verificar_contenido_nuevo(contenido, fuentes)` en rag_memoria.py (la función `cobertura_en_texto` y su firma no se tocan: la usa también la consolidación).

`fuentes` = la frase del usuario **+** sus 2 turnos anteriores del usuario (del buffer, solo `rol == "user"`) **+** el texto del elemento que se corrige (si lo hay). Reglas, en este orden:

1. **Detalles duros, 100 %:** toda **cifra** y toda **palabra con mayúscula inicial que no abra la oración** (nombres propios) del contenido deben aparecer (normalizadas) en las fuentes. Así «Moka» y «Cokoa» deben haber sido dichos; «Siamés», «tres», «Madrid» no pueden aparecer de la nada. Esta es la defensa contra «no debe añadir detalles que no dijo el usuario».
2. **Palabras de contenido, ≥ 60 %:** raíces de 4+ letras del contenido que **no** sean «de relleno» (verbos auxiliares y de trato como `tien, llam, ser, ten, hab, gust`, más `_RAICES_NARRADOR`) contra las fuentes. Con el relleno fuera, «Tienes dos gatos llamados Moka y Cokoa» queda en `gato, moka, coko` y se verifica contra las fuentes.
3. **Máximo de palabras nuevas sin respaldo:** a lo sumo 1 raíz sin respaldo (≈ conectores), si el contenido tiene ≤ 8 palabras de contenido.
4. **Longitud:** el contenido nuevo no puede ser > 1,5 × la longitud de las fuentes que lo respaldan, para evitar «relleno» largo.

Resultado de `verificar_contenido_nuevo`: `{ok, motivo, sin_respaldo: [...]}`. El motivo va al log y a las pruebas (no al usuario).

**Riesgos y por qué esta forma:** relajar el 60 % sin más abriría la puerta a invenciones. Por eso la relajación va **acompañada** de la regla 1 (nombres y cifras al 100 %) y de usar el contexto de los 2 turnos previos. Se documenta que un dato sin nombres ni cifras («le gusta el café fuerte») depende solo de la regla 2. Se prueba con un corpus de 30 pares (15 legítimos, 15 inventados), ver sección 4.

**Alternativa descartada:** pedirle al LLM que juzgue si el contenido es fiel. Gasta cuota, añade latencia y es justo el tipo de juicio que el código debe hacer.

### 2.5 Reglas limpias, ampliables y confirmación corta (punto 5)

1. **Limpieza determinista** `limpiar_regla(frase)` en cerebro.py (se aplica antes de guardar y es la base de `recordar_dato_usuario(tipo='regla')`):
   - quita relleno inicial (ya existe `_limpiar_frase_usuario`) y **muletillas intermedias y finales**: `eh, ehm, mmm, pues, o sea, bueno, este, a ver, ¿vale?, ¿ok?, ¿sí?, ¿me entiendes?, gracias, por favor` (lista cerrada, con tildes y sin ellas);
   - quita los marcadores de petición que no son parte de la regla: «recuerda que», «ten en cuenta que», «quiero que», «de ahora en adelante», «a partir de ahora», «siempre recuerda que»;
   - elimina repeticiones consecutivas de palabras («cuando cuando te pida» → «cuando te pida») y signos sueltos;
   - capitaliza la primera letra y termina con punto.
2. **Reescritura opcional del modelo, verificada.** `recordar_dato_usuario` ya recibe `contenido` del modelo. Para `regla`, si viene, se acepta **solo si** todas sus raíces de contenido están en la frase del usuario (100 %, sin añadir nada) y es más corto o igual que la limpieza determinista. Si no, se usa la limpieza determinista. Resultado: nunca se guarda algo que el usuario no dijo, y si el modelo ordena bien la frase, se guarda más limpia. No se hace una petición extra al LLM (cuota $0).
3. **Ampliar** (`corregir_dato(modo="ampliar")`): «súmale a esa regla que también ...» → resuelve la regla (por el referente: la que se acaba de guardar o listar; si hay duda, pregunta), limpia el añadido con `limpiar_regla`, y guarda `regla_vieja.rstrip('.') + "; " + añadido`. Verifica el tope `MAX_CARACTERES_FRASE`; decisión: **subir ese tope a 300 solo para reglas** (hoy 200), porque una regla ampliada se acerca al tope enseguida. Si aun así se pasa, se rechaza con el mensaje «La regla quedaría muy larga; ¿quieres que la guarde como otra regla?».
4. **Confirmación hablada corta:** `recordar_dato` pasa de «Listo, guardé la regla: <texto completo>» a «Listo, guardé la regla número 3.» (reglas y preferencias). El texto completo se puede oír con «léeme mis reglas». Las pruebas comprueban que la respuesta tiene ≤ 8 palabras.
5. Las reglas ya guardadas **no se reescriben automáticamente** (no se toca lo que el usuario ya tiene). El usuario puede limpiar una existente con «corrige la regla 2: ...».

### 2.6 No decir «El usuario» (punto 6)

- **Generación:** la plantilla de consolidación pasa a pedir el hecho «en segunda persona, dirigido al usuario» («Tienes dos gatos: Moka y Cokoa»). La instrucción 1 de la plantilla no cambia. El hecho sigue validándose contra la evidencia como hasta ahora.
- **Lectura (render):** función `a_segunda_persona(texto, nombre)` en rag_memoria.py, usada **solo al mostrar** (`listar_memoria` en cerebro, `_bloque_recuerdos` para el prompt), nunca al guardar. Convierte «El usuario tiene…» con una tabla cerrada de ~25 verbos frecuentes (tiene→tienes, es→eres, se llama→te llamas, vive→vives, trabaja→trabajas, estudia→estudias, prefiere→prefieres, le gusta→te gusta, quiere→quieres, usa→usas, juega→juegas, tiene→tienes…). Si el verbo no está en la tabla, **no conjuga** y usa la forma segura «Sobre ti: <resto en infinitivo sin sujeto>»; si tampoco es posible, deja el texto sin el sujeto. Así nunca produce una frase mal conjugada.
- **Prompt:** el bloque `[USUARIO]` ya da el nombre; el bloque de recuerdos usa el **nombre** cuando se conoce («Benjamin tiene dos gatos», que es 3.ª persona y no requiere conjugar) y «tú» en la lista hablada. Sin nombre → «tú» con la tabla.
- **Migración:** los hechos antiguos («El usuario ...») **no se reescriben en la base** (ya cifrados, con evidencia y FTS); se traducen al mostrar. Se puede añadir una migración opcional y reversible en una tarea aparte; la prueba de render cubre los antiguos.
- **Riesgo:** una tabla de verbos no cubre todo. Es aceptable porque el fallback es seguro y las pruebas incluyen los 25 hechos más comunes.

### 2.7 Buffer de RAM de 8.000 caracteres (punto 7)

**Investigación (hecha en esta rama leyendo el código; la medición real es el primer paso de la implementación):**
- Conteo inflado hasta 3× de cada resultado de herramienta (tabla, punto 7).
- El recorte quita `pop(0)` turnos sueltos: puede dejar un asistente sin el mensaje del usuario que lo causó y un resultado `tool` sin su llamada.
- Se envían todos los turnos al proveedor; el tope de 8.000 caracteres es el único límite, y no distingue conversación de resultados de herramientas.

**Propuesta, en tres capas (de menor a mayor riesgo; se implementan en este orden y se miden entre capas):**

1. **No contar dos veces (obligatoria).** `longitud_caracteres` cuenta el texto una vez: el turno `tool` cuenta solo `texto`; el turno del asistente no cuenta `herramientas` que ya están en turnos `tool` (los guarda para telemetría, pero no suman). Es un cambio localizado y no cambia lo que se manda a los modelos. Se espera ya menos de la mitad de expulsiones; se **mide** en las pruebas.
2. **Proteger la conversación (obligatoria).** Dos presupuestos: `texto conversacional` (user + assistant) y `resultados de herramientas` (tool). Constantes nuevas: `MIN_TURNOS_PROTEGIDOS = 6` (los últimos 6 turnos user/assistant **nunca** se descartan por el presupuesto de herramientas) y un tope propio para herramientas de 3.000 caracteres. Cuando se excede, **primero** se descartan o se comprimen los resultados `tool` más antiguos (se dejan como `[Acción] <una línea>`), y **después**, si hace falta, los turnos conversacionales más antiguos **por vueltas completas** (user + sus tool + su assistant), nunca sueltos.
3. **Subir el tope total de 8.000 a 12.000 (opcional, decidir con las mediciones).** Solo si tras (1) y (2) sigue perdiendo contexto útil. Costo: más tokens por petición en cada proveedor de la cascada (los modelos de la cascada admiten 8k+ tokens de sobra; el límite real es la cuota por minuto de tokens, no la ventana). Se mide el efecto sobre la latencia y el tamaño del prompt.

**Contratos:** `BufferMemoriaCortoPlazo.__init__(max_caracteres, max_tokens_estimados)`, `ajustar_limite`, `agregar_*` y `obtener_*` conservan sus firmas. Las constantes nuevas son atributos con valores por defecto. `obtener_resumen_sesion()` mantiene sus claves y añade `turnos_descartados_por_vuelta` (dato para la medición).

**Lo que NO se hace:** no se resume la conversación con un LLM (cuota y riesgo de inventar), y no se toca `_turnos_pendientes` (la consolidación no depende del buffer).

### 2.8 Hablar de la memoria no ejecuta otras acciones (punto 8)

Dos defensas, ambas en código y sin llamar al LLM:

1. **Clasificador de intención de memoria** `_es_intencion_memoria(comando)` (regex sobre texto normalizado): frases que hablan de «mi memoria», «lo que recuerdas / sabes de mí», «mis reglas / preferencias / datos», «olvida / borra / corrige / cambia / edita / actualiza ... (la regla|el dato|lo de...)», «súmale a esa regla», «no, uno se llama...» (corrección con diálogo activo), y cualquier frase mientras `_dialogo_memoria` esté activo. Es conservador: ante la duda **no** activa el modo memoria.
2. **Modo memoria por turno:** si el clasificador activa, ese turno solo ofrece al LLM el subconjunto `HERRAMIENTAS_MEMORIA` (+ `resolver_confirmacion_cierre` si hay un guardado pendiente, para no bloquearlo). Se aplica a **todos** los proveedores: la lista de `tools=[...]` de Gemini y la de `_convertir_herramientas_a_json()` (se le añade un parámetro opcional `solo=None`, compatible con las llamadas actuales). Además, **cinturón y tirantes**: `_ejecutar_react` rechaza en modo memoria cualquier herramienta que no sea de memoria (la registra en el log y devuelve «no ejecutada»), por si un proveedor ignorara la lista.
3. **Frases ambiguas** («abre la memoria» podría ser el programa Memoria o la pestaña de memoria de un sitio): no se activa el modo memoria y Chronnos pregunta («¿Te refieres a lo que recuerdo de ti o a abrir algo en el equipo?») solo si la frase contiene «memoria» + verbo de abrir y no hay ventana abierta con «memoria» en el título (usa `_obtener_resumen_ventanas`). Es un caso estrecho; ante cualquier duda, prima no ejecutar nada.
4. **Respaldo en la verificación de acciones:** `_RESPALDO_ABRIR` ya no cuenta `navegar_a_url` en modo memoria, así que «te abrí tu memoria» sin herramienta de memoria se detecta como imitación.

**Riesgo:** un falso positivo del clasificador bloquea herramientas legítimas en ese turno («borra la regla de oro del archivo...»). Mitigación: el modo dura **un turno**, el clasificador exige vocabulario de memoria (no solo «borra»), y la prueba incluye un corpus de falsos positivos (acciones legítimas que **no** deben activarlo).

---

## 3. Cambios por archivo

| Archivo | Cambio |
|---|---|
| **cerebro.py** | `_dialogo_memoria`, `_ultimo_referente`, `_enrutar_dialogo_memoria` (alias `_enrutar_olvido_pendiente`); `_resolver_referencia_olvido` devuelve **lista** de candidatos y soporta «todo lo de X»; `olvidar_hecho` multi con una sola confirmación que dice cuántos son; `corregir_dato` (+ registro en 4 sitios + regla 11 del prompt); `limpiar_regla`; `_es_intencion_memoria` y modo memoria en `procesar_respuesta`/`_ejecutar_react`/`_convertir_herramientas_a_json(solo=None)`; `listar_memoria` con `a_segunda_persona`; confirmación corta de reglas. |
| **rag_memoria.py** | `verificar_contenido_nuevo`, `a_segunda_persona`, `actualizar_hecho(id, contenido, evidencia)` (UPDATE + embedding + FTS), `reemplazar_regla/preferencia(id, texto)`, plantilla de consolidación en 2.ª persona, `_bloque_recuerdos` con nombre/«tú», `recordar_dato` con mensaje corto y tope de 300 para reglas. `cobertura_en_texto` y `consolidar_sesion_cognitiva` conservan su firma. |
| **memoria.py** | Conteo sin duplicados, presupuestos separados, `MIN_TURNOS_PROTEGIDOS`, recorte por vueltas. Firmas públicas sin cambio. |
| **main.py** | Sin cambios previstos. |
| **pruebas/pruebas_memoria_calidad.py** (nuevo) | Suite de nivel 1 de esta rama (sección 4). Las suites existentes (`pruebas_memoria.py`, `pruebas_guardado.py --nivel 1`, `pruebas_cuota.py`) se siguen ejecutando y deben seguir en verde. |
| **docs/informes/** | Informe de la rama al final, como la anterior. |

Reglas de CLAUDE.md que se respetan: sin `except: pass` (excepciones específicas o log), sin firmas existentes cambiadas (solo parámetros opcionales y herramientas **nuevas**), costo $0 (nada de peticiones extra al LLM: todo es código local), `py_compile` de lo tocado, y las pruebas con LLM, embeddings y reloj simulados, sin red y con clave maestra temporal (no tocan `.chronnos`).

---

## 4. Pruebas nuevas (nivel 1, sin red) por punto

Archivo `pruebas/pruebas_memoria_calidad.py`, mismo estilo que `pruebas_memoria.py` (entorno aislado por prueba, embeddings con hash determinista, reloj inyectable). Cada caso lleva un código `Q-nn`. Se ejecutan también con `PYTHONIOENCODING=utf-8` (problema de consola cp1252 visto en la rama anterior).

| Punto | Casos |
|---|---|
| **1 Corregir** | (a) «no, uno se llama Moka y la otra Cokoa» con el hecho previo «Tienes dos gatos: Max y Luna» → se reemplaza en el sitio (mismo id, el viejo ya no existe, el FTS devuelve el nuevo y no el viejo); (b) el modelo añade «de raza siamesa» → **rechazado**, el hecho no cambia; (c) el modelo inventa un nombre («Pelusa») → rechazado; (d) corrección que usa contexto del turno anterior («dos gatos» dicho antes) → aceptada; (e) corrección de nombre, de trato, de regla, de preferencia; (f) el texto viejo queda en `olvidos` y no se resucita desde el historial, **y** el turno de la corrección no se oculta; (g) corpus de validación: **30 pares (15 legítimos, 15 inventados)**: se informa «n/30 clasificados bien» y se exige 30/30 en los de nombres y cifras; (h) con la validación vieja (60 % de la frase sola) los casos (a) y (d) fallan: se deja una prueba que lo demuestra (regresión). |
| **2 Desambiguación** | Con tres hechos de gatos: «olvida lo de mis gatos» → lista numerada y estado guardado; «la primera», «la segunda», «el 3», «el tres», «ese», «la última», «las dos primeras» → resuelven el candidato correcto; «el 7» (fuera de rango) → vuelve a preguntar sin borrar; frase no relacionada → cancela el diálogo y sigue su camino; TTL de 60 s con reloj simulado; la numeración dicha no cambia aunque la memoria cambie en medio. Ídem con `accion="corregir"`. |
| **3 Olvidar varios** | «olvida todo lo de mis gatos» con 4 elementos de 3 tipos → **una** sola pregunta que dice «4 cosas»; «sí» borra las 4 con **una** llamada a `aplicar_olvidos`; «no» no borra ninguna; «sí» tras el TTL no borra; con 12 coincidencias → pide afinar y no borra; el hecho con evidencia desaparece del historial (como `olvidar_hecho`); un elemento que no contiene el tema («gato» ≠ «gatillo», raíces) no entra; intento de borrado por el modelo sin confirmación → no borra nada. |
| **4 «eso/ese»** | «olvida eso» sin referente → pregunta y no toca nada; tras `recordar_dato` de un solo elemento → lo resuelve; tras `listar_memoria` (varios) → pregunta; referente caducado por tiempo y por turnos → pregunta; «eso» tras una acción que no es de memoria → pregunta; «corrige eso: ...» igual. |
| **5 Reglas** | 20 frases con muletillas del reconocimiento de voz → regla guardada sin muletillas (comparación exacta con el resultado esperado); `contenido` del modelo con palabras añadidas → se descarta y se usa la limpieza determinista; `contenido` del modelo válido y más corto → se usa; «súmale a esa regla que...» amplía la regla correcta (la guardada/listada), queda ≤ 300; sin referente → pregunta; el resultado de guardar tiene **≤ 8 palabras** y no contiene la regla; la regla duplicada tras limpiar se detecta; las reglas viejas no se tocan. |
| **6 «El usuario»** | `listar_memoria` y el bloque de prompt, con 25 hechos antiguos, **no contienen** «el usuario» (sin distinguir mayúsculas); con y sin nombre; los verbos conjugados bien («Tiene→Tienes»); verbo desconocido → fallback «Sobre ti:»; hechos nuevos del extractor en 2.ª persona; la plantilla de consolidación ya no pide 3.ª persona; el texto guardado en la base de datos de los hechos antiguos **no cambia** (solo se traduce al mostrar). |
| **7 Buffer** | Simulación de **una sesión de 30 vueltas** con herramientas de 300–800 caracteres: se mide **antes** (código actual, usa `git stash`/copia de la clase vieja en la prueba) y **después**: turnos expulsados por vuelta y cuántos de los últimos 6 turnos conversacionales siguen presentes. Criterios: (a) ninguna duplicación en el conteo (`sum(len(texto))` ≈ `caracteres_acumulados`); (b) los últimos 6 user/assistant siempre presentes; (c) se descarta por vueltas completas, no turnos sueltos; (d) los resultados `tool` antiguos se comprimen antes que la conversación; (e) las firmas públicas y `obtener_resumen_sesion` conservan sus claves; (f) el historial formateado para Gemini y OpenAI no empieza con un asistente huérfano. Las cifras de «antes/después» se registran **medidas** en el informe. |
| **8 Sin otras acciones** | Clasificador: 25 frases que **deben** activar el modo memoria («edita mi memoria», «qué recuerdas de mí», «cambia la regla 2», «borra lo de mis gatos»…) y 25 que **no** («borra el archivo notas», «abre la calculadora», «busca recetas de gatos»…): se exige 50/50 y se informa. Con el modo activo: la lista de herramientas enviada a Gemini y a los 6 proveedores OpenAI-compatibles es **solo** el subconjunto de memoria; un LLM simulado que pide `navegar_a_url` → no se ejecuta (se cuenta cuántas veces se llamó al navegador: **0**); sin modo memoria la lista completa sigue intacta (regresión); con guardado pendiente, `resolver_confirmacion_cierre` sigue disponible. |
| **Transversal** | Extremo a extremo con LLM simulado: «tengo dos gatos, Max y Luna» → consolidación → «no, uno se llama Moka y la otra Cokoa» → «qué recuerdas» → «olvida todo lo de mis gatos» → «sí» → memoria vacía de gatos tras reiniciar el proceso simulado. `py_compile` de todo lo tocado. Las tres suites previas siguen en verde (65 + 229 + 157 casos). |

**Pruebas que solo puede hacer Benjamin en su PC (voz real):** (1) decir «recuerda que tengo dos gatos, Max y Luna», luego «no, uno se llama Moka y la otra Cokoa» y «qué recuerdas de mí»; (2) «olvida todo lo de mis gatos» → debe decir cuántos son y esperar un sí; (3) decir «olvida eso» sin contexto → debe preguntar; (4) decir una regla con muletillas («eh, pues recuerda que cuando te diga buenos días, o sea, me digas la hora, ¿vale?») y comprobar con «léeme mis reglas»; (5) «súmale a esa regla que también me diga el clima»; (6) hablar 10–12 vueltas con herramientas y preguntar «¿de qué estábamos hablando hace un rato?»; (7) decir «edita mi memoria» y comprobar que **no** se abre ninguna ventana ni el navegador. Mic, ventanas y navegador solo se prueban en su PC (CLAUDE.md, regla 7).

---

## 5. Orden de implementación y commits

Un commit por grupo, con `py_compile` y las suites en verde antes de cada uno, y las pruebas **escritas antes** que el código de su punto (se ve primero que fallan).

| # | Commit | Depende de |
|---|---|---|
| 0 | `docs: plan de calidad de memoria` (este documento, hecho) | — |
| 1 | `fix(memoria): el buffer no cuenta dos veces los resultados y protege la conversación` (punto 7, capas 1 y 2, con medición antes/después) | — |
| 2 | `feat: verificar_contenido_nuevo y a_segunda_persona (rag_memoria)` (base de los puntos 1, 5 y 6) | — |
| 3 | `feat: estado de diálogo de memoria, referente y elección de candidatos` (puntos 2 y 4) | 2 |
| 4 | `feat: olvidar varios con una confirmación` (punto 3) | 3 |
| 5 | `feat: corregir_dato (reemplazar y ampliar) y reglas limpias con confirmación corta` (puntos 1 y 5) | 2, 3 |
| 6 | `fix: sin «El usuario» al listar ni en el prompt; la consolidación escribe en 2.ª persona` (punto 6) | 2 |
| 7 | `fix: hablar de la memoria solo ofrece herramientas de memoria` (punto 8) | 3, 5 |
| 8 | `test: pruebas_memoria_calidad.py completas` + informe en `docs/informes/` | todos |

Orden recomendado por riesgo: el buffer (1) primero porque es el más independiente y la medición «antes» debe hacerse sobre el código actual.

---

## 6. Riesgos y decisiones abiertas

| ID | Riesgo | Mitigación / decisión |
|---|---|---|
| R-1 | Una corrección aplicada al elemento equivocado | Un solo candidato claro (margen ≥ 0,25) o diálogo de elección; la confirmación dice el texto nuevo; se guarda el valor anterior para un «deshaz eso» (opcional). **A decidir:** ¿se implementa el «deshaz»? Propuesta: sí, en una sola sesión, porque cuesta poco (un campo en RAM). |
| R-2 | Relajar el 60 % deja pasar invenciones | Reglas duras de nombres y cifras al 100 % + corpus de 30 pares con exigencia 30/30 en nombres/cifras; solo se aplica a `corregir_dato` y `recordar_dato_usuario`, nunca a la consolidación. |
| R-3 | Errores del reconocimiento de voz en nombres («Moka» → «Mocca») | La confirmación hablada repite el texto nuevo para que el usuario lo oiga y pueda corregir. Es el mismo problema de siempre y no se resuelve aquí. |
| R-4 | «Todo lo de mis gatos» borra de más | Una sola confirmación con el número exacto; tope de 8 a la vez (más → pedir que se afine); coincidencia por raíces (no por subcadena); solo los elementos de memoria (nunca el historial de turnos, que sigue siendo el registro literal). |
| R-5 | Falsos positivos del clasificador de memoria | Modo de un turno, vocabulario propio de memoria, corpus de 25 negativos. |
| R-6 | Compatibilidad con los 7 proveedores | La herramienta nueva se agrega al esquema JSON de OpenAI (todos los proveedores salvo Gemini) y a Gemini; la lista reducida se aplica a ambos. Prueba dedicada. Cohere y HF a veces ignoran `tools`: el filtro del arnés ReAct (2.8.2) es la segunda barrera. |
| R-7 | Más tokens por petición si se sube el buffer a 12.000 | Es opcional (capa 3) y se decide con la medición, no antes. |
| R-8 | `corregir_dato` usa más tools: aumenta el prompt de herramientas | Una herramienta más sobre ~40; sin impacto medible esperado; se verifica el tamaño del esquema. |
| R-9 | Hechos antiguos con «El usuario» y verbos fuera de la tabla | El fallback seguro («Sobre ti: …») nunca conjuga mal. La tabla se amplía con los verbos reales que aparezcan en la memoria de Benjamin. |

**Fuera de alcance (no se hace en esta rama):** nada de las fases 6 y 7, Anexo 1 y Meta Anexo; nada de Fase 5 (UI); no se cambia el almacenamiento, el cifrado ni la búsqueda híbrida; no se resume con un LLM; no se añade ninguna API de pago.

---

## 7. Criterio de «terminado»

1. Los 8 puntos tienen sus pruebas nuevas en verde (sin red, LLM simulado) y `py_compile` de lo tocado.
2. Las tres suites previas siguen en verde (65 + 229 + 157) y `git ls-files` no incluye `.chronnos`, `.enc`, `.db`, `.corrupto_*.json` ni claves.
3. Las cifras del buffer (expulsiones por vuelta, antes y después) están **medidas** y en el informe; lo no medido va como descripción cualitativa.
4. Benjamin hace las 7 pruebas por voz de la sección 4 y las anota en el informe.
5. Informe en `docs/informes/` y commit **antes** de cualquier merge a `main`.

---

## 8. Decisiones del usuario (Benjamin, 2026-12-04)

Estas decisiones resuelven las preguntas abiertas de las secciones 2.3, 2.5, 2.7, 2.8 y 6 (R-1). Donde contradicen el texto anterior, **prevalecen estas**.

1. **`corregir_dato` sin confirmación previa solo con un candidato claro** (margen ≥ 0,25 entre el primero y el segundo), y **siempre dice en voz alta «Cambié X por Y»** (X = texto anterior, Y = texto nuevo). Con varios candidatos o poca similitud **pregunta** (diálogo de elección).
2. **«Deshaz eso» solo deshace la última acción**, dentro de la sesión abierta. El buffer de deshacer **se vacía al cerrar** la sesión (no se persiste).
3. **Tope de reglas: de 200 a 300 caracteres, máximo 10 reglas.** Se **mide cuánto crece el prompt** con 10 reglas de 300 caracteres y se informa.
4. **El commit del buffer de RAM va primero o segundo** (se mantiene como commit 1 del orden de la sección 5).
5. **Si el modelo pide una herramienta bloqueada en un turno de memoria, se pregunta al usuario** en vez de ignorarla (sustituye al «devuelve no ejecutada» silencioso de 2.8.2).

**Restricciones de ejecución:** al final de cada commit se ejecutan las tres suites con `--nivel 1` y `PYTHONUTF8=1`. No se ejecuta nivel 2 ni nada que gaste cuota real de Gemini.
