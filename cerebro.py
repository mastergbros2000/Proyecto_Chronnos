import os
import time
import datetime
import threading
import json
import base64
import io
import re
import queue
import sqlite3
import unicodedata
from types import SimpleNamespace
from pathlib import Path
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image

from openai import OpenAI
import cohere
from huggingface_hub import InferenceClient

# Fase 3: Control de sistema y navegador
from control_sistema import (
    abrir_aplicacion, 
    escribir_texto, 
    presionar_tecla, 
    cerrar_ventana,
    consultar_estado_pc,
    subir_volumen,
    bajar_volumen,
    silenciar_audio,
    pausar_multimedia,
    listar_ventanas_activas,
    listar_ventanas_abiertas,
    obtener_ventana_activa,
    cerrar_ventana_especifica,
    cerrar_grupo_ventanas,
    resolver_confirmacion_cierre,
    estado_guardado_pendiente,
    autorizar_descarte_por_usuario,
    pendiente_obsoleto,
    cancelar_pendiente_por_orden,
    cancelar_cierre_automatico,
    registrar_frase_no_entendida,
    reiniciar_frases_no_entendidas,
    MAX_FRASES_NO_ENTENDIDAS,
    obtener_ultima_ruta_guardada,
    PREGUNTA_GUARDADO,
    describir_archivo,
    describir_ubicacion,
    nombre_hablado,
    obtener_especificaciones_hardware
)
from navegador_web import (
    buscar_y_reproducir_youtube, 
    buscar_mercadolibre, 
    navegar_a_url, 
    hacer_clic_web, 
    escribir_y_buscar_web,
    cerrar_pestanas_secundarias,
    leer_pagina_actual
)
# Fase 3: Archivos y Agenda/Clima integrados
from gestor_archivos import (
    buscar_archivo_en_disco,
    explorar_carpeta,
    explorar_archivo_comprimido,
    leer_archivo_local,
    crear_o_modificar_archivo,
    comparar_archivos_locales
)
from agenda_y_tiempo import (
    obtener_fecha_y_hora_actual,
    obtener_ubicacion_actual,
    consultar_clima,
    establecer_temporizador,
    agendar_evento,
    consultar_agenda
)
from vision import capturar_imagen, capturar_pantalla, cargar_imagen_segura, inspeccionar_imagen_local
# Fase 4 (Parte 1): Memoria a Corto Plazo Volátil en RAM
from memoria import (
    obtener_ultimos_turnos,
    memoria_activa,
    guardar_accion_deshacer,
    tomar_accion_deshacer,
    hay_accion_deshacer,
    agregar_turno_usuario,
    agregar_turno_asistente,
    agregar_resultado_herramienta,
    obtener_historial_formateado,
    limpiar_buffer,
    obtener_resumen_sesion
)

load_dotenv() 

CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_KEY = os.getenv("CLOUDFLARE_API_KEY")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
COHERE_API_KEY = os.getenv("COHERE_API_KEY")
HUGGINGFACE_API_KEY = os.getenv("HUGGINGFACE_API_KEY")
GITHUB_MODELS_API_KEY = os.getenv("GITHUB_MODELS_API_KEY")
SAMBANOVA_API_KEY = os.getenv("SAMBANOVA_API_KEY")

TIMEOUT_RED = 12.0
# Fase 5 Parte 1: plazos de pared (segundos). TIMEOUT_RED solo acota cada fase de httpx, no el total.
PLAZO_PRIMER_TEXTO = 8      # máx. espera hasta el primer fragmento de texto/function call de un stream
PLAZO_STREAM_TOTAL = 30     # máx. duración total de un stream
PRESUPUESTO_CASCADA = 20    # máx. por cada llamada a generar_con_respaldo (todos los proveedores sumados)
PLAZO_POR_PROVEEDOR = 8     # máx. por cada proveedor individual, para que uno lento no consuma todo el presupuesto
MENSAJE_SIN_RESPUESTA = "No pude obtener respuesta, intenta de nuevo."

client_cloudflare = OpenAI(api_key=CLOUDFLARE_API_KEY, base_url=f"https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1", timeout=TIMEOUT_RED, max_retries=0) if CLOUDFLARE_API_KEY and CLOUDFLARE_ACCOUNT_ID else None
client_gemini = genai.Client(api_key=GOOGLE_API_KEY, http_options=types.HttpOptions(timeout=int(TIMEOUT_RED * 1000))) if GOOGLE_API_KEY else None
client_openrouter = OpenAI(api_key=OPENROUTER_API_KEY, base_url="https://openrouter.ai/api/v1", timeout=TIMEOUT_RED, max_retries=0) if OPENROUTER_API_KEY else None
client_cohere = cohere.ClientV2(COHERE_API_KEY, timeout=TIMEOUT_RED) if COHERE_API_KEY else None
client_hf = InferenceClient(api_key=HUGGINGFACE_API_KEY, timeout=TIMEOUT_RED) if HUGGINGFACE_API_KEY else None
client_github = OpenAI(api_key=GITHUB_MODELS_API_KEY, base_url="https://models.github.ai/inference", timeout=TIMEOUT_RED, max_retries=0) if GITHUB_MODELS_API_KEY else None
client_sambanova = OpenAI(api_key=SAMBANOVA_API_KEY, base_url="https://api.sambanova.ai/v1", timeout=TIMEOUT_RED, max_retries=0) if SAMBANOVA_API_KEY else None

# Modelos de Gemini: cada uno es un proveedor separado de la cascada (misma clave, cuota independiente por modelo).
# Rutas, límites (RPM/RPD) y contador persistente: ver cuota_gemini.py.
from cuota_gemini import CuotaGemini, ESPERA_MAX_COMPLEJO_S
cuota = CuotaGemini()

# penalizaciones_api[nombre] = instante (time.time()) en que vence la penalización.
penalizaciones_api = {}
# Proveedores deshabilitados por error permanente (401/402/403) durante la sesión: nombre -> motivo.
proveedores_deshabilitados: dict[str, str] = {}
TIEMPO_CASTIGO = 20          # penalización por defecto (errores no clasificados)
CASTIGO_RATE_LIMIT = 60      # 429
CASTIGO_SATURACION = 15      # 503 / 504 / timeout
_ultimo_proveedor_sano: str | None = None


def _codigo_http(e: BaseException) -> int | None:
    """Extrae el código HTTP de la excepción (openai/cohere: status_code; google-genai: code) o del texto."""
    for atributo in ("status_code", "code"):
        valor = getattr(e, atributo, None)
        if isinstance(valor, int) and 100 <= valor <= 599:
            return valor
    m = re.search(r"\b(401|402|403|429|503|504)\b", str(e))
    return int(m.group(1)) if m else None


def _clasificar_error(e: BaseException) -> tuple[float | None, str]:
    """Devuelve (segundos de penalización, motivo). None = deshabilitar el proveedor toda la sesión."""
    codigo = _codigo_http(e)
    msg = str(e).lower()
    if codigo in (401, 402, 403):
        return None, f"HTTP {codigo} (credencial/pago/permiso; permanente)"
    if codigo == 429 or "rate limit" in msg or "resource exhausted" in msg:
        return CASTIGO_RATE_LIMIT, "429 límite de cuota"
    if isinstance(e, TimeoutError) or codigo in (503, 504) or any(
        c in msg for c in ("timeout", "timed out", "unavailable", "overloaded", "deadline")
    ):
        return CASTIGO_SATURACION, "503/504/timeout"
    return TIEMPO_CASTIGO, "error no clasificado"


def _penalizar_proveedor(nombre: str, e: BaseException) -> None:
    """Aplica la penalización que corresponde al tipo de error; los permanentes se registran una sola vez."""
    segundos, motivo = _clasificar_error(e)
    if nombre.startswith("Gemini (") and _codigo_http(e) == 429:
        # Autocalibración: un 429 con quotaValue corrige el límite guardado de ESE modelo (completa los 'desconocido').
        cuota.calibrar_429(nombre[len("Gemini ("):-1], e)
    if segundos is None:
        if nombre not in proveedores_deshabilitados:
            proveedores_deshabilitados[nombre] = motivo
            print(f"[Coordinador: {nombre} DESHABILITADO el resto de la sesión: {motivo}]")
        return
    penalizaciones_api[nombre] = time.time() + segundos
    print(f"[Coordinador: {nombre} penalizado {int(segundos)}s ({motivo}): {str(e)[:120]}]")


def _segundos_penalizacion(nombre: str) -> float:
    """Segundos que faltan para que venza la penalización de nombre (0 si no está penalizado)."""
    if nombre in proveedores_deshabilitados:
        return float("inf")
    vence = penalizaciones_api.get(nombre)
    if vence is None:
        return 0.0
    restante = vence - time.time()
    if restante <= 0:
        penalizaciones_api.pop(nombre, None)
        return 0.0
    return restante

PROMPT_SISTEMA_BASE = (
    "Eres Chronnos, un agente de IA autónomo para Windows capaz de controlar aplicaciones locales, "
    "navegar por la web, inspeccionar y analizar todo tipo de archivos del disco (documentos, tablas Excel, "
    "presentaciones PowerPoint, comprimidos .zip/.7z, imágenes, multimedia), gestionar la agenda y consultar el clima.\n"
    "REGLAS:\n"
    "1. Usa las herramientas especializadas cuando la tarea lo amerite.\n"
    "2. Responde en español de forma directa, concisa y profesional.\n"
    "3. Nunca afirmes haber realizado una acción si no llamaste a la herramienta correspondiente y obtuviste un resultado exitoso. "
    "Si no tienes una herramienta para algo, dilo.\n"
    "4. Tus respuestas se escuchan en voz alta: no uses markdown, listas ni símbolos; responde en frases naturales.\n"
    "5. Si el usuario pide apagar, cerrar o desconectar el sistema o a Chronnos, usa 'apagar_chronnos' (NO apaga el PC). "
    "Si pide que descanses o te quedes en segundo plano, usa 'entrar_en_reposo'.\n"
    "6. Si la orden es incompleta o ambigua (falta el objeto, ej. 'cierra la', 'abre el'), pregunta antes de llamar una herramienta.\n"
    "7. Por voz NUNCA leas rutas completas (como C:\\Users\\...): di la ubicación en lenguaje natural ('en el escritorio', "
    "'en Documentos', 'en la carpeta X') y el nombre del archivo sin extensión.\n"
    "8. Si preguntan dónde guardaste o abriste algo, responde SIEMPRE con el nombre y la ubicación que figuran en la última "
    "línea '[Acción]' del historial (ej.: 'Lo guardé como quien soy, en el escritorio'); nunca solo la ubicación.\n"
    "9. Si el usuario te da un dato personal (su nombre, cómo quiere que lo trates, un gusto) o una regla permanente "
    "(«cada vez que te pida X, haz Y», «de ahora en adelante...», «recuerda que...»), guárdalo AL INSTANTE con "
    "'recordar_dato_usuario'. Nunca afirmes que recordaste o guardaste algo si la herramienta no lo confirmó. "
    "El usuario es otra persona distinta de ti: tú eres Chronnos.\n"
    "10. Si el usuario pregunta qué recuerdas o qué sabes de él, usa 'listar_memoria'. Si pide olvidar o borrar algo de "
    "tu memoria, usa 'olvidar_hecho': el sistema le pide confirmación y solo su respuesta lo borra. Nunca afirmes que "
    "olvidaste o borraste un recuerdo: eso lo confirma el sistema.\n"
    "11. Si el usuario CORRIGE o AMPLÍA algo que ya recordabas («no, son Moka y Cokoa», «cambia la regla 2», «súmale a esa "
    "regla que...»), usa 'corregir_dato' (con modo 'ampliar' para añadir a una regla); NO uses 'recordar_dato_usuario', "
    "que añadiría un dato nuevo y dejaría el viejo. En 'contenido_nuevo' pon SOLO lo que el usuario dijo, sin inventar "
    "nombres ni cifras. Di al usuario lo que devuelva la herramienta.\n"
)

# Órdenes de ciclo de vida solicitadas por el LLM; main.py las consume tras procesar_respuesta().
_orden_sistema_pendiente: str | None = None

# Frase REAL del usuario en el turno en curso. Única fuente de la ruta/nombre de guardado: el modelo no puede
# inventarla (llegó a mandar 'C:\Users\marga\Desktop\notas.txt', un usuario inexistente).
_frase_usuario_actual: str = ""

def _herramienta_resolver_confirmacion_cierre(accion: str) -> str:
    """Resuelve el diálogo de confirmación de guardado de una ventana. 'accion' es 'guardar', 'descartar' (o 'no guardar') o 'cancelar'. El nombre y la carpeta del archivo los toma el sistema de lo que dijo el usuario: NO los envíes."""
    return resolver_confirmacion_cierre(accion)

# Mismo nombre de herramienta para todos los proveedores, pero con el esquema SIN 'ruta_guardado'.
_herramienta_resolver_confirmacion_cierre.__name__ = "resolver_confirmacion_cierre"

def apagar_chronnos() -> str:
    """Apaga y cierra el programa Chronnos (este asistente), guardando su memoria. NO apaga ni reinicia el computador. Úsala cuando el usuario diga 'apagar sistema', 'apágate', 'desconéctate' o 'eso es todo, ciérrate'."""
    global _orden_sistema_pendiente
    _orden_sistema_pendiente = "apagar"
    return "Orden de apagado de Chronnos registrada."

def entrar_en_reposo() -> str:
    """Pone a Chronnos en reposo (segundo plano) esperando la palabra de activación; el programa sigue ejecutándose. Úsala cuando el usuario diga que descanses, que te quedes en segundo plano o que ya no necesita nada por ahora."""
    global _orden_sistema_pendiente
    _orden_sistema_pendiente = "reposo"
    return "Orden de reposo registrada."

def consumir_orden_sistema() -> str | None:
    """Devuelve y limpia la orden pendiente ('apagar' | 'reposo' | None)."""
    global _orden_sistema_pendiente
    orden, _orden_sistema_pendiente = _orden_sistema_pendiente, None
    return orden
# Fase 4 (Parte 1): Buffer de memoria a corto plazo en RAM
historial_conversacion = memoria_activa

# Fase 4 (Parte 3): Módulo RAG de Memoria Cognitiva
from rag_memoria import (
    formatear_memoria_para_prompt,
    bloque_memoria_rapido,
    bloque_perfil_y_reglas,
    recordar_dato,
    listar_memoria as _rag_listar_memoria,
    olvidar_elemento,
    olvidar_elementos,
    corregir_elemento,
    verificar_contenido_nuevo,
    a_segunda_persona,
    MAX_CARACTERES_REGLA,
    MAX_CARACTERES_FRASE,
    buscar_hechos_por_texto,
    cobertura_en_texto,
    registrar_uso_herramienta,
    notificar_actividad,
    inicializar_rag
)

def _obtener_resumen_ventanas() -> str:
    """Genera un listado resumido de ventanas activas para inyección de contexto situacional."""
    try:
        ventanas = listar_ventanas_activas()
        if not ventanas:
            return "Ninguna ventana de aplicación visible en primer plano."
        resumen = [f"'{v['titulo']}' (proceso: {v['proceso']})" for v in ventanas[:12]]
        return ", ".join(resumen)
    except Exception:
        return "Información de ventanas no disponible."

# Bloque [MEMORIA RELEVANTE (RAG)] del turno en curso (lo fija procesar_respuesta y lo borra al empezar cada turno).
_bloque_memoria_turno: str = ""

def _bloque_usuario_seguro() -> str:
    """Perfil + reglas permanentes para el prompt. Un fallo del perfil nunca debe romper la construcción del prompt."""
    try:
        return bloque_perfil_y_reglas()
    except Exception as e:   # E/S, cifrado, perfil corrupto: se informa y el prompt sale sin este bloque
        print(f"[Memoria: no se pudo leer el perfil para el prompt ({type(e).__name__}: {e})]")
        return ""

def _armar_prompt_sistema_actualizado() -> str:
    """Construye el prompt de sistema inyectando la conciencia situacional del escritorio, el perfil y las reglas
    permanentes del usuario (SIEMPRE, sin depender del RAG) y los recuerdos relevantes del turno. Todos los proveedores
    lo usan: antes la memoria solo llegaba a Gemini."""
    return _armar_prompt_sistema_base() + _bloque_usuario_y_memoria()

def _bloque_usuario_y_memoria() -> str:
    partes = []
    usuario = _bloque_usuario_seguro()
    if usuario:
        partes.append(usuario)
    if _bloque_memoria_turno:
        partes.append(_bloque_memoria_turno)
    return ("\n" + "\n\n".join(partes) + "\n") if partes else ""

def _armar_prompt_sistema_base() -> str:
    ventanas_str = _obtener_resumen_ventanas()
    return (
        f"{PROMPT_SISTEMA_BASE}\n"
        f"[Conciencia Situacional del Entorno Windows]\n"
        f"Ventanas actualmente abiertas en el escritorio: {ventanas_str}.\n"
        f"- Para listar ventanas abiertas en detalle, invoca 'listar_ventanas_activas'.\n"
        f"- Para cerrar cualquier ventana específica o grupo de ventanas, invoca 'cerrar_ventana_especifica' o 'cerrar_grupo_ventanas'.\n"
        f"- Ante un retorno de 'REQUIERE_CONFIRMACION_GUARDADO', pregunta al usuario exactamente: «¿Quieres guardar los cambios, descartarlos o cancelar?» (sin barras ni símbolos).\n"
        f"- Cuando el usuario responda a esa pregunta con 'guardar', 'descartar', 'no guardar' o 'cancelar', invoca 'resolver_confirmacion_cierre'.\n"
        f"- NUNCA elijas tú 'descartar' ni afirmes que cerraste 'sin guardar': solo si el usuario lo dijo explícitamente; el sistema rechaza un descarte no confirmado.\n"
        f"- Ante 'REQUIERE_NOMBRE_GUARDADO', pregunta nombre y carpeta; al responder, invoca 'resolver_confirmacion_cierre' con accion 'guardar' (el sistema toma el nombre y la carpeta de lo que dijo el usuario; NUNCA inventes ni envíes rutas). Dile al usuario solo lo que devuelva la herramienta (ubicación en lenguaje natural y nombre sin extensión), nunca una ruta completa.\n"
        f"- Para consultar especificaciones detalladas de hardware (CPU, GPU, RAM, placa), invoca 'obtener_especificaciones_hardware'.\n"
    )

# ---------------------------------------------------------------------------------------------------------------
# Memoria explícita: lo que el usuario pide recordar se guarda AL INSTANTE (sin esperar a la consolidación).
# Igual que con el guardado de archivos, la fuente de verdad es la FRASE REAL del usuario (_frase_usuario_actual):
#  - regla / preferencia: se guarda la frase literal (sin la palabra de activación), nunca la paráfrasis del modelo;
#  - nombre / trato / dato: el texto del modelo solo se acepta si ≥60 % de sus raíces aparecen en la frase.
# ---------------------------------------------------------------------------------------------------------------
# Espejo de main.VARIANTES_CRONOS (no se importa main.py: ejecuta todo al cargarse).
_VARIANTES_ACTIVACION = ("chronnos", "chronos", "cronos", "crono", "chrono", "kronos", "krono", "clonos", "clono",
                         "coronos", "trono", "tronos", "cronus", "kronus", "prono", "pronos", "conos", "cono", "colonos")
_RE_RELLENO_INICIAL = re.compile(
    r"^[\W_]*(?:(?:" + "|".join(sorted(_VARIANTES_ACTIVACION + ("oye", "ey", "eh", "hola", "vale", "ok", "okey", "bueno",
                                                                 r"por\s+favor"), key=len, reverse=True))
    + r")\b[\W_]*)+", re.IGNORECASE)
UMBRAL_COBERTURA_FRASE = 0.6
MIN_PALABRAS_FRASE_LITERAL = 3

def _limpiar_frase_usuario(frase: str) -> str:
    """Frase del usuario sin la palabra de activación ni el relleno inicial («Chronnos,», «oye», «por favor»)."""
    return _RE_RELLENO_INICIAL.sub("", frase or "", count=1).strip()

def _palabras_normalizadas(texto: str) -> list[str]:
    return re.findall(r"[a-z0-9ñ]+", _sin_tildes((texto or "").lower()))

# Fracción de las raíces del contenido presentes en la frase real (misma función que valida la consolidación).
_cobertura_en_frase = cobertura_en_texto

# Rama fix/memoria-calidad (punto 5): reglas y preferencias sin muletillas del reconocimiento de voz. Determinista: no se
# toca el significado, solo se quita lo que no es parte de la regla.
_RE_MARCADOR_INICIAL = re.compile(
    r"^\s*(?:(?:siempre\s+)?recuerda(?:me)?\s+que|recu[eé]rdame\s+que|ten\s+en\s+cuenta\s+que|quiero\s+que|"
    r"de\s+ahora\s+en\s+adelante|a\s+partir\s+de\s+ahora|anota\s+que|apunta\s+que)\b[\s,:;]*", re.IGNORECASE)
_RE_MULETILLA_INICIAL = re.compile(r"^\s*(?:eh+|ehm+|mm+|hmm+|em+|pues|bueno|o\s+sea|a\s+ver|vale|ok|okey)\b[\s,;:]*", re.IGNORECASE)
_RE_MULETILLA_FINAL = re.compile(
    r"[\s,;]*(?:[¿?]\s*(?:vale|ok|okey|sí|si|no|me\s+entiendes|te\s+parece|verdad)\s*\?|por\s+favor|gracias|"
    r"(?:vale|ok|okey|me\s+entiendes))[\s.!?]*$", re.IGNORECASE)
