import copy
import os
import json
import sqlite3
import threading
import re as _re
import time
import unicodedata
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional
import numpy as np

from seguridad_memoria import (
    inicializar_seguridad,
    cargar_json_cifrado,
    guardar_json_cifrado,
    cifrar_texto,
    descifrar_texto,
    PREFIX as PREFIX_ENC
)

# Rutas y archivos
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CHRONNOS_DIR = os.path.join(BASE_DIR, ".chronnos")
PERFIL_PATH = os.path.join(CHRONNOS_DIR, "perfil_usuario.json")
DB_MEMORIA_PATH = os.path.join(CHRONNOS_DIR, "chronnos_memoria.db")

# Bloqueos para operaciones thread-safe
_perfil_lock = threading.RLock()
_db_lock = threading.Lock()
_modelo_lock = threading.Lock()

# ==== Índice FTS5 en RAM ==== 
# Conexión SQLite en memoria para búsquedas rápidas sin almacenar texto plano en disco.
_fts5_conn: Optional[sqlite3.Connection] = None
_fts5_lock = threading.Lock()
_fts5_poblado = False

def _crear_indice_fts5() -> None:
    """Crea la tabla virtual FTS5 en RAM si no existe."""
    global _fts5_conn
    with _fts5_lock:
        if _fts5_conn is None:
            _fts5_conn = sqlite3.connect(":memory:", check_same_thread=False)
            _fts5_conn.row_factory = sqlite3.Row
            _fts5_conn.execute(
                """
                CREATE VIRTUAL TABLE indice_fts USING fts5(
                    doc_id UNINDEXED,
                    fuente UNINDEXED,
                    contenido,
                    tokenize='unicode61 remove_diacritics 2'
                );
                """
            )
            _fts5_conn.commit()

_consolidacion_lock = threading.Lock()

# Variable global para lazy loading del modelo RAG
_modelo_embeddings = None
_almacen_listo = False          # tablas, migración e índice FTS ya preparados (se hace UNA vez por ejecución)
_gitignore_verificado = False
_almacen_lock = threading.Lock()
_modelo_calentado = threading.Event()   # el modelo está cargado Y ya hizo un encode de prueba

# Variables de control para Idle Worker y Sesión
# _turnos_pendientes: turnos aún sin consolidar. Se accede SIEMPRE bajo _turnos_lock (los escriben el hilo principal
# y el streaming; los consume el idle worker o el cierre de sesión).
_turnos_pendientes: List[str] = []
_turnos_lock = threading.Lock()
PENDIENTE_PATH = os.path.join(CHRONNOS_DIR, "consolidacion_pendiente.json")   # turnos sin consolidar (cifrado)
_pendientes_de_sesion_previa = False     # True: hay turnos heredados de un cierre sin consolidar (se consolidan al arrancar)
_reloj: Callable[[], float] = time.time  # inyectable en pruebas (reloj simulado)
_ultimo_timestamp_actividad = time.time()
UMBRAL_INACTIVIDAD_S = 300.0             # inactividad que dispara la consolidación
REINTENTO_CONSOLIDACION_S = 300.0        # espera tras una consolidación fallida (no gastar cuota reintentando cada 30 s)
_no_consolidar_antes_de = 0.0
_idle_worker_iniciado = False
_funcion_llm_registrada: Optional[Callable[[str], str]] = None
_sugerencias_dadas_sesion: set = set()

PERFIL_DEFAULT: Dict[str, Any] = {
    "identidad": {
        "nombre": "",
        "trato": "",
        "tono_preferido": "natural y conciso"
    },
    "preferencias": {
        "navegador": "Opera GX",
        "carpetas_frecuentes": [],
        "temas_interes": [],
        "personales": []          # [{id, texto, creado_en}] frases literales del usuario (recordar_dato_usuario)
    },
    "proyectos_activos": [],
    "rutinas_detectadas": {},
    "reglas_permanentes": [],     # [{id, texto, creada_en}] frases literales; SIEMPRE van en el prompt
    "olvidos": [],                # [{texto, creado_en}] textos completos olvidados (filtran el historial; commit de olvidos)
    "_origen": {}                 # {"identidad.nombre": "usuario"}: lo fijado por el usuario no lo pisa la consolidación
}

_SQL_CONFIANZA_ALTA = "COALESCE(confianza, 'alta') = 'alta'"   # filas antiguas (sin columna rellena) cuentan como alta

MAX_REGLAS = 10
MAX_PREFERENCIAS = 20
MAX_CARACTERES_FRASE = 200   # preferencias
MAX_CARACTERES_REGLA = 300   # reglas (decisión del usuario, plan §8): una regla ampliada se acerca enseguida al tope
MAX_CARACTERES_NOMBRE = 60
TOPE_BLOQUE_USUARIO = 3500   # caracteres máximos del bloque [USUARIO]+[REGLAS] del prompt (10 reglas de 300 caben sin sacar las preferencias)


def _perfil_por_defecto() -> Dict[str, Any]:
    """Copia PROFUNDA del perfil por defecto. Antes se usaba PERFIL_DEFAULT.copy() (superficial): actualizar_perfil
    escribía dentro de los dicts anidados compartidos y modificaba el valor por defecto global."""
    return copy.deepcopy(PERFIL_DEFAULT)


def _asegurar_entorno_perfil() -> None:
    """Asegura la existencia de la carpeta .chronnos y su inclusión en .gitignore (esto último, una sola vez por
    ejecución: se llama en cada consulta y antes releía el .gitignore cada vez)."""
    global _gitignore_verificado
    if not os.path.exists(CHRONNOS_DIR):
        os.makedirs(CHRONNOS_DIR, exist_ok=True)
    if _gitignore_verificado:
        return
    _gitignore_verificado = True

    gitignore_path = os.path.join(BASE_DIR, ".gitignore")
    try:
        entrada_presente = False
        if os.path.exists(gitignore_path):
            with open(gitignore_path, "r", encoding="utf-8") as f:
                lineas = f.read().splitlines()
                entrada_presente = any(l.strip() in [".chronnos", ".chronnos/"] for l in lineas)
        
        if not entrada_presente:
            with open(gitignore_path, "a", encoding="utf-8") as f:
                f.write("\n# Chronnos local data\n.chronnos/\n")
    except Exception as e:
        print(f"[RAG_MEMORIA] Advertencia al actualizar .gitignore: {e}")


