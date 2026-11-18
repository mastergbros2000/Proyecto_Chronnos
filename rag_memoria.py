import os
import json
import sqlite3
import threading
import time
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
_perfil_lock = threading.Lock()
_db_lock = threading.Lock()
_modelo_lock = threading.Lock()
_consolidacion_lock = threading.Lock()

# Variable global para lazy loading del modelo RAG
_modelo_embeddings = None

# Variables de control para Idle Worker y Sesión
_turnos_pendientes: List[str] = []
_ultimo_timestamp_actividad = time.time()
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
        "temas_interes": []
    },
    "proyectos_activos": [],
    "rutinas_detectadas": {}
}


def _asegurar_entorno_perfil() -> None:
    """Asegura la existencia de la carpeta .chronnos y su inclusión en .gitignore."""
    if not os.path.exists(CHRONNOS_DIR):
        os.makedirs(CHRONNOS_DIR, exist_ok=True)
    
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


def cargar_perfil() -> Dict[str, Any]:
    """Carga el perfil estructurado del usuario de forma thread-safe y cifrada."""
    _asegurar_entorno_perfil()
    inicializar_seguridad()
    with _perfil_lock:
        if not os.path.exists(PERFIL_PATH):
            guardar_json_cifrado(PERFIL_PATH, PERFIL_DEFAULT)
            return PERFIL_DEFAULT.copy()
        
        try:
            return cargar_json_cifrado(PERFIL_PATH, defecto=PERFIL_DEFAULT.copy())
        except Exception as e:
            print(f"[RAG_MEMORIA] Error al leer {PERFIL_PATH}: {e}. Retornando perfil por defecto.")
            return PERFIL_DEFAULT.copy()


def actualizar_perfil(clave: str, valor: Any) -> bool:
    """
    Actualiza una clave de primer nivel o anidada en el perfil de forma thread-safe y cifrada.
    Soporta notación por puntos: ej. 'identidad.nombre' o 'preferencias.navegador'.
    """
    _asegurar_entorno_perfil()
    inicializar_seguridad()
    with _perfil_lock:
        perfil = {}
        if os.path.exists(PERFIL_PATH):
            try:
                perfil = cargar_json_cifrado(PERFIL_PATH, defecto=PERFIL_DEFAULT.copy())
            except Exception:
                perfil = PERFIL_DEFAULT.copy()
        else:
            perfil = PERFIL_DEFAULT.copy()

        partes = clave.split(".")
        actual = perfil
        for parte in partes[:-1]:
            if parte not in actual or not isinstance(actual[parte], dict):
                actual[parte] = {}
            actual = actual[parte]
        
        actual[partes[-1]] = valor

        try:
            guardar_json_cifrado(PERFIL_PATH, perfil)
            return True
        except Exception as e:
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


def inicializar_rag():
    """
    Carga diferida (lazy loading) del modelo de embeddings en CPU a costo $0 USD,
    inicializa seguridad, asegura creación y migración de tablas a formato cifrado en SQLite.
    Retorna la instancia de SentenceTransformer.
    """
    global _modelo_embeddings
    inicializar_seguridad()
    _crear_tablas_si_no_existen()
    migrar_hechos_planos_a_cifrado()
    if _modelo_embeddings is None:
        with _modelo_lock:
            if _modelo_embeddings is None:
                try:
                    from sentence_transformers import SentenceTransformer
                    _modelo_embeddings = SentenceTransformer('all-MiniLM-L6-v2', device='cpu')
                except Exception as e:
                    print(f"[RAG_MEMORIA] Error al inicializar modelo de embeddings: {e}")
                    return None
    return _modelo_embeddings


def _calcular_embedding(texto: str) -> np.ndarray:
    """Calcula el vector float32 normalizado para el texto."""
    modelo = inicializar_rag()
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
                
                cursor.execute("""
                    INSERT INTO hechos_cognitivos (categoria, contenido, embedding, importancia, accesos, creado_en, ultimo_acceso, activo)
                    VALUES (?, ?, ?, ?, 1, ?, ?, 1);
                """, (categoria_limpia, contenido_cifrado, blob_nuevo, importancia_val, ahora_iso, ahora_iso))
                return cursor.lastrowid
        finally:
            conn.close()


