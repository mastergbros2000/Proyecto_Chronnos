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

MAX_REGLAS = 10
MAX_PREFERENCIAS = 20
MAX_CARACTERES_FRASE = 200
MAX_CARACTERES_NOMBRE = 60
TOPE_BLOQUE_USUARIO = 2300   # caracteres máximos del bloque [USUARIO]+[REGLAS] del prompt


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
                cursor.execute("SELECT id_hecho, contenido FROM hechos_cognitivos WHERE activo=1;")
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
    """
    inicializar_seguridad()
    categoria_limpia = categoria.lower() if categoria.lower() in ('episodica', 'semantica', 'procedimental') else 'semantica'
    importancia_val = max(1.0, min(5.0, float(importancia)))
    ahora_iso = datetime.now().isoformat()
    
    vec_nuevo = _calcular_embedding(contenido)
    blob_nuevo = vec_nuevo.tobytes()
    contenido_cifrado = cifrar_texto(contenido)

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
                
                cursor.execute("""
                    INSERT INTO hechos_cognitivos (categoria, contenido, embedding, importancia, accesos, creado_en, ultimo_acceso, activo)
                    VALUES (?, ?, ?, ?, 1, ?, ?, 1);
                """, (categoria_limpia, contenido_cifrado, blob_nuevo, importancia_val, ahora_iso, ahora_iso))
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
            _fts5_conn.execute(
                "INSERT INTO indice_fts (doc_id, fuente, contenido) VALUES (?, 'hecho', ?);",
                (str(id_nuevo), contenido)
            )
            _fts5_conn.commit()

    return id_nuevo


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
                    "FROM hechos_cognitivos WHERE activo = 1;"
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
    de embeddings. Las reglas nunca se recortan (máx. 10 de 200 caracteres); las preferencias entran de la más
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
        if len(texto) > MAX_CARACTERES_FRASE:
            return {"ok": False, "mensaje": f"No lo guardé: la frase es muy larga (máximo {MAX_CARACTERES_FRASE} caracteres). Dímela más corta."}
        es_regla = tipo == "regla"

        def _agregar(perfil: Dict[str, Any]) -> str:
            lista = perfil["reglas_permanentes"] if es_regla else perfil["preferencias"]["personales"]
            if any(_normalizar_texto(x.get("texto", "")) == _normalizar_texto(texto) for x in lista if isinstance(x, dict)):
                return "duplicada"
            if len(lista) >= (MAX_REGLAS if es_regla else MAX_PREFERENCIAS):
                return "tope"
            _agregar_frase(lista, texto, "creada_en" if es_regla else "creado_en")
            return "ok"
        estado = _modificar_perfil(_agregar)
        if estado == "duplicada":
            return {"ok": True, "mensaje": f"Ya tenía guardada {'esa regla' if es_regla else 'esa preferencia'}."}
        if estado == "tope":
            return {"ok": False, "mensaje": (f"No lo guardé: ya tienes {MAX_REGLAS} reglas permanentes, que es el máximo. Pídeme olvidar alguna antes de añadir otra."
                                             if es_regla else f"No lo guardé: ya tienes {MAX_PREFERENCIAS} preferencias guardadas. Pídeme olvidar alguna antes.")}
        return {"ok": True, "mensaje": f"Listo, guardé {'la regla' if es_regla else 'tu preferencia'}: {texto}."}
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
                "SELECT id_hecho, contenido FROM hechos_cognitivos WHERE activo = 1 "
                "ORDER BY importancia DESC, id_hecho DESC LIMIT ?;", (limite_hechos,)).fetchall()
        finally:
            conn.close()
    for f in filas:
        hechos.append({"id": f["id_hecho"], "contenido": descifrar_texto(f["contenido"])})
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
    _inicializar_almacen()
    with _db_lock:
        conn = _obtener_conexion_db()
        try:
            fila = conn.execute("SELECT contenido FROM hechos_cognitivos WHERE id_hecho = ?;", (id_hecho,)).fetchone()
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
    return descifrar_texto(fila["contenido"])


def olvidar_elemento(tipo: str, id_elemento: Any = None) -> Dict[str, Any]:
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
        texto = _borrar_hecho(int(id_elemento))
        if texto is not None:
            _modificar_perfil(lambda perfil: _agregar_olvido_en(perfil, texto))
    else:
        return {"ok": False, "texto": ""}
    if texto is None:
        return {"ok": False, "texto": ""}
    aplicar_olvidos()
    return {"ok": True, "texto": texto}


def _bloque_recuerdos(recuerdos: List[Dict[str, Any]]) -> str:
    if not recuerdos:
        return ""
    lineas = []
    for r in recuerdos:
        etiqueta = "[Hecho]" if r.get("fuente", "hecho") == "hecho" else "[Historial]"
        lineas.append(f"- {etiqueta} {r['contenido']}")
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

def consolidar_sesion_cognitiva(turnos_texto: str, funcion_llm_ligera: Callable[[str], str]) -> bool:
    """
    Analiza un conjunto de turnos recientes con un modelo LLM ligero para extraer
    actualizaciones al perfil estructurado y nuevos hechos de memoria (RAG).
    Thread-safe protegido con _consolidacion_lock.
    """
    if not turnos_texto or not turnos_texto.strip() or funcion_llm_ligera is None:
        return False

    prompt_extraccion = (
        "Eres el sistema de Consolidación Cognitiva del Proyecto Chronnos.\n"
        "Analiza la siguiente conversación reciente y extrae hechos duraderos, preferencias del usuario o rutinas.\n"
        "Devuelve EXCLUSIVAMENTE un objeto JSON válido con este formato estricto (sin markdown ni explicaciones adicionales):\n"
        "{\n"
        '  "perfil_updates": {\n'
        '    "identidad.nombre": "nombre si se menciona o null",\n'
        '    "preferencias.navegador": "navegador preferido o null",\n'
        '    "preferencias.temas_interes": ["lista de temas nuevos o null"]\n'
        "  },\n"
        '  "hechos": [\n'
        "    {\n"
        '      "contenido": "Descripción atómica del hecho en tercera persona",\n'
        '      "categoria": "episodica | semantica | procedimental",\n'
        '      "importancia": 1.0 a 5.0\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "CONVERSACIÓN:\n"
        f"{turnos_texto}\n"
    )

    with _consolidacion_lock:
        try:
            respuesta_raw = funcion_llm_ligera(prompt_extraccion)
            if not respuesta_raw:
                return False

            # Limpiar posible formato markdown en la respuesta
            texto_json = respuesta_raw.strip()
            if texto_json.startswith("```json"):
                texto_json = texto_json[7:]
            elif texto_json.startswith("```"):
                texto_json = texto_json[3:]
            if texto_json.endswith("```"):
                texto_json = texto_json[:-3]
            texto_json = texto_json.strip()

            datos = json.loads(texto_json)

            # Actualizar perfil si hay cambios
            updates = datos.get("perfil_updates", {})
            if isinstance(updates, dict):
                for k, v in updates.items():
                    if v is not None and v != "" and v != []:
                        # Si es lista (temas_interes), combinar sin duplicados
                        if isinstance(v, list) and k == "preferencias.temas_interes":
                            perfil = cargar_perfil()
                            existentes = set(perfil.get("preferencias", {}).get("temas_interes", []))
                            nuevos = list(existentes.union(v))
                            actualizar_perfil(k, nuevos)
                        else:
                            actualizar_perfil(k, v)

            # Indexar hechos nuevos
            hechos = datos.get("hechos", [])
            if isinstance(hechos, list):
                for h in hechos:
                    if isinstance(h, dict) and h.get("contenido"):
                        cat = h.get("categoria", "semantica")
                        imp = float(h.get("importancia", 3.0))
                        indexar_hecho(h["contenido"], categoria=cat, importancia=imp)

            return True
        except Exception as e:
            print(f"[RAG_MEMORIA] Error en consolidar_sesion_cognitiva: {e}")
            return False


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
    """Consolida los turnos pendientes y retira SOLO los consumidos. Usada por el idle worker y por el cierre."""
    turnos = tomar_turnos_pendientes()
    if not turnos:
        return False
    exito = consolidar_sesion_cognitiva("\n---\n".join(turnos), funcion_llm_ligera)
    if exito:
        retirar_turnos_consumidos(len(turnos))
    return exito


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
