# CLAUDE.md — Proyecto Chronnos

Agente autónomo de IA por voz para Windows 10, en Python 3.13.5 (venv). Proyecto de título de Benjamin.
Pilares: **costo $0 USD**, bajo impacto local, memoria propia construida desde cero, modularidad estricta.

## Idioma
Responder, comentar código y redactar informes SIEMPRE en español.

## Estado de fases (Barrera de Desarrollo Estricta)
- Fases 1, 2 y 3 (cerebro, voz, manos/ojos/entorno): COMPLETADAS.
- Fase 4 Partes 1–5 (memoria RAM, SQLite WAL, RAG, cifrado DPAPI+Fernet, búsqueda híbrida FTS5+RRF): COMPLETADA.
- **Fase 5 (Interfaz UI y .exe): ACTIVA.** Se avanza parte por parte (ver abajo). No adelantar partes no autorizadas.
- Fases 6, 7, Anexo 1 y Meta Anexo: BLOQUEADAS. No implementar nada de ellas.

## Estructura (todo en la raíz)
- `main.py` arranque y bucle principal · `cerebro.py` cascada Multi-API, enrutador, ReAct (5 pasos), function calling
- `audio.py` STT, wake-word, edge-tts en RAM, barge-in, anti-eco · `control_sistema.py` Windows, ventanas, confirmación de guardado
- `navegador_web.py` Playwright + perfil Opera GX (executor de 1 hilo) · `gestor_archivos.py` · `vision.py` · `agenda_y_tiempo.py`
- `memoria.py` · `persistencia_sqlite.py` · `rag_memoria.py` (sentence-transformers all-MiniLM-L6-v2) · `seguridad_memoria.py`
- `.chronnos/` datos locales cifrados (NO tocar a mano) · Informes: `..\informes_Chronnos\` (fuera del repo)

## Comandos
- Python SIEMPRE del venv: `.\venv\Scripts\python.exe`
- Ejecutar: `.\venv\Scripts\python.exe main.py`
- Compilar/verificar: `.\venv\Scripts\python.exe -m py_compile <archivo>.py`

## Reglas
1. **Secretos:** JAMÁS leer, mostrar ni modificar `.env`, `.chronnos/.master_key.dpapi` ni archivos `*.enc`. Los nombres de variables están en `.env.example`.
2. **Contratos:** no cambiar firmas de funciones existentes ni esquemas JSON de function calling salvo pedido explícito. Mantener compatibilidad con todos los proveedores de la cascada (Gemini, SambaNova, OpenRouter, GitHub Models, Cohere, Cloudflare, HF).
3. **Errores y recursos:** prohibido `except: pass`. Capturar excepciones específicas o registrarlas. Liberar siempre recursos (`.close()`, `.stop()`, hilos, `pygame.mixer`, Playwright).
4. **Costo $0:** solo librerías locales y cuotas gratuitas. No agregar APIs de pago.
5. **Cambios incrementales:** parches localizados antes que reescrituras. Explicar la causa raíz técnica de cada cambio.
6. **Idempotencia:** antes de editar, revisar el archivo. Si lo pedido ya existe y funciona, no reescribirlo; solo informarlo.
7. **Verificación:** cada grupo de cambios termina con `py_compile` de los archivos tocados y una instrucción de prueba concreta para Benjamin (micrófono, ventanas y navegador solo se prueban en su PC).
8. **Dependencias:** si se instala algo, actualizar `requirements.txt` con `pip freeze` del venv.

## Cierre de cada parte (obligatorio, en este orden)
1. `py_compile` de lo modificado.
2. **Commit primero** en rama `feature/fase5-parteN-<nombre>` (protege el trabajo si se acaban los tokens).
3. Informe PDF en `..\informes_Chronnos\` (reportlab, `Paragraph` con `wordWrap='CJK'`, tablas con `repeatRows=1`) con: fecha `YYYY-MM-DD HH:MM:SS`, pruebas y verificación, errores y soluciones, métricas, entorno/hardware, resiliencia, mejoras sugeridas (solo dentro de fases activas).
4. **Métricas honestas:** solo porcentajes o tiempos efectivamente medidos, indicando cómo (ej. "47/50 intentos"). Lo no medido va como descripción cualitativa.
Si los tokens se agotan, el relevo (Copilot) hace: `git status`/`git diff`, `py_compile`, informe pendiente y merge a `main`.

## Plan Fase 5 (orden: 1 → 2 → 3 y 4 → 5 → 6)
Regla de oro: **el núcleo nunca sabe que existe una ventana**; solo emite eventos.
1. **Desacople:** `eventos.py` (bus thread-safe con `queue.Queue`; eventos `estado`, `mensaje`, `accion`, `confirmacion`, `nivel_audio`). Reemplazar `print()` por eventos/`logging`. La confirmación de guardado (`REQUIERE_CONFIRMACION_GUARDADO` / `resolver_confirmacion_cierre()`) debe poder resolverse por voz O por evento de la UI. **Timeouts en todas las llamadas LLM, incluido el camino de streaming `generate_content_stream`.** Adaptador de consola. *Termina:* funciona igual en consola vía bus, sin `print()` en módulos, ninguna API colgada congela el sistema.
2. **Ventana y bitácora:** pywebview (`interfaz/index.html`, `estilos.css`, `app.js`). Python→JS con `evaluate_js` agrupado (~10/s); JS→Python con `js_api`. Bitácora usuario (mensajes, acciones resumidas, confirmaciones) + log técnico `RotatingFileHandler` en `%APPDATA%\Chronnos\logs\`. *Termina:* conversación visible, botones de confirmación funcionan, cierre limpio sin hilos ni micrófono tomados.
3. **Avatar:** esfera de puntos en `<canvas>` reactiva a `nivel_audio`. Entrada = energía del micrófono; salida = envolvente simulada mientras habla (decodificar MP3 a PCM solo si sobra tiempo). Estados: reposo, escuchando, pensando, hablando. No dibujar con ventana oculta. *Termina:* reacciona a los 4 estados, CPU baja en reposo.
4. **Configuración:** `config.json` en `%APPDATA%\Chronnos\` con defaults y validación. Pestañas: Avatar y Estado, Audio y Voz, Claves API (enmascaradas, cifradas con DPAPI, nunca en config ni logs), Personalidad, Agenda y Memoria (borrar con confirmación). *Termina:* persiste tras reinicio, ninguna clave en texto plano.
5. **Segundo plano:** pystray (`run_detached()`; probar primero en script mínimo junto a pywebview), cerrar = ocultar, aviso la primera vez, instancia única (mutex), pausar escucha libera el micrófono, inicio con Windows (`HKCU\...\Run`). *Termina:* sigue respondiendo con la ventana cerrada, sin procesos duplicados.
6. **Empaquetado:** PyInstaller `--onedir`, rutas vía `%APPDATA%`/`ruta_recurso()`, instalador Inno Setup, prueba en VM Windows limpia. *Termina:* instala y funciona en una VM sin Python.

## Pendientes conocidos
- `requirements.txt` desactualizado (faltan sentence-transformers/torch): regenerar con `pip freeze`.
- Antes de la Parte 6: evaluar reemplazar PyTorch por ONNX (`onnxruntime`) para el mismo modelo de embeddings (peso del .exe, RAM, futuro servidor de 4 GB).
- Revisar dependencias posiblemente sin uso (`pyttsx3`, `playsound`, `google-ai-generativelanguage`, `anthropic`) antes de eliminarlas.
- `__pycache__` contiene un `.pyc` de Python 3.11: algo se ejecutó fuera del venv.
