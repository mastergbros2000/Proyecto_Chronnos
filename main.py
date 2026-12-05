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
from cerebro import procesar_respuesta, generar_stream_oraciones, interrupcion_stream, consumir_orden_sistema, decidir_captura_vacia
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
    inicializar_rag_en_segundo_plano,
    evaluar_sugerencia_proactiva,
    consolidar_sesion_cognitiva,
    dividir_en_tandas,
    iniciar_idle_worker,
    notificar_actividad,
    tomar_turnos_pendientes,
    persistir_turnos_pendientes,
    retirar_turnos_consumidos,
    INSTRUCCION_SISTEMA_CONSOLIDACION
)
from cierre_sesion import CierreSesion
from cerebro import generar_texto_ligero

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

# Fase 4 (Parte 3): Inicialización del RAG cognitivo + Idle Worker.
# Tablas y FTS en el acto; el modelo de embeddings (lo lento) se carga y precalienta en segundo plano, sin bloquear
# «Sistemas en línea». Mientras no esté listo, las consultas usan el respaldo léxico (cerebro._obtener_memoria_con_timeout).
inicializar_rag_en_segundo_plano()

def _funcion_llm_consolidacion(prompt: str) -> str:
    """Adaptador de la consolidación cognitiva: ruta RÁPIDA, prompt exacto (sin historial ni prompt de Chronnos) y
    sin excepciones (generar_texto_ligero devuelve "" si nadie responde; la consolidación deja los turnos pendientes)."""
    return generar_texto_ligero(prompt, INSTRUCCION_SISTEMA_CONSOLIDACION)

iniciar_idle_worker(_funcion_llm_consolidacion)

hablar("Sistemas en línea. Llámame por mi nombre si me necesitas.")
print("[Modo reposo: Esperando la palabra 'Chronnos'...]")

def _finalizar_sesion_db():
    cerrar_sesion(id_sesion_activa)
    limpiar_buffer()

# Cierre ÚNICO de la memoria (apagado por voz, Ctrl+C y KeyboardInterrupt lo comparten): vuelca a SQLite, persiste los
# turnos sin consolidar, avisa por voz y consolida con plazo de 15 s. Ver cierre_sesion.py.
cierre = CierreSesion(
    volcar=lambda: volcar_buffer_a_sqlite(id_sesion_activa, memoria_activa),
    finalizar=_finalizar_sesion_db,
    tomar_pendientes=tomar_turnos_pendientes,
    persistir_pendientes=persistir_turnos_pendientes,
    retirar_pendientes=retirar_turnos_consumidos,
    consolidar=lambda texto: consolidar_sesion_cognitiva(texto, _funcion_llm_consolidacion),
    avisar=hablar,
    dividir=dividir_en_tandas,
)

def _cerrar_memoria_sesion(motivo: str):
    cierre.ejecutar(motivo)

def apagar_sistema():
    hablar("Desconectando el sistema. Hasta luego.")
    time.sleep(2.0)
    cerrar_navegador(finalizar_hilo=True)
    _cerrar_memoria_sesion("apagado por voz")
    pygame.mixer.quit()
    sys.exit(0)

def _cerrar_generador(generador):
    """Cierra el generador de la respuesta en streaming: su `finally` escribe el turno en el historial y en la cola de
    consolidación. Tras un barge-in hablar_stream deja de consumirlo, pero no lo cierra."""
    cerrar = getattr(generador, "close", None)
    if callable(cerrar):
        try:
            cerrar()
        except ValueError as e:   # 'generator already executing': el hilo sintetizador aún lo está usando
            print(f"[Sistema: el generador de la respuesta seguía en uso y no se cerró ahora: {e}]")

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
    if cierre.iniciado:
        # Segundo Ctrl+C (o cierre ya en marcha): salida inmediata. Nada se pierde: los turnos sin consolidar ya
        # están persistidos en disco y se consolidan en el próximo arranque.
        print("\n[Sistema: segundo Ctrl+C; salida inmediata.]")
        os._exit(0)
    _detener_ejecucion = True
    print("\n[Sistema: Ctrl+C detectado. Cerrando Chronnos...]")
    try:
        detener_habla()
    except Exception as e:
        print(f"[Sistema: no se pudo detener el habla: {e}]")
    try:
        cerrar_navegador(finalizar_hilo=True)
    except Exception as e:
        print(f"[Sistema: no se pudo cerrar el navegador: {e}]")
    _cerrar_memoria_sesion("Ctrl+C")   # consolida ANTES de salir (antes hacía os._exit sin consolidar)
    try:
        pygame.mixer.quit()
    except pygame.error as e:
        print(f"[Sistema: no se pudo cerrar el mezclador de audio: {e}]")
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
                
                reintento_vacio = False   # con una confirmación pendiente, una captura vacía se reintenta UNA vez
                while True:
                    comando = escuchar(silencioso=False)
                    decision_captura = decidir_captura_vacia(comando, reintento_vacio)
                    if decision_captura == "reintentar":
                        reintento_vacio = True
                        print("[Sistema: captura vacía con una confirmación pendiente; vuelvo a escuchar una vez]")
                        continue
                    reintento_vacio = False

                    if decision_captura == "reposo":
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
                        try:
                            hablar_stream(respuesta)
                        finally:
                            _cerrar_generador(respuesta)   # registra el turno aunque hubiera barge-in

                print("\n[Volviendo al modo reposo... Esperando a 'Chronnos']")

except KeyboardInterrupt:
    print("\n[Sistema: Interrupción manual detectada (Ctrl+C). Apagando Chronnos de forma segura...]")
    cerrar_navegador(finalizar_hilo=True)
    _cerrar_memoria_sesion("KeyboardInterrupt")
    pygame.mixer.quit()
    sys.exit(0)
