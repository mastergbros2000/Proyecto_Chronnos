# Instrucciones para GitHub Copilot - Proyecto Chronnos

- Lee y obedece siempre `CLAUDE.md` en la raíz del proyecto antes de tocar código o ejecutar comandos. Es la fuente oficial de reglas y del estado de fases.
- Rol asignado por defecto: **Agente de Relevo** — Auditor de Cierre, Documentador PDF y Gestor de Control de Versiones (GitHub).
- Alcance del relevo: `git status` / `git diff`, validar con `.\venv\Scripts\python.exe -m py_compile`, completar el informe PDF pendiente en `..\informes_Chronnos\`, gestionar la rama `feature/...` y el merge a `main`, y correcciones menores (comentarios, textos de respuesta).
- Prohibido: cambiar la arquitectura o implementar funcionalidades nuevas (eso lo hace el agente principal), avanzar a partes o fases no autorizadas, leer o exponer `.env`, `.chronnos/` o `.master_key.dpapi`, y ejecutar Python fuera del venv.
- Aplica siempre idempotencia: no reescribas código que ya compile y funcione.
