import os
import sys
import signal
import pygame
import time
import re
import unicodedata

from audio import (
    hablar, 
    hablar_stream, 
    escuchar, 
    detener_habla,
    reproducir_chime_activacion, 
    reproducir_chime_ejecucion
)
from cerebro import procesar_respuesta, generar_stream_oraciones, interrupcion_stream, consumir_orden_sistema
from control_sistema import cancelar_pendiente_por_orden
from agenda_y_tiempo import registrar_callback_voz, cargar_y_reprogramar_recordatorios_existentes
from navegador_web import cerrar_navegador
from memoria import memoria_activa, limpiar_buffer
from seguridad_memoria import inicializar_seguridad
from persistencia_sqlite import (
    inicializar_db,
    crear_sesion,
    cerrar_sesion,
    volcar_buffer_a_sqlite,
    generar_respaldo_rotativo
)
# Fase 4 (Parte 3): Módulo RAG de Memoria Cognitiva
from rag_memoria import (
    inicializar_rag,
    evaluar_sugerencia_proactiva,
    consolidar_sesion_cognitiva,
    iniciar_idle_worker,
    notificar_actividad
)
from cerebro import generar_con_respaldo as _llm_ligera_wrapper

# Enlace proactivo de alarmas y agenda con el sintetizador de voz
registrar_callback_voz(hablar)
cargar_y_reprogramar_recordatorios_existentes()
print("[Memoria a Corto Plazo: Buffer volátil en RAM inicializado y activo]")

# Fase 4 (Parte 4): Inicialización criptográfica DPAPI — DEBE ir antes de DB y RAG
try:
    inicializar_seguridad()
    print("[Seguridad DPAPI: Clave maestra Fernet cargada correctamente]")
except Exception as _e_seguridad:
    print(f"[Seguridad DPAPI: ERROR CRÍTICO al inicializar cifrado -> {_e_seguridad}]")
    sys.exit(1)

# Fase 4 (Parte 2): Inicialización de persistencia relacional SQLite
inicializar_db()
generar_respaldo_rotativo()
id_sesion_activa = crear_sesion()

# Fase 4 (Parte 3): Inicialización del RAG cognitivo + Idle Worker
inicializar_rag()

def _funcion_llm_consolidacion(prompt: str) -> str:
    """Adaptador síncrono para consolidación cognitiva con la API principal."""
    try:
        resp = _llm_ligera_wrapper([prompt], None)
        return getattr(resp, 'text', '') or ''
    except Exception:
        return ''

iniciar_idle_worker(_funcion_llm_consolidacion)

hablar("Sistemas en línea. Llámame por mi nombre si me necesitas.")
print("[Modo reposo: Esperando la palabra 'Chronnos'...]")

def apagar_sistema():
    hablar("Desconectando el sistema. Hasta luego.")
    time.sleep(2.0)
    cerrar_navegador(finalizar_hilo=True)
    # Fase 4 (Parte 3): Consolidación cognitiva de la sesión antes de cerrar
    try:
        from memoria import obtener_resumen_sesion
        resumen = obtener_resumen_sesion()
        if resumen:
            consolidar_sesion_cognitiva(resumen, _funcion_llm_consolidacion)
    except Exception:
        pass
    # Fase 4: Volcado de memoria RAM a SQLite antes de liberar
    volcar_buffer_a_sqlite(id_sesion_activa, memoria_activa)
    cerrar_sesion(id_sesion_activa)
    limpiar_buffer()
    pygame.mixer.quit()
    sys.exit(0)

VARIANTES_CRONOS = {
    "cronos", "chronos", "chronnos", "crono", "chrono", "kronos", "krono", 
    "clonos", "clono", "coronos", "trono", "tronos", "cronus", "kronus",
    "prono", "pronos", "conos", "cono", "colonos"
}

def normalizar_wake_word(texto: str) -> list[str]:
    """Limpia estrictamente signos de puntuación, acentos y símbolos dejando palabras limpias."""
    if not texto:
        return []
    texto_sin_acentos = "".join(
        c for c in unicodedata.normalize('NFD', texto.lower().strip())
        if unicodedata.category(c) != 'Mn'
    )
    tokens = re.findall(r'[a-z0-9]+', texto_sin_acentos)
    return tokens

_RELLENO_ORDEN = {"por", "favor", "muchas", "ok", "vale"} | VARIANTES_CRONOS
_ORDENES_APAGAR = {"apaga", "apagar", "apagate", "desconecta", "desconectate", "desconectar", "salir", "finalizar", "ya puedes apagarte",
                   "apagar sistema", "apaga el sistema"}
_ORDENES_DORMIR = {"gracias", "descansa", "eso es todo", "duerme", "adios",
                   "gracias eso es todo", "eso es todo gracias", "puedes descansar"}