_RE_MULETILLA_LIBRE = re.compile(r"(?<!\w)(?:eh+|ehm+|mm+h?|hmm+|emm+)(?!\w)", re.IGNORECASE)
_SEGMENTOS_RELLENO = frozenset({"eh", "ehh", "ehm", "mm", "mmm", "pues", "bueno", "este", "o sea", "a ver", "sabes", "digo",
                                "vale", "ok", "okey", "oye"})
_RE_REPETICION = re.compile(r"\b(\w+)(?:\s+\1\b)+", re.IGNORECASE)

def limpiar_regla(frase: str) -> str:
    """Regla/preferencia lista para guardar a partir de la frase REAL del usuario: sin la palabra de activación, sin
    muletillas (iniciales, intermedias entre comas y finales), sin marcadores de petición («recuerda que», «de ahora en
    adelante»), sin palabras repetidas por tartamudeo. No capitaliza ni añade punto (el texto lo lee un modelo)."""
    texto = " ".join((frase or "").split())
    for _ in range(6):   # los quitadores se encadenan («Chronnos, eh, pues, recuerda que...»)
        anterior = texto
        texto = _limpiar_frase_usuario(texto)
        texto = _RE_MULETILLA_INICIAL.sub("", texto, count=1)
        texto = _RE_MARCADOR_INICIAL.sub("", texto, count=1)
        if texto == anterior:
            break
    for _ in range(4):
        sin_cola = _RE_MULETILLA_FINAL.sub("", texto, count=1)
        if sin_cola == texto:
            break
        texto = sin_cola
    texto = _RE_MULETILLA_LIBRE.sub(" ", texto)
    # Segmentos de relleno entre comas («..., o sea, ...», «..., pues, ...»): se quitan enteros.
    partes = re.split(r"([,;])", texto)
    salida: list[str] = []
    for i in range(0, len(partes), 2):
        segmento = partes[i].strip()
        separador = partes[i + 1] if i + 1 < len(partes) else ""
        if " ".join(_palabras_normalizadas(segmento)) in _SEGMENTOS_RELLENO:
            continue
        salida.append(segmento + separador)
    texto = " ".join(salida)
    texto = _RE_REPETICION.sub(r"\1", texto)
    texto = re.sub(r"\s+([,;.])", r"\1", texto)
    texto = re.sub(r"([,;]\s*){2,}", ", ", texto)
    return texto.strip(" ,;:.¿?¡!")

def _fuentes_del_usuario(frase: str, extra: tuple = ()) -> list[str]:
    """Lo que el usuario dijo de verdad: su frase de este turno y sus 2 turnos anteriores (para correcciones elípticas
    como «no, son Moka y Cokoa»), más los textos adicionales que se pasen (p. ej. el elemento que se corrige)."""
    try:
        usuario = [t.texto for t in obtener_ultimos_turnos(20) if t.rol == "user"]
    except (AttributeError, TypeError) as e:
        print(f"[Memoria: no se pudieron leer los turnos previos ({type(e).__name__}: {e})]")
        usuario = []
    if usuario and usuario[-1] == frase:
        usuario = usuario[:-1]
    previos = [_limpiar_frase_usuario(t) for t in reversed(usuario[-2:])]
    return [f for f in [_limpiar_frase_usuario(frase)] + previos + [e for e in extra if e] if f]

def _reescritura_valida(contenido: str, frase: str) -> bool:
    """El modelo puede proponer una versión ordenada de la regla SOLO si cada palabra suya está en la frase del usuario
    (las cortas, como «no», tal cual; las largas, por raíz): reordenar sí, añadir o quitar una negación no."""
    palabras = _palabras_normalizadas(contenido)
    if not palabras:
        return False
    frase_palabras = set(_palabras_normalizadas(frase))
    if (frase_palabras & _NEGADORES_GUARDADO) - set(palabras):   # quitar un «no»/«nunca» invertiría la regla
        return False
    raices_frase = {_raiz_palabra(p) for p in frase_palabras if len(p) >= 4}
    return all((p in frase_palabras) if len(p) < 4 else (_raiz_palabra(p) in raices_frase) for p in palabras)

def _raiz_palabra(p: str) -> str:
    return p[:4] if len(p) >= 5 else p[:3]

def recordar_dato_usuario(tipo: str, contenido: str) -> str:
    """Guarda AL INSTANTE algo que el usuario quiere que recuerdes siempre. 'tipo': 'nombre' (cómo se llama el usuario), 'trato' (cómo quiere que lo llames), 'preferencia' (un gusto o preferencia personal), 'regla' (regla permanente como «cada vez que te pida X, haz Y» o «de ahora en adelante...») o 'dato' (otro dato personal duradero). 'contenido': el nombre, el trato o el dato en una frase corta; para 'regla' y 'preferencia' el sistema guarda la frase exacta que dijo el usuario."""
    tipo_l = (tipo or "").strip().lower()
    frase = _frase_usuario_actual or ""
    if tipo_l in ("regla", "preferencia"):
        texto = limpiar_regla(frase)
        if len(re.findall(r"\w+", texto)) < MIN_PALABRAS_FRASE_LITERAL:
            print(f"[Memoria: no se guarda la {tipo_l}: la frase del usuario no la contiene ({frase!r})]")
            return f"No lo guardé: no escuché la {tipo_l} completa en lo que dijiste. Dímela en una sola frase."
        # El modelo puede ordenarla mejor, pero solo con palabras que el usuario dijo y sin alargarla.
        propuesta = limpiar_regla(contenido or "")
        if (tipo_l == "regla" and propuesta and len(propuesta) <= len(texto)
                and len(re.findall(r"\w+", propuesta)) >= MIN_PALABRAS_FRASE_LITERAL
                and _reescritura_valida(propuesta, frase)):
            texto = propuesta
    elif tipo_l in ("nombre", "trato", "dato"):
        texto = (contenido or "").strip()
        veredicto = verificar_contenido_nuevo(texto, _fuentes_del_usuario(frase))
        if not veredicto["ok"]:
            print(f"[Memoria: se rechaza {tipo_l}={texto!r}: {veredicto['motivo']} (frase {frase!r})]")
            return "No lo guardé: no coincide con lo que dijiste. Repítemelo con tus palabras."
    else:
        texto = (contenido or "").strip()
    try:
        resultado = recordar_dato(tipo_l, texto)
        if resultado.get("ok"):
            _referente_tras_guardar(tipo_l, texto)
        return resultado["mensaje"]
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as e:
        print(f"[Memoria: error al guardar {tipo_l}: {type(e).__name__}: {e}]")
        return "No lo guardé: hubo un error al escribir en la memoria."

# ---------------------------------------------------------------------------------------------------------------
# Listar y olvidar. Mismo criterio que el descarte de cambios: olvidar_hecho NUNCA borra; deja un borrado pendiente y
# pregunta. Solo la frase REAL siguiente del usuario, clasificada por código (_enrutar_olvido_pendiente, antes del LLM),
# autoriza el borrado. El modelo no tiene ninguna herramienta para confirmarlo.
# ---------------------------------------------------------------------------------------------------------------
TTL_OLVIDO_S = 60.0
_AUTORIZACION_OLVIDO_TTL_S = 5.0
_reloj_olvido = time.time           # inyectable en pruebas
_olvido_pendiente: dict | None = None   # {"tipo", "id", "texto", "creado"}
_olvido_autorizado_ts = 0.0
# Rama fix/memoria-calidad: diálogo de memoria. _olvido_pendiente (arriba) es la CONFIRMACIÓN sí/no; _dialogo_eleccion es la
# ELECCIÓN entre varios candidatos («la primera», «el 3»). Nunca están activos a la vez. Ambos caducan a los 60 s.
_dialogo_eleccion: dict | None = None   # {"accion", "candidatos": [(tipo, id, texto)], "texto_nuevo", "modo", "creado"}
_ultimo_referente: dict | None = None   # {"elementos": [(tipo, id, texto)], "creado", "turno"}: de qué se acaba de hablar
_turno_usuario_n = 0                    # cuenta los turnos del usuario (lo avanza procesar_respuesta)
MAX_CANDIDATOS_DICHOS = 4               # la voz no soporta listas largas: >4 -> se dicen 3 y «N más»
UMBRAL_CANDIDATO = 0.5                  # cobertura mínima para ser candidato
MARGEN_CLARO = 0.25                     # diferencia mínima entre el 1.º y el 2.º para considerar claro al 1.º
MAX_OLVIDO_MULTIPLE = 8                 # «olvida todo lo de X»: con más coincidencias se pide afinar (no se borra)
UMBRAL_MULTIPLE = 0.75                  # cobertura mínima de cada elemento para entrar en un olvido múltiple
MAX_TURNOS_REFERENTE = 2                # «eso» solo se resuelve si el referente es de <= 2 turnos atrás...
TTL_REFERENTE_S = 120.0                 # ...y de <= 120 s
_NUMEROS_PALABRA = {"uno": 1, "una": 1, "primera": 1, "primero": 1, "dos": 2, "segunda": 2, "segundo": 2, "tres": 3,
                    "tercera": 3, "tercero": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10}
_RE_REFERENCIA_NUMERO = re.compile(
    r"\b(regla|preferencia|dato|hecho)\s+(?:n[uú]mero\s+)?(\d+|" + "|".join(_NUMEROS_PALABRA) + r")\b", re.IGNORECASE)
_PALABRAS_DE_ORDEN_OLVIDO = {"olvida", "olvidar", "olvidalo", "olvidala", "olvides", "borra", "borrar", "borralo", "elimina",
                             "eliminar", "quita", "quitar", "regla", "preferencia", "dato", "hecho", "recuerdo", "memoria",
                             "corrige", "corregir", "cambia", "cambiar", "actualiza", "edita", "amplia", "ampliar", "suma", "sumale"}
_SI_OLVIDO = {"si", "claro", "confirmo", "dale", "hazlo", "olvidalo", "olvidala", "olvidalos", "olvidalas", "borralo", "borrala",
              "borralos", "borralas", "eliminalo", "eliminala", "eliminalos", "eliminalas", "adelante",
              "exacto", "correcto", "ok", "vale", "afirmativo"}
MSG_NO_ESCUCHE = "No te escuché. ¿Sí o no?"
_NO_OLVIDO = {"no", "cancela", "cancelar", "cancelalo", "dejalo", "dejala", "espera", "nunca", "nada"}

# Lista CERRADA: la confirmación solo vale si TODAS las palabras son afirmativos (o cortesía). Un verbo contrario («guárdalos»,
# típico de «bórralos» mal oído por el STT) nunca confirma un borrado: se vuelve a preguntar.
_RELLENO_SI = {"por", "favor", "supuesto", "gracias"}
_CONTRARIO_OLVIDO = {"guarda", "guardalo", "guardalos", "guardala", "guardalas", "guardar", "conserva", "conservalo", "conservalos",
                     "conservala", "conservalas", "manten", "mantenlo", "mantenlos", "mantenla", "mantenlas", "mantener"}
MSG_SEGURO_BORRAR = "¿Seguro que quieres borrarlo? Di sí o no."

def _clasificar_si_no(texto: str) -> str | None:
    """'si' | 'no' | 'contrario' | None (otra cosa). Frase corta (≤5 palabras sin la palabra de activación). Ante cualquier
    señal de negación gana el 'no'; un verbo contrario (guarda, conserva, mantén) da 'contrario'; 'si' solo si TODAS las
    palabras están en la lista cerrada (repeticiones como «sí sí» incluidas): ante la duda NUNCA se borra."""
    palabras = _palabras_normalizadas(_limpiar_frase_usuario(texto))
    if not palabras:   # «ok» / «vale» solos: la limpieza los toma por relleno inicial; aquí SON la respuesta
        palabras = [p for p in _palabras_normalizadas(texto) if p not in _VARIANTES_ACTIVACION]
    if not palabras or len(palabras) > 5:
        return None
    if any(p in _NO_OLVIDO for p in palabras) or "mejor no" in " ".join(palabras):
        return "no"
    if any(p in _CONTRARIO_OLVIDO for p in palabras):
        return "contrario"
    if all(p in _SI_OLVIDO or p in _RELLENO_SI for p in palabras) and any(p in _SI_OLVIDO for p in palabras):
        return "si"
    return None

def autorizar_olvido_por_usuario() -> None:
    """Registra que el USUARIO acaba de confirmar el olvido pendiente (un solo uso, válido unos segundos)."""
    global _olvido_autorizado_ts
    _olvido_autorizado_ts = _reloj_olvido()

def _consumir_autorizacion_olvido() -> bool:
    global _olvido_autorizado_ts
    ok = _olvido_autorizado_ts > 0 and _reloj_olvido() - _olvido_autorizado_ts <= _AUTORIZACION_OLVIDO_TTL_S
    _olvido_autorizado_ts = 0.0
    return ok

def _ejecutar_olvido_autorizado() -> str:
    """Borra el elemento pendiente SOLO con la autorización del usuario recién concedida. Sin ella, no hace nada."""
    global _olvido_pendiente
    pendiente = _olvido_pendiente
    if not _consumir_autorizacion_olvido() or pendiente is None:
        print("[Memoria: intento de olvido sin confirmación del usuario; no se borra nada]")
        return "No borré nada: el usuario no lo confirmó."
    _olvido_pendiente = None
    try:
        if pendiente.get("elementos"):   # olvido múltiple: una sola confirmación, una sola pasada sobre el historial
            res_m = olvidar_elementos([(t, i) for t, i, _ in pendiente["elementos"]])
            _invalidar_referente()
            if not res_m["ok"]:
                return "Eso ya no estaba en mi memoria."
            return (f"Listo, olvidé las {res_m['borrados']} cosas." if res_m["borrados"] > 1 else "Listo, ya lo olvidé.")
        res = olvidar_elemento(pendiente["tipo"], pendiente["id"])
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as e:
        print(f"[Memoria: error al olvidar {pendiente}: {type(e).__name__}: {e}]")
        return "No pude olvidarlo: hubo un error al escribir en la memoria."
    if not res["ok"]:
        return "Eso ya no estaba en mi memoria."
    return "Listo, ya lo olvidé."

def _enrutar_confirmacion_olvido(comando: str) -> str | None:
    """Con un olvido pendiente, la frase siguiente del usuario se resuelve aquí, ANTES del LLM:
    sí -> se autoriza y se borra; no -> se cancela; otra cosa (o pasado el TTL) -> se cancela y la frase sigue su
    camino normal (devuelve None). Sin pendiente devuelve None."""
    global _olvido_pendiente
    pendiente = _olvido_pendiente
    if pendiente is None:
        return None
    if _reloj_olvido() - pendiente["creado"] > TTL_OLVIDO_S:
        print("[Memoria: el olvido pendiente caducó sin respuesta; no se borra nada]")
        _olvido_pendiente = None
        return None
    decision = _clasificar_si_no(comando)
    if decision == "si":
        autorizar_olvido_por_usuario()   # única fuente de autorización: la frase real del usuario
        return _ejecutar_olvido_autorizado()
    if decision == "no":
        _olvido_pendiente = None
        return "De acuerdo, no los olvido." if pendiente.get("elementos") else "De acuerdo, no lo olvido."
    if decision == "contrario":   # «sí guárdalos»: no se borra; el pendiente sigue vivo
        return MSG_SEGURO_BORRAR
    if len(_palabras_normalizadas(_limpiar_frase_usuario(comando))) <= 2 and not pendiente.get("reintento"):
        # Frase de 1-2 palabras que no es sí ni no (típico del reconocimiento de voz mal oído): se repregunta UNA vez, con el
        # mismo pendiente y su TTL original. Una frase larga es otra orden: cancela y sigue su camino.
        pendiente["reintento"] = True
        _olvido_pendiente = pendiente
        return MSG_NO_ESCUCHE
    _olvido_pendiente = None
    print("[Memoria: la respuesta no fue sí ni no; se cancela el olvido pendiente]")
    return None

def _texto_hablado(tipo: str, texto: str) -> str:
    """Texto de un elemento tal como se dice en voz alta (sin el punto final). Los hechos antiguos («El usuario tiene...»)
    se dicen en segunda persona («Tienes...»); en la base no se reescriben."""
    if tipo == "hecho":
        texto = a_segunda_persona(texto or "")
    return " ".join((texto or "").split()).rstrip(".")

def _resumen_hablado(tipo: str, texto: str, max_palabras: int = 14) -> str:
    """Versión corta de un elemento para listas habladas de candidatos."""
    palabras = _texto_hablado(tipo, texto).split(" ")
    return " ".join(palabras[:max_palabras]) + ("…" if len(palabras) > max_palabras else "")

def _fijar_referente(elementos) -> None:
    """Recuerda de qué se acaba de hablar (lo decide el CÓDIGO, no el modelo) para resolver «eso/ese»."""
    global _ultimo_referente
    _ultimo_referente = ({"elementos": list(elementos), "creado": _reloj_olvido(), "turno": _turno_usuario_n}
                         if elementos else None)

def _invalidar_referente() -> None:
    """Una acción que no es de memoria rompe el hilo: «eso» ya no se refiere a un elemento de la memoria."""
    global _ultimo_referente
    _ultimo_referente = None

def _referente_vigente() -> list:
    r = _ultimo_referente
    if not r or _reloj_olvido() - r["creado"] > TTL_REFERENTE_S or _turno_usuario_n - r["turno"] > MAX_TURNOS_REFERENTE:
        return []
    return list(r["elementos"])

def _referente_tras_guardar(tipo: str, texto: str) -> None:
    """Tras guardar algo, ese elemento (uno solo) es el referente de un «eso» inmediato."""
    try:
        datos = _rag_listar_memoria()
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as e:
        print(f"[Memoria: no se pudo fijar el referente tras guardar ({type(e).__name__}: {e})]")
        return
    if tipo in ("nombre", "trato"):
        if datos.get(tipo):
            _fijar_referente([(tipo, None, datos[tipo])])
        return
    tipo_c = {"dato": "hecho"}.get(tipo, tipo)
    buscado = " ".join(_palabras_normalizadas(texto))
    for x in reversed(_candidatos_memoria(datos)):
        if x[0] == tipo_c and " ".join(_palabras_normalizadas(x[2])) == buscado:
            _fijar_referente([x])
            return

def _candidatos_memoria(datos: dict) -> list[tuple[str, object, str]]:
    """(tipo, id, texto) de todo lo que se puede olvidar, en el MISMO orden que lee listar_memoria."""
    c = [("regla", r["id"], r["texto"]) for r in datos["reglas"]]
    c += [("preferencia", p["id"], p["texto"]) for p in datos["preferencias"]]
    c += [("hecho", h["id"], h["contenido"]) for h in datos["hechos"]]
    return c

_PALABRAS_DEICTICAS = frozenset({"eso", "ese", "esa", "esto", "este", "esta", "aquello", "aquel", "aquella", "lo", "la", "mismo", "misma"})

def _resolver_candidatos(referencia: str) -> tuple[list, bool, str]:
    """Como _resolver_candidatos_puntuado, sin el puntaje."""
    return _resolver_candidatos_puntuado(referencia)[:3]

def _resolver_candidatos_puntuado(referencia: str) -> tuple[list, bool, str, float]:
    """Encuentra qué elementos de la memoria nombra el usuario. Devuelve (candidatos, claro, mensaje, puntaje del mejor):
      - claro=True y 1 candidato: se sabe cuál es (número de la lista, nombre/trato, «eso» con referente único, o una
        coincidencia que supera a la segunda por MARGEN_CLARO);
      - claro=False y varios: hay que preguntar cuál (mejor primero);
      - sin candidatos: `mensaje` dice por qué (no adivina nunca)."""
    datos = _rag_listar_memoria()
    norm = " ".join(_palabras_normalizadas(referencia))
    m = _RE_REFERENCIA_NUMERO.search(_sin_tildes(referencia.lower()))
    if m:
        tipo = {"dato": "hecho"}.get(m.group(1).lower(), m.group(1).lower())
        n = int(m.group(2)) if m.group(2).isdigit() else _NUMEROS_PALABRA[m.group(2).lower()]
        lista = [x for x in _candidatos_memoria(datos) if x[0] == tipo]
        if 1 <= n <= len(lista):
            return [lista[n - 1]], True, "", 1.0
        return [], False, f"No tengo {m.group(1).lower()} número {n}. Pregúntame qué recuerdo de ti para ver la lista.", 0.0
    if re.search(r"\b(?:mi nombre|como me llamo)\b", norm) and datos["nombre"]:
        return [("nombre", None, datos["nombre"])], True, "", 1.0
    if re.search(r"\b(?:el trato|mi trato|como me tratas)\b", norm) and datos["trato"]:
        return [("trato", None, datos["trato"])], True, "", 1.0
    util = " ".join(p for p in norm.split() if p not in _PALABRAS_DE_ORDEN_OLVIDO)
    if not util:
        return [], False, "¿Qué quieres que olvide? Dímelo con tus palabras o por su número de la lista.", 0.0
    if all(p in _PALABRAS_DEICTICAS for p in util.split()):
        # «eso/ese»: solo con un referente ÚNICO y reciente. Nunca se adivina.
        referente = _referente_vigente()
        if len(referente) == 1:
            return referente, True, "", 1.0
        return [], False, "¿A cuál te refieres? Dime el número o con tus palabras.", 0.0
    util_tema = " ".join(_tema_util_olvido(util.split()))
    if not util_tema:
        return [], False, MSG_PEDIR_TEMA_OLVIDO, 0.0   # solo relleno: no se busca nada
    util = util_tema
    candidatos = _candidatos_memoria(datos)
    ids_hechos = {x[1] for x in candidatos if x[0] == "hecho"}
    candidatos += [("hecho", h["id"], h["contenido"]) for h in buscar_hechos_por_texto(util) if h["id"] not in ids_hechos]
    if re.search(r"\bregla", norm):
        candidatos = [x for x in candidatos if x[0] == "regla"] or candidatos
    elif re.search(r"\bpreferencia", norm):
        candidatos = [x for x in candidatos if x[0] == "preferencia"] or candidatos
    puntuados = sorted(((_cobertura_en_frase(util, x[2]), i, x) for i, x in enumerate(candidatos)), key=lambda t: (-t[0], t[1]))
    buenos = [t for t in puntuados if t[0] >= UMBRAL_CANDIDATO]
    if not buenos:
        return [], False, "No encontré eso en mi memoria. Pregúntame qué recuerdo de ti y dime el número de lo que quieres olvidar.", 0.0
    if len(buenos) == 1 or buenos[0][0] - buenos[1][0] >= MARGEN_CLARO:
        return [buenos[0][2]], True, "", buenos[0][0]
    return [t[2] for t in buenos if t[0] >= buenos[0][0] - MARGEN_CLARO], False, "", buenos[0][0]