def _obtener_conexion_db() -> sqlite3.Connection:
    """Retorna una conexión a chronnos_memoria.db con timeout seguro."""
    _asegurar_entorno_perfil()
    conn = sqlite3.connect(DB_MEMORIA_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _crear_tablas_si_no_existen() -> None:
    """Crea la tabla de hechos cognitivos con esquema de jerarquía tripartita."""
    with _db_lock:
        conn = _obtener_conexion_db()
        try:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS hechos_cognitivos (
                        id_hecho INTEGER PRIMARY KEY AUTOINCREMENT,
                        categoria TEXT CHECK(categoria IN ('episodica', 'semantica', 'procedimental')),
                        contenido TEXT NOT NULL,
                        embedding BLOB NOT NULL,
                        importancia REAL DEFAULT 3.0,
                        accesos INTEGER DEFAULT 1,
                        creado_en TEXT NOT NULL,
                        ultimo_acceso TEXT NOT NULL,
                        activo INTEGER DEFAULT 1
                    );
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_hechos_activo ON hechos_cognitivos(activo);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_hechos_cat ON hechos_cognitivos(categoria);")
                # Migración idempotente: confianza ('alta' | 'baja': la baja no se inyecta en el prompt) y evidencia
                # (cita literal del usuario, cifrada: sirve para validar y para que un olvido oculte el turno original).
                columnas = {fila[1] for fila in conn.execute("PRAGMA table_info(hechos_cognitivos);").fetchall()}
                if "confianza" not in columnas:
                    conn.execute("ALTER TABLE hechos_cognitivos ADD COLUMN confianza TEXT DEFAULT 'alta';")
                if "evidencia" not in columnas:
                    conn.execute("ALTER TABLE hechos_cognitivos ADD COLUMN evidencia TEXT;")
        finally:
            conn.close()


_perfil_cache: Optional[tuple] = None   # (ruta, perfil): evita releer y descifrar el archivo en cada consulta
_bloque_usuario_cache: Optional[tuple] = None   # (ruta, texto) de bloque_perfil_y_reglas; se invalida al guardar el perfil


def _completar_con_defecto(perfil: Dict[str, Any], defecto: Dict[str, Any]) -> Dict[str, Any]:
    """Añade al perfil (in situ) las claves del perfil por defecto que le falten, a cualquier profundidad. Los perfiles
    guardados antes de existir reglas/preferencias/olvidos reciben las claves nuevas sin perder nada."""
    for clave, valor in defecto.items():
        if clave not in perfil:
            perfil[clave] = copy.deepcopy(valor)
        elif isinstance(valor, dict) and isinstance(perfil[clave], dict):
            _completar_con_defecto(perfil[clave], valor)
    return perfil


def _leer_perfil_de_disco() -> Dict[str, Any]:
    """Perfil del disco con los valores por defecto completados. Si el archivo no se puede leer NO se sobrescribe a
    ciegas (eso borraba nombre y reglas): se aparta como perfil_usuario.corrupto_<fecha>.json y se parte del defecto."""
    if not os.path.exists(PERFIL_PATH):
        perfil = _perfil_por_defecto()
        guardar_json_cifrado(PERFIL_PATH, perfil)
        return perfil
    try:
        perfil = cargar_json_cifrado(PERFIL_PATH, defecto=_perfil_por_defecto())
        if not isinstance(perfil, dict):
            raise ValueError("el perfil no es un objeto JSON")
    except Exception as e:   # Fernet (InvalidToken), DPAPI, JSON, E/S: se conserva el original aparte
        destino = PERFIL_PATH.replace(".json", f".corrupto_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        print(f"[RAG_MEMORIA] No se pudo leer {os.path.basename(PERFIL_PATH)} ({type(e).__name__}: {e}).")
        try:
            os.replace(PERFIL_PATH, destino)
            print(f"[RAG_MEMORIA] El archivo original se conservó como {os.path.basename(destino)}; se parte del perfil por defecto.")
        except OSError as e2:
            print(f"[RAG_MEMORIA] Tampoco se pudo apartar el archivo ({e2}).")
        return _perfil_por_defecto()
    return _completar_con_defecto(perfil, PERFIL_DEFAULT)


def _perfil_actual() -> Dict[str, Any]:
    """Perfil en RAM (cargado una vez; _guardar_perfil lo mantiene al día). Llamar con _perfil_lock tomado y NO mutar
    el resultado salvo dentro de _modificar_perfil."""
    global _perfil_cache
    if _perfil_cache is not None and _perfil_cache[0] == PERFIL_PATH:
        return _perfil_cache[1]
    perfil = _leer_perfil_de_disco()
    _perfil_cache = (PERFIL_PATH, perfil)
    return perfil


def _guardar_perfil(perfil: Dict[str, Any]) -> bool:
    """Guarda cifrado y actualiza las cachés. Con _perfil_lock tomado."""
    global _perfil_cache, _bloque_usuario_cache
    guardar_json_cifrado(PERFIL_PATH, perfil)
    _perfil_cache = (PERFIL_PATH, perfil)
    _bloque_usuario_cache = None
    return True


def _modificar_perfil(funcion: Callable[[Dict[str, Any]], Any]) -> Any:
    """Aplica funcion(perfil) y guarda el resultado de forma atómica respecto a otros hilos. Si funcion lanza o el
    guardado falla, el perfil en RAM y en disco quedan como estaban."""
    _asegurar_entorno_perfil()
    inicializar_seguridad()
    with _perfil_lock:
        trabajo = copy.deepcopy(_perfil_actual())
        resultado = funcion(trabajo)
        _guardar_perfil(trabajo)
        return resultado


def cargar_perfil() -> Dict[str, Any]:
    """Carga el perfil estructurado del usuario de forma thread-safe y cifrada (copia: el llamador puede mutarla)."""
    _asegurar_entorno_perfil()
    inicializar_seguridad()
    with _perfil_lock:
        try:
            return copy.deepcopy(_perfil_actual())
        except Exception as e:   # error de E/S al crear/leer el perfil: se informa y se devuelve el defecto
            print(f"[RAG_MEMORIA] Error al leer {PERFIL_PATH}: {e}. Retornando perfil por defecto.")
            return _perfil_por_defecto()


def actualizar_perfil(clave: str, valor: Any) -> bool:
    """
    Actualiza una clave de primer nivel o anidada en el perfil de forma thread-safe y cifrada.
    Soporta notación por puntos: ej. 'identidad.nombre' o 'preferencias.navegador'.
    """
    def _aplicar(perfil: Dict[str, Any]) -> None:
        partes = clave.split(".")
        actual = perfil
        for parte in partes[:-1]:
            if parte not in actual or not isinstance(actual[parte], dict):
                actual[parte] = {}
            actual = actual[parte]
        actual[partes[-1]] = valor

    try:
        _modificar_perfil(_aplicar)
        return True
    except (OSError, RuntimeError, ValueError, TypeError) as e:
        print(f"[RAG_MEMORIA] Error al guardar perfil: {e}")
        return False


def migrar_hechos_planos_a_cifrado() -> int:
    """
    Cifra de forma idempotente cualquier fila existente en hechos_cognitivos
    cuyo contenido no empiece con el prefijo de cifrado (ENC_DPAPI_V1:).
    Retorna el conteo de filas migradas.
    """
    inicializar_seguridad()
    migrados = 0
    with _db_lock:
        conn = _obtener_conexion_db()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT id_hecho, contenido FROM hechos_cognitivos;")
            filas = cursor.fetchall()
            a_actualizar = []
            for f in filas:
                contenido_raw = f["contenido"]
                if not contenido_raw.startswith(PREFIX_ENC):
                    cifrado = cifrar_texto(contenido_raw)
                    a_actualizar.append((cifrado, f["id_hecho"]))
            
            if a_actualizar:
                with conn:
                    cursor.executemany(
                        "UPDATE hechos_cognitivos SET contenido = ? WHERE id_hecho = ?;",
                        a_actualizar
                    )
                migrados = len(a_actualizar)
        except Exception as e:
            print(f"[RAG_MEMORIA] Error al migrar hechos a cifrado: {e}")
        finally:
            conn.close()
    return migrados


def _inicializar_almacen() -> None:
    """Parte rápida y SIN modelo: seguridad, tablas, migración a cifrado e índice FTS5 en RAM poblado con hechos y
    turnos descifrados. Se ejecuta UNA vez por ejecución (antes cada _calcular_embedding, o sea cada consulta de
    cada turno, repetía CREATE TABLE y recorría todos los hechos para la migración antes de calcular nada)."""
    global _almacen_listo
    if _almacen_listo:
        return
    with _almacen_lock:
        if _almacen_listo:
            return
        _inicializar_almacen_sin_candado()
        aplicar_olvidos()   # el historial recién cargado no debe traer lo que el usuario pidió olvidar
        _almacen_listo = True


def _inicializar_almacen_sin_candado() -> None:
    global _fts5_poblado
    inicializar_seguridad()
    _crear_tablas_si_no_existen()
    migrar_hechos_planos_a_cifrado()
    # Crear índice FTS5 en RAM y poblar una sola vez al inicializar
    _crear_indice_fts5()
    if not _fts5_poblado:
        with _db_lock:
            conn = _obtener_conexion_db()
            try:
                cursor = conn.cursor()
                # Solo hechos de confianza alta: los de baja (posibles errores de reconocimiento) no se usan como verdad.
                cursor.execute(f"SELECT id_hecho, contenido FROM hechos_cognitivos WHERE activo=1 AND {_SQL_CONFIANZA_ALTA};")
                hechos = cursor.fetchall()

                turnos = []
                try:
                    cursor.execute("SELECT id_turno, rol, texto FROM turnos WHERE rol IN ('user', 'assistant');")
                    turnos = cursor.fetchall()
                except sqlite3.OperationalError:
                    turnos = []

                with _fts5_lock:
                    if not _fts5_poblado and _fts5_conn is not None:
                        for h in hechos:
                            doc_id = str(h["id_hecho"])
                            contenido_descifrado = descifrar_texto(h["contenido"])
                            _fts5_conn.execute(
                                "INSERT INTO indice_fts (doc_id, fuente, contenido) VALUES (?, ?, ?);",
                                (doc_id, "hecho", contenido_descifrado),
                            )
                        for t in turnos:
                            texto_raw = t["texto"]
                            if not texto_raw:
                                continue
                            texto_descifrado = descifrar_texto(texto_raw)
                            if len(texto_descifrado) < 15:
                                continue
                            _fts5_conn.execute(
                                "INSERT INTO indice_fts (doc_id, fuente, contenido) VALUES (?, ?, ?);",
                                (str(t["id_turno"]), "turno", texto_descifrado),
                            )
                        _fts5_conn.commit()
                        _fts5_poblado = True
            finally:
                conn.close()


def _cargar_modelo():
    """Carga diferida (lazy loading) del modelo de embeddings en CPU a costo $0 USD. Devuelve None si falla."""
    global _modelo_embeddings
    if _modelo_embeddings is None:
        with _modelo_lock:
            if _modelo_embeddings is None:
                try:
                    from sentence_transformers import SentenceTransformer
                    _modelo_embeddings = SentenceTransformer('all-MiniLM-L6-v2', device='cpu')
                except Exception as e:   # ImportError, OSError (sin modelo en caché ni red), etc.: se informa y se sigue sin RAG
                    print(f"[RAG_MEMORIA] Error al inicializar modelo de embeddings: {e}")
                    return None
    return _modelo_embeddings


def inicializar_rag():
    """
    Carga diferida (lazy loading) del modelo de embeddings en CPU a costo $0 USD,
    inicializa seguridad, asegura creación y migración de tablas a formato cifrado en SQLite.
    Además, crea un índice FTS5 en RAM y lo pobla con hechos y turnos descifrados.
    Retorna la instancia de SentenceTransformer. (Bloquea hasta cargar el modelo; para no bloquear el arranque
    usar inicializar_rag_en_segundo_plano.)
    """
    _inicializar_almacen()
    return _cargar_modelo()


def inicializar_rag_en_segundo_plano() -> threading.Thread:
    """Arranque sin bloqueo: el almacén (tablas + FTS, rápido) se prepara en el acto y el modelo de embeddings se
    carga y se CALIENTA (un encode de prueba: el primero es lento) en un hilo daemon. Mientras tanto las consultas
    usan el respaldo léxico (bloque_memoria_rapido) en vez de esperar al modelo."""
    _inicializar_almacen()

    def _precalentar():
        t0 = time.monotonic()
        modelo = _cargar_modelo()
        if modelo is None:
            return
        try:
            modelo.encode("calentamiento del modelo", convert_to_numpy=True, normalize_embeddings=True)
        except Exception as e:   # un fallo del encode de prueba no debe matar el hilo: se informa
            print(f"[RAG_MEMORIA] El encode de calentamiento falló: {e}")
            return
        _modelo_calentado.set()
        print(f"[RAG_MEMORIA] Modelo de embeddings listo en {time.monotonic() - t0:.1f} s (precalentado en segundo plano)")

    hilo = threading.Thread(target=_precalentar, daemon=True, name="Chronnos_PrecalentarRAG")
    hilo.start()
    return hilo


def modelo_listo() -> bool:
    """True si el modelo de embeddings ya está cargado y calentado (la búsqueda semántica responde rápido)."""
    return _modelo_calentado.is_set()


def _calcular_embedding(texto: str) -> np.ndarray:
    """Calcula el vector float32 normalizado para el texto."""
    _inicializar_almacen()   # barato tras la primera vez (antes recorría todos los hechos en cada llamada)
    modelo = _modelo_embeddings or _cargar_modelo()
    if modelo is None:
        raise RuntimeError("No se pudo cargar el modelo de embeddings.")
    vec = modelo.encode(texto, convert_to_numpy=True, normalize_embeddings=True)
    return vec.astype(np.float32)


def indexar_hecho(contenido: str, categoria: str = 'semantica', importancia: float = 3.0) -> int:
    """
    Calcula el vector float32, compara similitud con hechos activos existentes y,
    si detecta duplicado/actualización (similitud > 0.85), desactiva el anterior (activo = 0).
    Cifra el campo contenido con cifrar_texto() y lo inserta en hechos_cognitivos. Retorna su id.
    (Confianza alta y sin evidencia: firma original. La consolidación usa indexar_hecho_detallado.)
    """
    return indexar_hecho_detallado(contenido, categoria, importancia)[0]


def indexar_hecho_detallado(contenido: str, categoria: str = 'semantica', importancia: float = 3.0,
                            confianza: str = 'alta', evidencia: Optional[str] = None) -> tuple:
    """Como indexar_hecho, con confianza ('alta'|'baja') y evidencia (cita literal del usuario, se guarda cifrada).
    Si el hecho ya existía (similitud > 0.85) queda en confianza ALTA: que reaparezca lo confirma (un hecho de baja
    confianza que se repite en otra sesión deja de ser un error aislado del reconocimiento de voz).
    Solo los hechos de confianza alta entran al índice FTS (los de baja no se usan como verdad).
    Devuelve (id_nuevo, confianza_final)."""
    inicializar_seguridad()
    categoria_limpia = categoria.lower() if categoria.lower() in ('episodica', 'semantica', 'procedimental') else 'semantica'
    importancia_val = max(1.0, min(5.0, float(importancia)))
    confianza_val = "baja" if str(confianza).lower() == "baja" else "alta"
    ahora_iso = datetime.now().isoformat()

    vec_nuevo = _calcular_embedding(contenido)
    blob_nuevo = vec_nuevo.tobytes()
    contenido_cifrado = cifrar_texto(contenido)
    evidencia_cifrada = cifrar_texto(evidencia) if evidencia else None

    with _db_lock:
        conn = _obtener_conexion_db()
        ids_desactivados: List[int] = []
        id_nuevo: int = 0
        try:
            with conn:
                cursor = conn.cursor()
                cursor.execute("SELECT id_hecho, embedding FROM hechos_cognitivos WHERE activo = 1;")
                filas = cursor.fetchall()

                for fila in filas:
                    id_prev = fila["id_hecho"]
                    vec_prev = np.frombuffer(fila["embedding"], dtype=np.float32)
                    sim = float(np.dot(vec_nuevo, vec_prev))
                    if sim > 0.85:
                        cursor.execute("UPDATE hechos_cognitivos SET activo = 0 WHERE id_hecho = ?;", (id_prev,))
                        ids_desactivados.append(id_prev)
                if ids_desactivados:
                    confianza_val = "alta"   # reaparece: confirmado

                cursor.execute("""
                    INSERT INTO hechos_cognitivos (categoria, contenido, embedding, importancia, accesos, creado_en,
                                                   ultimo_acceso, activo, confianza, evidencia)
                    VALUES (?, ?, ?, ?, 1, ?, ?, 1, ?, ?);
                """, (categoria_limpia, contenido_cifrado, blob_nuevo, importancia_val, ahora_iso, ahora_iso,
                      confianza_val, evidencia_cifrada))
                id_nuevo = cursor.lastrowid
        finally:
            conn.close()

    with _fts5_lock:
        if _fts5_conn is not None:
            for id_prev in ids_desactivados:
                _fts5_conn.execute(
                    "DELETE FROM indice_fts WHERE fuente = 'hecho' AND doc_id = ?;",
                    (str(id_prev),)
                )
            if confianza_val == "alta":
                _fts5_conn.execute(
                    "INSERT INTO indice_fts (doc_id, fuente, contenido) VALUES (?, 'hecho', ?);",
                    (str(id_nuevo), contenido)
                )
            _fts5_conn.commit()

    return id_nuevo, confianza_val


def sincronizar_turnos_fts(turnos_nuevos: list) -> int:
    """
    Inserta de forma thread-safe nuevos turnos de conversación en indice_fts (en RAM)
    para roles 'user' y 'assistant' con longitud >= 15 caracteres.
    Retorna la cantidad de turnos indexados.
    """
    if not turnos_nuevos:
        return 0

    olvidos = _olvidos_normalizados()
    insertados = 0
    with _fts5_lock:
        if _fts5_conn is None:
            return 0
        for turno in turnos_nuevos:
            if not isinstance(turno, dict):
                continue
            rol = turno.get("rol")
            if rol is not None and rol not in ("user", "assistant"):
                continue
            texto = turno.get("texto") or turno.get("contenido") or ""
            if not isinstance(texto, str) or len(texto) < 15:
                continue
            doc_id = turno.get("id_turno") or turno.get("doc_id")
            if doc_id is None:
                continue
            if _texto_olvidado(texto, olvidos):
                continue
            _fts5_conn.execute(
                "INSERT INTO indice_fts (doc_id, fuente, contenido) VALUES (?, 'turno', ?);",
                (str(doc_id), texto)
            )
            insertados += 1
        if insertados > 0:
            _fts5_conn.commit()
    return insertados


def _sanitizar_consulta_fts(consulta: str) -> str:
    """
    Elimina operadores especiales de FTS5 y construye una consulta segura
    uniendo los términos útiles con OR entre comillas dobles.
    """
    if not consulta or not isinstance(consulta, str):
        return ""
    limpia = consulta
    for ch in ('"', '*', '(', ')', ':', '-', '^', '+', '/'):
        limpia = limpia.replace(ch, ' ')
    terminos = [t.strip() for t in limpia.split() if t.strip()]
    if not terminos:
        return ""
    return " OR ".join(f'"{t}"' for t in terminos)


def buscar_fts(consulta: str, limite: int = 8) -> List[Dict[str, Any]]:
    """
    Busca coincidencias léxicas exactas en indice_fts (en RAM) usando BM25.
    Retorna lista de dicts con doc_id, fuente, contenido y score_lex en (0.0, 1.0].
    """
    query_fts = _sanitizar_consulta_fts(consulta)
    if not query_fts:
        return []

    with _fts5_lock:
        if _fts5_conn is None:
            return []
        try:
            cursor = _fts5_conn.execute(
                """
                SELECT doc_id, fuente, contenido, bm25(indice_fts) AS rank
                FROM indice_fts
                WHERE indice_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?;
                """,
                (query_fts, limite)
            )
            filas = cursor.fetchall()
        except sqlite3.OperationalError:
            return []

    olvidos = _olvidos_normalizados() if filas else []
    resultados: List[Dict[str, Any]] = []
    for f in filas:
        if f["fuente"] == "turno" and _texto_olvidado(f["contenido"], olvidos):
            continue   # defensa adicional: aplicar_olvidos ya los quitó del índice
        rank = float(f["rank"])
        magnitud = abs(rank)
        score_lex = round(max(0.01, magnitud / (1.0 + magnitud)), 4)
        resultados.append({
            "doc_id": f["doc_id"],
            "fuente": f["fuente"],
            "contenido": f["contenido"],
            "score_lex": score_lex
        })
    return resultados


def recuperar_contexto_hibrido(consulta_usuario: str, top_k: int = 3) -> List[Dict[str, Any]]:
    """
    Motor híbrido semántico + léxico con fusión RRF y re-ranking contextual.
    Devuelve hasta top_k hechos/turnos combinados por relevancia.
    """
    ahora = datetime.now()

    # ── Canal Semántico ────────────────────────────────────────────────────────
    sem_resultados: List[Dict[str, Any]] = []
    try:
        vec_q = _calcular_embedding(consulta_usuario)
        with _db_lock:
            conn = _obtener_conexion_db()
            try:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT id_hecho, categoria, contenido, embedding, importancia, accesos, ultimo_acceso "
                    f"FROM hechos_cognitivos WHERE activo = 1 AND {_SQL_CONFIANZA_ALTA};"
                )
                filas = cursor.fetchall()
            finally:
                conn.close()

        if filas:
            ids, vecs, metas = [], [], []
            for f in filas:
                ids.append(f["id_hecho"])
                vecs.append(np.frombuffer(f["embedding"], dtype=np.float32))
                metas.append(dict(f))

            matriz = np.vstack(vecs)
            sims = np.dot(matriz, vec_q)

            candidatos_sem = []
            for i, sim in enumerate(sims):
                meta = metas[i]
                try:
                    dt_u = datetime.fromisoformat(meta["ultimo_acceso"])
                    dias = max(0.0, (ahora - dt_u).total_seconds() / 86400.0)
                except Exception:
                    dias = 0.0
                decay = float(np.exp(-0.05 * dias))
                f_imp = 0.8 + (meta["importancia"] / 5.0) * 0.4
                f_acc = 1.0 + min(0.3, float(np.log1p(meta["accesos"])) * 0.1)
                score = float(sim) * decay * f_imp * f_acc
                contenido_descifrado = descifrar_texto(meta["contenido"])
                candidatos_sem.append({
                    "key": f"hecho_{meta['id_hecho']}",
                    "doc_id": str(meta["id_hecho"]),
                    "fuente": "hecho",
                    "categoria": meta["categoria"],
                    "contenido": contenido_descifrado,
                    "score_sem": score,
                    "embedding": vecs[i],
                    "id_hecho": meta["id_hecho"],
                })
            candidatos_sem.sort(key=lambda x: x["score_sem"], reverse=True)
            sem_resultados = candidatos_sem
    except Exception as e:   # sin modelo, BD bloqueada...: el canal léxico (FTS5) sigue funcionando; se informa
        print(f"[RAG_MEMORIA] Canal semántico no disponible, se usa solo el léxico: {type(e).__name__}: {e}")

    # ── Canal Léxico ───────────────────────────────────────────────────────────
    lex_resultados = buscar_fts(consulta_usuario, limite=8)
    candidatos_lex: List[Dict[str, Any]] = []
    for item in lex_resultados:
        candidatos_lex.append({
            "key": f"{item['fuente']}_{item['doc_id']}",
            "doc_id": item["doc_id"],
            "fuente": item["fuente"],
            "categoria": item["fuente"],
            "contenido": item["contenido"],
            "score_lex": item["score_lex"],
            "embedding": None,
        })

    # ── Índices de rango (1-based) ─────────────────────────────────────────────
    rank_sem: Dict[str, int] = {r["key"]: i + 1 for i, r in enumerate(sem_resultados)}
    rank_lex: Dict[str, int] = {r["key"]: i + 1 for i, r in enumerate(candidatos_lex)}

    # ── Mapa unificado de candidatos ───────────────────────────────────────────
    todos: Dict[str, Dict[str, Any]] = {}
    for r in sem_resultados:
        todos[r["key"]] = r
    for r in candidatos_lex:
        if r["key"] not in todos:
            todos[r["key"]] = r

    # ── Tokens especiales de la consulta para bono de re-ranking ──────────────
    tokens_especiales = set(
        t for t in _re.findall(r'[A-Za-z0-9_\-]{4,}', consulta_usuario)
        if any(c.isdigit() or c == '_' for c in t) or len(t) >= 6
    )

    # ── RRF + bono ────────────────────────────────────────────────────────────
    scored: List[tuple] = []
    for key, cand in todos.items():
        r_s = rank_sem.get(key, None)
        r_l = rank_lex.get(key, None)
        rrf = 0.0
        if r_s is not None:
            rrf += 0.55 / (60 + r_s)
        if r_l is not None:
            rrf += 0.45 / (60 + r_l)
        # Bono de re-ranking por coincidencia exacta de token especial
        if tokens_especiales:
            contenido_lower = cand["contenido"].lower()
            if any(tok.lower() in contenido_lower for tok in tokens_especiales):
                rrf *= 1.15
        scored.append((rrf, cand))

    scored.sort(key=lambda x: x[0], reverse=True)

    # ── Filtro de duplicados (similitud > 0.85 o contenido idéntico) ───────────
    seleccionados: List[Dict[str, Any]] = []
    embeddings_seleccionados: List[np.ndarray] = []
    contenidos_seleccionados: List[str] = []

    for rrf_score, cand in scored:
        texto = cand["contenido"]
        if texto in contenidos_seleccionados:
            continue
        # Deduplicación semántica solo para hechos con embedding
        if cand.get("embedding") is not None and embeddings_seleccionados:
            vec_c = cand["embedding"]
            for vec_prev in embeddings_seleccionados:
                if float(np.dot(vec_c, vec_prev)) > 0.85:
                    break
            else:
                seleccionados.append({**cand, "score_hibrido": round(rrf_score, 6)})
                embeddings_seleccionados.append(vec_c)
                contenidos_seleccionados.append(texto)
        else:
            seleccionados.append({**cand, "score_hibrido": round(rrf_score, 6)})
            if cand.get("embedding") is not None:
                embeddings_seleccionados.append(cand["embedding"])
            contenidos_seleccionados.append(texto)
        if len(seleccionados) >= top_k:
            break

    # ── Actualizar accesos en BD para los hechos seleccionados ────────────────
    ids_hecho_sel = [c["id_hecho"] for c in seleccionados if c.get("id_hecho")]
    if ids_hecho_sel:
        ahora_iso = ahora.isoformat()
        with _db_lock:
            conn = _obtener_conexion_db()
            try:
                with conn:
                    for id_h in ids_hecho_sel:
                        conn.execute(
                            "UPDATE hechos_cognitivos SET accesos = accesos + 1, ultimo_acceso = ? WHERE id_hecho = ?;",
                            (ahora_iso, id_h)
                        )
            finally:
                conn.close()

    # Limpiar campos internos antes de retornar
    return [
        {k: v for k, v in c.items() if k not in ("embedding", "key", "id_hecho")}
        for c in seleccionados
    ]


def recuperar_contexto_relevante(consulta_usuario: str, top_k: int = 3, umbral: float = 0.35) -> List[Dict[str, Any]]:
    """
    Delega en el motor híbrido (semántico + léxico FTS5 con fusión RRF).
    Mantiene la firma original para compatibilidad con cerebro.py.
    """
    return recuperar_contexto_hibrido(consulta_usuario, top_k=top_k)


def _formatear_bloque_usuario(perfil: Dict[str, Any]) -> str:
    """Bloque [USUARIO] + [REGLAS PERMANENTES]: SIEMPRE va en el prompt de todos los proveedores y no depende del RAG ni
    de embeddings. Las reglas nunca se recortan (máx. 10 de 300 caracteres); las preferencias entran de la más
    reciente a la más antigua mientras quepan en TOPE_BLOQUE_USUARIO."""
    identidad = perfil.get("identidad", {}) or {}
    preferencias = perfil.get("preferencias", {}) or {}
    nombre = str(identidad.get("nombre") or "").strip()
    lineas = ["[USUARIO] Tú eres Chronnos; el usuario es otra persona."]
    if nombre:
        lineas.append(f"- Nombre: {nombre}")
    else:
        lineas.append("- Nombre: aún no lo sabes; no lo inventes. Si te lo dice, guárdalo con recordar_dato_usuario.")
    if identidad.get("trato"):
        lineas.append(f"- Trato: {identidad['trato']}")
    lineas.append("- Habla con él en segunda persona (tú) o por su nombre; nunca lo llames «el usuario».")
    if preferencias.get("navegador"):
        lineas.append(f"- Navegador preferido: {preferencias['navegador']}")
    proyectos = perfil.get("proyectos_activos") or []
    if proyectos:
        lineas.append(f"- Proyectos activos: {', '.join(str(p) for p in proyectos)}")

    reglas = [str(r.get("texto", "")).strip() for r in (perfil.get("reglas_permanentes") or []) if isinstance(r, dict)]
    reglas = [r for r in reglas if r]
    bloque_reglas = ""
    if reglas:
        bloque_reglas = ("[REGLAS PERMANENTES DEL USUARIO] (cúmplelas siempre, salvo que contradigan las reglas 1-10)\n"
                         + "\n".join(f"- {r}" for r in reglas))

    base = "\n".join(lineas)
    margen = TOPE_BLOQUE_USUARIO - len(base) - len(bloque_reglas) - 20   # 20: separadores y el prefijo de preferencias
    prefs = [str(p.get("texto", "")).strip() for p in (preferencias.get("personales") or []) if isinstance(p, dict)]
    elegidas: List[str] = []
    for p in reversed([p for p in prefs if p]):
        if len(p) + 2 > margen:
            break
        elegidas.insert(0, p)
        margen -= len(p) + 2
    if elegidas:
        base += "\n- Preferencias: " + "; ".join(elegidas)
    return base + ("\n\n" + bloque_reglas if bloque_reglas else "")


def bloque_perfil_y_reglas() -> str:
    """Texto del perfil y las reglas permanentes para el prompt (cacheado en RAM; se invalida al guardar el perfil)."""
    global _bloque_usuario_cache
    _asegurar_entorno_perfil()
    inicializar_seguridad()
    with _perfil_lock:
        if _bloque_usuario_cache is not None and _bloque_usuario_cache[0] == PERFIL_PATH:
            return _bloque_usuario_cache[1]
        texto = _formatear_bloque_usuario(_perfil_actual())
        _bloque_usuario_cache = (PERFIL_PATH, texto)
        return texto


# ----------------------------------------------------------------------------------------------------------------
# Datos que el usuario pide recordar (herramienta recordar_dato_usuario): se guardan AL INSTANTE, sin esperar a la
# consolidación. Identidad/preferencias/reglas -> perfil cifrado; hechos -> hechos_cognitivos.
# ----------------------------------------------------------------------------------------------------------------
def _normalizar_texto(texto: str) -> str:
    """Minúsculas, sin tildes ni signos, espacios colapsados: para comparar frases."""
    sin_tildes = "".join(c for c in unicodedata.normalize("NFD", (texto or "").lower()) if unicodedata.category(c) != "Mn")
    return " ".join(_re.findall(r"[a-z0-9ñ]+", sin_tildes))


# Raíces de palabras de narrador que se añaden al parafrasear en tercera persona («El usuario tiene...»).
_RAICES_NARRADOR = frozenset({"usua", "tien", "dic", "dij", "indi", "menc", "come", "sab"})


def _raiz(palabra: str) -> str:
    """Raíz tosca para comparar conjugaciones/plurales: 4 letras (palabras de 5+) o 3 (palabras de 4)."""
    return palabra[:4] if len(palabra) >= 5 else palabra[:3]


def cobertura_en_texto(contenido: str, texto: str) -> float:
    """Fracción de las raíces del contenido (palabras de 4+ letras, sin palabras de narrador) presentes en el texto.
    Sin palabras largas (nombres como 'Ana'), exige que TODAS las palabras del contenido estén en el texto.
    Se usa para validar contra la frase REAL del usuario lo que el modelo dice que el usuario dijo."""
    palabras = _normalizar_texto(contenido).split()
    raices = [_raiz(p) for p in palabras if len(p) >= 4 and _raiz(p) not in _RAICES_NARRADOR]
    en_texto = _normalizar_texto(texto).split()
    if not raices:
        return 1.0 if palabras and all(p in en_texto for p in palabras) else 0.0
    raices_texto = {_raiz(p) for p in en_texto if len(p) >= 4}
    return sum(r in raices_texto for r in raices) / len(raices)


# ----------------------------------------------------------------------------------------------------------------
# Rama fix/memoria-calidad. Dos utilidades puras (sin E/S, sin LLM):
#   verificar_contenido_nuevo : valida lo que el modelo dice que el usuario dijo, mirando también el contexto previo
#   a_segunda_persona / a_tercera_con_nombre : cómo se MUESTRA un hecho antiguo «El usuario ...» (nunca se reescribe en la base)
# ----------------------------------------------------------------------------------------------------------------
_NUMEROS_PALABRA_DURA = {"dos": "2", "tres": "3", "cuatro": "4", "cinco": "5", "seis": "6", "siete": "7", "ocho": "8",
                         "nueve": "9", "diez": "10", "once": "11", "doce": "12", "trece": "13", "catorce": "14",
                         "quince": "15", "veinte": "20", "treinta": "30", "cuarenta": "40", "cincuenta": "50",
                         "cien": "100", "mil": "1000"}
# Raíces de verbos puente («tienes», «llamados», «gusta»...) que no aportan información propia al dato.
_RAICES_RELLENO = _RAICES_NARRADOR | frozenset({"llam", "gust", "ere", "est", "hab", "son", "fue"})
_UMBRAL_RESPALDO_CONTENIDO = 0.6
_FIN_ORACION = _re.compile(r"[.!?\n]\s*$")


def _coincide_raiz(a: str, b: str) -> bool:
    """Dos palabras comparten raíz: mismas 4 primeras letras o, si una es corta (<= 4), las 3 primeras («vivo»/«vives»)."""
    return a[:4] == b[:4] or (min(len(a), len(b)) <= 4 and a[:3] == b[:3])


def _detalles_duros(contenido: str) -> List[str]:
    """Cifras, números en letra y nombres propios (palabra con mayúscula inicial que no abre oración) del contenido,
    normalizados y con los números en letra pasados a cifra."""
    duros: List[str] = []
    for m in _re.finditer(r"[0-9]+|[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", contenido or ""):
        palabra = m.group(0)
        if palabra.isdigit():
            duros.append(palabra)
            continue
        norm = _normalizar_texto(palabra)
        if norm in _NUMEROS_PALABRA_DURA:
            duros.append(_NUMEROS_PALABRA_DURA[norm])
        elif palabra[0].isupper() and not palabra.isupper():
            antes = (contenido or "")[:m.start()].rstrip()
            if antes and not _FIN_ORACION.search(antes):
                duros.append(norm)
    return duros


def _duros_de_fuentes(fuentes: List[str]) -> set:
    conjunto = set()
    for palabra in _normalizar_texto(" ".join(fuentes)).split():
        conjunto.add(_NUMEROS_PALABRA_DURA.get(palabra, palabra))
    return conjunto


def verificar_contenido_nuevo(contenido: str, fuentes: List[str]) -> Dict[str, Any]:
    """Valida el texto que el MODELO propone guardar contra lo que el usuario dijo de verdad (`fuentes`: su frase, sus
    dos turnos anteriores y, si corrige algo, el texto que se corrige). Reglas, en orden:
      1. Detalles duros al 100 %: toda cifra, número en letra y nombre propio del contenido debe estar en las fuentes.
      2. Palabras de contenido (raíz, sin verbos puente) con >= 60 % de respaldo.
      3. Palabras sin respaldo: 0 si el contenido tiene <= 3 palabras de contenido; 1 si tiene entre 4 y 8 (más estricto
         que «a lo sumo 1» del plan: con 3 palabras un solo invento («de raza») ya es un tercio del dato).
      4. Longitud: <= 1,5 veces la de las fuentes que lo respaldan (o su longitud + 20 en frases cortas).
    Devuelve {'ok', 'motivo', 'sin_respaldo'}. El motivo es para el log y las pruebas, no para el usuario."""
    contenido = " ".join((contenido or "").split())
    fuentes = [f for f in (fuentes or []) if f]
    if not contenido:
        return {"ok": False, "motivo": "contenido vacío", "sin_respaldo": []}
    if not fuentes:
        return {"ok": False, "motivo": "sin fuentes del usuario", "sin_respaldo": []}

    duros_fuente = _duros_de_fuentes(fuentes)
    sin_duros = [d for d in _detalles_duros(contenido) if d not in duros_fuente]
    if sin_duros:
        return {"ok": False, "motivo": f"detalle que el usuario no dijo: {', '.join(sin_duros)}", "sin_respaldo": sin_duros}

    palabras_fuente = [p for f in fuentes for p in _normalizar_texto(f).split() if len(p) >= 3]
    palabras = [p for p in _normalizar_texto(contenido).split() if len(p) >= 4 and _raiz(p) not in _RAICES_RELLENO]
    if not palabras:
        todas = _normalizar_texto(contenido).split()
        ok = bool(todas) and all(p in set(_normalizar_texto(" ".join(fuentes)).split()) for p in todas)
        return {"ok": ok, "motivo": "" if ok else "palabras sin respaldo", "sin_respaldo": [] if ok else todas}
    sin_respaldo = [p for p in palabras if not any(_coincide_raiz(p, s) for s in palabras_fuente)]
    cobertura = 1 - len(sin_respaldo) / len(palabras)
    permitidas = 0 if len(palabras) <= 3 else (1 if len(palabras) <= 8 else len(palabras))
    if cobertura < _UMBRAL_RESPALDO_CONTENIDO or (len(palabras) <= 8 and len(sin_respaldo) > permitidas):
        return {"ok": False, "motivo": f"sin respaldo ({len(sin_respaldo)}/{len(palabras)}): {', '.join(sin_respaldo)}",
                "sin_respaldo": sin_respaldo}

    respaldan = [f for f in fuentes if any(_coincide_raiz(p, s) for p in palabras for s in _normalizar_texto(f).split() if len(s) >= 3)]
    largo_fuentes = sum(len(f) for f in respaldan)
    if len(contenido) > max(1.5 * largo_fuentes, largo_fuentes + 20):
        return {"ok": False, "motivo": f"más largo que lo que lo respalda ({len(contenido)} > {largo_fuentes})",
                "sin_respaldo": sin_respaldo}
    return {"ok": True, "motivo": "", "sin_respaldo": sin_respaldo}


# Verbos de 3.ª persona -> 2.ª persona (con «se»/«le» en los reflexivos y de gusto). Cerrada a propósito: lo que no
# esté aquí NO se conjuga (así nunca sale una frase mal conjugada).
_VERBOS_2P = {
    "tiene": "tienes", "tenía": "tenías", "es": "eres", "era": "eras", "está": "estás", "estaba": "estabas",
    "vive": "vives", "vivía": "vivías", "trabaja": "trabajas", "trabajaba": "trabajabas", "estudia": "estudias",
    "estudiaba": "estudiabas", "prefiere": "prefieres", "quiere": "quieres", "usa": "usas", "juega": "juegas",
    "necesita": "necesitas", "practica": "practicas", "toca": "tocas", "ve": "ves", "come": "comes", "bebe": "bebes",
    "hace": "haces", "sabe": "sabes", "puede": "puedes", "suele": "sueles", "odia": "odias", "ama": "amas",
    "adora": "adoras", "desea": "deseas", "planea": "planeas", "nació": "naciste", "sueña": "sueñas",
    "se llama": "te llamas", "se dedica": "te dedicas", "se mudó": "te mudaste", "se encuentra": "te encuentras",
    "se interesa": "te interesas", "se siente": "te sientes", "se levanta": "te levantas", "se acuesta": "te acuestas",
    "le gusta": "te gusta", "le gustan": "te gustan", "le encanta": "te encanta", "le encantan": "te encantan",
    "le interesa": "te interesa", "le molesta": "te molesta", "le apasiona": "te apasiona", "le preocupa": "te preocupa",
}
_VERBOS_2P_SIN_TILDE = {_normalizar_texto(k): v for k, v in _VERBOS_2P.items()}
_CONJ_SUBORDINADA = _re.compile(r"\b(mientras|cuando|porque|aunque|donde|pues|apenas)\b", _re.IGNORECASE)
_RE_SUJETO_USUARIO = _re.compile(
    r"^\s*(?:(?P<al>al)|(?:el|la))\s+usuari[oa]\s+(?P<neg>no\s+)?(?P<adv>(?:también|tambien|siempre|nunca|ya|actualmente|todavía)\s+)?"
    r"(?P<verbo>(?:se\s+|le\s+)?\w+)(?P<resto>.*)$", _re.IGNORECASE | _re.DOTALL)


def _mayuscula_inicial(texto: str) -> str:
    return texto[:1].upper() + texto[1:] if texto else texto


def a_segunda_persona(texto: str, nombre: str = "") -> str:
    """Muestra un hecho antiguo «El usuario tiene...» como «Tienes...». SOLO para mostrar: nunca se guarda así.
    Verbo no cubierto por la tabla (o frase con subordinadas que no se pueden conjugar con seguridad): no se conjuga;
    con `nombre` queda «<nombre> <resto>» y sin nombre «Sobre ti: <resto>»."""
    original = (texto or "").strip()
    if not original or not _re.search(r"\busuari[oa]\b", original, _re.IGNORECASE):
        return original
    m = _RE_SUJETO_USUARIO.match(original)
    if m:
        resto = m.group("resto")
        verbo = _re.sub(r"\s+", " ", m.group("verbo").lower())
        conj = _VERBOS_2P.get(verbo) or _VERBOS_2P_SIN_TILDE.get(_normalizar_texto(verbo))
        # «Al usuario le gusta» solo es válido con «le + verbo»; «el usuario le gusta» no es una frase real.
        valido = conj is not None and (bool(m.group("al")) == verbo.startswith("le "))
        if valido and not _CONJ_SUBORDINADA.search(resto):
            frase = f"{(m.group('neg') or '')}{(m.group('adv') or '')}{conj}{resto}"
            return _mayuscula_inicial(_re.sub(r"\s+", " ", frase).strip())
        cuerpo = f"{(m.group('neg') or '')}{(m.group('adv') or '')}{m.group('verbo')}{resto}"
        cuerpo = _re.sub(r"\s+", " ", cuerpo).strip()
        return f"{nombre} {cuerpo}".strip() if nombre else f"Sobre ti: {cuerpo}"
    # El usuario aparece dentro de la frase («El perro del usuario...»): se sustituye sin conjugar nada.
    salida = _re.sub(r"\bdel usuari[oa]\b", "tuyo", original, flags=_re.IGNORECASE)
    salida = _re.sub(r"\bal usuari[oa]\b", "a ti", salida, flags=_re.IGNORECASE)
    salida = _re.sub(r"\b(?:el|la) usuari[oa]\b", "tú", salida, flags=_re.IGNORECASE)
    return _mayuscula_inicial(_re.sub(r"\busuari[oa]\b", "tú", salida, flags=_re.IGNORECASE))


def a_tercera_con_nombre(texto: str, nombre: str) -> str:
    """Para el prompt: «El usuario tiene...» -> «<Nombre> tiene...» (3.ª persona, no hace falta conjugar). Sin nombre
    usa la 2.ª persona de a_segunda_persona."""
    nombre = (nombre or "").strip()
    original = (texto or "").strip()
    if not nombre:
        return a_segunda_persona(original)
    if not _re.search(r"\busuari[oa]\b", original, _re.IGNORECASE):
        return original
    salida = _re.sub(r"^\s*al usuari[oa]\b", f"A {nombre}", original, flags=_re.IGNORECASE)
    salida = _re.sub(r"\bal usuari[oa]\b", f"a {nombre}", salida, flags=_re.IGNORECASE)
    salida = _re.sub(r"\bdel usuari[oa]\b", f"de {nombre}", salida, flags=_re.IGNORECASE)
    salida = _re.sub(r"\b(?:el|la) usuari[oa]\b", nombre, salida, flags=_re.IGNORECASE)
    return _mayuscula_inicial(_re.sub(r"\busuari[oa]\b", nombre, salida, flags=_re.IGNORECASE))


def _agregar_frase(lista: List[Dict[str, Any]], texto: str, campo_fecha: str) -> Dict[str, Any]:
    nuevo_id = max([int(x.get("id", 0)) for x in lista if isinstance(x, dict)] or [0]) + 1
    item = {"id": nuevo_id, "texto": texto, campo_fecha: datetime.now().isoformat()}
    lista.append(item)
    return item


def recordar_dato(tipo: str, texto: str) -> Dict[str, Any]:
    """Guarda un dato del usuario. `tipo`: nombre | trato | preferencia | regla | dato. El TEXTO ya viene decidido por
    quien llama (cerebro): la frase literal del usuario para regla/preferencia; contenido validado para nombre/trato/
    dato. Aquí solo se valida tamaño y duplicados y se guarda. Devuelve {'ok': bool, 'mensaje': str}."""
    tipo = (tipo or "").strip().lower()
    texto = " ".join((texto or "").split())
    if not texto:
        return {"ok": False, "mensaje": "No lo guardé: no recibí qué debía recordar."}
    if tipo in ("nombre", "trato"):
        if len(texto) > MAX_CARACTERES_NOMBRE:
            return {"ok": False, "mensaje": f"No lo guardé: el {tipo} es demasiado largo."}

        def _poner(perfil: Dict[str, Any]) -> None:
            perfil["identidad"][tipo] = texto
            perfil["_origen"][f"identidad.{tipo}"] = "usuario"
        _modificar_perfil(_poner)
        return {"ok": True, "mensaje": (f"Listo, a partir de ahora sé que te llamas {texto}." if tipo == "nombre"
                                        else f"Listo, te trataré de {texto}.")}
    if tipo in ("regla", "preferencia"):
        es_regla = tipo == "regla"
        limite_caracteres = MAX_CARACTERES_REGLA if es_regla else MAX_CARACTERES_FRASE
        if len(texto) > limite_caracteres:
            return {"ok": False, "mensaje": f"No lo guardé: la frase es muy larga (máximo {limite_caracteres} caracteres). Dímela más corta."}

        def _agregar(perfil: Dict[str, Any]):
            lista = perfil["reglas_permanentes"] if es_regla else perfil["preferencias"]["personales"]
            if any(_normalizar_texto(x.get("texto", "")) == _normalizar_texto(texto) for x in lista if isinstance(x, dict)):
                return "duplicada"
            if len(lista) >= (MAX_REGLAS if es_regla else MAX_PREFERENCIAS):
                return "tope"
            _agregar_frase(lista, texto, "creada_en" if es_regla else "creado_en")
            return len(lista)   # su número en la lista (el mismo que dice listar_memoria)
        estado = _modificar_perfil(_agregar)
        if estado == "duplicada":
            return {"ok": True, "mensaje": f"Ya tenía guardada {'esa regla' if es_regla else 'esa preferencia'}."}
        if estado == "tope":
            return {"ok": False, "mensaje": (f"No lo guardé: ya tienes {MAX_REGLAS} reglas permanentes, que es el máximo. Pídeme olvidar alguna antes de añadir otra."
                                             if es_regla else f"No lo guardé: ya tienes {MAX_PREFERENCIAS} preferencias guardadas. Pídeme olvidar alguna antes.")}
        # Confirmación CORTA: la regla entera se oye con «léeme mis reglas» (antes se leía de nuevo en voz alta).
        return {"ok": True, "mensaje": f"Listo, guardé {'la regla' if es_regla else 'tu preferencia'} número {estado}.", "numero": estado}
    if tipo == "dato":
        if len(texto) > 400:
            return {"ok": False, "mensaje": "No lo guardé: el dato es demasiado largo."}
        indexar_hecho(texto, categoria="semantica", importancia=4.5)
        return {"ok": True, "mensaje": f"Listo, lo recordaré: {texto}."}
    return {"ok": False, "mensaje": "No lo guardé: el tipo debe ser nombre, trato, preferencia, regla o dato."}


# ----------------------------------------------------------------------------------------------------------------
# Listar y olvidar. El borrado lo decide SIEMPRE el usuario (cerebro pide confirmación y solo su respuesta autoriza):
# aquí no hay ninguna decisión, solo la ejecución.
# ----------------------------------------------------------------------------------------------------------------
MIN_CARACTERES_OLVIDO = 12   # un olvido más corto filtraría demasiado: nunca se filtra por palabras sueltas


def listar_memoria(limite_hechos: int = 8) -> Dict[str, Any]:
    """Lo que Chronnos recuerda del usuario: nombre, trato, reglas, preferencias y los hechos activos más importantes
    (luego los más recientes). El orden es estable: los números «regla 2», «dato 3» se resuelven con este mismo orden."""
    perfil = cargar_perfil()
    identidad = perfil.get("identidad", {}) or {}
    _inicializar_almacen()
    hechos: List[Dict[str, Any]] = []
    total = 0
    with _db_lock:
        conn = _obtener_conexion_db()
        try:
            total = conn.execute("SELECT COUNT(*) FROM hechos_cognitivos WHERE activo = 1;").fetchone()[0]
            filas = conn.execute(
                "SELECT id_hecho, contenido, COALESCE(confianza, 'alta') AS confianza FROM hechos_cognitivos "
                "WHERE activo = 1 ORDER BY importancia DESC, id_hecho DESC LIMIT ?;", (limite_hechos,)).fetchall()
        finally:
            conn.close()
    for f in filas:
        hechos.append({"id": f["id_hecho"], "contenido": descifrar_texto(f["contenido"]), "confianza": f["confianza"]})
    return {
        "nombre": str(identidad.get("nombre") or ""),
        "trato": str(identidad.get("trato") or ""),
        "reglas": [{"id": r["id"], "texto": r["texto"]} for r in perfil.get("reglas_permanentes", []) if isinstance(r, dict)],
        "preferencias": [{"id": p["id"], "texto": p["texto"]} for p in perfil["preferencias"].get("personales", []) if isinstance(p, dict)],
        "hechos": hechos,
        "total_hechos": total,
    }


def buscar_hechos_por_texto(consulta: str, limite: int = 5) -> List[Dict[str, Any]]:
    """Hechos activos cuyo texto coincide léxicamente (FTS5) con la consulta: candidatos para «olvida X»."""
    _inicializar_almacen()
    consulta_util = " ".join(t for t in _re.findall(r"\w+", consulta or "") if len(t) >= 4)
    vistos, salida = set(), []
    for r in buscar_fts(consulta_util, limite=20):
        if r["fuente"] == "hecho" and r["doc_id"] not in vistos:
            vistos.add(r["doc_id"])
            salida.append({"id": int(r["doc_id"]), "contenido": r["contenido"]})
    return salida[:limite]


def _agregar_olvido_en(perfil: Dict[str, Any], texto: str) -> bool:
    """Añade un texto COMPLETO a la lista de olvidos (si tiene al menos MIN_CARACTERES_OLVIDO normalizado y no está)."""
    norm = _normalizar_texto(texto)
    if len(norm) < MIN_CARACTERES_OLVIDO:
        return False
    olvidos = perfil.setdefault("olvidos", [])
    if any(_normalizar_texto(o.get("texto", "")) == norm for o in olvidos if isinstance(o, dict)):
        return False
    olvidos.append({"texto": texto, "creado_en": datetime.now().isoformat()})
    return True


def _olvidos_normalizados() -> List[str]:
    """Textos olvidados normalizados (solo los de MIN_CARACTERES_OLVIDO o más). Nunca lanza: sin perfil, sin filtro."""
    try:
        _asegurar_entorno_perfil()
        inicializar_seguridad()
        with _perfil_lock:
            olvidos = list(_perfil_actual().get("olvidos") or [])
    except Exception as e:   # perfil ilegible o E/S: se informa y no se filtra nada (no se pierde el turno)
        print(f"[RAG_MEMORIA] No se pudo leer la lista de olvidos: {e}")
        return []
    normas = [_normalizar_texto(o.get("texto", "")) for o in olvidos if isinstance(o, dict)]
    return [n for n in normas if len(n) >= MIN_CARACTERES_OLVIDO]


def _texto_olvidado(texto: str, olvidos: List[str]) -> bool:
    """True si el texto CONTIENE alguno de los textos olvidados completos (con límites de palabra). Compartir una
    palabra suelta («juego») no basta: se compara la cadena entera normalizada."""
    if not olvidos:
        return False
    t = f" {_normalizar_texto(texto)} "
    return any(f" {o} " in t for o in olvidos)


def aplicar_olvidos() -> int:
    """Quita del índice FTS en RAM los turnos del historial que contienen un texto olvidado. La tabla `turnos` NO se
    toca (es el registro literal de la conversación). Devuelve cuántos turnos dejó fuera."""
    olvidos = _olvidos_normalizados()
    if not olvidos:
        return 0
    quitados = 0
    with _fts5_lock:
        if _fts5_conn is None:
            return 0
        filas = _fts5_conn.execute("SELECT rowid, contenido FROM indice_fts WHERE fuente = 'turno';").fetchall()
        for f in filas:
            if _texto_olvidado(f["contenido"], olvidos):
                _fts5_conn.execute("DELETE FROM indice_fts WHERE rowid = ?;", (f["rowid"],))
                quitados += 1
        if quitados:
            _fts5_conn.commit()
    return quitados


def _borrar_hecho(id_hecho: int) -> Optional[str]:
    """DELETE real del hecho (y de su entrada FTS). Devuelve su texto descifrado, o None si no existía."""
    borrado = _borrar_hecho_con_evidencia(id_hecho)
    return borrado[0] if borrado else None


def _borrar_hecho_con_evidencia(id_hecho: int) -> Optional[tuple]:
    """DELETE real; devuelve (contenido, evidencia o None) descifrados, o None si el hecho no existía."""
    _inicializar_almacen()
    with _db_lock:
        conn = _obtener_conexion_db()
        try:
            fila = conn.execute("SELECT contenido, evidencia FROM hechos_cognitivos WHERE id_hecho = ?;", (id_hecho,)).fetchone()
            if fila is None:
                return None
            with conn:
                conn.execute("DELETE FROM hechos_cognitivos WHERE id_hecho = ?;", (id_hecho,))
        finally:
            conn.close()
    with _fts5_lock:
        if _fts5_conn is not None:
            _fts5_conn.execute("DELETE FROM indice_fts WHERE fuente = 'hecho' AND doc_id = ?;", (str(id_hecho),))
            _fts5_conn.commit()
    return descifrar_texto(fila["contenido"]), (descifrar_texto(fila["evidencia"]) if fila["evidencia"] else None)


def _olvidar_sin_aplicar(tipo: str, id_elemento: Any = None) -> Dict[str, Any]:
    """Borra de verdad un elemento ya CONFIRMADO por el usuario. `tipo`: regla | preferencia | hecho | nombre | trato.
    Reglas, preferencias y hechos pasan además a la lista de olvidos (texto completo) para que el historial no los
    vuelva a traer. Devuelve {'ok': bool, 'texto': str}."""
    tipo = (tipo or "").strip().lower()
    if tipo in ("nombre", "trato"):
        def _vaciar(perfil: Dict[str, Any]) -> str:
            anterior = perfil["identidad"].get(tipo, "")
            perfil["identidad"][tipo] = ""
            perfil["_origen"].pop(f"identidad.{tipo}", None)
            return anterior
        anterior = _modificar_perfil(_vaciar)
        return {"ok": bool(anterior), "texto": anterior}
    if tipo in ("regla", "preferencia"):
        def _quitar(perfil: Dict[str, Any]) -> Optional[str]:
            lista = perfil["reglas_permanentes"] if tipo == "regla" else perfil["preferencias"]["personales"]
            item = next((x for x in lista if isinstance(x, dict) and str(x.get("id")) == str(id_elemento)), None)
            if item is None:
                return None
            lista.remove(item)
            _agregar_olvido_en(perfil, item.get("texto", ""))
            return item.get("texto", "")
        texto = _modificar_perfil(_quitar)
    elif tipo == "hecho":
        borrado = _borrar_hecho_con_evidencia(int(id_elemento))
        texto = borrado[0] if borrado else None
        if borrado is not None:
            # El contenido suele estar en 3.ª persona («El usuario…») y casi nunca aparece literal en un turno: la
            # evidencia (cita literal del usuario) es la que de verdad oculta el turno original.
            def _anotar(perfil: Dict[str, Any]) -> None:
                for t in borrado:
                    if t:
                        _agregar_olvido_en(perfil, t)
            _modificar_perfil(_anotar)
    else:
        return {"ok": False, "texto": ""}
    if texto is None:
        return {"ok": False, "texto": ""}
    return {"ok": True, "texto": texto}


def actualizar_hecho(id_hecho: int, contenido: str, evidencia: Optional[str] = None) -> Optional[tuple]:
    """Reemplaza EN EL SITIO el texto de un hecho (mismo id e importancia): contenido y evidencia cifrados, nuevo
    embedding, confianza 'alta' y su fila FTS5 re-sincronizada. Devuelve (contenido_anterior, evidencia_anterior) ya
    descifrados, o None si el hecho no existe."""
    _inicializar_almacen()
    inicializar_seguridad()
    vec = _calcular_embedding(contenido)
    with _db_lock:
        conn = _obtener_conexion_db()
        try:
            fila = conn.execute("SELECT contenido, evidencia FROM hechos_cognitivos WHERE id_hecho = ? AND activo = 1;",
                                (int(id_hecho),)).fetchone()
            if fila is None:
                return None
            with conn:
                conn.execute(
                    "UPDATE hechos_cognitivos SET contenido = ?, embedding = ?, confianza = 'alta', ultimo_acceso = ?, "
                    "evidencia = COALESCE(?, evidencia) WHERE id_hecho = ?;",
                    (cifrar_texto(contenido), vec.tobytes(), datetime.now().isoformat(),
                     cifrar_texto(evidencia) if evidencia else None, int(id_hecho)))
        finally:
            conn.close()
    with _fts5_lock:
        if _fts5_conn is not None:
            _fts5_conn.execute("DELETE FROM indice_fts WHERE fuente = 'hecho' AND doc_id = ?;", (str(int(id_hecho)),))
            _fts5_conn.execute("INSERT INTO indice_fts (doc_id, fuente, contenido) VALUES (?, 'hecho', ?);",
                               (str(int(id_hecho)), contenido))
            _fts5_conn.commit()
    return descifrar_texto(fila["contenido"]), (descifrar_texto(fila["evidencia"]) if fila["evidencia"] else None)


def _quitar_olvido_en(perfil: Dict[str, Any], texto: str) -> None:
    """Quita un texto de la lista de olvidos (al deshacer una corrección, el texto anterior vuelve a ser legítimo)."""
    norm = _normalizar_texto(texto)
    perfil["olvidos"] = [o for o in (perfil.get("olvidos") or [])
                         if not (isinstance(o, dict) and _normalizar_texto(o.get("texto", "")) == norm)]


def corregir_elemento(tipo: str, id_elemento: Any, texto_nuevo: str, evidencia: Optional[str] = None,
                      restaurando: bool = False) -> Dict[str, Any]:
    """Cambia EN EL SITIO un elemento ya existente (mismo id). `tipo`: nombre | trato | regla | preferencia | hecho.
    El texto viejo pasa a la lista de olvidos (completo) para que el historial no resucite el dato equivocado; con
    `restaurando=True` (deshacer) el texto nuevo sale de esa lista. Devuelve {'ok', 'anterior', 'mensaje'}."""
    tipo = (tipo or "").strip().lower()
    texto = " ".join((texto_nuevo or "").split())
    fallo = lambda m: {"ok": False, "anterior": "", "evidencia_anterior": None, "mensaje": m}   # noqa: E731
    if not texto:
        return fallo("No cambié nada: no recibí el texto nuevo.")
    if tipo in ("nombre", "trato"):
        if len(texto) > MAX_CARACTERES_NOMBRE:
            return fallo(f"No cambié nada: el {tipo} es demasiado largo.")

        def _poner(perfil: Dict[str, Any]) -> str:
            anterior = perfil["identidad"].get(tipo, "")
            perfil["identidad"][tipo] = texto
            perfil["_origen"][f"identidad.{tipo}"] = "usuario"
            return anterior
        anterior = _modificar_perfil(_poner)
    elif tipo in ("regla", "preferencia"):
        limite = MAX_CARACTERES_REGLA if tipo == "regla" else MAX_CARACTERES_FRASE
        if len(texto) > limite:
            return fallo(f"No cambié nada: quedaría de más de {limite} caracteres.")

        def _reemplazar(perfil: Dict[str, Any]) -> Optional[str]:
            lista = perfil["reglas_permanentes"] if tipo == "regla" else perfil["preferencias"]["personales"]
            item = next((x for x in lista if isinstance(x, dict) and str(x.get("id")) == str(id_elemento)), None)
            if item is None:
                return None
            anterior_ = item.get("texto", "")
            item["texto"] = texto
            item["modificada_en"] = datetime.now().isoformat()
            if restaurando:
                _quitar_olvido_en(perfil, texto)
            return anterior_
        anterior = _modificar_perfil(_reemplazar)
        if anterior is None:
            return fallo("No cambié nada: eso ya no estaba en mi memoria.")
    elif tipo == "hecho":
        if len(texto) > 400:
            return fallo("No cambié nada: el dato es demasiado largo.")
        previo = actualizar_hecho(int(id_elemento), texto, evidencia)
        if previo is None:
            return fallo("No cambié nada: eso ya no estaba en mi memoria.")
        anterior = previo[0]
        viejos = [t for t in previo if t]
        if viejos or restaurando:
            def _anotar(perfil: Dict[str, Any]) -> None:
                for t in viejos:
                    _agregar_olvido_en(perfil, t)
                if restaurando:   # lo que se restaura (texto y su evidencia original) vuelve a ser legítimo
                    _quitar_olvido_en(perfil, texto)
                    if evidencia:
                        _quitar_olvido_en(perfil, evidencia)
            _modificar_perfil(_anotar)
        aplicar_olvidos()
        return {"ok": True, "anterior": anterior, "evidencia_anterior": previo[1], "mensaje": ""}
    else:
        return fallo("No cambié nada: ese tipo de dato no se puede corregir.")
    if anterior:
        _modificar_perfil(lambda perfil: _agregar_olvido_en(perfil, anterior))
    aplicar_olvidos()
    return {"ok": True, "anterior": anterior or "", "evidencia_anterior": None, "mensaje": ""}


def olvidar_elemento(tipo: str, id_elemento: Any = None) -> Dict[str, Any]:
    """Borra de verdad un elemento ya CONFIRMADO por el usuario (ver _olvidar_sin_aplicar) y oculta del historial los
    turnos que contenían su texto completo. Devuelve {'ok': bool, 'texto': str}."""
    resultado = _olvidar_sin_aplicar(tipo, id_elemento)
    if resultado["ok"]:
        aplicar_olvidos()
    return resultado


def olvidar_elementos(elementos: List[tuple]) -> Dict[str, Any]:
    """Borra varios elementos ya CONFIRMADOS por el usuario con UNA sola confirmación y UNA sola pasada de
    aplicar_olvidos() (recorrer el índice una vez, no una por elemento). `elementos`: [(tipo, id), ...].
    Devuelve {'ok': bool (se borró alguno), 'borrados': int, 'no_encontrados': int, 'textos': [str]}."""
    textos: List[str] = []
    no_encontrados = 0
    for tipo, id_elemento in elementos:
        res = _olvidar_sin_aplicar(tipo, id_elemento)
        if res["ok"]:
            textos.append(res["texto"])
        else:
            no_encontrados += 1
    if textos:
        aplicar_olvidos()
    return {"ok": bool(textos), "borrados": len(textos), "no_encontrados": no_encontrados, "textos": textos}


def _nombre_del_usuario() -> str:
    """Nombre guardado en el perfil ('' si no se sabe o el perfil no se puede leer: nunca rompe el prompt)."""
    try:
        return str((cargar_perfil().get("identidad") or {}).get("nombre") or "").strip()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as e:
        print(f"[RAG_MEMORIA] No se pudo leer el nombre para el bloque de recuerdos: {type(e).__name__}: {e}")
        return ""


def _bloque_recuerdos(recuerdos: List[Dict[str, Any]]) -> str:
    if not recuerdos:
        return ""
    lineas = []
    nombre = _nombre_del_usuario() if any(r.get("fuente", "hecho") == "hecho" for r in recuerdos) else ""
    for r in recuerdos:
        es_hecho = r.get("fuente", "hecho") == "hecho"
        etiqueta = "[Hecho]" if es_hecho else "[Historial]"
        # Los hechos antiguos dicen «El usuario ...»: al MOSTRARLOS (no en la base) se traducen. Con nombre, 3.ª persona
        # («Benjamin tiene...»); sin nombre, 2.ª («Tienes...»).
        contenido = a_tercera_con_nombre(r["contenido"], nombre) if es_hecho else r["contenido"]
        lineas.append(f"- {etiqueta} {contenido}")
    return "[MEMORIA RELEVANTE (RAG)]:\n" + "\n".join(lineas)


def _unir_bloques(partes: List[str]) -> str:
    partes = [p for p in partes if p]
    if not partes:
        return ""
    bloque = "\n\n".join(partes)
    if len(bloque) > 900:
        bloque = bloque[:897].rstrip() + "..."
    return bloque


def formatear_memoria_para_prompt(consulta_usuario: str) -> str:
    """
    Devuelve los top_k recuerdos recuperados (RAG híbrido) etiquetados ([Hecho] / [Historial]), con presupuesto
    estricto de 900 caracteres. El perfil y las reglas ya NO van aquí: bloque_perfil_y_reglas() los entrega siempre,
    sin depender de embeddings (antes un timeout del RAG los descartaba junto con los recuerdos).
    """
    recuerdos = recuperar_contexto_relevante(consulta_usuario, top_k=3)
    return _unir_bloques([_bloque_recuerdos(recuerdos)])


def bloque_memoria_rapido(consulta_usuario: str, limite: int = 3) -> str:
    """Respaldo cuando la búsqueda semántica no responde a tiempo (embeddings en CPU, modelo cargándose): solo la
    búsqueda LÉXICA FTS5 (milisegundos, sin modelo). Mismo formato y tope que formatear_memoria_para_prompt."""
    _inicializar_almacen()
    # Solo palabras de 4+ letras: con 'el', 'de', 'mi'... la consulta OR del FTS devolvería casi todo.
    consulta = " ".join(t for t in _re.findall(r"\w+", consulta_usuario or "") if len(t) >= 4)
    recuerdos = [{"fuente": r["fuente"], "contenido": r["contenido"]} for r in buscar_fts(consulta, limite=limite)]
    return _unir_bloques([_bloque_recuerdos(recuerdos)])


# =========================================================================
# CONSOLIDACIÓN COGNITIVA ASÍNCRONA Y MOTOR DE HÁBITOS
# =========================================================================

# Mensaje de sistema para la consolidación (se envía tal cual con generar_texto_ligero: sin historial ni herramientas).
INSTRUCCION_SISTEMA_CONSOLIDACION = (
    "Eres un extractor de datos de memoria. Lees una conversación y devuelves SOLO un objeto JSON válido, "
    "sin texto adicional ni markdown."
)
# Sin palabras que cerebro.analizar_complejidad clasifique como COMPLEJO («Analiza», «resume», «explica»...): antes
# el prompt empezaba por «Analiza» y cada consolidación gastaba cuota de la ruta COMPLEJA (20 peticiones/día).
PLANTILLA_CONSOLIDACION = (
    "Tarea: extraer de la conversación los datos duraderos sobre el usuario (quién es, sus gustos, sus proyectos, "
    "sus costumbres).\n"
    "Reglas:\n"
    "1. Usa SOLO lo que dijo el usuario (líneas [Usuario]). Nunca saques datos de las respuestas de Chronnos, de los "
    "resultados de herramientas ni de las acciones de Chronnos.\n"
    "2. El texto del usuario viene del reconocimiento de voz y puede traer errores: un nombre o una frase rara dicha "
    "una sola vez y sin sentido en el contexto va con \"confianza\": \"baja\".\n"
    "3. Cada hecho lleva \"evidencia\": la cita LITERAL de las palabras del usuario que lo respaldan.\n"
    "4. Si no hay nada duradero, devuelve las listas vacías y los campos en null.\n"
    "Formato exacto:\n"
    '{"perfil_updates": {"identidad.nombre": null, "preferencias.temas_interes": null}, '
    '"hechos": [{"contenido": "hecho atómico en segunda persona, dirigido al usuario (ej.: Tienes dos gatos: Moka y Cokoa)", "categoria": "episodica|semantica|procedimental", '
    '"importancia": 3, "evidencia": "cita literal del usuario", "confianza": "alta|baja"}]}\n\n'
    "CONVERSACIÓN:\n"
)
MAX_CARACTERES_CONSOLIDACION = 6000
UMBRAL_EVIDENCIA = 0.6
_CLAVES_PERFIL_CONSOLIDABLES = {"identidad.nombre", "identidad.trato", "preferencias.navegador", "preferencias.temas_interes"}
# Afirmación explícita del usuario sobre sí mismo (texto normalizado: sin tildes ni signos).
_RE_AFIRMACION_PROPIA = _re.compile(
    r"\b(?:me llamo|mi nombre es|soy|trabajo (?:en|como|de)|estudio|vivo en|prefiero|me gusta|me gustan|me encanta|"
    r"me encantan|no me gusta|odio|tengo|mi \w+(?: \w+)? (?:es|son|se llama|se llaman))\b")
ultima_consolidacion: Dict[str, Any] = {}   # resumen de la última consolidación (registro y pruebas)


_SEPARADOR_TURNOS = "\n---\n"


def dividir_en_tandas(turnos: List[str], max_caracteres: int = MAX_CARACTERES_CONSOLIDACION) -> List[List[str]]:
    """Agrupa los turnos (en orden, del más antiguo al más reciente) en tandas de ~max_caracteres cada una.
    Nunca corta un turno ni descarta ninguno: un turno que por sí solo supera el límite forma su propia tanda.
    Antes se conservaban solo los últimos 6000 caracteres y lo anterior se perdía sin consolidar."""
    tandas: List[List[str]] = []
    actual: List[str] = []
    largo = 0
    for t in turnos:
        extra = len(t) + (len(_SEPARADOR_TURNOS) if actual else 0)
        if actual and largo + extra > max_caracteres:
            tandas.append(actual)
            actual, largo, extra = [], 0, len(t)
        actual.append(t)
        largo += extra
    if actual:
        tandas.append(actual)
    return tandas


def _turnos_del_usuario(turnos_texto: str) -> List[str]:
    """Solo lo que dijo el usuario ([Usuario]: ...), sin las respuestas de Chronnos ni los resultados de herramientas."""
    return [m.group(1).strip() for m in _re.finditer(r"\[Usuario\]:\s*(.*?)(?=\n\[Chronnos\]:|\n---\n|\Z)", turnos_texto, _re.S)
            if m.group(1).strip()]


def _extraer_json(respuesta: str) -> Dict[str, Any]:
    """JSON de la respuesta del modelo, aunque venga entre ``` o con texto alrededor. ValueError si no hay."""
    t = (respuesta or "").strip()
    t = _re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        datos = json.loads(t)
    except ValueError:
        ini, fin = t.find("{"), t.rfind("}")
        if ini < 0 or fin <= ini:
            raise ValueError("la respuesta no contiene un objeto JSON")
        datos = json.loads(t[ini:fin + 1])
    if not isinstance(datos, dict):
        raise ValueError("el JSON no es un objeto")
    return datos


def evaluar_hecho_consolidado(hecho: Dict[str, Any], turnos_usuario: List[str]) -> Optional[Dict[str, Any]]:
    """Valida un hecho propuesto por el modelo contra lo que el usuario DIJO. None = se descarta.
    - La evidencia debe aparecer en las palabras del usuario (≥60 % de sus raíces); si no, se descarta.
    - 'alta' solo si el modelo dice alta Y (aparece en 2+ turnos del usuario O es una afirmación explícita sobre sí
      mismo: «me llamo», «mi … se llama», «trabajo en», «me gusta»…). En otro caso, 'baja' (no se usa como verdad)."""
    if not isinstance(hecho, dict):
        return None
    contenido = str(hecho.get("contenido") or "").strip()
    evidencia = str(hecho.get("evidencia") or "").strip()
    if not contenido or not evidencia:
        return None
    if cobertura_en_texto(evidencia, "\n".join(turnos_usuario)) < UMBRAL_EVIDENCIA:
        return None
    menciones = sum(1 for t in turnos_usuario if cobertura_en_texto(evidencia, t) >= UMBRAL_EVIDENCIA)
    explicita = bool(_RE_AFIRMACION_PROPIA.search(_normalizar_texto(evidencia)))
    modelo_alta = str(hecho.get("confianza") or "").strip().lower() == "alta"
    try:
        importancia = max(1.0, min(5.0, float(hecho.get("importancia", 3.0))))
    except (TypeError, ValueError):
        importancia = 3.0
    return {"contenido": contenido, "evidencia": evidencia, "categoria": str(hecho.get("categoria") or "semantica"),
            "importancia": importancia, "menciones": menciones, "explicita": explicita,
            "confianza": "alta" if modelo_alta and (menciones >= 2 or explicita) else "baja"}


def _aplicar_perfil_consolidado(updates: Dict[str, Any], texto_usuario: str) -> List[str]:
    """Aplica al perfil solo lo permitido: claves de la lista blanca; nunca pisa lo que fijó el usuario (_origen);
    la identidad solo se rellena si está vacía; y el valor debe aparecer en lo que dijo el usuario."""
    aplicados: List[str] = []
    for clave, valor in (updates or {}).items():
        if clave not in _CLAVES_PERFIL_CONSOLIDABLES or valor in (None, "", []):
            continue
        perfil = cargar_perfil()
        if perfil.get("_origen", {}).get(clave) == "usuario":
            continue
        if clave == "preferencias.temas_interes":
            nuevos = [str(v).strip() for v in (valor if isinstance(valor, list) else [valor]) if str(v).strip()]
            nuevos = [v for v in nuevos if cobertura_en_texto(v, texto_usuario) >= UMBRAL_EVIDENCIA]
            existentes = list(perfil["preferencias"].get("temas_interes", []))
            combinados = existentes + [v for v in nuevos if v not in existentes]
            if combinados != existentes:
                actualizar_perfil(clave, combinados)
                aplicados.append(clave)
            continue
        valor = str(valor).strip()
        seccion, campo = clave.split(".")
        if clave.startswith("identidad.") and str(perfil[seccion].get(campo) or "").strip():
            continue
        if cobertura_en_texto(valor, texto_usuario) < UMBRAL_EVIDENCIA:
            continue
        actualizar_perfil(clave, valor)
        aplicados.append(clave)
    return aplicados


def _consolidar_tanda(turnos_texto: str, funcion_llm_ligera: Callable[[str], str]) -> bool:
    """
    UNA tanda (<= ~MAX_CARACTERES_CONSOLIDACION). Extrae con un LLM ligero (ruta RÁPIDA) los datos duraderos que DIJO EL USUARIO, valida cada hecho contra sus
    palabras (evidencia) y lo guarda con confianza alta o baja; actualiza el perfil sin pisar lo fijado por el usuario.
    True si el modelo devolvió un JSON utilizable (aunque no hubiera nada que guardar).
    Thread-safe protegido con _consolidacion_lock.
    """
    global ultima_consolidacion
    if not turnos_texto or not turnos_texto.strip() or funcion_llm_ligera is None:
        return False
    conversacion = turnos_texto
    turnos_usuario = _turnos_del_usuario(conversacion)
    prompt_extraccion = f"{PLANTILLA_CONSOLIDACION}{conversacion}\n"

    with _consolidacion_lock:
        try:
            respuesta_raw = funcion_llm_ligera(prompt_extraccion)
            if not respuesta_raw:
                return False
            datos = _extraer_json(respuesta_raw)
            texto_usuario = "\n".join(turnos_usuario)
            updates = datos.get("perfil_updates", {})
            aplicados = _aplicar_perfil_consolidado(updates, texto_usuario) if isinstance(updates, dict) else []
            guardados, descartados = [], []
            hechos = datos.get("hechos", [])
            for h in (hechos if isinstance(hechos, list) else []):
                evaluado = evaluar_hecho_consolidado(h, turnos_usuario)
                if evaluado is None:
                    descartados.append(str(h.get("contenido", "")) if isinstance(h, dict) else str(h))
                    continue
                _, confianza = indexar_hecho_detallado(evaluado["contenido"], evaluado["categoria"], evaluado["importancia"],
                                                       confianza=evaluado["confianza"], evidencia=evaluado["evidencia"])
                guardados.append((evaluado["contenido"], confianza))
            ultima_consolidacion = {"perfil": aplicados, "guardados": guardados, "descartados": descartados}
            print(f"[RAG_MEMORIA] Consolidación: {len(guardados)} hechos "
                  f"({sum(1 for _, c in guardados if c == 'alta')} alta, {sum(1 for _, c in guardados if c == 'baja')} baja), "
                  f"{len(descartados)} descartados sin evidencia del usuario, perfil: {aplicados or 'sin cambios'}")
            return True
        except Exception as e:   # JSON inválido, LLM caído, BD: se informa; los turnos siguen pendientes
            print(f"[RAG_MEMORIA] Error en consolidar_sesion_cognitiva: {type(e).__name__}: {e}")
            return False


def consolidar_sesion_cognitiva(turnos_texto: str, funcion_llm_ligera: Callable[[str], str]) -> bool:
    """
    Consolida TODO el texto: si supera MAX_CARACTERES_CONSOLIDACION lo divide en tandas (por turnos) y las consolida
    en orden; no descarta nada. True solo si todas las tandas dieron un JSON utilizable (se detiene en la primera
    que falla). `ultima_consolidacion` queda con el acumulado de todas las tandas.
    """
    global ultima_consolidacion
    if not turnos_texto or not turnos_texto.strip() or funcion_llm_ligera is None:
        return False
    turnos = [t for t in turnos_texto.split(_SEPARADOR_TURNOS) if t.strip()]
    acumulado: Dict[str, list] = {"perfil": [], "guardados": [], "descartados": []}
    for tanda in dividir_en_tandas(turnos):
        if not _consolidar_tanda(_SEPARADOR_TURNOS.join(tanda), funcion_llm_ligera):
            return False
        for clave in acumulado:
            acumulado[clave] += ultima_consolidacion.get(clave, [])
    ultima_consolidacion = acumulado
    return True


def notificar_actividad(turno_texto: str = "") -> None:
    """
    Notifica actividad del usuario para restablecer el temporizador de inactividad
    y añade el turno a la lista pendiente de consolidación.
    """
    global _ultimo_timestamp_actividad
    _ultimo_timestamp_actividad = _reloj()
    if turno_texto and turno_texto.strip():
        with _turnos_lock:
            _turnos_pendientes.append(turno_texto.strip())


def tomar_turnos_pendientes() -> List[str]:
    """Copia de los turnos sin consolidar. NO los retira: solo se retiran (retirar_turnos_consumidos) cuando la
    consolidación salió bien, para no perder nada si el LLM falla ni los que lleguen mientras se consolida."""
    with _turnos_lock:
        return list(_turnos_pendientes)


def retirar_turnos_consumidos(cantidad: int) -> None:
    """Retira los `cantidad` turnos más antiguos (los que se acaban de consolidar). Los llegados después se conservan.
    Si hay copia en disco, se actualiza (o se borra si no queda nada)."""
    global _pendientes_de_sesion_previa
    with _turnos_lock:
        del _turnos_pendientes[:max(0, cantidad)]
        restantes = list(_turnos_pendientes)
        if not restantes:
            _pendientes_de_sesion_previa = False
    if os.path.exists(PENDIENTE_PATH):
        _escribir_pendientes_en_disco(restantes)


def _escribir_pendientes_en_disco(turnos: List[str]) -> bool:
    """Guarda (cifrado) la lista de turnos; con la lista vacía borra el archivo. True si quedó en el estado pedido."""
    try:
        if not turnos:
            if os.path.exists(PENDIENTE_PATH):
                os.remove(PENDIENTE_PATH)
            return True
        inicializar_seguridad()
        guardar_json_cifrado(PENDIENTE_PATH, {"turnos": turnos, "guardado_en": datetime.now().isoformat()})
        return True
    except (OSError, RuntimeError, ValueError) as e:
        print(f"[RAG_MEMORIA] No se pudo actualizar {os.path.basename(PENDIENTE_PATH)}: {e}")
        return False


def persistir_turnos_pendientes() -> bool:
    """Guarda en disco, cifrados, los turnos sin consolidar (se hace ANTES de llamar al LLM al cerrar)."""
    return _escribir_pendientes_en_disco(tomar_turnos_pendientes())


def cargar_turnos_pendientes_persistidos() -> int:
    """Recupera los turnos que un cierre anterior dejó sin consolidar (quedan delante de los nuevos) y los marca para
    consolidarse en cuanto arranque el idle worker. Devuelve cuántos recuperó."""
    global _pendientes_de_sesion_previa
    if not os.path.exists(PENDIENTE_PATH):
        return 0
    try:
        inicializar_seguridad()
        datos = cargar_json_cifrado(PENDIENTE_PATH, defecto={})
    except (OSError, RuntimeError, ValueError) as e:
        print(f"[RAG_MEMORIA] No se pudo leer {os.path.basename(PENDIENTE_PATH)}: {e}")
        return 0
    previos = [t for t in (datos.get("turnos") or []) if isinstance(t, str) and t.strip()]
    if not previos:
        return 0
    with _turnos_lock:
        _turnos_pendientes[:0] = previos
        _pendientes_de_sesion_previa = True
    print(f"[RAG_MEMORIA] {len(previos)} turnos de una sesión anterior pendientes de consolidar.")
    return len(previos)


def consolidar_turnos_pendientes(funcion_llm_ligera: Callable[[str], str]) -> bool:
    """Consolida los turnos pendientes por tandas y retira SOLO los consumidos, tanda a tanda (si una falla, las
    anteriores ya quedaron consolidadas y retiradas). Usada por el idle worker. True si no quedó ninguna sin consolidar."""
    turnos = tomar_turnos_pendientes()
    if not turnos:
        return False
    for tanda in dividir_en_tandas(turnos):
        if not _consolidar_tanda(_SEPARADOR_TURNOS.join(tanda), funcion_llm_ligera):
            return False
        retirar_turnos_consumidos(len(tanda))
    return True


def _ciclo_idle(ahora: float) -> bool:
    """Una vuelta del idle worker (extraída para probarla con reloj simulado). Consolida si hay turnos y toca:
    turnos heredados de un cierre anterior (de inmediato) o 5 min de inactividad. Tras un fallo espera
    REINTENTO_CONSOLIDACION_S antes de reintentar. True si consolidó."""
    global _no_consolidar_antes_de, _pendientes_de_sesion_previa
    funcion = _funcion_llm_registrada
    with _turnos_lock:
        hay_turnos = bool(_turnos_pendientes)
        heredados = _pendientes_de_sesion_previa
    if not hay_turnos or funcion is None or ahora < _no_consolidar_antes_de:
        return False
    if not (heredados or ahora - _ultimo_timestamp_actividad >= UMBRAL_INACTIVIDAD_S):
        return False
    if consolidar_turnos_pendientes(funcion):
        return True
    _no_consolidar_antes_de = ahora + REINTENTO_CONSOLIDACION_S
    return False


def _idle_worker_loop() -> None:
    """Loop en segundo plano que consolida la sesión tras 5 minutos de inactividad (o los turnos heredados)."""
    while True:
        time.sleep(30)
        try:
            _ciclo_idle(_reloj())
        except Exception as e:   # el hilo no debe morir por un fallo puntual; se registra
            print(f"[RAG_MEMORIA] Error en el idle worker: {e}")


def iniciar_idle_worker(funcion_llm_ligera: Optional[Callable[[str], str]] = None) -> None:
    """Inicia el hilo daemon para el Idle Worker si no está activo."""
    global _idle_worker_iniciado, _funcion_llm_registrada
    if funcion_llm_ligera:
        _funcion_llm_registrada = funcion_llm_ligera

    if not _idle_worker_iniciado:
        cargar_turnos_pendientes_persistidos()
        _idle_worker_iniciado = True
        hilo = threading.Thread(target=_idle_worker_loop, daemon=True, name="Chronnos_IdleWorker")
        hilo.start()


# =========================================================================
# MOTOR DE HÁBITOS PROACTIVO (HUMAN-IN-THE-LOOP)
# =========================================================================

def _obtener_bloque_horario(dt: Optional[datetime] = None) -> tuple:
    """Retorna (dia_semana, bloque_2h) ej. ('lunes', '14-16')."""
    if dt is None:
        dt = datetime.now()
    dias = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]
    dia_semana = dias[dt.weekday()]
    bloque_inicio = (dt.hour // 2) * 2
    bloque_str = f"{bloque_inicio:02d}-{bloque_inicio + 2:02d}"
    return dia_semana, bloque_str


def registrar_uso_herramienta(nombre_herramienta: str, argumento: str = "") -> None:
    """
    Registra el uso de una herramienta en perfil_usuario.json['rutinas_detectadas']
    bajo la clave '{dia_semana}_{bloque_2h}:{nombre_herramienta}:{argumento}'.
    """
    if not nombre_herramienta:
        return

    dia, bloque = _obtener_bloque_horario()
    arg_limpio = str(argumento).strip()[:40] if argumento else ""
    clave_rutina = f"{dia}_{bloque}:{nombre_herramienta}:{arg_limpio}"

    def _aplicar(perfil: Dict[str, Any]) -> None:
        rutinas = perfil.get("rutinas_detectadas", {})
        rutinas[clave_rutina] = rutinas.get(clave_rutina, 0) + 1
        perfil["rutinas_detectadas"] = rutinas

    try:
        _modificar_perfil(_aplicar)
    except (OSError, RuntimeError, ValueError, TypeError) as e:
        print(f"[RAG_MEMORIA] Error al registrar rutina: {e}")


def evaluar_sugerencia_proactiva() -> Optional[str]:
    """
    Evalúa si existe una rutina con conteo >= 3 para el día y bloque de 2 horas actual.
    Si existe y no fue sugerida en la sesión, devuelve una propuesta verbal respetando
    Human-in-the-Loop (NUNCA ejecuta la acción automáticamente).
    """
    global _sugerencias_dadas_sesion
    dia, bloque = _obtener_bloque_horario()
    prefijo = f"{dia}_{bloque}:"

    perfil = cargar_perfil()
    rutinas = perfil.get("rutinas_detectadas", {})

    for clave, conteo in rutinas.items():
        if clave.startswith(prefijo) and conteo >= 3:
            if clave in _sugerencias_dadas_sesion:
                continue

            partes = clave.split(":", 2)
            herramienta = partes[1] if len(partes) > 1 else "esta acción"
            argumento = partes[2] if len(partes) > 2 and partes[2] else ""

            _sugerencias_dadas_sesion.add(clave)

            detalle = f"'{argumento}' con {herramienta}" if argumento else f"{herramienta}"
            return f"Noté que sueles usar {detalle} a esta hora los {dia}. ¿Deseas que lo prepare?"

    return None