def recuperar_contexto_relevante(consulta_usuario: str, top_k: int = 3, umbral: float = 0.35) -> List[Dict[str, Any]]:
    """
    Calcula similitud coseno vectorizada ponderada con Memory Decay (días de inactividad,
    importancia y frecuencia de accesos). Actualiza accesos y ultimo_acceso de los seleccionados.
    """
    vec_q = _calcular_embedding(consulta_usuario)
    ahora = datetime.now()

    with _db_lock:
        conn = _obtener_conexion_db()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id_hecho, categoria, contenido, embedding, importancia, accesos, ultimo_acceso
                FROM hechos_cognitivos
                WHERE activo = 1;
            """)
            filas = cursor.fetchall()
            if not filas:
                return []

            ids = []
            vecs = []
            metadatos = []

            for f in filas:
                ids.append(f["id_hecho"])
                vecs.append(np.frombuffer(f["embedding"], dtype=np.float32))
                metadatos.append({
                    "id_hecho": f["id_hecho"],
                    "categoria": f["categoria"],
                    "contenido": f["contenido"],
                    "importancia": float(f["importancia"]),
                    "accesos": int(f["accesos"]),
                    "ultimo_acceso": f["ultimo_acceso"]
                })

            matriz_vecs = np.vstack(vecs)
            similitudes = np.dot(matriz_vecs, vec_q)

            candidatos = []
            for i, sim in enumerate(similitudes):
                if sim < umbral:
                    continue
                meta = metadatos[i]
                
                try:
                    dt_ultimo = datetime.fromisoformat(meta["ultimo_acceso"])
                    dias_inactivo = max(0.0, (ahora - dt_ultimo).total_seconds() / 86400.0)
                except Exception:
                    dias_inactivo = 0.0

                factor_tiempo = np.exp(-0.05 * dias_inactivo)
                factor_importancia = 0.8 + (meta["importancia"] / 5.0) * 0.4
                factor_accesos = 1.0 + min(0.3, np.log1p(meta["accesos"]) * 0.1)

                score_final = float(sim * factor_tiempo * factor_importancia * factor_accesos)
                candidatos.append((score_final, float(sim), meta))

            candidatos.sort(key=lambda x: x[0], reverse=True)
            seleccionados = candidatos[:top_k]

            if seleccionados:
                ahora_iso = ahora.isoformat()
                with conn:
                    for _, _, meta in seleccionados:
                        conn.execute("""
                            UPDATE hechos_cognitivos
                            SET accesos = accesos + 1, ultimo_acceso = ?
                            WHERE id_hecho = ?;
                        """, (ahora_iso, meta["id_hecho"]))

            return [
                {
                    "id_hecho": meta["id_hecho"],
                    "categoria": meta["categoria"],
                    "contenido": descifrar_texto(meta["contenido"]),
                    "score_ponderado": round(score, 4),
                    "similitud_base": round(sim_base, 4)
                }
                for score, sim_base, meta in seleccionados
            ]
        finally:
            conn.close()


def formatear_memoria_para_prompt(consulta_usuario: str) -> str:
    """
    Devuelve un bloque de texto compacto con datos relevantes de perfil_usuario.json
    + los top_k hechos recuperados (o cadena vacía si no hay coincidencias).
    """
    perfil = cargar_perfil()
    hechos = recuperar_contexto_relevante(consulta_usuario, top_k=3, umbral=0.35)

    partes = []

    identidad = perfil.get("identidad", {})
    preferencias = perfil.get("preferencias", {})
    proyectos = perfil.get("proyectos_activos", [])

    detalles_perfil = []
    if identidad.get("nombre"):
        detalles_perfil.append(f"Usuario: {identidad['nombre']}")
    if identidad.get("trato"):
        detalles_perfil.append(f"Trato: {identidad['trato']}")
    if preferencias.get("navegador"):
        detalles_perfil.append(f"Navegador preferido: {preferencias['navegador']}")
    if proyectos:
        detalles_perfil.append(f"Proyectos activos: {', '.join(proyectos)}")

    if detalles_perfil:
        partes.append("[PERFIL DE USUARIO]:\n" + "\n".join(f"- {d}" for d in detalles_perfil))

    if hechos:
        lineas_hechos = [f"- [{h['categoria'].upper()}] {h['contenido']} (relevancia: {h['score_ponderado']})" for h in hechos]
        partes.append("[MEMORIA RELEVANTE (RAG)]:\n" + "\n".join(lineas_hechos))

    if not partes:
        return ""

    return "\n\n".join(partes)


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
    global _ultimo_timestamp_actividad, _turnos_pendientes
    _ultimo_timestamp_actividad = time.time()
    if turno_texto and turno_texto.strip():
        _turnos_pendientes.append(turno_texto.strip())


def _idle_worker_loop() -> None:
    """Loop en segundo plano que consolida la sesión tras 5 minutos de inactividad."""
    global _turnos_pendientes
    while True:
        time.sleep(30)
        ahora = time.time()
        inactividad_segundos = ahora - _ultimo_timestamp_actividad

        if inactividad_segundos >= 300 and _turnos_pendientes and _funcion_llm_registrada:
            texto_acumulado = "\n---\n".join(_turnos_pendientes)
            exito = consolidar_sesion_cognitiva(texto_acumulado, _funcion_llm_registrada)
            if exito:
                _turnos_pendientes.clear()


def iniciar_idle_worker(funcion_llm_ligera: Optional[Callable[[str], str]] = None) -> None:
    """Inicia el hilo daemon para el Idle Worker si no está activo."""
    global _idle_worker_iniciado, _funcion_llm_registrada
    if funcion_llm_ligera:
        _funcion_llm_registrada = funcion_llm_ligera

    if not _idle_worker_iniciado:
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

    _asegurar_entorno_perfil()
    with _perfil_lock:
        perfil = cargar_perfil()
        rutinas = perfil.get("rutinas_detectadas", {})
        rutinas[clave_rutina] = rutinas.get(clave_rutina, 0) + 1
        perfil["rutinas_detectadas"] = rutinas

        try:
            with open(PERFIL_PATH, "w", encoding="utf-8") as f:
                json.dump(perfil, f, indent=2, ensure_ascii=False)
        except Exception as e:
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