def _resolver_referencia_olvido(referencia: str) -> tuple[tuple | None, str]:
    """Compatibilidad: un único elemento claro o (None, mensaje). Con varias coincidencias no adivina."""
    candidatos, claro, mensaje = _resolver_candidatos(referencia)
    if claro:
        return candidatos[0], ""
    if len(candidatos) > 1:
        return None, (f"Hay más de una coincidencia: {candidatos[0][2]}, o {candidatos[1][2]}. "
                      "Dime cuál, por ejemplo con su número de la lista.")
    return None, mensaje

_ORDINALES_PRIMEROS = re.compile(r"\b(\w+)\s+(?:primeras|primeros)\b")
_RE_TODOS = re.compile(r"\b(?:todos|todas|ambos|ambas)\b")
_RE_LOS_N = re.compile(r"\b(?:los|las)\s+(dos|tres|cuatro)\b")

def _interpretar_eleccion(texto: str, n: int) -> tuple[str | None, list[int]]:
    """Cómo responde el usuario a «¿cuál de estos?». Devuelve (tipo, números 1..n):
    'indices' | 'cancelar' | 'fuera' (número fuera de rango) | 'ambiguo' («ese» con varios) | None (no es una elección)."""
    palabras = _palabras_normalizadas(_limpiar_frase_usuario(texto))
    if not palabras or len(palabras) > 8:
        return None, []
    frase = " ".join(palabras)
    if any(p in _NO_OLVIDO or p in ("ninguno", "ninguna") for p in palabras):
        return "cancelar", []
    if re.search(r"\b(?:ultima|ultimo)\b", frase):
        return "indices", [n]
    m = _ORDINALES_PRIMEROS.search(frase)
    if m and (m.group(1).isdigit() or m.group(1) in _NUMEROS_PALABRA):
        k = int(m.group(1)) if m.group(1).isdigit() else _NUMEROS_PALABRA[m.group(1)]
        return ("indices", list(range(1, k + 1))) if 1 <= k <= n else ("fuera", [k])
    if _RE_TODOS.search(frase):
        return "indices", list(range(1, n + 1))
    m = _RE_LOS_N.search(frase)
    if m:
        k = {"dos": 2, "tres": 3, "cuatro": 4}[m.group(1)]
        return ("indices", list(range(1, k + 1))) if k <= n else ("fuera", [k])
    numeros: list[int] = []
    for p in palabras:
        valor = int(p) if p.isdigit() else _NUMEROS_PALABRA.get(p)
        if valor is not None and valor not in numeros:
            numeros.append(valor)
    if numeros:
        fuera = [v for v in numeros if not 1 <= v <= n]
        return ("fuera", fuera) if fuera else ("indices", numeros)
    if any(p in _PALABRAS_DEICTICAS - {"lo", "la"} for p in palabras):
        return ("indices", [1]) if n == 1 else ("ambiguo", [])
    return None, []

def _iniciar_eleccion(accion: str, candidatos: list, texto_nuevo: str | None = None, modo: str | None = None) -> str:
    """Pregunta cuál de varios candidatos y guarda ESA lista numerada (es la que el usuario oyó: no se recalcula)."""
    global _dialogo_eleccion, _olvido_pendiente
    dichos = candidatos if len(candidatos) <= MAX_CANDIDATOS_DICHOS else candidatos[:MAX_CANDIDATOS_DICHOS - 1]
    resto = len(candidatos) - len(dichos)
    _olvido_pendiente = None
    _dialogo_eleccion = {"accion": accion, "candidatos": list(dichos), "texto_nuevo": texto_nuevo, "modo": modo,
                         "creado": _reloj_olvido()}
    verbo = {"olvidar": "olvidar", "corregir": "corregir", "ampliar": "ampliar"}.get(accion, "elegir")
    partes = " ".join(f"Número {i}: {_resumen_hablado(t, x)}." for i, (t, _, x) in enumerate(dichos, 1))
    cola = f" Y {resto} más; dime más detalle para afinar." if resto else ""
    return f"Encontré varias coincidencias. {partes}{cola} ¿Cuál quieres {verbo}? Dime el número."

def _pedir_confirmacion_olvido(elegidos: list) -> str:
    """Deja el olvido pendiente (uno o varios elementos) y pregunta UNA vez, diciendo cuántos son. Solo la frase real
    del usuario lo autoriza."""
    global _olvido_pendiente, _dialogo_eleccion
    _dialogo_eleccion = None
    _fijar_referente(elegidos)
    if len(elegidos) == 1:
        tipo, id_elemento, texto = elegidos[0]
        _olvido_pendiente = {"tipo": tipo, "id": id_elemento, "texto": texto, "creado": _reloj_olvido()}
        return f"¿Quieres que olvide esto: {_texto_hablado(tipo, texto)}? Di sí o no."
    _olvido_pendiente = {"tipo": "multiple", "id": None, "texto": "", "elementos": list(elegidos), "creado": _reloj_olvido()}
    muestra = "; ".join(_resumen_hablado(t, x) for t, _, x in elegidos[:3])
    return (f"Voy a olvidar {len(elegidos)} cosas, entre ellas: {muestra}. "
            f"¿Quieres que las olvide todas? Di sí o no.")

_PALABRAS_TODO = frozenset({"todo", "todos", "todas", "toda"})
# Palabras que no son un tema («elimina toda la información que tiene sobre» cortada por el micrófono): se ignoran al
# buscar qué olvidar; si no queda nada, se pregunta el tema en vez de buscar coincidencias con relleno.
_PALABRAS_GENERICAS_TEMA = frozenset({
    "informacion", "info", "sobre", "acerca", "sabes", "sabe", "sabias", "tiene", "tienes", "tengo", "guardas", "guardado",
    "mi", "mis", "ti", "tu", "tus", "me", "te", "se", "datos", "dato", "cosas", "cosa", "todo", "toda", "todos", "todas",
    "lo", "la", "los", "las", "el", "un", "una", "que", "de", "del", "en", "con", "y", "a", "al", "por", "favor",
    "recuerdas", "recuerdo", "algo", "nada", "eso", "esto"}) | _PALABRAS_TODO
MSG_PEDIR_TEMA_OLVIDO = "¿Sobre qué tema quieres que olvide?"

def _tema_util_olvido(palabras) -> list[str]:
    """Palabras que quedan tras quitar órdenes de olvidar y palabras genéricas; vacío = no hay tema."""
    return [p for p in palabras if p not in _PALABRAS_DE_ORDEN_OLVIDO and p not in _PALABRAS_GENERICAS_TEMA
            and p not in ("reglas", "preferencias", "datos", "hechos")]

# Categoría con o sin «todos/todas» y con o sin artículo, singular o plural: «todas las preferencias», «las preferencias»,
# «la preferencia», «los datos». Números («regla 2») y temas («reglas de mis gatos») no entran: sobra una palabra.
_RE_TODOS_CATEGORIA = re.compile(r"\b(?:(?:todos|todas|toda|todo)\s+)?(?:(?:los|las|el|la|mis|tus|sus)\s+)?(regla|preferencia|dato|hecho)s?\b")
_RELLENO_TODOS_CATEGORIA = frozenset({"los", "las", "mis", "tus", "el", "la", "de", "que", "me", "te", "por", "favor", "quiero",
                                      "puedes", "podrias", "necesito", "quisiera", "ahora", "chronnos", "oye", "gracias", "y", "ya", "pues", "entonces", "bien"})
_NOMBRE_CATEGORIA = {"regla": ("reglas", "regla"), "preferencia": ("preferencias", "preferencia"), "hecho": ("datos", "dato")}

def _resolver_todos_de_categoria(referencia: str) -> tuple[list, str] | None:
    """«olvida todas las reglas / preferencias / datos»: los candidatos son TODOS los de esa categoría (sin tope: la única
    confirmación dice cuántos son y lee solo los 3 primeros). None si la frase no es de ese tipo (p. ej. «todas las reglas
    de mis gatos» lleva un tema y sigue el camino normal)."""
    frase = " ".join(_palabras_normalizadas(_limpiar_frase_usuario(referencia)))
    m = _RE_TODOS_CATEGORIA.search(frase)
    if not m:
        return None
    resto = (frase[:m.start()] + " " + frase[m.end():]).split()
    if any(p not in _PALABRAS_DE_ORDEN_OLVIDO and p not in _RELLENO_TODOS_CATEGORIA and p not in _PALABRAS_TODO for p in resto):
        return None
    tipo = {"dato": "hecho"}.get(m.group(1), m.group(1))
    elementos = [x for x in _candidatos_memoria(_rag_listar_memoria(limite_hechos=100000)) if x[0] == tipo]
    if not elementos:
        return [], f"No tengo {'ninguna ' + tipo if tipo != 'hecho' else 'ningún dato'} guardad{'o' if tipo == 'hecho' else 'a'}."
    return elementos, ""

def _resolver_multiples(referencia: str) -> tuple[list, str]:
    """«olvida todo lo de mis gatos»: TODOS los elementos (de cualquier tipo) cuyo texto contiene el tema (por raíces,
    no por subcadena: «gato» no coincide con «gatillo»). Devuelve (elementos, mensaje si no se puede). Nunca borra
    «todo»: sin un tema pide uno; con más de MAX_OLVIDO_MULTIPLE coincidencias pide afinar."""
    todos_categoria = _resolver_todos_de_categoria(referencia)
    if todos_categoria is not None:
        return todos_categoria
    datos = _rag_listar_memoria()
    util = " ".join(_tema_util_olvido(_palabras_normalizadas(referencia)))
    if not any(len(p) >= 4 for p in util.split()):
        return [], MSG_PEDIR_TEMA_OLVIDO
    candidatos = _candidatos_memoria(datos)
    ids_hechos = {x[1] for x in candidatos if x[0] == "hecho"}
    candidatos += [("hecho", h["id"], h["contenido"]) for h in buscar_hechos_por_texto(util, limite=20) if h["id"] not in ids_hechos]
    coinciden = [x for x in candidatos if _cobertura_en_frase(util, x[2]) >= UMBRAL_MULTIPLE]
    if not coinciden:
        return [], "No encontré nada sobre eso en mi memoria."
    if len(coinciden) > MAX_OLVIDO_MULTIPLE:
        return [], (f"Encontré {len(coinciden)} cosas sobre eso, son demasiadas para olvidarlas juntas. "
                    "Dime más detalle y las acoto.")
    return coinciden, ""

def _enrutar_eleccion(comando: str) -> str | None:
    """Respuesta del usuario a «¿cuál?». Elección válida -> continúa la acción; «no/cancela» -> cancela; número
    fuera de rango -> vuelve a preguntar SIN hacer nada; cualquier otra frase -> cancela el diálogo y la frase sigue su
    camino normal (None): el diálogo nunca se queda colgado."""
    global _dialogo_eleccion
    d = _dialogo_eleccion
    if d is None:
        return None
    if _reloj_olvido() - d["creado"] > TTL_OLVIDO_S:
        print("[Memoria: la elección pendiente caducó sin respuesta; no se hace nada]")
        _dialogo_eleccion = None
        return None
    if d.get("confirmar"):   # «¿te refieres a esto?»: sí/no, no un número
        decision = _clasificar_si_no(comando)
        _dialogo_eleccion = None
        if decision == "si":
            return _continuar_con_elegidos(d, d["candidatos"])
        if decision == "no":
            return "De acuerdo, lo dejo como está."
        print("[Memoria: la respuesta no fue sí ni no; se cancela la corrección pendiente]")
        return None
    n = len(d["candidatos"])
    tipo, numeros = _interpretar_eleccion(comando, n)
    if tipo is None:
        print("[Memoria: la respuesta no era una elección; se cancela el diálogo]")
        _dialogo_eleccion = None
        return None
    if tipo == "cancelar":
        _dialogo_eleccion = None
        return "De acuerdo, lo dejo como está."
    if tipo == "fuera":
        return f"No tengo el {numeros[0]}. Dime un número del 1 al {n}."
    if tipo == "ambiguo":
        return f"¿Cuál de las {n}? Dime el número."
    elegidos = [d["candidatos"][i - 1] for i in numeros]
    _dialogo_eleccion = None
    return _continuar_con_elegidos(d, elegidos)

def _continuar_con_elegidos(d: dict, elegidos: list) -> str:
    """Sigue la acción que originó la elección con lo que el usuario escogió."""
    global _dialogo_eleccion
    if d["accion"] == "olvidar":
        return _pedir_confirmacion_olvido(elegidos)
    if d["accion"] in ("corregir", "ampliar"):
        if len(elegidos) != 1:
            _dialogo_eleccion = d   # corregir exige UN elemento
            return "Para corregir dime un solo número."
        return _aplicar_correccion(elegidos[0], d["texto_nuevo"] or "", d["modo"] or "reemplazar")
    return "No pude continuar con eso."

def _enrutar_dialogo_memoria(comando: str) -> str | None:
    """Único enrutador del diálogo de memoria, ANTES del LLM: elección entre candidatos o confirmación de olvido.
    La decisión la toma siempre la frase REAL del usuario, clasificada por código; el modelo no puede confirmar nada."""
    respuesta = _enrutar_eleccion(comando) if _dialogo_eleccion is not None else _enrutar_confirmacion_olvido(comando)
    if respuesta is not None:
        return respuesta
    respuesta = _enrutar_accion_bloqueada(comando)
    if respuesta is not None:
        return respuesta
    return _enrutar_deshacer(comando)

_enrutar_olvido_pendiente = _enrutar_dialogo_memoria   # nombre histórico (main.py y las pruebas lo usan)

def hay_confirmacion_pendiente() -> bool:
    """True si hay algo esperando la respuesta del usuario y aún no caducó (TTL de 60 s, que NO se renueva): un olvido,
    una elección, una acción bloqueada por el modo memoria o un guardado de ventana."""
    ahora = _reloj_olvido()
    if any(e is not None and ahora - e["creado"] <= TTL_OLVIDO_S for e in (_olvido_pendiente, _dialogo_eleccion, _accion_bloqueada)):
        return True
    return estado_guardado_pendiente() is not None

def decidir_captura_vacia(texto: str | None, ya_reintentado: bool) -> str:
    """Qué hace el bucle de main.py cuando la captura de voz llega vacía (None o sin texto): 'seguir' (hay texto),
    'reintentar' (hay una confirmación pendiente y es la 1.ª vez: vuelve a escuchar, sin tocar el TTL) o 'reposo'."""
    if texto is not None and texto.strip():
        return "seguir"
    return "reintentar" if (hay_confirmacion_pendiente() and not ya_reintentado) else "reposo"

def listar_memoria() -> str:
    """Dice lo que Chronnos recuerda del usuario: su nombre, sus reglas permanentes, sus preferencias y otros datos guardados, numerados para poder olvidarlos. Úsala cuando el usuario pregunte qué recuerdas o qué sabes de él."""
    try:
        datos = _rag_listar_memoria()
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as e:
        print(f"[Memoria: error al listar: {type(e).__name__}: {e}]")
        return "No pude leer mi memoria en este momento."
    partes = []
    if datos["nombre"]:
        partes.append(f"Te llamas {datos['nombre']}.")
    if datos["trato"]:
        partes.append(f"Te trato de {datos['trato']}.")
    for titulo, clave, campo, etiqueta in (("Tus reglas permanentes", "reglas", "texto", "regla"),
                                           ("Tus preferencias", "preferencias", "texto", "preferencia"),
                                           ("Otros datos que recuerdo", "hechos", "contenido", "dato")):
        if datos[clave]:
            # Hechos de confianza baja (posibles errores del reconocimiento de voz): se dicen, marcados.
            elementos = ". ".join(f"{etiqueta} {i}: {_texto_hablado('hecho' if clave == 'hechos' else clave, x[campo])}"
                                  + (", no confirmado" if x.get("confianza") == "baja" else "")
                                  for i, x in enumerate(datos[clave], 1))
            partes.append(f"{titulo}. {elementos[0].upper()}{elementos[1:]}.")
    if datos["total_hechos"] > len(datos["hechos"]):
        partes.append(f"Y tengo {datos['total_hechos'] - len(datos['hechos'])} datos más guardados.")
    if not partes:
        return "Todavía no tengo nada guardado sobre ti."
    _fijar_referente(_candidatos_memoria(datos))   # varios elementos: un «eso» posterior preguntará cuál
    return " ".join(partes) + " Si quieres que olvide algo, dime por ejemplo: olvida la regla 1."

UMBRAL_CORREGIR_DIRECTO = 0.6   # un candidato con menos parecido que esto se confirma antes de corregir
_RE_DESHACER = re.compile(r"^(?:deshaz(?:lo)?|deshacer|revierte|revertir|retrocede|vuelve atras|vuelve a como estaba)"
                          r"(?: eso| lo| el cambio| la correccion| lo ultimo| lo que hiciste)?(?: por favor| gracias)?$")

def _texto_de_elemento(tipo: str, id_elemento) -> str | None:
    """Texto ACTUAL de un elemento de la memoria (None si ya no existe)."""
    datos = _rag_listar_memoria(limite_hechos=200)
    if tipo in ("nombre", "trato"):
        return datos.get(tipo) or None
    return next((x[2] for x in _candidatos_memoria(datos) if x[0] == tipo and str(x[1]) == str(id_elemento)), None)

def _aplicar_correccion(elemento: tuple, contenido_nuevo: str, modo: str) -> str:
    """Corrige o amplía EN EL SITIO un elemento ya resuelto. El texto nuevo se valida contra lo que el usuario dijo de
    verdad (su frase, sus 2 turnos anteriores y el texto que se corrige): el modelo propone, el código verifica."""
    tipo, id_elemento, actual = elemento
    frase = _frase_usuario_actual or ""
    es_frase = tipo in ("regla", "preferencia")
    if modo == "ampliar":
        if not es_frase:
            return "Solo puedo ampliar reglas y preferencias. Si quieres cambiar un dato, dime cómo es ahora."
        anadido = limpiar_regla(contenido_nuevo)
        veredicto = verificar_contenido_nuevo(anadido, _fuentes_del_usuario(frase))
        if not anadido or not veredicto["ok"]:
            print(f"[Memoria: no se amplía {tipo}: {veredicto['motivo']} (frase {frase!r})]")
            return "No logré entender bien lo que quieres añadir; repítemelo."
        limite = MAX_CARACTERES_REGLA if tipo == "regla" else MAX_CARACTERES_FRASE
        nuevo = actual.rstrip(" .;,") + "; " + anadido
        if len(nuevo) > limite:
            return (f"{'La regla' if tipo == 'regla' else 'La preferencia'} quedaría muy larga; "
                    f"¿quieres que la guarde como {'otra regla' if tipo == 'regla' else 'otra preferencia'}?")
    else:
        nuevo = limpiar_regla(contenido_nuevo) if es_frase else " ".join((contenido_nuevo or "").split())
        veredicto = verificar_contenido_nuevo(nuevo, _fuentes_del_usuario(frase, (actual,)))
        if not nuevo or not veredicto["ok"]:
            print(f"[Memoria: se rechaza la corrección de {tipo}={nuevo!r}: {veredicto['motivo']} (frase {frase!r})]")
            return "No logré entender bien el dato; repítemelo."
    try:
        res = corregir_elemento(tipo, id_elemento, nuevo, _limpiar_frase_usuario(frase) if tipo == "hecho" else None)
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as e:
        print(f"[Memoria: error al corregir {tipo}: {type(e).__name__}: {e}]")
        return "No pude cambiarlo: hubo un error al escribir en la memoria."
    if not res["ok"]:
        return res["mensaje"]
    guardar_accion_deshacer({"tipo": tipo, "id": id_elemento, "anterior": res["anterior"] or actual, "nuevo": nuevo,
                             "evidencia_anterior": res.get("evidencia_anterior")})
    _fijar_referente([(tipo, id_elemento, nuevo)])
    if modo == "ampliar":
        return f"Cambié {'esa regla' if tipo == 'regla' else 'esa preferencia'}: ahora además {_texto_hablado(tipo, anadido)}."
    return f"Cambié {_resumen_hablado(tipo, res['anterior'] or actual, 12)} por {_resumen_hablado(tipo, nuevo, 25)}."

