# Informe: calidad de la memoria (rama `fix/memoria-calidad`)

Fecha: 2026-12-04. Plan: `docs/plan_memoria_calidad.md` (decisiones del usuario en la sección 8).

## Qué se hizo (un commit por punto)
| Commit | Punto |
|---|---|
| c591ebb | Buffer de RAM: conteo único, presupuesto propio de herramientas, compresión de resultados antiguos, 6 turnos protegidos |
| 9bc578f | `verificar_contenido_nuevo` y `a_segunda_persona` |
| d05a2ee | Estado de diálogo, referente («eso») y elección numerada de candidatos |
| ffb4250 | Olvidar varios con una sola confirmación |
| e4353df | `corregir_dato` (reemplazar/ampliar), deshacer y reglas limpias |
| 5ab8f7f | Sin «El usuario» al listar ni en el prompt |
| 70c8a6c | Hablar de la memoria solo ofrece herramientas de memoria |
| (este) | Prueba transversal e informe |

Principio: lo que se guarda, corrige o borra lo decide el código a partir de la frase REAL del usuario; el modelo propone y el código verifica.

## Pruebas (`--nivel 1`, `PYTHONUTF8=1`, sin cuota de Gemini)
| Suite | Resultado |
|---|---|
| pruebas_memoria_calidad (nueva) | 161/161 |
| pruebas_memoria | 157/157 |
| pruebas_guardado | 229/229 |
| pruebas_cuota | 65/65 |

Nivel 2 no se ejecutó (decisión del usuario). `py_compile` de lo tocado: correcto.

## Cifras medidas
- Buffer (30 vueltas simuladas, herramientas de 300–800 caracteres): turnos expulsados por vuelta 2,67 → 0,90; vueltas visibles 3 → 21; 6/6 últimos turnos presentes en ambos casos.
- Prompt, bloque [USUARIO]+[REGLAS]: vacío 181 caracteres; 10 reglas de 200 = 2294; 10 de 300 = 3294 (+1000 caracteres, unos 250 tokens, solo si se llenan al máximo). Con 20 preferencias largas: 3446 (tope 3500).
- Verificación de contenido nuevo: corpus de 30 casos, 30/30. Traducción de 25 hechos antiguos a 2.ª persona: 25/25 correctos.
- Clasificador del modo memoria: 25 frases que deben activarlo y 25 que no, 50/50 (corpus propio; no es una medida sobre habla real).

## Errores encontrados y solución
- `obtener_resumen_sesion` fallaba si `pasos_resumen` era texto: se valida el tipo.
- Deshacer no restauraba la evidencia original: se guarda `evidencia_anterior`.
- Las pruebas del modo memoria fallaban porque el LLM simulado pedía navegar en cualquier frase y «qué hora es» tiene atajo local antes del enrutador: se corrigió la prueba, no el código.
- La verificación rechazó una corrección con «tres» que el usuario no había dicho: comportamiento correcto.

## Desviaciones del plan
- `limpiar_regla` no capitaliza ni añade punto (rompería suites previas).
- `_olvido_pendiente` se conserva junto a `_dialogo_eleccion` por compatibilidad.
- Verificación más estricta: 0 fallos con ≤3 palabras de contenido.
- «ese» con varios candidatos repregunta.
- Deshacer solo cubre correcciones y ampliaciones.
- Un «sí/no» pendiente sobrevive a las consultas de hora/fecha (atajo anterior al enrutador); el TTL de 60 s lo acota.

## Pruebas de voz para Benjamin (no automatizables)
1. «Tengo dos gatos, Moka y Cokoa» → cerrar sesión → abrir → «¿qué recuerdas de mí?».
2. «No, tengo tres gatos: Moka, Cokoa y Nube» → debe decir «Cambié X por Y».
3. «Deshaz eso» → vuelve al dato anterior; tras cerrar la sesión ya no deshace.
4. «Olvida todo lo de mis gatos» → una sola pregunta → «sí».
5. «Edita mi memoria» → no debe abrir el navegador ni apps; «abre la memoria» debe preguntar a qué te refieres.
6. Una regla de más de 300 caracteres o la regla número 11 → debe rechazarse con aviso.

## Pendientes
- Medir el clasificador del modo memoria con frases reales de voz.
- No se ha probado con cuota real de Gemini ni con micrófono.
- Merge a `main` tras la revisión de Benjamin.