def _es_orden_exacta(comando: str, ordenes: set[str]) -> bool:
    """True solo si el comando es esencialmente la orden (ignorando relleno como 'Chronnos' o 'por favor')."""
    tokens = [t for t in normalizar_wake_word(comando) if t not in _RELLENO_ORDEN]
    return " ".join(tokens) in ordenes

_detener_ejecucion = False

def _manejar_sigint(signum, frame):
    """Manejador inmediato de Ctrl+C en Windows para liberar recursos y salir sin bloqueos."""
    global _detener_ejecucion
    _detener_ejecucion = True
    print("\n[Sistema: Ctrl+C detectado. Cerrando Chronnos de inmediato...]")
    try:
        detener_habla()
    except Exception:
        pass
    try:
        cerrar_navegador(finalizar_hilo=True)
    except Exception:
        pass
    try:
        volcar_buffer_a_sqlite(id_sesion_activa, memoria_activa)
        cerrar_sesion(id_sesion_activa)
        limpiar_buffer()
    except Exception:
        pass
    try:
        pygame.mixer.quit()
    except Exception:
        pass
    os._exit(0)

signal.signal(signal.SIGINT, _manejar_sigint)

try:
    while not _detener_ejecucion:
        # Escucha en reposo optimizada para captar la palabra aislada en milisegundos
        activacion = escuchar(silencioso=True, es_wake_word=True)
        
        if activacion:
            palabras = normalizar_wake_word(activacion)
            # Detección ultra-sensible de Cronos aislado o en frase
            cadena_unida = "".join(palabras)
            es_cronos = (
                any(p in VARIANTES_CRONOS for p in palabras) or 
                any(raiz in cadena_unida for raiz in ["crono", "chrono", "krono", "clono"])
            )
            
            if es_cronos:
                reproducir_chime_activacion()
                hablar("Te escucho.")
                
                # Fase 4 (Parte 3): Sugerencia proactiva de hábitos (Human-in-the-Loop)
                try:
                    sugerencia = evaluar_sugerencia_proactiva()
                    if sugerencia:
                        hablar(sugerencia)
                except Exception:
                    pass
                
                while True:
                    comando = escuchar(silencioso=False)
                    
                    if comando is None:
                        cancelar_pendiente_por_orden()   # un guardado pendiente no debe quedar atrapado al reposar
                        hablar("Entrando en reposo.")
                        break

                    comando_min = comando.lower()

                    # Apagado y reposo funcionan SIEMPRE: si había un guardado pendiente se cancela antes.
                    if _es_orden_exacta(comando_min, _ORDENES_APAGAR):
                        cancelar_pendiente_por_orden()
                        apagar_sistema()

                    if _es_orden_exacta(comando_min, _ORDENES_DORMIR):
                        cancelar_pendiente_por_orden()
                        hablar("De acuerdo, me quedo en segundo plano.")
                        break
                        
                    print("[Chronnos está pensando...]")
                    interrupcion_stream.clear()
                    respuesta = procesar_respuesta(comando)
                    # Si procesar_respuesta devuelve texto plano (ruta de herramientas/visión),
                    # se reproduce el chime de ejecución exitosa y se habla directamente.
                    # Si devuelve un generador (ruta conversacional), se usa hablar_stream.
                    if isinstance(respuesta, str):
                        # Órdenes de ciclo de vida pedidas por el LLM (herramientas apagar_chronnos / entrar_en_reposo)
                        orden_llm = consumir_orden_sistema()
                        if orden_llm in ("apagar", "reposo"):
                            cancelar_pendiente_por_orden()
                        if orden_llm == "apagar":
                            apagar_sistema()
                        if orden_llm == "reposo":
                            hablar("De acuerdo, me quedo en segundo plano.")
                            break
                        reproducir_chime_ejecucion()
                        hablar(respuesta)
                        # Registrar el turno en el buffer de consolidación
                        notificar_actividad(f"[Usuario]: {comando}\n[Chronnos]: {respuesta}")
                    else:
                        hablar_stream(respuesta)
                    
                print("\n[Volviendo al modo reposo... Esperando a 'Chronnos']")

except KeyboardInterrupt:
    print("\n[Sistema: Interrupción manual detectada (Ctrl+C). Apagando Chronnos de forma segura...]")
    cerrar_navegador(finalizar_hilo=True)
    # Fase 4 (Parte 3): Consolidación cognitiva antes del cierre forzado
    try:
        from memoria import obtener_resumen_sesion
        resumen = obtener_resumen_sesion()
        if resumen:
            consolidar_sesion_cognitiva(resumen, _funcion_llm_consolidacion)
    except Exception:
        pass
    # Fase 4: Volcado de seguridad antes del cierre forzado
    volcar_buffer_a_sqlite(id_sesion_activa, memoria_activa)
    cerrar_sesion(id_sesion_activa)
    limpiar_buffer()
    pygame.mixer.quit()
    sys.exit(0)