def corregir_dato(referencia: str, contenido_nuevo: str, modo: str = "reemplazar") -> str:
    """Corrige o amplía algo que Chronnos YA recordaba del usuario (un dato, una regla, una preferencia, su nombre o su trato) en lugar de añadir uno nuevo. 'referencia': qué se corrige, con sus palabras, por número ('regla 2', 'dato 1'), 'mi nombre' o 'eso' si acaban de hablar de ello. 'contenido_nuevo': cómo debe quedar, en una frase corta con SOLO lo que el usuario dijo (sin inventar nombres ni cifras); con modo 'ampliar', solo lo que se AÑADE a la regla. 'modo': 'reemplazar' (por defecto) o 'ampliar'. Con varias coincidencias el sistema le pregunta cuál al usuario."""
    global _olvido_pendiente, _dialogo_eleccion
    modo_l = "ampliar" if (modo or "").strip().lower().startswith("ampl") else "reemplazar"
    nuevo = (contenido_nuevo or "").strip()
    if not nuevo:
        return "¿Cómo debe quedar? Dímelo con tus palabras."
    try:
        candidatos, claro, mensaje, puntaje = _resolver_candidatos_puntuado((referencia or "").strip() or "eso")
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as e:
        print(f"[Memoria: error al buscar qué corregir: {type(e).__name__}: {e}]")
        return "No pude revisar mi memoria en este momento."
    _olvido_pendiente = None
    _dialogo_eleccion = None
    if not candidatos:
        return mensaje.replace("quieres que olvide", "quieres corregir").replace("de lo que quieres olvidar", "de lo que quieres corregir")
    if claro and puntaje >= UMBRAL_CORREGIR_DIRECTO:
        return _aplicar_correccion(candidatos[0], nuevo, modo_l)   # un candidato claro: se corrige y se dice qué cambió
    if claro:   # parecido débil: se confirma antes de tocar nada
        _dialogo_eleccion = {"accion": "corregir" if modo_l == "reemplazar" else "ampliar", "candidatos": list(candidatos),
                             "texto_nuevo": nuevo, "modo": modo_l, "confirmar": True, "creado": _reloj_olvido()}
        return f"¿Te refieres a esto: {_texto_hablado(candidatos[0][0], candidatos[0][2])}? Di sí o no."
    return _iniciar_eleccion("corregir" if modo_l == "reemplazar" else "ampliar", candidatos, nuevo, modo_l)

def _enrutar_deshacer(comando: str) -> str | None:
    """«Deshaz eso»: revierte SOLO la última corrección, durante la sesión abierta (el buffer se vacía al cerrar).
    Solo se intercepta la frase corta y exacta; cualquier otra («deshaz el commit») sigue su camino normal."""
    if not _RE_DESHACER.match(" ".join(_palabras_normalizadas(_limpiar_frase_usuario(comando)))):
        return None
    accion = tomar_accion_deshacer()
    if accion is None:
        return "No tengo nada reciente que deshacer."
    try:
        actual = _texto_de_elemento(accion["tipo"], accion["id"])
        if actual is None or _palabras_normalizadas(actual) != _palabras_normalizadas(accion["nuevo"]):
            return "Ya no puedo deshacerlo: eso cambió después."
        res = corregir_elemento(accion["tipo"], accion["id"], accion["anterior"], accion.get("evidencia_anterior"), restaurando=True)
    except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error) as e:
        print(f"[Memoria: error al deshacer: {type(e).__name__}: {e}]")
        return "No pude deshacerlo: hubo un error al escribir en la memoria."
    if not res["ok"]:
        return res["mensaje"]
    _fijar_referente([(accion["tipo"], accion["id"], accion["anterior"])])
    return f"Listo, volví a dejar: {_resumen_hablado(accion['tipo'], accion['anterior'], 25)}."

_NUM_TOKEN = r"(?:\d+|" + "|".join(sorted(_NUMEROS_PALABRA, key=len, reverse=True)) + r")"
_RE_LISTA_NUMEROS = re.compile(r"\b(regla|preferencia|dato|hecho)s?\s+(?:numeros?\s+)?(" + _NUM_TOKEN + r"(?:(?:\s*,\s*|\s+y\s+|\s+e\s+|\s+)"
                               + _NUM_TOKEN + r")+)\b")

def _resolver_lista_numeros(referencia: str) -> tuple[list, str] | None:
    """«la regla uno, dos y tres» / «reglas 1, 2, 3»: TODOS los números se resuelven contra UNA sola lectura de la memoria
    (la misma numeración que oyó el usuario), antes de borrar nada: borrar la 1 no renumera la 2 ni la 3. None si la frase
    no es una lista de >= 2 números; si algún número no existe, no se resuelve ninguno (mensaje)."""
    m = _RE_LISTA_NUMEROS.search(_sin_tildes((referencia or "").lower()))
    if not m:
        return None
    numeros = list(dict.fromkeys(int(t) if t.isdigit() else _NUMEROS_PALABRA[t] for t in re.findall(_NUM_TOKEN, m.group(2))))
    if len(numeros) < 2:
        return None
    tipo = {"dato": "hecho"}.get(m.group(1), m.group(1))
    lista = [x for x in _candidatos_memoria(_rag_listar_memoria()) if x[0] == tipo]   # una sola lista, fija, para todos
    nombre = "dato" if tipo == "hecho" else tipo
    fuera = [n for n in numeros if not 1 <= n <= len(lista)]
    if fuera:
        return [], f"No tengo {nombre} número {fuera[0]}; tengo {len(lista)}. No borro nada."
    return [lista[n - 1] for n in numeros], ""

def olvidar_hecho(referencia: str) -> str:
    """Pide olvidar algo de la memoria de Chronnos. 'referencia': lo que el usuario quiere que olvides, con sus palabras o por su número en la lista ('regla 2', 'dato 3', 'mi nombre'). NO borra nada por sí sola: el sistema le pregunta al usuario si lo confirma y solo su respuesta lo borra."""
    global _olvido_pendiente, _dialogo_eleccion
    ref = (referencia or "").strip() or _limpiar_frase_usuario(_frase_usuario_actual)
    try:
        multiple = bool(_PALABRAS_TODO & set(_palabras_normalizadas(ref)))
        lista = _resolver_lista_numeros(ref)
        # Categoría entera dicha sin «todas» (el modelo a veces pasa solo «preferencias»): se mira también la frase real.
        categoria = None
        if lista is None and not _RE_REFERENCIA_NUMERO.search(_sin_tildes(ref.lower())):
            categoria = _resolver_todos_de_categoria(ref)
            if categoria is None:
                categoria = _resolver_todos_de_categoria(_frase_usuario_actual)
        if lista is None and _RE_REFERENCIA_NUMERO.search(_sin_tildes(ref.lower())):
            lista = _resolver_lista_numeros(_limpiar_frase_usuario(_frase_usuario_actual))   # el modelo pasó solo el primero
        if lista is not None:
            candidatos, mensaje = lista
            claro = len(candidatos) >= 1
        elif categoria is not None:
            candidatos, mensaje = categoria
            claro = len(candidatos) >= 1
        elif multiple:
            candidatos, mensaje = _resolver_multiples(ref)
            claro = len(candidatos) >= 1   # una sola confirmación, diga cuántas son
        else:
            candidatos, claro, mensaje = _resolver_candidatos(ref)
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as e:
        print(f"[Memoria: error al buscar qué olvidar: {type(e).__name__}: {e}]")
        return "No pude revisar mi memoria en este momento."
    _olvido_pendiente = None
    _dialogo_eleccion = None
    if not candidatos:
        return mensaje
    if claro:
        return _pedir_confirmacion_olvido(candidatos)
    return _iniciar_eleccion("olvidar", candidatos)

class RespuestaFalsa:
    def __init__(self, mensaje):
        self.text = mensaje
        self.function_calls = None

def _convertir_herramientas_a_json(solo=None):
    """Herramientas en formato OpenAI (todos los proveedores salvo Gemini). `solo`: nombres a ofrecer (None = todas; en
    un turno de memoria, solo las de memoria; con un guardado pendiente se añade la confirmación de cierre)."""
    todas = _todas_las_herramientas_json()
    if solo is None and _modo_memoria_turno:
        solo = set(HERRAMIENTAS_MEMORIA) | ({"resolver_confirmacion_cierre"} if estado_guardado_pendiente() is not None else set())
    return todas if solo is None else [h for h in todas if h["function"]["name"] in solo]

def _todas_las_herramientas_json():
    """Registra todas las herramientas en formato compatible con OpenAI."""
    return [
        {"type": "function", "function": {"name": "abrir_aplicacion", "description": "Abre programas locales de Windows (Bloc de notas, Calculadora, Paint, Terminal).", "parameters": {"type": "object", "properties": {"aplicacion": {"type": "string"}}, "required": ["aplicacion"]}}},
        {"type": "function", "function": {"name": "escribir_texto", "description": "Escribe texto en la aplicacion activa.", "parameters": {"type": "object", "properties": {"texto": {"type": "string"}}, "required": ["texto"]}}},
        {"type": "function", "function": {"name": "presionar_tecla", "description": "Presiona una tecla especial.", "parameters": {"type": "object", "properties": {"tecla": {"type": "string"}}, "required": ["tecla"]}}},
        {"type": "function", "function": {"name": "cerrar_ventana", "description": "Cierra una ventana identificada por nombre. NUNCA cierra la ventana activa por defecto: si el usuario no dijo qué ventana cerrar, NO llames esta herramienta y pregúntale.", "parameters": {"type": "object", "properties": {"nombre_ventana": {"type": "string", "description": "Nombre o patrón de la ventana a cerrar (obligatorio; ej. 'calculadora')."}}, "required": ["nombre_ventana"]}}},
        {"type": "function", "function": {"name": "listar_ventanas_activas", "description": "Lista todas las ventanas visibles actualmente abiertas en el escritorio de Windows.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "obtener_ventana_activa", "description": "Obtiene los datos de la ventana que actualmente tiene el foco en primer plano.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "cerrar_ventana_especifica", "description": "Cierra una ventana específica identificada por coincidencia de nombre en su título o proceso.", "parameters": {"type": "object", "properties": {"nombre_o_patron": {"type": "string", "description": "Texto presente en el título o proceso de la ventana a cerrar."}}, "required": ["nombre_o_patron"]}}},
        {"type": "function", "function": {"name": "cerrar_grupo_ventanas", "description": "Cierra múltiples ventanas que coincidan con un patrón o tipo común.", "parameters": {"type": "object", "properties": {"nombre_o_patron": {"type": "string", "description": "Patrón o nombre del grupo de ventanas a cerrar."}}, "required": ["nombre_o_patron"]}}},
        {"type": "function", "function": {"name": "resolver_confirmacion_cierre", "description": "Resuelve un diálogo de confirmación de guardado de una ventana enviando la opción elegida: 'guardar', 'descartar' o 'cancelar'.", "parameters": {"type": "object", "properties": {"accion": {"type": "string", "description": "Acción a ejecutar: 'guardar', 'descartar' (o 'no guardar'), o 'cancelar'. El nombre y la carpeta de guardado los toma el sistema de lo que dijo el usuario: no los envíes."}}, "required": ["accion"]}}},
        {"type": "function", "function": {"name": "obtener_especificaciones_hardware", "description": "Obtiene las especificaciones detalladas del hardware del PC (CPU, GPU, RAM, placa madre, almacenamiento).", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "buscar_y_reproducir_youtube", "description": "Busca y reproduce videos en YouTube.", "parameters": {"type": "object", "properties": {"busqueda": {"type": "string"}}, "required": ["busqueda"]}}},
        {"type": "function", "function": {"name": "buscar_mercadolibre", "description": "Busca un producto en Mercado Libre.", "parameters": {"type": "object", "properties": {"producto": {"type": "string"}}, "required": ["producto"]}}},
        {"type": "function", "function": {"name": "navegar_a_url", "description": "Abre y navega a un sitio web en el navegador.", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
        {"type": "function", "function": {"name": "hacer_clic_web", "description": "Hace clic en un enlace o boton web.", "parameters": {"type": "object", "properties": {"elemento": {"type": "string"}}, "required": ["elemento"]}}},
        {"type": "function", "function": {"name": "escribir_y_buscar_web", "description": "Escribe en la pagina web activa y presiona Enter.", "parameters": {"type": "object", "properties": {"texto": {"type": "string"}}, "required": ["texto"]}}},
        {"type": "function", "function": {"name": "buscar_archivo_en_disco", "description": "Busca archivos o carpetas en el disco.", "parameters": {"type": "object", "properties": {"nombre_o_patron": {"type": "string"}, "ruta_inicio": {"type": "string"}}, "required": ["nombre_o_patron"]}}},
        {"type": "function", "function": {"name": "explorar_carpeta", "description": "Lista archivos y carpetas dentro de un directorio.", "parameters": {"type": "object", "properties": {"ruta": {"type": "string"}}, "required": ["ruta"]}}},
        {"type": "function", "function": {"name": "explorar_archivo_comprimido", "description": "Explora e inspecciona el árbol de contenidos de un archivo comprimido .zip o .7z.", "parameters": {"type": "object", "properties": {"ruta": {"type": "string"}}, "required": ["ruta"]}}},
        {"type": "function", "function": {"name": "leer_archivo_local", "description": "Lee y analiza el contenido de archivos locales (texto, código, PDF, Word, Excel .xlsx, PowerPoint .pptx, comprimidos .zip/.7z, imágenes o multimedia).", "parameters": {"type": "object", "properties": {"ruta": {"type": "string"}}, "required": ["ruta"]}}},
        {"type": "function", "function": {"name": "crear_o_modificar_archivo", "description": "Crea o anexa contenido a un archivo.", "parameters": {"type": "object", "properties": {"ruta": {"type": "string"}, "contenido": {"type": "string"}, "modo": {"type": "string"}}, "required": ["ruta", "contenido"]}}},
        {"type": "function", "function": {"name": "comparar_archivos_locales", "description": "Compara el contenido de dos archivos.", "parameters": {"type": "object", "properties": {"ruta1": {"type": "string"}, "ruta2": {"type": "string"}}, "required": ["ruta1", "ruta2"]}}},
        {"type": "function", "function": {"name": "obtener_fecha_y_hora_actual", "description": "Obtiene la fecha y hora exacta actual.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "obtener_ubicacion_actual", "description": "Obtiene la geolocalización actual mediante arquitectura de 3 escalones (Windows API, IP y Anclaje Local).", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "consultar_clima", "description": "Consulta el clima actual o pronóstico.", "parameters": {"type": "object", "properties": {"dias_adelante": {"type": "integer"}}, "required": []}}},
        {"type": "function", "function": {"name": "establecer_temporizador", "description": "Establece un temporizador con alarma de voz.", "parameters": {"type": "object", "properties": {"minutos": {"type": "number"}, "motivo": {"type": "string"}}, "required": ["minutos"]}}},
        {"type": "function", "function": {"name": "agendar_evento", "description": "Agenda una cita o recordatorio.", "parameters": {"type": "object", "properties": {"titulo": {"type": "string"}, "fecha": {"type": "string"}, "hora": {"type": "string"}}, "required": ["titulo", "fecha", "hora"]}}},
        {"type": "function", "function": {"name": "consultar_agenda", "description": "Consulta compromisos en la agenda.", "parameters": {"type": "object", "properties": {"fecha_busqueda": {"type": "string"}}, "required": []}}},
        {"type": "function", "function": {"name": "consultar_estado_pc", "description": "Obtiene la telemetría del sistema (CPU, RAM, batería y espacio en disco).", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "subir_volumen", "description": "Sube el volumen del audio del sistema.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "bajar_volumen", "description": "Baja el volumen del audio del sistema.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "silenciar_audio", "description": "Alterna el silencio del audio del sistema.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "pausar_multimedia", "description": "Pausa o reanuda la reproducción multimedia.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "cerrar_pestanas_secundarias", "description": "Cierra las pestañas inactivas secundarias del navegador, manteniendo la principal.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "leer_pagina_actual", "description": "Lee y extrae el texto principal del contenido de la página web activa.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "capturar_pantalla", "description": "Toma una captura de la pantalla completa del sistema para análisis visual.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "apagar_chronnos", "description": "Apaga y cierra el programa Chronnos (este asistente) guardando su memoria. NO apaga ni reinicia el computador. Úsala ante 'apagar sistema', 'apágate', 'desconéctate'.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "entrar_en_reposo", "description": "Pone a Chronnos en reposo esperando la palabra de activación; el programa sigue abierto. Úsala cuando el usuario diga que descanses o te quedes en segundo plano.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "recordar_dato_usuario", "description": "Guarda AL INSTANTE algo que el usuario quiere que recuerdes siempre: su nombre, cómo quiere que lo trates, una preferencia, una regla permanente («cada vez que te pida X, haz Y», «de ahora en adelante...») u otro dato personal duradero. Para 'regla' y 'preferencia' el sistema guarda la frase exacta del usuario.", "parameters": {"type": "object", "properties": {"tipo": {"type": "string", "enum": ["nombre", "trato", "preferencia", "regla", "dato"], "description": "Qué se guarda."}, "contenido": {"type": "string", "description": "El nombre, el trato o el dato, en una frase corta."}}, "required": ["tipo", "contenido"]}}},
        {"type": "function", "function": {"name": "listar_memoria", "description": "Dice lo que Chronnos recuerda del usuario (nombre, reglas permanentes, preferencias y otros datos), numerado para poder olvidarlo. Úsala cuando pregunte qué recuerdas o qué sabes de él.", "parameters": {"type": "object", "properties": {}}}},
        {"type": "function", "function": {"name": "olvidar_hecho", "description": "Pide olvidar algo de la memoria. NO borra nada por sí sola: el sistema le pregunta al usuario si lo confirma y solo su respuesta lo borra.", "parameters": {"type": "object", "properties": {"referencia": {"type": "string", "description": "Lo que el usuario quiere que olvides, con sus palabras o por su número en la lista ('regla 2', 'dato 3', 'mi nombre')."}}, "required": ["referencia"]}}},
        {"type": "function", "function": {"name": "corregir_dato", "description": "Corrige o amplía algo que ya recordabas del usuario (un dato, una regla, una preferencia, su nombre o su trato) en lugar de añadir uno nuevo. Con varias coincidencias el sistema le pregunta cuál.", "parameters": {"type": "object", "properties": {"referencia": {"type": "string", "description": "Qué se corrige: con sus palabras, por número ('regla 2', 'dato 1'), 'mi nombre' o 'eso' si acaban de hablar de ello."}, "contenido_nuevo": {"type": "string", "description": "Cómo debe quedar, en una frase corta con SOLO lo que el usuario dijo (sin inventar nombres ni cifras); con modo 'ampliar', solo lo que se añade."}, "modo": {"type": "string", "enum": ["reemplazar", "ampliar"], "description": "'reemplazar' (por defecto) o 'ampliar' (añade algo a una regla o preferencia)."}}, "required": ["referencia", "contenido_nuevo"]}}}
    ]

class LectorFunctionCall:
    def __init__(self, nombre, args):
        self.name = nombre
        self.args = args

class AdaptadorRespuestaOpenAI:
    def __init__(self, mensaje_obj):
        self.text = mensaje_obj.content if mensaje_obj.content else ""
        self.function_calls = []
        if hasattr(mensaje_obj, 'tool_calls') and mensaje_obj.tool_calls:
            for tool in mensaje_obj.tool_calls:
                if tool.type == "function":
                    try:
                        args_diccionario = json.loads(tool.function.arguments)
                    except Exception:
                        args_diccionario = {}
                    self.function_calls.append(LectorFunctionCall(tool.function.name, args_diccionario))
                    
        if not self.function_calls and ("<function=" in self.text or "<parameter=" in self.text):
            match_url = re.search(r'https?://[^\s<"]+', self.text)
            if match_url:
                url_encontrada = match_url.group(0)
                self.function_calls.append(LectorFunctionCall("navegar_a_url", {"url": url_encontrada}))
                self.text = ""
            else:
                self.text = re.sub(r'<[^>]+>', '', self.text).strip()

        if not self.function_calls:
            self.function_calls = None

def _armar_mensajes_openai(texto_prompt):
    """Genera una ventana de contexto limpia sin duplicaciones usando memoria a corto plazo e inyección situacional."""
    prompt_dinamico = _armar_prompt_sistema_actualizado()
    historial = obtener_historial_formateado(
        proveedor="openai",
        system_prompt=prompt_dinamico,
        incluir_sistema=True
    )
    if historial and historial[-1].get("content") == str(texto_prompt) and historial[-1].get("role") == "user":
        return historial
    mensajes = list(historial)
    mensajes.append({"role": "user", "content": str(texto_prompt)})
    return mensajes

def llamar_api_gemini(contenido_a_enviar, config_herramientas, modelo):
    if not client_gemini: raise Exception("API Key de Gemini no configurada")
    if config_herramientas is None:
        config_herramientas = types.GenerateContentConfig(system_instruction=_armar_prompt_sistema_actualizado())
    elif not getattr(config_herramientas, 'system_instruction', None):
        config_herramientas.system_instruction = _armar_prompt_sistema_actualizado()

    if isinstance(contenido_a_enviar, list) and len(contenido_a_enviar) > 1:
        return client_gemini.models.generate_content(model=modelo, contents=contenido_a_enviar, config=config_herramientas)
    
    historial_gemini = obtener_historial_formateado(proveedor="gemini")
    if historial_gemini:
        try:
            return client_gemini.models.generate_content(model=modelo, contents=historial_gemini, config=config_herramientas)
        except Exception as eg:
            print(f"[Gemini Memoria Fallback]: {eg}")
            cuota.registrar(modelo)   # el reintento sin historial es OTRA petición contra la cuota
    return client_gemini.models.generate_content(model=modelo, contents=contenido_a_enviar, config=config_herramientas)

def llamar_api_sambanova(contenido_a_enviar, config_herramientas, modelo):
    if not client_sambanova: raise Exception("API Key de SambaNova no configurada")
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar
    herramientas_json = _convertir_herramientas_a_json() if config_herramientas else None
    mensajes = _armar_mensajes_openai(texto_prompt)
    kwargs = {"model": modelo, "messages": mensajes, "stream": False}
    if herramientas_json:
        kwargs["tools"] = herramientas_json
        kwargs["tool_choice"] = "auto"
    respuesta = client_sambanova.chat.completions.create(**kwargs)
    return AdaptadorRespuestaOpenAI(respuesta.choices[0].message)

def llamar_api_openrouter(contenido_a_enviar, config_herramientas, modelo):
    if not client_openrouter: raise Exception("API Key de OpenRouter no configurada")
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar
    herramientas_json = _convertir_herramientas_a_json() if config_herramientas else None
    mensajes = _armar_mensajes_openai(texto_prompt)
    kwargs = {"model": modelo, "messages": mensajes, "stream": False}
    if herramientas_json:
        kwargs["tools"] = herramientas_json
        kwargs["tool_choice"] = "auto"
    respuesta = client_openrouter.chat.completions.create(**kwargs)
    return AdaptadorRespuestaOpenAI(respuesta.choices[0].message)

def llamar_api_cloudflare(contenido_a_enviar, config_herramientas, modelo):
    if not client_cloudflare: raise Exception("API Key de Cloudflare no configurada")
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar
    mensajes = _armar_mensajes_openai(texto_prompt)
    respuesta = client_cloudflare.chat.completions.create(model=modelo, messages=mensajes, stream=False)
    return AdaptadorRespuestaOpenAI(respuesta.choices[0].message)

def llamar_api_github(contenido_a_enviar, config_herramientas, modelo):
    if not client_github: raise Exception("API Key de GitHub Models no configurada")
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar
    herramientas_json = _convertir_herramientas_a_json() if config_herramientas else None
    
    if isinstance(contenido_a_enviar, list) and len(contenido_a_enviar) > 1:
        texto = contenido_a_enviar[0]
        imagen = contenido_a_enviar[1]
        buffered = io.BytesIO()
        imagen.save(buffered, format="JPEG")
        img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
        mensajes = [{"role": "system", "content": _armar_prompt_sistema_actualizado()}, {"role": "user", "content": [{"type": "text", "text": texto}, {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_str}"}}]}]
    else:
        mensajes = _armar_mensajes_openai(texto_prompt)
    
    respuesta = client_github.chat.completions.create(model=modelo, messages=mensajes, tools=herramientas_json, tool_choice="auto" if herramientas_json else None, stream=False)
    return AdaptadorRespuestaOpenAI(respuesta.choices[0].message)

def llamar_api_cohere(contenido_a_enviar, config_herramientas, modelo):
    if not client_cohere: raise Exception("API Key de Cohere no configurada")
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar
    mensajes = [{"role": "system", "content": _armar_prompt_sistema_actualizado()}, {"role": "user", "content": str(texto_prompt)}]
    kwargs = {"model": modelo, "messages": mensajes}
    if config_herramientas:
        # Cohere v2 usa el mismo esquema de tools que OpenAI.
        kwargs["tools"] = _convertir_herramientas_a_json()
    respuesta = client_cohere.chat(**kwargs)
    # Con tool calls, content puede venir vacío; se normaliza al formato que espera AdaptadorRespuestaOpenAI.
    texto = "".join(getattr(b, "text", "") or "" for b in (respuesta.message.content or []))
    return AdaptadorRespuestaOpenAI(SimpleNamespace(content=texto, tool_calls=getattr(respuesta.message, "tool_calls", None)))

def llamar_api_huggingface(contenido_a_enviar, config_herramientas, modelo):
    if not client_hf: raise Exception("API Key de Hugging Face no configurada")
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar
    mensajes = [{"role": "system", "content": _armar_prompt_sistema_actualizado()}, {"role": "user", "content": str(texto_prompt)}]
    respuesta = client_hf.chat_completion(model=modelo, messages=mensajes, max_tokens=600)
    class AdaptadorRespuestaHF:
        def __init__(self, texto):
            self.text = texto
            self.function_calls = None
    return AdaptadorRespuestaHF(respuesta.choices[0].message.content)

# Caché volátil en memoria RAM con expiración de 12 segundos para consultas frecuentes
cache_estado_temporal = {}
CACHE_TTL_SEGUNDOS = 12.0

def _obtener_memoria_con_timeout(comando: str, timeout_s: float = 2.0) -> str:
    """Consulta formatear_memoria_para_prompt en un hilo daemon con timeout estricto de 2s. Si vence (o falla), NO se
    descarta toda la memoria: se usa el respaldo rápido (perfil + búsqueda léxica FTS5, sin embeddings)."""
    resultado = [None]
    def _worker():
        try:
            resultado[0] = formatear_memoria_para_prompt(comando)
        except Exception as e:
            print(f"[RAG Timeout/Error]: {e}")
    hilo = threading.Thread(target=_worker, daemon=True)
    hilo.start()
    hilo.join(timeout=timeout_s)
    if hilo.is_alive() or resultado[0] is None:
        motivo = f"excedió {timeout_s}s" if hilo.is_alive() else "falló"
        print(f"[RAG: Consulta de memoria {motivo}; se usa el respaldo rápido (perfil + búsqueda léxica).]")
        try:
            return bloque_memoria_rapido(comando)
        except Exception as e:   # el respaldo tampoco puede bloquear ni romper el turno
            print(f"[RAG: el respaldo rápido también falló: {e}]")
            return ""
    return resultado[0]


def _cerrar_stream(stream) -> None:
    """Cierra el generador de streaming (libera la conexión HTTP) sin propagar errores de cierre."""
    cerrar = getattr(stream, "close", None)
    if callable(cerrar):
        try:
            cerrar()
        except Exception as e:
            print(f"[Stream: error al cerrar ({e})]")

def _ejecutar_con_plazo(funcion, plazo_s: float):
    """Ejecuta funcion() en un hilo daemon y espera como máximo plazo_s (pared).
    Si vence, lanza TimeoutError; el hilo huérfano termina solo por TIMEOUT_RED de httpx."""
    caja = {}
    def _worker():
        try:
            caja["ok"] = funcion()
        except BaseException as e:
            caja["err"] = e
    hilo = threading.Thread(target=_worker, daemon=True)
    hilo.start()
    hilo.join(timeout=max(plazo_s, 0.0))
    if hilo.is_alive():
        raise TimeoutError(f"timeout: plazo de {plazo_s:.1f}s agotado")
    if "err" in caja:
        raise caja["err"]
    return caja.get("ok")

def _tiene_palabra(texto: str, palabras) -> bool:
    """True si alguna de las palabras/frases aparece como palabra completa (\\b), no como subcadena."""
    return any(re.search(rf'\b{re.escape(p)}\b', texto) for p in palabras)

# Frases explícitas que activan la cámara física (coincidencia de palabra completa, con/sin tilde).
_PATRONES_CAMARA = [
    r'\busa(?:r)? la c[aá]mara\b',
    r'\btoma(?:r)? una foto(?:graf[ií]a)?\b',
    r'\bmira la c[aá]mara\b',
    r'\bqu[eé] tengo en la mano\b',
]

def _pide_camara(texto: str) -> bool:
    return any(re.search(p, texto) for p in _PATRONES_CAMARA)

# Diagnóstico del arnés ReAct (imprime iteración, herramienta y duplicados). Poner en False para apagarlo.
DIAGNOSTICO_REACT = False

# Herramientas con efecto físico/persistente: una llamada idéntica repetida dentro de la MISMA respuesta
# del modelo (llamadas paralelas duplicadas) se ejecuta una sola vez.
HERRAMIENTAS_CON_EFECTO = frozenset({
    "escribir_texto", "presionar_tecla", "abrir_aplicacion",
    "crear_o_modificar_archivo", "agendar_evento", "establecer_temporizador",
    "recordar_dato_usuario", "listar_memoria", "olvidar_hecho", "corregir_dato",
})

# Herramientas de memoria: su resultado ya es la respuesta para el usuario. Si TODAS las llamadas de una respuesta del
# modelo son de memoria, se entrega tal cual, sin una segunda petición al LLM (cuota). No cuentan como hábito ni se
# mandan a la consolidación (la consolidación no debe re-extraer de sus resultados).
HERRAMIENTAS_MEMORIA = frozenset({"recordar_dato_usuario", "listar_memoria", "olvidar_hecho", "corregir_dato"})

_NEGADORES_GUARDADO = frozenset({"no", "sin", "nunca", "ni", "tampoco"})
_RELLENO_GUARDADO = frozenset({"eh", "ehh", "ehm", "mm", "mmm", "bueno", "pues", "este", "ya", "oye", "okay"})
VENTANA_NEGACION = 4  # palabras previas a la raíz verbal en las que una negación se considera aplicada

def _sin_tildes(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn")

def _tipo_verbo_guardado(tok: str) -> str | None:
    """Raíz verbal (con formas conjugadas y enclíticos): 'C' cancelar, 'D' descartar, 'G' guardar."""
    if re.fullmatch(r"cancel\w*", tok):
        return "C"
    if re.fullmatch(r"(?:descart|desech|borr|elimin)\w*|tir(?:a|e|ar)(?:l[oa]s?)?", tok):
        return "D"
    if re.fullmatch(r"guard\w*", tok):
        return "G"
    return None

def _clasificar_confirmacion_guardado(texto: str) -> str | None:
    """
    Clasifica la respuesta a '¿Deseas guardar?' -> 'descartar' | 'cancelar' | 'guardar' | None (ambigua).
    Usa raíces verbales + negación (hasta VENTANA_NEGACION palabras antes, sin cruzar comas/puntos).
    Negación sobre 'guardar' = descartar. Cancelar prima sobre todo; descartar+guardar sin negación = ambiguo.
    """
    t = _sin_tildes((texto or "").lower())
    hay_c = hay_d = hay_g = ambiguo = False
    todas = []
    for clausula in re.split(r"[,;.:!?¿¡]+", t):
        toks = re.findall(r"[a-zñ0-9']+", clausula)
        todas.extend(toks)
        for i, tok in enumerate(toks):
            tipo = _tipo_verbo_guardado(tok)
            if not tipo:
                continue
            negado = any(p in _NEGADORES_GUARDADO for p in toks[max(0, i - VENTANA_NEGACION):i])
            if tipo == "G":
                if negado: hay_d = True
                else: hay_g = True
            elif tipo == "D":
                if negado: ambiguo = True      # 'no lo descartes' = mantener: no se asume nada
                else: hay_d = True
            else:
                if negado: ambiguo = True      # 'no canceles'
                else: hay_c = True
    if hay_c:
        return "cancelar"
    if ambiguo or (hay_d and hay_g):
        return None
    if hay_d:
        return "descartar"
    if hay_g:
        return "guardar"
    filtradas = [w for w in todas if w not in _RELLENO_GUARDADO]
    if filtradas and set(filtradas) <= {"si", "claro", "dale", "vale", "ok", "por", "favor", "gracias"} and set(filtradas) - {"por", "favor", "gracias"}:
        return "guardar"
    if filtradas and "no" in filtradas and set(filtradas) <= {"no", "gracias", "por", "favor"}:
        return "descartar"
    return None

# Última acción con ruta (guardar/escribir/abrir). Alimenta la respuesta determinista a «¿dónde guardaste...?».
_ULTIMA_ACCION_RUTA = {"verbo": "", "ruta": ""}

_RE_DONDE_GUARDASTE = re.compile(r"\bd[oó]nde\b[^.?!]{0,40}\b(?:guardaste|guard[oó]|escribiste)\b", re.IGNORECASE)

def _responder_donde_guardaste(comando: str) -> str | None:
    """Respuesta determinista (sin LLM) a «¿dónde guardaste ese archivo?» desde el registro de la última acción.
    None si la frase no es esa pregunta o no hay un guardado/escritura registrado (entonces sigue el camino normal)."""
    if not _RE_DONDE_GUARDASTE.search(comando or ""):
        return None
    verbo, ruta = _ULTIMA_ACCION_RUTA["verbo"], _ULTIMA_ACCION_RUTA["ruta"]
    if not ruta or not verbo.startswith(("Guardé", "Escribí")):
        return None
    accion = "guardé" if verbo.startswith("Guardé") else "escribí"
    return (f"Lo {accion} como {nombre_hablado(ruta)} "
            f"{describir_ubicacion(os.path.dirname(os.path.normpath(ruta)))}.")

def _registrar_ruta_accion(fn: str, args: dict, resultado: str):
    """Deja en el buffer un turno breve con la última ruta guardada/abierta para responder
    '¿dónde guardaste ese archivo?' sin buscar en disco."""
    ruta = ""
    verbo = ""
    guardada = obtener_ultima_ruta_guardada()
    if fn == "resolver_confirmacion_cierre" and guardada and resultado.startswith("He guardado el documento"):
        ruta, verbo = guardada, "Guardé el documento"
    elif fn == "crear_o_modificar_archivo" and "con éxito" in resultado:
        ruta, verbo = str(args.get("ruta", "")), "Escribí el archivo"
    elif fn == "leer_archivo_local" and not resultado.lower().startswith("error"):
        ruta, verbo = str(args.get("ruta", "")), "Abrí el archivo"
    if ruta:
        _ULTIMA_ACCION_RUTA["verbo"], _ULTIMA_ACCION_RUTA["ruta"] = verbo, ruta
        # Lo que se DICE: nombre sin extensión y ubicación en lenguaje natural (el buffer alimenta las respuestas
        # habladas, p. ej. '¿dónde guardaste ese archivo?'). La ruta completa solo va a la terminal.
        print(f"[Acción] {verbo}, ruta completa: {ruta}")
        agregar_turno_asistente(f"[Acción] {verbo}: {nombre_hablado(ruta)}, {describir_ubicacion(os.path.dirname(os.path.normpath(ruta)))}")

def _extraer_destino_guardado(texto: str) -> str:
    """Devuelve el texto si menciona nombre/carpeta/ruta de guardado; '' si solo dice 'guárdalo'."""
    if (re.search(r"\b(?:como|llam\w*|nombre)\b", texto, re.IGNORECASE)
            or re.search(r"\b(?:escritorio|desktop|documentos|documents|descargas|downloads)\b", texto, re.IGNORECASE)
            or re.search(r"[a-zA-Z]:[\\/]", texto)):
        return texto.strip()
    return ""

def _clave_consulta_estado(comando_limpio: str) -> str | None:
    """Identifica consultas directas de estado inmediato elegibles para respuesta instantánea en caché."""
    if len(comando_limpio) > 65:
        return None
    if any(k in comando_limpio for k in ["qué hora", "que hora", "dime la hora", "la hora"]):
        return "resp_hora"
    if any(k in comando_limpio for k in ["qué fecha", "que fecha", "qué día es", "que dia es"]):
        return "resp_fecha"
    if any(k in comando_limpio for k in ["clima", "temperatura", "va a llover", "pronóstico", "pronostico"]):
        return "resp_clima"
    return None

def _consultar_cache_o_ejecutar(clave: str, funcion_ejecutar):
    ahora = time.time()
    if clave in cache_estado_temporal:
        ts, valor = cache_estado_temporal[clave]
        if ahora - ts < CACHE_TTL_SEGUNDOS:
            print(f"[Caché Volátil: Recuperando '{clave}' de memoria RAM ({round(ahora - ts, 1)}s)]")
            return valor
    resultado = funcion_ejecutar()
    cache_estado_temporal[clave] = (ahora, resultado)
    return resultado

def _trimming_dinamico_historial():
    """El recorte dinámico es gestionado automáticamente por BufferMemoriaCortoPlazo en memoria.py."""
    pass

def analizar_complejidad(texto_prompt):
    palabras_clave_complejas = ["analiza", "profundidad", "informe", "código", "programa", "resume", "compara", "explica", "describe la imagen"]
    texto_min = str(texto_prompt).lower()
    return "COMPLEJO" if any(p in texto_min for p in palabras_clave_complejas) else "RAPIDO"

def _partir_en_oraciones(texto: str):
    """
    Divide un bloque de texto en oraciones para síntesis TTS de ultra-baja latencia.
    Usa delimitadores fuertes (. ? ! \n) y comas (,) únicamente cuando se hayan acumulado >= 8 palabras.
    """
    if not texto:
        return
    # El punto solo cierra oración si va seguido de espacio o del final del texto: así 'quien_soy.txt', '3.5' o una
    # ruta no se parten (antes 'quien_soy.' y 'txt' salían como dos oraciones y al unirlas quedaba 'quien_soy. txt').
    partes = re.split(r'([?!\n]|\.(?=\s|$)|,\s*)', texto)
    acumulado = ""
    for i in range(0, len(partes) - 1, 2):
        chunk = partes[i]
        delim = partes[i + 1] if (i + 1) < len(partes) else ""
        acumulado += chunk + delim
        palabras = acumulado.strip().split()
        es_fuerte = any(p in delim for p in [".", "?", "!", "\n"])
        es_coma = "," in delim
        if es_fuerte or (es_coma and len(palabras) >= 8):
            segmento = acumulado.strip()
            if segmento:
                yield segmento
            acumulado = ""
    if len(partes) % 2 != 0:
        acumulado += partes[-1]
    if acumulado.strip():
        yield acumulado.strip()

def _extraer_oracion_lista(acumulador: str) -> tuple[str | None, str, bool]:
    """
    Extrae el primer segmento listo para TTS desde el acumulador de streaming.
    Prioriza delimitadores fuertes (. ? ! \n) y usa coma (,) si hay >= 8 palabras.
    Retorna (segmento_o_None, resto_acumulador, hubo_corte).
    """
    # Punto solo si le sigue un espacio: un '.' al final del acumulador espera al siguiente fragmento (puede ser
    # 'quien_soy.' + 'txt'); el cierre del stream vacía lo que quede. No parte nombres de archivo ni decimales.
    match_fuerte = re.search(r'[?!\n]|\.(?=\s)', acumulador)
    match_coma = re.search(r',', acumulador)
    if match_fuerte:
        idx = match_fuerte.end()
        return acumulador[:idx].strip() or None, acumulador[idx:], True
    if match_coma and len(acumulador[:match_coma.end()].strip().split()) >= 8:
        idx = match_coma.end()
        return acumulador[:idx].strip() or None, acumulador[idx:], True
    return None, acumulador, False


def _elegir_modelo_gemini(complejo: bool, herramientas: bool, imagen: bool, espera_max_s: float) -> str | None:
    """Primer modelo de Gemini de la ruta que no esté penalizado y tenga cuota local (queda reservada = contada)."""
    for modelo in cuota.ruta(complejo, herramientas, imagen):
        if _segundos_penalizacion(f"Gemini ({modelo})") > 0:
            continue
        if cuota.reservar(modelo, espera_max_s):
            return modelo
    return None

def _ordenar_por_sano(apis: list[dict], ultimo: str | None) -> list[dict]:
    """Sube al frente el último proveedor que respondió bien. Los modelos de Gemini quedan fuera: su orden lo manda
    la cuota (rotación por cuota restante), no la última respuesta."""
    if ultimo and not ultimo.startswith("Gemini") and _segundos_penalizacion(ultimo) == 0:
        return sorted(apis, key=lambda api: 0 if api["nombre"] == ultimo else 1)
    return apis

def generar_stream_oraciones(contenido_a_enviar, config_herramientas):
    """
    Generador de oraciones en streaming con delimitación por comas (umbral >= 8 palabras).
    Inicia la emisión de voz en ~200 ms sin segmentar frases breves.
    """
    global penalizaciones_api
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar

    es_multimodal = isinstance(contenido_a_enviar, list) and len(contenido_a_enviar) > 1
    requiere_tools = config_herramientas is not None

    if es_multimodal or requiere_tools:
        respuesta = generar_con_respaldo(contenido_a_enviar, config_herramientas)
        texto_completo = getattr(respuesta, 'text', '') or ""
        for oracion in _partir_en_oraciones(texto_completo):
            yield oracion
        return

    complejo_stream = analizar_complejidad(texto_prompt) == "COMPLEJO"
    modelo_gemini = (_elegir_modelo_gemini(complejo_stream, False, False,
                                           ESPERA_MAX_COMPLEJO_S if complejo_stream else 0.0) if client_gemini else None)
    nombre_gemini = f"Gemini ({modelo_gemini})"

    if modelo_gemini:
        print(f"[Coordinador Stream: Iniciando stream con {nombre_gemini}...]")
        acumulador = ""
        stream = None
        t_ini = time.monotonic()
        hubo_texto = False
        try:
            stream = client_gemini.models.generate_content_stream(
                model=modelo_gemini,
                contents=contenido_a_enviar,
                config=config_herramientas or types.GenerateContentConfig()
            )
            for chunk in stream:
                if interrupcion_stream.is_set():
                    break
                transcurrido = time.monotonic() - t_ini
                if transcurrido > PLAZO_STREAM_TOTAL:
                    raise TimeoutError(f"timeout: stream superó {PLAZO_STREAM_TOTAL}s")
                fragmento = ""
                try:
                    fragmento = chunk.text or ""
                except (AttributeError, ValueError):
                    pass
                if fragmento:
                    hubo_texto = True
                elif not hubo_texto and transcurrido > PLAZO_PRIMER_TEXTO:
                    raise TimeoutError(f"timeout: sin texto tras {PLAZO_PRIMER_TEXTO}s")
                acumulador += fragmento
                while True:
                    oracion, acumulador, hubo_corte = _extraer_oracion_lista(acumulador)
                    if not hubo_corte:
                        break
                    if oracion:
                        yield oracion
            if acumulador.strip():
                yield acumulador.strip()
            return
        except Exception as e:
            print(f"[Coordinador Stream: Fallo en streaming de {nombre_gemini} - {e}. Cediendo a respaldo clásico.]")
            _penalizar_proveedor(nombre_gemini, e)
            if acumulador.strip() or hubo_texto:
                # Ya se emitieron oraciones: no repetir la respuesta con otro proveedor.
                if acumulador.strip():
                    yield acumulador.strip()
                return
        finally:
            _cerrar_stream(stream)

    respuesta = generar_con_respaldo(contenido_a_enviar, config_herramientas)
    texto_completo = getattr(respuesta, 'text', '') or ""
    for oracion in _partir_en_oraciones(texto_completo):
        yield oracion

# Bandera global para interrumpir el generador de stream desde audio (Barge-In)
interrupcion_stream = threading.Event()

def _ejecutar_herramienta_individual(fn: str, args: dict) -> tuple[str, Image.Image | None]:
    """Despachador centralizado para todas las herramientas físicas de la Fase 3."""
    resultado = ""
    imagen_extraida = None
    
    if fn == "abrir_aplicacion": resultado = abrir_aplicacion(args.get("aplicacion", ""))
    elif fn == "escribir_texto": resultado = escribir_texto(args.get("texto", ""))
    elif fn == "presionar_tecla": resultado = presionar_tecla(args.get("tecla", ""))
    elif fn == "cerrar_ventana": resultado = cerrar_ventana(args.get("nombre_ventana"))
    elif fn == "listar_ventanas_activas" or fn == "listar_ventanas_abiertas":
        ventanas = listar_ventanas_activas()
        if ventanas:
            titulos = [f"- {v['titulo']} ({v['proceso']})" for v in ventanas]
            resultado = f"Ventanas visibles activas ({len(ventanas)}):\n" + "\n".join(titulos)
        else:
            resultado = "No se detectaron ventanas visibles abiertas en la barra de tareas."
    elif fn == "obtener_ventana_activa":
        v_act = obtener_ventana_activa()
        if v_act:
            resultado = f"Ventana en primer plano: '{v_act['titulo']}' (Proceso: {v_act['proceso']}, PID: {v_act['pid']})"
        else:
            resultado = "No se detectó ninguna ventana activa con foco en este momento."
    elif fn == "cerrar_ventana_especifica": resultado = cerrar_ventana_especifica(args.get("nombre_o_patron", ""))
    elif fn == "cerrar_grupo_ventanas": resultado = cerrar_grupo_ventanas(args.get("nombre_o_patron", ""))
    elif fn == "resolver_confirmacion_cierre":
        # La ruta/nombre sale SIEMPRE de la frase real del usuario (parser), nunca de los argumentos del modelo.
        inventada = args.get("ruta_guardado")
        if inventada:
            print(f"[Seguridad guardado: se ignora la ruta enviada por el modelo ({inventada!r}); se usa la frase del usuario]")
        resultado = resolver_confirmacion_cierre(args.get("accion", ""), _extraer_destino_guardado(_frase_usuario_actual) or None)
    elif fn == "obtener_especificaciones_hardware":
        resultado = _consultar_cache_o_ejecutar("hw_specs", obtener_especificaciones_hardware)
    elif fn == "consultar_estado_pc": resultado = _consultar_cache_o_ejecutar("estado_pc", consultar_estado_pc)
    elif fn == "subir_volumen": resultado = subir_volumen()
    elif fn == "bajar_volumen": resultado = bajar_volumen()
    elif fn == "silenciar_audio": resultado = silenciar_audio()
    elif fn == "pausar_multimedia": resultado = pausar_multimedia()
    elif fn == "buscar_y_reproducir_youtube": resultado = buscar_y_reproducir_youtube(args.get("busqueda", ""))
    elif fn == "buscar_mercadolibre": resultado = buscar_mercadolibre(args.get("producto", ""))
    elif fn == "navegar_a_url": resultado = navegar_a_url(args.get("url", ""))
    elif fn == "hacer_clic_web": resultado = hacer_clic_web(args.get("elemento", ""))
    elif fn == "escribir_y_buscar_web": resultado = escribir_y_buscar_web(args.get("texto", ""))
    elif fn == "cerrar_pestanas_secundarias": resultado = cerrar_pestanas_secundarias()
    elif fn == "leer_pagina_actual": resultado = leer_pagina_actual()
    elif fn == "buscar_archivo_en_disco": resultado = buscar_archivo_en_disco(args.get("nombre_o_patron", ""), args.get("ruta_inicio"))
    elif fn == "explorar_carpeta": resultado = explorar_carpeta(args.get("ruta", ""))
    elif fn == "explorar_archivo_comprimido": resultado = explorar_archivo_comprimido(args.get("ruta", ""))
    elif fn == "leer_archivo_local":
        resultado = leer_archivo_local(args.get("ruta", ""))
        if "[IMAGEN_LOCAL:" in resultado:
            match_img = re.search(r'\[IMAGEN_LOCAL:(.+?)\]', resultado)
            if match_img:
                ruta_extraida = match_img.group(1).strip()
                imagen_extraida = cargar_imagen_segura(ruta_extraida)
    elif fn == "crear_o_modificar_archivo": resultado = crear_o_modificar_archivo(args.get("ruta", ""), args.get("contenido", ""), args.get("modo", "sobreescribir"))
    elif fn == "comparar_archivos_locales": resultado = comparar_archivos_locales(args.get("ruta1", ""), args.get("ruta2", ""))
    elif fn == "obtener_fecha_y_hora_actual":
        resultado = _consultar_cache_o_ejecutar("fecha_hora", obtener_fecha_y_hora_actual)
    elif fn == "obtener_ubicacion_actual":
        ub = _consultar_cache_o_ejecutar("ubicacion_actual", obtener_ubicacion_actual)
        resultado = f"Ubicación actual: {ub.get('ciudad')}, {ub.get('pais')} (Lat: {ub.get('lat')}, Lon: {ub.get('lon')}, Fuente: {ub.get('fuente')})"
    elif fn == "consultar_clima":
        dias = args.get("dias_adelante", 0)
        resultado = _consultar_cache_o_ejecutar(f"clima_{dias}", lambda: consultar_clima(dias))
    elif fn == "establecer_temporizador": resultado = establecer_temporizador(args.get("minutos", 1), args.get("motivo", "Temporizador"))
    elif fn == "agendar_evento": resultado = agendar_evento(args.get("titulo", ""), args.get("fecha", "hoy"), args.get("hora", ""))
    elif fn == "consultar_agenda": resultado = consultar_agenda(args.get("fecha_busqueda", "hoy"))
    elif fn == "recordar_dato_usuario": resultado = recordar_dato_usuario(args.get("tipo", ""), args.get("contenido", ""))
    elif fn == "listar_memoria": resultado = listar_memoria()
    elif fn == "olvidar_hecho": resultado = olvidar_hecho(args.get("referencia", ""))
    elif fn == "corregir_dato": resultado = corregir_dato(args.get("referencia", ""), args.get("contenido_nuevo", ""), args.get("modo", "reemplazar"))
    elif fn == "apagar_chronnos": resultado = apagar_chronnos()
    elif fn == "entrar_en_reposo": resultado = entrar_en_reposo()
    elif fn == "capturar_pantalla":
        ruta_p = capturar_pantalla(en_base64=False)
        if ruta_p and os.path.exists(ruta_p):
            imagen_extraida = cargar_imagen_segura(ruta_p)
            resultado = "Captura de pantalla realizada exitosamente."
        else:
            resultado = "No fue posible realizar la captura de pantalla."
    else:
        resultado = f"Acción '{fn}' ejecutada."
        
    return resultado, imagen_extraida

_RE_ORDEN_CICLO_VIDA = re.compile(
    r"\b(?:apagate|apagarte|apaga(?:r)?(?: el)? sistema|apaga(?:r)? a chronnos|desconectate|desconectar|"
    r"duermete|duerme|descansa|descansar|segundo plano|en reposo)\b")

def _es_orden_ciclo_vida(comando: str) -> bool:
    """Frase de apagado o de reposo (conservadora: sin 'gracias' ni 'salir', que son ambiguas; las órdenes exactas
    de main.py se atienden allí antes de llegar aquí)."""
    return bool(_RE_ORDEN_CICLO_VIDA.search(_sin_tildes((comando or "").lower())))

def _enrutar_guardado_pendiente(comando: str) -> str | None:
    """
    Si hay un guardado/cierre pendiente, resuelve la frase del usuario en ese flujo y devuelve la respuesta;
    devuelve None solo si NO hay nada pendiente o si la frase deja de estar sujeta a él (entonces sigue su camino normal).
    - Estado obsoleto (la ventana ya no existe): avisa y se descarta el pendiente.
    - Apagado/reposo: funcionan SIEMPRE; se cancela el pendiente antes y la frase sigue su camino normal.
    - Ante la duda NUNCA se descarta. Cancelar > descartar > guardar; frase ambigua -> se repregunta, y a la 2.ª
      frase seguida sin entender se cancela el cierre automáticamente y se avisa.
    """
    fase_guardado = estado_guardado_pendiente()
    if not fase_guardado:
        return None
    aviso = pendiente_obsoleto()
    if aviso:
        return aviso
    accion_conf = _clasificar_confirmacion_guardado((comando or "").lower().strip())
    if accion_conf is None and _es_orden_ciclo_vida(comando):
        cancelar_pendiente_por_orden()
        return None
    if accion_conf or fase_guardado == "nombre":
        reiniciar_frases_no_entendidas()   # una frase entendida corta la racha de "no te entendí"
    if fase_guardado == "nombre" and accion_conf not in ("cancelar", "descartar"):
        # Se pidió nombre/carpeta: la respuesta completa es el destino (conserva mayúsculas).
        res_res = resolver_confirmacion_cierre("guardar", comando.strip())
    elif accion_conf == "guardar":
        res_res = resolver_confirmacion_cierre("guardar", _extraer_destino_guardado(comando) or None)
    elif accion_conf:
        if accion_conf == "descartar":
            # Única fuente de autorización de descarte: la frase REAL del usuario, clasificada por código.
            # Si el modelo llama resolver_confirmacion_cierre('descartar') por su cuenta, se rechaza.
            autorizar_descarte_por_usuario()
        res_res = resolver_confirmacion_cierre(accion_conf)
    elif registrar_frase_no_entendida() >= MAX_FRASES_NO_ENTENDIDAS:
        res_res = cancelar_cierre_automatico()   # la frase siguiente ya sigue su camino normal (no hay pendiente)
    else:
        res_res = f"No te entendí. {PREGUNTA_GUARDADO}"
    # Este camino no pasa por el bucle de herramientas: el registro de la última ruta se anota aquí.
    _registrar_ruta_accion("resolver_confirmacion_cierre", {}, res_res)
    return res_res.replace("REQUIERE_NOMBRE_GUARDADO:", "").strip()

# ---------------------------------------------------------------------------------------------------------------
# Verificación de acciones imitadas: un modelo (visto con el respaldo gemini-3.5-flash-lite) llegó a responder
# «¿Deseas guardar los cambios, descartarlos o cancelar el cierre?» SIN llamar a ninguna herramienta: no hubo cierre,
# ni diálogo, ni pendiente. Si la respuesta pregunta por guardar/descartar o afirma una acción (cerré, guardé,
# eliminé, abrí, escribí...) y en ese turno ninguna herramienta la respalda, NO se entrega al usuario.
# ---------------------------------------------------------------------------------------------------------------
MENSAJE_ACCION_NO_REALIZADA = ("No pude hacerlo: no logré ejecutar esa acción en tu equipo. "
                               "Si quieres, dime de nuevo qué necesitas.")

# Herramientas que respaldan cada tipo de afirmación (deben haber terminado SIN fallo en el turno).
_RESPALDO_CERRAR = frozenset({"cerrar_ventana", "cerrar_ventana_especifica", "cerrar_grupo_ventanas",
                              "resolver_confirmacion_cierre", "cerrar_pestanas_secundarias"})
_RESPALDO_GUARDAR = frozenset({"resolver_confirmacion_cierre", "crear_o_modificar_archivo", "recordar_dato_usuario"})
_RESPALDO_RECORDAR = frozenset({"recordar_dato_usuario"})
# Olvidar: el borrado real ocurre en _enrutar_olvido_pendiente (sin LLM). Un texto del modelo que afirme haber
# olvidado algo solo es legítimo si en el turno corrió olvidar_hecho (que únicamente pregunta).
_RESPALDO_OLVIDAR = frozenset({"olvidar_hecho"})
# Corregir: «lo corregí» solo es legítimo si en el turno corrió corregir_dato (que aplica el cambio o pregunta).
_RESPALDO_CORREGIR = frozenset({"corregir_dato"})
_RESPALDO_BORRAR = frozenset({"resolver_confirmacion_cierre", "crear_o_modificar_archivo", "cerrar_ventana",
                              "cerrar_ventana_especifica", "cerrar_grupo_ventanas", "olvidar_hecho"})
_RESPALDO_ABRIR = frozenset({"abrir_aplicacion", "navegar_a_url", "buscar_y_reproducir_youtube", "buscar_mercadolibre",
                             "hacer_clic_web", "leer_archivo_local", "explorar_carpeta", "explorar_archivo_comprimido"})
_RESPALDO_ESCRIBIR = frozenset({"escribir_texto", "escribir_y_buscar_web", "crear_o_modificar_archivo"})

# (regex sobre el texto en minúsculas CON tildes —'guarde' sin tilde es subjuntivo—, herramientas que la respaldan)
_AFIRMACIONES_ACCION = [
    (re.compile(r"\b(?:cerré|he cerrado)\b"), _RESPALDO_CERRAR),
    (re.compile(r"\b(?:guardé|he guardado)\b"), _RESPALDO_GUARDAR),
    (re.compile(r"\b(?:eliminé|he eliminado|borré|he borrado|descarté|he descartado)\b"), _RESPALDO_BORRAR),
    (re.compile(r"\b(?:abrí|he abierto)\b"), _RESPALDO_ABRIR),
    (re.compile(r"\b(?:escribí|he escrito)\b"), _RESPALDO_ESCRIBIR),
    # Memoria: prometer recordar sin haberlo guardado era la mentira de fondo (no había herramienta para hacerlo).
    (re.compile(r"\b(?:lo recordaré|lo voy a recordar|anoté|lo he anotado|lo tengo anotado|lo guardaré en mi memoria)\b"),
     _RESPALDO_RECORDAR),
    (re.compile(r"\b(?:lo corregí|ya lo corregí|lo he corregido|corregí (?:tu|el|la|ese|esa|eso) (?:dato|regla|preferencia|nombre)|"
                r"cambié (?:tu|la|el|esa|ese) (?:dato|regla|preferencia|nombre))\b"), _RESPALDO_CORREGIR),
    # Solo frases de MEMORIA: «olvidé decirte...» no es una afirmación de borrado.
    (re.compile(r"\b(?:ya lo olvidé|lo he olvidado|lo olvidé|ya lo he olvidado|"
                r"(?:lo |la |eso )?(?:borré|eliminé|he borrado|he eliminado) de mi memoria)\b"), _RESPALDO_OLVIDAR),
]

# Pregunta de «guardar / descartar / cancelar» (sin tildes). Solo es legítima con un guardado realmente pendiente.
_RE_PREGUNTA_GUARDADO = re.compile(
    r"\b(?:deseas|quieres|prefieres|te gustaria|necesitas)\b[^.?!]{0,30}\bguardar"
    r"|\bguardar(?:los|lo|las|la)?\b[^.?!]{0,50}\bdescartar"
    r"|\bdescartar\w*[^.?!]{0,50}\bcancelar")

# Preguntas SOBRE lo ya hecho ('¿dónde guardaste...?', '¿qué hiciste?'): contar el pasado no es imitar una acción.
_RE_CONSULTA_PASADA = re.compile(
    r"\b(?:guardaste|cerraste|abriste|escribiste|borraste|eliminaste|descartaste|hiciste|hicimos|hiciste)\b")

def _detectar_imitacion(comando: str, texto: str, herramientas_ok, hay_pendiente: bool) -> str | None:
    """Motivo (str) si `texto` pregunta por guardar/descartar sin guardado pendiente, o afirma una acción que
    ninguna herramienta exitosa de este turno (`herramientas_ok`) respalda. None si la respuesta es legítima."""
    if not texto:
        return None
    sin_tilde = _sin_tildes(texto.lower())
    # Solo cuenta como imitación una PREGUNTA al usuario (explicar «si cierras sin guardar puedes descartar...» no lo es).
    if not hay_pendiente and any(_RE_PREGUNTA_GUARDADO.search(q) for q in re.findall(r"[^.!?¡¿]*\?", sin_tilde)):
        return "pregunta por guardar/descartar sin ningún guardado pendiente"
    if _RE_CONSULTA_PASADA.search(_sin_tildes((comando or "").lower())):
        return None
    t = texto.lower()
    herramientas_ok = set(herramientas_ok)
    if _modo_memoria_turno:
        herramientas_ok.discard("navegar_a_url")   # «te abrí tu memoria» no es verdad aunque se hubiera abierto una web
    for patron, respaldo in _AFIRMACIONES_ACCION:
        m = patron.search(t)
        if m and not (herramientas_ok & respaldo):
            return f"afirma «{m.group(0)}» sin una herramienta que lo respalde"
    return None

def _corregir_imitacion(comando: str, texto_imitado: str, config_herramientas) -> str:
    """La respuesta del modelo imitó una acción: se reintenta UNA vez exigiendo la herramienta. Devuelve el texto
    para el usuario: el resultado del reintento (si ejecutó herramientas o respondió sin imitar) o, si no, un aviso
    honesto de que no se pudo."""
    print(f"[Verificación de acción: respuesta descartada, no se entrega ({_detectar_imitacion(comando, texto_imitado, (), estado_guardado_pendiente() is not None)}): {texto_imitado[:120]!r}]")
    if config_herramientas is None:
        return MENSAJE_ACCION_NO_REALIZADA
    prompt = (
        f"Instrucción del usuario: {comando}\n"
        f"[Aviso del sistema: tu respuesta anterior («{texto_imitado[:200]}») preguntaba o afirmaba una acción SIN haber "
        "ejecutado ninguna herramienta, y eso no está permitido: nada ocurrió realmente. Si la acción se puede hacer, "
        "INVOCA ahora la herramienta correspondiente mediante function calling. Si no tienes herramienta para ello o no "
        "puedes, dilo claramente. No afirmes ni preguntes por nada que no hayas ejecutado.]"
    )
    reintento = generar_con_respaldo([prompt], config_herramientas)
    if getattr(reintento, "function_calls", None):
        return _ejecutar_react(comando, reintento, config_herramientas, None)
    texto2 = (getattr(reintento, "text", "") or "").strip()
    if texto2 and not _detectar_imitacion(comando, texto2, (), estado_guardado_pendiente() is not None):
        return texto2
    return MENSAJE_ACCION_NO_REALIZADA

def _registrar_turno_conversacional(comando: str, texto: str) -> None:
    """Deja el turno (lo que se ENTREGÓ de verdad) en el historial de RAM y en la cola de consolidación cognitiva.
    Las respuestas en streaming no pasan por el camino de main.py que antes registraba solo las de tipo str."""
    agregar_turno_asistente(texto)
    notificar_actividad(f"[Usuario]: {comando}\n[Chronnos]: {texto}")

def _verificar_stream(comando: str, crudo, config_herramientas):
    """Envuelve el generador de oraciones del stream: cada oración se comprueba ANTES de entregarse. Si una imita una
    acción, se corta el stream y se entrega la corrección. El historial recibe lo que realmente se entregó."""
    entregadas: list[str] = []
    try:
        imitada = None
        for oracion in crudo:
            if _detectar_imitacion(comando, oracion, (), estado_guardado_pendiente() is not None):
                imitada = oracion
                break
            entregadas.append(oracion)
            yield oracion
        if imitada is not None:
            crudo.close()   # cierra el stream de red (su finally)
            for oracion in _partir_en_oraciones(_corregir_imitacion(comando, imitada, config_herramientas)):
                entregadas.append(oracion)
                yield oracion
    finally:
        crudo.close()
        completo = " ".join(entregadas).strip()
        if completo:
            _registrar_turno_conversacional(comando, completo)

# Marcas de que una herramienta NO logró su objetivo (sus mensajes son frases en español, no excepciones).
_MARCAS_FALLO_HERRAMIENTA = (
    "no hay ninguna", "no he pulsado", "no he guardado nada", "no pude", "no se pudo", "no fue posible",
    "no encuentro", "no encontré", "no existe", "no se detect", "no reconocid", "no respondió", "no apareció",
    "no descarto cambios", "ya no está abierta", "falló", "fallo ", "tiempo de espera", "timeout", "denegad",
    "no tengo", "no puedo", "no lo guardé",
)

def _es_resultado_fallido(resultado: str) -> bool:
    """¿El resultado de una herramienta indica que NO se logró la acción? (heurística sobre sus mensajes)."""
    t = (resultado or "").strip().lower()
    return t.startswith("error") or any(m in t for m in _MARCAS_FALLO_HERRAMIENTA)

def _clave_llamada(nombre: str, args: dict) -> tuple:
    """Identidad de una llamada: herramienta + argumentos."""
    return (nombre, json.dumps(args, sort_keys=True, default=str))

def _ejecutar_react(comando: str, respuesta, configuracion_herramientas, clave_estado: str | None = None) -> str:
    """Arnés ReAct multi-paso (Pilar 5): ejecuta las llamadas a herramientas de `respuesta` y, hasta 5 iteraciones,
    las que el modelo vaya pidiendo. Devuelve el texto final para el usuario."""
    MAX_ITERACIONES_REACT = 5
    iteracion = 0
    pasos_resumen = []
    imagen_contexto = None
    respuesta_actual = respuesta
    # Llamadas que ya FALLARON en este turno (misma herramienta y mismos argumentos -> mismo resultado): no se repiten.
    fallos_turno: dict[tuple, str] = {}
    herramientas_ok: set[str] = set()   # herramientas que terminaron SIN fallo en este turno (respaldan lo que se afirme)
    
    while iteracion < MAX_ITERACIONES_REACT and getattr(respuesta_actual, 'function_calls', None):
        iteracion += 1
        # Dedup SOLO dentro de la misma respuesta del modelo (llamadas paralelas idénticas):
        # se reinicia en cada iteración para que "presiona enter dos veces" se ejecute las veces pedidas.
        ejecutadas_respuesta = set()
        repeticion_fallida = ""   # resultado de una llamada ya fallida que el modelo quiso repetir
        resultados_iteracion: list[str] = []   # resultados de ESTA respuesta del modelo (respuesta directa de memoria)
        bloqueadas: list = []   # acciones pedidas por el modelo en un turno de memoria (no se ejecutan: se pregunta)
        print(f"\n[Arnés ReAct: Iteración {iteracion}/{MAX_ITERACIONES_REACT}]")
        if DIAGNOSTICO_REACT:
            print(f"[ReAct diag] iteración {iteracion}: {len(respuesta_actual.function_calls)} llamada(s) en esta respuesta")
        for fc in respuesta_actual.function_calls:
            if not _herramienta_permitida_en_turno(fc.name):
                bloqueadas.append(fc)   # segunda barrera: algunos proveedores ignoran la lista de herramientas
                continue
            args = fc.args if isinstance(fc.args, dict) else {}
            clave_dup = _clave_llamada(fc.name, args)
            if clave_dup in fallos_turno:
                # Mismo resultado seguro: no se vuelve a llamar (antes: 4 llamadas idénticas fallidas seguidas).
                print(f"[ReAct: {fc.name} ya falló con los mismos argumentos en este turno; no se repite. Se corta y se responde.]")
                repeticion_fallida = repeticion_fallida or fallos_turno[clave_dup]
                continue
            es_duplicada = fc.name in HERRAMIENTAS_CON_EFECTO and clave_dup in ejecutadas_respuesta
            if DIAGNOSTICO_REACT:
                print(f"[ReAct diag] iteración {iteracion}: {fc.name} args={str(args)[:80]} duplicada={es_duplicada}")
            if es_duplicada:
                res_accion, img = ("Llamada idéntica repetida en la misma respuesta; no se repite. "
                                   "La acción ya está hecha."), None
            else:
                if fc.name in HERRAMIENTAS_CON_EFECTO:
                    ejecutadas_respuesta.add(clave_dup)
                res_accion, img = _ejecutar_herramienta_individual(fc.name, args)
            pasos_resumen.append(res_accion)
            if not es_duplicada:
                resultados_iteracion.append(res_accion)
            if _es_resultado_fallido(res_accion):
                if not es_duplicada:
                    fallos_turno[clave_dup] = res_accion
            else:
                herramientas_ok.add(fc.name)
            # Registrar el resultado de la herramienta en memoria a corto plazo
            agregar_resultado_herramienta(fc.name, res_accion, args=args)
            if fc.name not in HERRAMIENTAS_MEMORIA:
                _invalidar_referente()   # otra acción rompe el hilo: «eso» ya no es de la memoria
            _registrar_ruta_accion(fc.name, args, res_accion)
            # Fase 4 (Parte 3): Registrar uso de herramienta y notificar actividad para hábitos y consolidación.
            # Las de memoria no: no son un hábito y la consolidación no debe re-extraer de sus resultados.
            if fc.name not in HERRAMIENTAS_MEMORIA:
                try:
                    arg_principal = next(iter(args.values()), "") if args else ""
                    registrar_uso_herramienta(fc.name, str(arg_principal)[:40])
                    notificar_actividad(f"[Herramienta: {fc.name}] {res_accion[:200]}")
                except Exception as e_uso:   # el registro de hábitos nunca debe romper el turno
                    print(f"[ReAct: no se pudo registrar el uso de {fc.name}]: {e_uso}")
            if img:
                imagen_contexto = img
            if "REQUIERE_CONFIRMACION_GUARDADO" in res_accion or "REQUIERE_NOMBRE_GUARDADO" in res_accion:
                pregunta_cierre = (res_accion.replace("REQUIERE_CONFIRMACION_GUARDADO:", "")
                                   .replace("REQUIERE_NOMBRE_GUARDADO:", "").strip())
                agregar_turno_asistente(pregunta_cierre, herramientas=pasos_resumen)
                return pregunta_cierre

        if bloqueadas:
            texto_bloqueo = " ".join([r.strip() for r in resultados_iteracion if r.strip()] + [_preguntar_accion_bloqueada(bloqueadas[0])])
            agregar_turno_asistente(texto_bloqueo, herramientas=pasos_resumen)
            return texto_bloqueo

        # Orden de apagado/reposo: se corta el ciclo ReAct; main.py ejecuta el flujo (voz propia).
        if _orden_sistema_pendiente:
            return ""

        # Solo herramientas de memoria: su resultado ya es la respuesta (ahorra una petición al LLM).
        if (resultados_iteracion and not repeticion_fallida
                and all(fc.name in HERRAMIENTAS_MEMORIA for fc in respuesta_actual.function_calls)):
            texto_directo = " ".join(r.strip() for r in resultados_iteracion if r.strip())
            agregar_turno_asistente(texto_directo, herramientas=pasos_resumen)
            return texto_directo

        # El modelo insiste en una llamada que ya falló: se corta el ciclo y se responde con ese resultado.
        if repeticion_fallida:
            texto_fallo = (repeticion_fallida.replace("REQUIERE_NOMBRE_GUARDADO:", "")
                           .replace("REQUIERE_CONFIRMACION_GUARDADO:", "").strip())
            agregar_turno_asistente(texto_fallo, herramientas=pasos_resumen)
            return texto_fallo

        resumen_acciones = " ".join(pasos_resumen)
        
        if imagen_contexto:
            prompt_react = (
                f"Instrucción del usuario: {comando}\n"
                f"[Resultados de herramientas ejecutadas: {resumen_acciones}]\n"
                "Analiza la imagen adjunta y responde detalladamente a la solicitud del usuario."
            )
            contenido_siguiente = [prompt_react, imagen_contexto]
        else:
            prompt_react = (
                f"Instrucción del usuario: {comando}\n"
                f"[Resultados de herramientas ejecutadas: {resumen_acciones}]\n"
                "Si la tarea ya está concluida, responde brevemente confirmando la acción realizada. "
                "Si requieres otra acción física adicional, invócala mediante Function Calling."
            )
            contenido_siguiente = [prompt_react]
            
        config_siguiente = configuracion_herramientas if iteracion < (MAX_ITERACIONES_REACT - 1) else None
        respuesta_actual = generar_con_respaldo(contenido_siguiente, config_siguiente)
        
    texto_respuesta = getattr(respuesta_actual, 'text', '') or resumen_acciones
    motivo = _detectar_imitacion(comando, texto_respuesta, herramientas_ok, estado_guardado_pendiente() is not None)
    if motivo:
        # Tras las herramientas, el modelo afirma algo que ninguna respalda (p. ej. 'cerré' tras un cierre fallido).
        print(f"[Verificación de acción: texto final descartado ({motivo}): {texto_respuesta[:120]!r}]")
        texto_respuesta = next(reversed(fallos_turno.values()), MENSAJE_ACCION_NO_REALIZADA)
    if clave_estado and texto_respuesta:
        cache_estado_temporal[clave_estado] = (time.time(), texto_respuesta)
    agregar_turno_asistente(texto_respuesta, herramientas=pasos_resumen)
    return texto_respuesta


# ---------------------------------------------------------------------------------------------------------------
# Modo memoria (rama fix/memoria-calidad, punto 8). Cuando el usuario habla de SU MEMORIA («edita mi memoria», «qué
# recuerdas de mí», «cambia la regla 2»), ese turno solo ofrece las herramientas de memoria: con las ~40 herramientas
# a la vista, el modelo llegó a abrir el navegador. Lo decide un clasificador por código ANTES del LLM; el modo dura UN
# turno. Segunda barrera: _ejecutar_react no ejecuta nada que no sea de memoria en ese turno (algunos proveedores
# ignoran la lista de herramientas). Si el modelo pide algo bloqueado, se PREGUNTA al usuario.
# ---------------------------------------------------------------------------------------------------------------
_modo_memoria_turno = False
_accion_bloqueada = None   # {"nombre", "args", "creado"}: la acción que el modelo pidió en un turno de memoria
_RE_NO_ES_DE_MEMORIA = r"(?!\s+(?:ram|usb|flash|virtual|de video|grafica|externa|interna|del equipo|del pc|del sistema|del ordenador))"
_RE_VERBO_MEMORIA = (r"(?:edita|editar|cambia|cambiar|corrige|corregir|actualiza|actualizar|modifica|modificar|borra|borrar|elimina|"
                     r"eliminar|limpia|limpiar|vacia|vaciar|resetea|abre|abrir|muestra|mostrar|muestrame|ensename|ver|revisa|revisar|"
                     r"dime|lee|leeme|leer|lista|listame|consulta|consultar|accede)")
_NUM_REGLA = r"(?:\d+|uno|una|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez)"
_PATRONES_MEMORIA = [re.compile(p) for p in (
    rf"\b{_RE_VERBO_MEMORIA}\s+(?:\w+\s+){{0,2}}(?:mi|tu)\s+memoria\b{_RE_NO_ES_DE_MEMORIA}",
    r"\b(?:que|lo que)\s+(?:recuerdas|sabes|guardas|recuerda|sabe)\s+(?:de|sobre|acerca de)\s+mi\b",
    r"\b(?:mis|mi)\s+(?:reglas?|preferencias?|datos guardados|datos personales)\b",
    r"\bque\s+(?:reglas|preferencias|datos)\s+(?:tengo|tienes)\s+guardad",
    rf"\b(?:olvida|olvidar|borra|borrar|cambia|cambiar|corrige|corregir|edita|editar|actualiza|actualizar|elimina|eliminar|quita|quitar|amplia|ampliar)"
    rf"\s+(?:\w+\s+){{0,2}}(?:regla|preferencia|dato)\s+(?:numero\s+)?{_NUM_REGLA}\b",
    r"^(?:\w+\s+)?(?:olvida|olvidar|olvidalo|olvidala|olvidame)\b",
    r"\b(?:borra|borrar|elimina|eliminar|quita|quitar)\s+(?:todo\s+)?lo\s+(?:de|que)\s+(?:mi|mis|te\s+dije|te\s+conte)\b",
    r"\b(?:sumale|agregale|anadele|ponle|amplia|ampliar)\s+(?:a\s+)?(?:esa|esta|la)\s+(?:regla|preferencia)\b",
    r"\b(?:cambia|corrige|actualiza|edita|modifica)\s+(?:mi|el)\s+(?:nombre|trato)\b",
)]
_RE_CORRECCION_ELIPTICA = re.compile(r"^(?:no|mejor|corrijo|perdon)\b")
_RE_CORREGIR_ESO = re.compile(r"^(?:corrige|cambia|edita|actualiza|modifica)\s+(?:eso|ese|esa|lo)\b")
_RE_ABRIR_MEMORIA_AMBIGUA = re.compile(rf"\b(?:abre|abrir|abreme|muestra|mostrar|muestrame|ve a|ir a)\s+(?:\w+\s+){{0,1}}(?:la|el)\s+memoria\b{_RE_NO_ES_DE_MEMORIA}")
_DESCRIPCION_ACCION = {
    "navegar_a_url": "abrir una página web", "escribir_y_buscar_web": "buscar en internet", "hacer_clic_web": "hacer clic en una web",
    "abrir_aplicacion": "abrir una aplicación", "buscar_y_reproducir_youtube": "poner un video", "buscar_mercadolibre": "buscar en Mercado Libre",
    "crear_o_modificar_archivo": "escribir un archivo", "cerrar_ventana": "cerrar una ventana",
    "cerrar_ventana_especifica": "cerrar una ventana", "cerrar_grupo_ventanas": "cerrar ventanas", "escribir_texto": "escribir un texto",
    "presionar_tecla": "pulsar una tecla", "leer_archivo_local": "leer un archivo", "buscar_archivo_en_disco": "buscar un archivo",
}

def _es_intencion_memoria(comando: str) -> bool:
    """¿El usuario habla de administrar SU memoria (qué recuerdas, editar/borrar/corregir/ampliar lo guardado)? Es
    conservador: exige vocabulario propio de la memoria (no basta «borra» o «abre»); ante la duda, False (el turno
    conserva todas las herramientas)."""
    n = " ".join(_palabras_normalizadas(_limpiar_frase_usuario(comando)))
    if not n:
        return False
    if any(p.search(n) for p in _PATRONES_MEMORIA):
        return True
    if _referente_vigente() and (_RE_CORRECCION_ELIPTICA.match(n) or _RE_CORREGIR_ESO.match(n)):
        return True   # «no, son Moka y Cokoa» justo después de hablar de un dato de la memoria
    return False

def _es_apertura_ambigua_memoria(comando: str) -> bool:
    """«abre la memoria»: puede ser lo que Chronnos recuerda o un programa/pestaña del equipo. Solo es ambigua si no hay
    ninguna ventana abierta con «memoria» en el título (entonces es evidente a qué se refiere)."""
    n = " ".join(_palabras_normalizadas(_limpiar_frase_usuario(comando)))
    if not _RE_ABRIR_MEMORIA_AMBIGUA.search(n):
        return False
    return "memoria" not in _sin_tildes(_obtener_resumen_ventanas().lower())

def _herramienta_permitida_en_turno(nombre: str) -> bool:
    """En un turno de memoria solo se ejecutan herramientas de memoria (y la confirmación de guardado si hay una pendiente)."""
    if not _modo_memoria_turno:
        return True
    return nombre in HERRAMIENTAS_MEMORIA or (nombre == "resolver_confirmacion_cierre" and estado_guardado_pendiente() is not None)

def _preguntar_accion_bloqueada(fc) -> str:
    """El modelo pidió otra acción en un turno de memoria: no se ejecuta; se deja pendiente y se PREGUNTA (solo el «sí»
    real del usuario la ejecuta)."""
    global _accion_bloqueada
    _accion_bloqueada = {"nombre": fc.name, "args": dict(fc.args) if isinstance(fc.args, dict) else {}, "creado": _reloj_olvido()}
    print(f"[Modo memoria: se bloquea {fc.name}; se pregunta al usuario]")
    return (f"Hablabas de mi memoria, así que no ejecuté la acción de "
            f"{_DESCRIPCION_ACCION.get(fc.name, fc.name.replace('_', ' '))}. ¿Querías que la hiciera? Di sí o no.")

def _enrutar_accion_bloqueada(comando: str) -> str | None:
    """Respuesta del usuario a «¿querías que la hiciera?». Sí -> se ejecuta SOLO esa acción; no -> se descarta; otra
    frase (o pasados 60 s) -> se descarta y la frase sigue su camino normal."""
    global _accion_bloqueada
    pendiente, _accion_bloqueada = _accion_bloqueada, None
    if pendiente is None or _reloj_olvido() - pendiente["creado"] > TTL_OLVIDO_S:
        return None
    decision = _clasificar_si_no(comando)
    if decision == "si":
        resultado, _ = _ejecutar_herramienta_individual(pendiente["nombre"], pendiente["args"])
        agregar_resultado_herramienta(pendiente["nombre"], resultado, args=pendiente["args"])
        return resultado
    if decision == "no":
        return "De acuerdo, no hago nada."
    return None

def _herramientas_gemini() -> list:
    """Herramientas que se ofrecen a Gemini en este turno: todas, o solo las de memoria en un turno de memoria."""
    if _modo_memoria_turno:
        solo = [recordar_dato_usuario, listar_memoria, olvidar_hecho, corregir_dato]
        if estado_guardado_pendiente() is not None:
            solo.append(_herramienta_resolver_confirmacion_cierre)
        return solo
    return [
        abrir_aplicacion, escribir_texto, presionar_tecla, cerrar_ventana,
        listar_ventanas_activas, obtener_ventana_activa,
        cerrar_ventana_especifica, cerrar_grupo_ventanas,
        _herramienta_resolver_confirmacion_cierre, obtener_especificaciones_hardware,
        consultar_estado_pc, subir_volumen, bajar_volumen, silenciar_audio, pausar_multimedia,
        buscar_y_reproducir_youtube, buscar_mercadolibre,
        navegar_a_url, hacer_clic_web, escribir_y_buscar_web,
        cerrar_pestanas_secundarias, leer_pagina_actual,
        buscar_archivo_en_disco, explorar_carpeta, explorar_archivo_comprimido,
        leer_archivo_local, crear_o_modificar_archivo, comparar_archivos_locales,
        obtener_fecha_y_hora_actual, obtener_ubicacion_actual, consultar_clima, establecer_temporizador,
        agendar_evento, consultar_agenda, capturar_pantalla,
        apagar_chronnos, entrar_en_reposo, recordar_dato_usuario, listar_memoria, olvidar_hecho, corregir_dato
    ]

def procesar_respuesta(comando):
    global _frase_usuario_actual, _bloque_memoria_turno, _modo_memoria_turno
    _frase_usuario_actual = comando or ""
    _modo_memoria_turno = False   # el modo memoria dura UN turno (se decide más abajo, antes del LLM)
    _bloque_memoria_turno = ""   # los recuerdos del turno anterior no deben colarse en este (p. ej. ruta de visión)
    # Registrar el turno del usuario en la memoria viva de corto plazo
    agregar_turno_usuario(comando)
    global _turno_usuario_n
    _turno_usuario_n += 1
    comando_limpio = comando.lower()

    # Caché volátil (12s) para consultas repetitivas de estado inmediato (hora, fecha, clima)
    clave_estado = _clave_consulta_estado(comando_limpio)
    if clave_estado and clave_estado in cache_estado_temporal:
        ts_est, resp_est = cache_estado_temporal[clave_estado]
        if time.time() - ts_est < CACHE_TTL_SEGUNDOS:
            print(f"[Caché Volátil: Respuesta instantánea para '{clave_estado}']")
            agregar_turno_asistente(resp_est)
            return resp_est

    # Resolución local instantánea para consultas directas de hora o fecha (sin latencia de red/RAG)
    if clave_estado in ("resp_hora", "resp_fecha"):
        resp_local = _consultar_cache_o_ejecutar("fecha_hora", obtener_fecha_y_hora_actual)
        cache_estado_temporal[clave_estado] = (time.time(), resp_local)
        agregar_turno_asistente(resp_local)
        return resp_local

    # Confirmación de guardado pendiente: la siguiente frase va SIEMPRE al flujo de guardado, nunca al LLM
    # (antes dependía de que el último texto del asistente contuviera ciertas frases y un paso fallido la perdía).
    res_guardado = _enrutar_guardado_pendiente(comando)
    if res_guardado is not None:
        agregar_turno_asistente(res_guardado)
        return res_guardado

    # Olvido pendiente de confirmación: la respuesta del usuario se clasifica por código, nunca la decide el LLM.
    res_olvido = _enrutar_dialogo_memoria(comando)
    if res_olvido is not None:
        agregar_turno_asistente(res_olvido)
        return res_olvido

    # Hablar de la memoria no ejecuta otras acciones: el turno solo ofrece herramientas de memoria. «Abre la memoria»
    # sin ninguna ventana que lo aclare es ambigua: se pregunta en vez de abrir algo.
    _modo_memoria_turno = _es_intencion_memoria(comando)
    if not _modo_memoria_turno and _es_apertura_ambigua_memoria(comando):
        pregunta_memoria = "¿Te refieres a lo que recuerdo de ti o a abrir algo en el equipo?"
        agregar_turno_asistente(pregunta_memoria)
        return pregunta_memoria

    # «¿Dónde guardaste ese archivo?»: se responde desde el registro, sin LLM (un modelo pequeño llegó a decir
    # «no tengo registro» teniendo el dato en el historial).
    resp_donde = _responder_donde_guardaste(comando)
    if resp_donde is not None:
        agregar_turno_asistente(resp_donde)
        return resp_donde

    # 1. Comprobación de si el comando cita directamente un archivo de imagen en el disco
    imagen_directa = None
    coincidencia_img = re.search(r'([a-zA-Z]:[\\/][^:*?"<>|\r\n]+\.(?:png|jpg|jpeg|bmp|webp)|[\w\-.]+\.(?:png|jpg|jpeg|bmp|webp))', comando, re.IGNORECASE)
    if coincidencia_img:
        posible_ruta = coincidencia_img.group(1).strip()
        if os.path.exists(posible_ruta) and os.path.isfile(posible_ruta):
            imagen_directa = cargar_imagen_segura(posible_ruta)
            
    palabras_pantalla = [
        "pantalla", "screen", "mi monitor", "el monitor", "qué se ve", "que se ve", 
        "error sale", "qué error", "que error", "este código", "este codigo", 
        "este programa", "este artículo", "este articulo", "revisa la pantalla", 
        "mira la pantalla", "mira mi pantalla", "revisa este código", "revisa este codigo",
        "revisa este artículo", "revisa este articulo", "qué dice aquí", "que dice aqui",
        "captura la pantalla", "toma una captura"
    ]
    
    requiere_vision = imagen_directa is not None or _pide_camara(comando_limpio)
    requiere_pantalla = any(palabra in comando_limpio for palabra in palabras_pantalla)
    
    contenido_a_enviar = [comando]
    
    if imagen_directa:
        contenido_a_enviar = [comando, imagen_directa]
    elif requiere_pantalla:
        ruta_pantalla = capturar_pantalla(en_base64=False)
        if ruta_pantalla and os.path.exists(ruta_pantalla):
            img_scr = cargar_imagen_segura(ruta_pantalla)
            if img_scr:
                contenido_a_enviar = [comando, img_scr]
                requiere_vision = True
    elif requiere_vision:
        ruta_camara = capturar_imagen()
        if ruta_camara and os.path.exists(ruta_camara):
            img_cam = cargar_imagen_segura(ruta_camara)
            if img_cam:
                contenido_a_enviar = [comando, img_cam]
            
    if requiere_vision and len(contenido_a_enviar) > 1:
        configuracion_herramientas = None
    else:
        # Inyección de memoria cognitiva (RAG) con timeout estricto de 2s. Va por _armar_prompt_sistema_actualizado
        # (junto al perfil y las reglas), así le llega a TODOS los proveedores y no solo a Gemini.
        _bloque_memoria_turno = _obtener_memoria_con_timeout(comando, timeout_s=2.0) or ""
        prompt_sistema_completo = _armar_prompt_sistema_actualizado()
        configuracion_herramientas = types.GenerateContentConfig(
            system_instruction=prompt_sistema_completo,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tools=_herramientas_gemini()
        )
        
    respuesta = None
    complejo_stream = analizar_complejidad(comando) == "COMPLEJO"
    modelo_gemini_stream = (_elegir_modelo_gemini(complejo_stream, configuracion_herramientas is not None,
                                                  len(contenido_a_enviar) > 1,
                                                  ESPERA_MAX_COMPLEJO_S if complejo_stream else 0.0) if client_gemini else None)
    nombre_gemini_stream = f"Gemini ({modelo_gemini_stream})"

    if modelo_gemini_stream:
        stream_iter = None
        stream_cedido = False  # True cuando _generador_stream_vivo asume el cierre del stream
        t_stream = time.monotonic()
        try:
            stream_iter = iter(client_gemini.models.generate_content_stream(
                model=modelo_gemini_stream,
                contents=contenido_a_enviar,
                config=configuracion_herramientas or types.GenerateContentConfig()
            ))
            primer_texto = ""
            fcs_detectadas = []
            for chunk in stream_iter:
                if interrupcion_stream.is_set():
                    break
                if time.monotonic() - t_stream > PLAZO_PRIMER_TEXTO:
                    raise TimeoutError(f"timeout: sin primer texto tras {PLAZO_PRIMER_TEXTO}s")
                chunk_fcs = getattr(chunk, "function_calls", None)
                if chunk_fcs:
                    fcs_detectadas.extend(chunk_fcs)
                    for resto in stream_iter:
                        resto_fcs = getattr(resto, "function_calls", None)
                        if resto_fcs:
                            fcs_detectadas.extend(resto_fcs)
                        if time.monotonic() - t_stream > PLAZO_STREAM_TOTAL:
                            raise TimeoutError(f"timeout: stream superó {PLAZO_STREAM_TOTAL}s")
                    break
                frag = ""
                try:
                    frag = getattr(chunk, "text", None) or ""
                except (AttributeError, ValueError):
                    frag = ""
                if frag:
                    primer_texto += frag
                    break

            if fcs_detectadas:
                class _RespStreamFC:
                    def __init__(self, fcs):
                        self.function_calls = fcs
                        self.text = ""
                respuesta = _RespStreamFC(fcs_detectadas)
            elif primer_texto or interrupcion_stream.is_set():
                def _generador_stream_vivo():
                    acumulador = primer_texto
                    texto_total = []
                    try:
                        while True:
                            oracion, acumulador, hubo_corte = _extraer_oracion_lista(acumulador)
                            if not hubo_corte:
                                break
                            if oracion:
                                texto_total.append(oracion)
                                yield oracion
                        for chunk in stream_iter:
                            if interrupcion_stream.is_set():
                                break
                            if time.monotonic() - t_stream > PLAZO_STREAM_TOTAL:
                                print(f"[Cerebro Stream: plazo total de {PLAZO_STREAM_TOTAL}s agotado; se corta la respuesta.]")
                                _penalizar_proveedor(nombre_gemini_stream, TimeoutError("timeout: plazo total del stream"))
                                break
                            frag = ""
                            try:
                                frag = chunk.text or ""
                            except (AttributeError, ValueError):
                                frag = ""
                            if not frag:
                                continue
                            acumulador += frag
                            while True:
                                oracion, acumulador, hubo_corte = _extraer_oracion_lista(acumulador)
                                if not hubo_corte:
                                    break
                                if oracion:
                                    texto_total.append(oracion)
                                    yield oracion
                        if acumulador.strip() and not interrupcion_stream.is_set():
                            final = acumulador.strip()
                            texto_total.append(final)
                            yield final
                    except Exception as e_mid:
                        print(f"[Cerebro Stream: Fallo a mitad de stream ({e_mid}).]")
                        _penalizar_proveedor(nombre_gemini_stream, e_mid)
                        if not texto_total:
                            texto_total.append(MENSAJE_SIN_RESPUESTA)
                            yield MENSAJE_SIN_RESPUESTA
                    finally:
                        _cerrar_stream(stream_iter)
                stream_cedido = True
                # El verificador comprueba cada oración antes de entregarla y escribe el historial con lo entregado.
                return _verificar_stream(comando, _generador_stream_vivo(), configuracion_herramientas)
        except Exception as e:
            print(f"[Cerebro Stream: Fallo en stream inicial ({e}). Usando respaldo clásico.]")
            _penalizar_proveedor(nombre_gemini_stream, e)
        finally:
            if not stream_cedido:
                _cerrar_stream(stream_iter)

    if respuesta is None:
        respuesta = generar_con_respaldo(contenido_a_enviar, configuracion_herramientas)
    
    # 2. Arnés ReAct Multi-Paso Iterativo (Pilar 5): hasta 5 iteraciones de herramientas
    if getattr(respuesta, 'function_calls', None):
        return _ejecutar_react(comando, respuesta, configuracion_herramientas, clave_estado)
                
    # --- Ruta conversacional (sin Function Calling): emite oraciones para streaming TTS ---
    texto_conversacional = getattr(respuesta, 'text', '') or "No pude generar una respuesta."
    if "user safety: safe" in texto_conversacional.lower():
        texto_conversacional = "La respuesta fue filtrada por las políticas de seguridad del modelo."
    if _detectar_imitacion(comando, texto_conversacional, (), estado_guardado_pendiente() is not None):
        texto_conversacional = _corregir_imitacion(comando, texto_conversacional, configuracion_herramientas)

    def _generador_con_historial():
        texto_acumulado = []
        try:
            for oracion in _partir_en_oraciones(texto_conversacional):
                texto_acumulado.append(oracion)
                yield oracion
        finally:
            # En un `finally`: con barge-in el generador se cierra sin agotarse y antes el turno no se registraba.
            texto_completo = " ".join(texto_acumulado).strip()
            if texto_completo:
                _registrar_turno_conversacional(comando, texto_completo)

    return _generador_con_historial()

def procesar_respuesta_texto(comando: str) -> str:
    """
    Punto de entrada por TEXTO para pruebas automáticas (sin voz ni TTS). Ejecuta exactamente el mismo
    flujo que procesar_respuesta() y, si devuelve un generador de oraciones, lo consume y lo une.
    No forma parte del flujo de voz de main.py.
    """
    interrupcion_stream.clear()
    respuesta = procesar_respuesta(comando)
    if isinstance(respuesta, str):
        return respuesta
    return " ".join(respuesta)

def generar_con_respaldo(contenido_a_enviar, config_herramientas):
    global penalizaciones_api, _ultimo_proveedor_sano
    texto_prompt = contenido_a_enviar[0] if isinstance(contenido_a_enviar, list) else contenido_a_enviar
    nivel_complejidad = analizar_complejidad(texto_prompt)
    print(f"\n[Cerebro Coordinador: Nivel de complejidad evaluado -> {nivel_complejidad}]")
    
    modelo_sambanova = "Meta-Llama-3.3-70B-Instruct"
    modelo_github = "openai/gpt-4o" if nivel_complejidad == "COMPLEJO" else "openai/gpt-4o-mini"
    modelo_openrouter = "openrouter/free"
    modelo_cloudflare = "@cf/meta/llama-3.1-8b-instruct-fp8"
    modelo_cohere = "command-r-plus-08-2024" if nivel_complejidad == "COMPLEJO" else "command-r-08-2024"
    modelo_hf = "meta-llama/Llama-3.2-3B-Instruct"

    # Enrutamiento dinámico: prioriza Gemini / Cloudflare para tareas rápidas y directas
    if nivel_complejidad == "RAPIDO":
        apis_a_probar = [
            {"nombre": f"Cloudflare ({modelo_cloudflare})", "funcion": lambda cont, conf: llamar_api_cloudflare(cont, conf, modelo_cloudflare)},
            {"nombre": f"OpenRouter ({modelo_openrouter})", "funcion": lambda cont, conf: llamar_api_openrouter(cont, conf, modelo_openrouter)},
            {"nombre": f"SambaNova ({modelo_sambanova})", "funcion": lambda cont, conf: llamar_api_sambanova(cont, conf, modelo_sambanova)},
            {"nombre": f"GitHub Models ({modelo_github})", "funcion": lambda cont, conf: llamar_api_github(cont, conf, modelo_github)},
            {"nombre": f"Hugging Face ({modelo_hf})", "funcion": lambda cont, conf: llamar_api_huggingface(cont, conf, modelo_hf)},
            {"nombre": f"Cohere ({modelo_cohere})", "funcion": lambda cont, conf: llamar_api_cohere(cont, conf, modelo_cohere)}
        ]
    else:
        apis_a_probar = [
            {"nombre": f"GitHub Models ({modelo_github})", "funcion": lambda cont, conf: llamar_api_github(cont, conf, modelo_github)},
            {"nombre": f"SambaNova ({modelo_sambanova})", "funcion": lambda cont, conf: llamar_api_sambanova(cont, conf, modelo_sambanova)},
            {"nombre": f"OpenRouter ({modelo_openrouter})", "funcion": lambda cont, conf: llamar_api_openrouter(cont, conf, modelo_openrouter)},
            {"nombre": f"Cloudflare ({modelo_cloudflare})", "funcion": lambda cont, conf: llamar_api_cloudflare(cont, conf, modelo_cloudflare)},
            {"nombre": f"Hugging Face ({modelo_hf})", "funcion": lambda cont, conf: llamar_api_huggingface(cont, conf, modelo_hf)},
            {"nombre": f"Cohere ({modelo_cohere})", "funcion": lambda cont, conf: llamar_api_cohere(cont, conf, modelo_cohere)}
        ]
    
    # Cada modelo de Gemini es un proveedor separado (cuota independiente), delante del resto de la cascada.
    # RÁPIDO: 3.5-lite -> 3.1-lite -> 2.5-lite. COMPLEJO: rota entre 3.6/3.8/hydrogen por cuota restante y cae a 3.5-lite.
    es_complejo = nivel_complejidad == "COMPLEJO"
    con_imagen = isinstance(contenido_a_enviar, list) and len(contenido_a_enviar) > 1
    gemini_apis = [{"nombre": f"Gemini ({m})", "modelo_gemini": m,
                    "funcion": lambda cont, conf, m=m: llamar_api_gemini(cont, conf, m)}
                   for m in cuota.ruta(es_complejo, config_herramientas is not None, con_imagen)]
    apis_a_probar = gemini_apis + apis_a_probar

    # Excluye modelos que no soportan llamadas a funciones JSON
    if config_herramientas:
        apis_a_probar = [api for api in apis_a_probar if "Cloudflare" not in api['nombre'] and "Hugging Face" not in api['nombre']]
    
    # Visión multimodality: solo Gemini y GitHub soportan imágenes en este pipeline
    if isinstance(contenido_a_enviar, list) and len(contenido_a_enviar) > 1:
        apis_a_probar = [api for api in apis_a_probar if "Gemini" in api['nombre'] or "GitHub" in api['nombre']]

    # Prioridad a API sana reciente: mover al frente si está disponible y no penalizada
    apis_a_probar = _ordenar_por_sano(apis_a_probar, _ultimo_proveedor_sano)

    # Elegibles = no deshabilitados. Se prueban primero los no penalizados; si todos lo están,
    # se intenta solo el de penalización más próxima a vencer (en vez de fallar en 0 s).
    elegibles = [api for api in apis_a_probar if api['nombre'] not in proveedores_deshabilitados]
    if not elegibles:
        print("[Coordinador: Todos los proveedores elegibles están deshabilitados por error permanente.]")
        return RespuestaFalsa(MENSAJE_SIN_RESPUESTA)
    candidatos = [api for api in elegibles if _segundos_penalizacion(api['nombre']) == 0]
    for api in elegibles:
        if api not in candidatos:
            print(f"[Coordinador: Omitiendo {api['nombre']} (Penalizada. Restan {int(_segundos_penalizacion(api['nombre']))}s)]")
    if not candidatos:
        mejor = min(elegibles, key=lambda api: _segundos_penalizacion(api['nombre']))
        print(f"[Coordinador: Todos penalizados; se prueba {mejor['nombre']} (vence en {int(_segundos_penalizacion(mejor['nombre']))}s).]")
        candidatos = [mejor]

    t_cascada = time.monotonic()
    for api in candidatos:
        nombre_api = api['nombre']
        restante = PRESUPUESTO_CASCADA - (time.monotonic() - t_cascada)
        if restante <= 0:
            print(f"[Coordinador: Presupuesto de {PRESUPUESTO_CASCADA}s agotado antes de probar {nombre_api}; se aborta la cascada.]")
            return RespuestaFalsa(MENSAJE_SIN_RESPUESTA)

        if api.get("modelo_gemini"):
            # Cuota local ANTES de llamar (sin esperar al 429). RÁPIDO nunca espera; COMPLEJO espera ≤3 s si cabe.
            espera = min(ESPERA_MAX_COMPLEJO_S, restante) if es_complejo else 0.0
            if not cuota.reservar(api["modelo_gemini"], espera):
                continue
        print(f"[Coordinador: Intentando procesar con {nombre_api}...]")
        try:
            respuesta = _ejecutar_con_plazo(lambda f=api["funcion"]: f(contenido_a_enviar, config_herramientas), min(PLAZO_POR_PROVEEDOR, restante))
            _ultimo_proveedor_sano = nombre_api
            print(f"[Coordinador: ¡Éxito con {nombre_api}!]")
            return respuesta
        except Exception as e:
            if _ultimo_proveedor_sano == nombre_api:
                _ultimo_proveedor_sano = None
            _penalizar_proveedor(nombre_api, e)
            continue
                
    print(f"[Coordinador: Cascada agotada en {time.monotonic() - t_cascada:.1f}s sin respuesta de ningún proveedor.]")
    return RespuestaFalsa(MENSAJE_SIN_RESPUESTA)


# ---------------------------------------------------------------------------------------------------------------
# Llamada LIGERA para tareas internas (consolidación de memoria): siempre por la ruta RÁPIDA de Gemini y después por
# el resto de proveedores, con EXACTAMENTE un mensaje de sistema y uno de usuario.
# Por qué no generar_con_respaldo: (1) clasifica la complejidad por palabras del prompt y el de consolidación caía en
# COMPLEJO (3.6/3.8/hydrogen, 20 peticiones/día); (2) con una lista de un elemento, llamar_api_gemini envía el
# HISTORIAL de la conversación en lugar del prompt, con el prompt de sistema de Chronnos (el JSON salía vacío).
# ---------------------------------------------------------------------------------------------------------------
PLAZO_TEXTO_LIGERO = 12.0   # < 15 s del cierre de sesión: debe poder terminar dentro de ese plazo

def _texto_openai_compatible(cliente, modelo: str, sistema: str, prompt: str) -> str:
    r = cliente.chat.completions.create(model=modelo, stream=False,
                                        messages=[{"role": "system", "content": sistema}, {"role": "user", "content": prompt}])
    return r.choices[0].message.content or ""

def _proveedores_ligeros(sistema: str, prompt: str, como_json: bool) -> list[tuple[str, str | None, object]]:
    """(nombre, modelo_gemini|None, función sin argumentos) en orden: Gemini RÁPIDO y luego el orden RÁPIDO de la cascada."""
    lista: list[tuple[str, str | None, object]] = []
    if client_gemini:
        config = types.GenerateContentConfig(system_instruction=sistema,
                                             response_mime_type="application/json" if como_json else None)
        for m in cuota.ruta(False, False, False):   # ruta RÁPIDA: nunca la rotación COMPLEJA
            lista.append((f"Gemini ({m})", m, lambda m=m: getattr(client_gemini.models.generate_content(
                model=m, contents=prompt, config=config), "text", "") or ""))
    if client_cloudflare:
        lista.append(("Cloudflare (@cf/meta/llama-3.1-8b-instruct-fp8)", None,
                      lambda: _texto_openai_compatible(client_cloudflare, "@cf/meta/llama-3.1-8b-instruct-fp8", sistema, prompt)))
    if client_openrouter:
        lista.append(("OpenRouter (openrouter/free)", None,
                      lambda: _texto_openai_compatible(client_openrouter, "openrouter/free", sistema, prompt)))
    if client_sambanova:
        lista.append(("SambaNova (Meta-Llama-3.3-70B-Instruct)", None,
                      lambda: _texto_openai_compatible(client_sambanova, "Meta-Llama-3.3-70B-Instruct", sistema, prompt)))
    if client_github:
        lista.append(("GitHub Models (openai/gpt-4o-mini)", None,
                      lambda: _texto_openai_compatible(client_github, "openai/gpt-4o-mini", sistema, prompt)))
    if client_cohere:
        def _cohere():
            r = client_cohere.chat(model="command-r-08-2024", messages=[{"role": "system", "content": sistema},
                                                                         {"role": "user", "content": prompt}])
            return "".join(getattr(b, "text", "") or "" for b in (r.message.content or []))
        lista.append(("Cohere (command-r-08-2024)", None, _cohere))
    return lista

def generar_texto_ligero(prompt: str, sistema: str, plazo_s: float = PLAZO_TEXTO_LIGERO, como_json: bool = True) -> str:
    """Texto de la primera respuesta válida, o "" si ningún proveedor respondió a tiempo (nunca lanza). Respeta la
    cuota local de Gemini (reserva sin esperar), las penalizaciones y los proveedores deshabilitados."""
    t0 = time.monotonic()
    for nombre, modelo_gemini, funcion in _proveedores_ligeros(sistema, prompt, como_json):
        restante = plazo_s - (time.monotonic() - t0)
        if restante <= 0:
            print(f"[Llamada ligera: plazo de {plazo_s:.0f}s agotado antes de probar {nombre}]")
            break
        if nombre in proveedores_deshabilitados or _segundos_penalizacion(nombre) > 0:
            continue
        if modelo_gemini and not cuota.reservar(modelo_gemini, 0.0):
            continue
        try:
            texto = _ejecutar_con_plazo(funcion, min(PLAZO_POR_PROVEEDOR, restante))
        except Exception as e:   # error de red/cuota del proveedor: se penaliza y se prueba el siguiente
            _penalizar_proveedor(nombre, e)
            continue
        if texto and texto.strip():
            print(f"[Llamada ligera: respuesta de {nombre}]")
            return texto
    print("[Llamada ligera: ningún proveedor respondió]")
    return ""
