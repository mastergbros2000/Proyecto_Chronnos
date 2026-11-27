"""
Módulo de Persistencia Relacional SQLite - Proyecto Chronnos
Fase 4 (Parte 2): Almacenamiento relacional entre sesiones con volcado
asíncrono (Lazy Flush), autodiagnóstico, respaldos rotativos y Payload Pruning.
"""

import os
import sys
import json
import shutil
import sqlite3
import threading
import uuid
from datetime import datetime
from typing import List, Dict, Any, Optional

from seguridad_memoria import (
    inicializar_seguridad,
    cifrar_texto,
    descifrar_texto,
    cifrar_bytes,
    descifrar_bytes,
    PREFIX as PREFIX_ENC
)

# Directorio base del proyecto y carpeta aislada de datos
DIR_PROYECTO = os.path.dirname(os.path.abspath(__file__))
DIR_CHRONNOS_DATA = os.path.join(DIR_PROYECTO, ".chronnos")
DIR_BACKUPS = os.path.join(DIR_CHRONNOS_DATA, "backups")
RUTA_BD = os.path.join(DIR_CHRONNOS_DATA, "chronnos_memoria.db")

# Umbral de truncado para payloads pesados de herramientas (Payload Pruning)
MAX_PAYLOAD_CARACTERES = 1500
MAX_BACKUPS_ROTATIVOS = 5

# Cerrojo global para operaciones de escritura concurrentes
_lock_db = threading.Lock()


def _asegurar_directorios():
    """Crea los directorios .chronnos/ y .chronnos/backups/ si no existen."""
    os.makedirs(DIR_CHRONNOS_DATA, exist_ok=True)
    os.makedirs(DIR_BACKUPS, exist_ok=True)


def _obtener_conexion() -> sqlite3.Connection:
    """Crea una conexión SQLite configurada con WAL, claves foráneas y timeout anti-bloqueo."""
    conn = sqlite3.connect(RUTA_BD, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.row_factory = sqlite3.Row
    return conn


def _truncar_payload(texto: str) -> str:
    """
    Payload Pruning: Recorta salidas de herramientas o metadatos que excedan
    el umbral configurable, preservando un resumen legible.
    """
    if not texto or len(texto) <= MAX_PAYLOAD_CARACTERES:
        return texto
    mitad = MAX_PAYLOAD_CARACTERES // 2
    return (
        texto[:mitad]
        + f"\n\n[... TRUNCADO: {len(texto) - MAX_PAYLOAD_CARACTERES} caracteres omitidos para optimizar almacenamiento ...]\n\n"
        + texto[-mitad:]
    )


def migrar_turnos_planos_a_cifrado() -> int:
    """
    Cifra de forma idempotente cualquier registro en la tabla turnos
    cuyos campos texto o herramientas_json no tengan el prefijo ENC_DPAPI_V1:.
    Retorna el número de registros actualizados.
    """
    inicializar_seguridad()
    turnos_migrados = 0
    with _lock_db:
        try:
            conn = _obtener_conexion()
            cursor = conn.cursor()
            cursor.execute("SELECT id_turno, texto, herramientas_json FROM turnos;")
            filas = cursor.fetchall()
            a_actualizar = []
            for f in filas:
                id_t = f["id_turno"]
                txt = f["texto"]
                h_json = f["herramientas_json"]
                modificado = False

                nuevo_txt = txt
                if txt and not txt.startswith(PREFIX_ENC):
                    nuevo_txt = cifrar_texto(txt)
                    modificado = True

                nuevo_h_json = h_json
                if h_json and not h_json.startswith(PREFIX_ENC):
                    nuevo_h_json = cifrar_texto(h_json)
                    modificado = True

                if modificado:
                    a_actualizar.append((nuevo_txt, nuevo_h_json, id_t))

            if a_actualizar:
                with conn:
                    cursor.executemany(
                        "UPDATE turnos SET texto = ?, herramientas_json = ? WHERE id_turno = ?;",
                        a_actualizar
                    )
                turnos_migrados = len(a_actualizar)
                print(f"[Persistencia SQLite: {turnos_migrados} turnos antiguos migrados a formato cifrado]")
            conn.close()
        except Exception as e:
            print(f"[Persistencia SQLite: Error al migrar turnos a cifrado -> {e}]")
    return turnos_migrados


def inicializar_db() -> bool:
    """
    Inicializa la base de datos SQLite: crea directorios, aplica PRAGMAs,
    crea tablas e índices, y ejecuta autodiagnóstico con PRAGMA quick_check.
    Si se detecta corrupción, renombra el archivo dañado y restaura el último backup válido.
    Asegura inicialización criptográfica y migra turnos antiguos de forma idempotente.
    """
    _asegurar_directorios()
    inicializar_seguridad()

    # Autodiagnóstico: verificar integridad si la base ya existe
    if os.path.exists(RUTA_BD):
        try:
            conn_check = sqlite3.connect(RUTA_BD, timeout=5.0)
            resultado_check = conn_check.execute("PRAGMA quick_check;").fetchone()
            conn_check.close()
            if resultado_check and resultado_check[0] != "ok":
                raise sqlite3.DatabaseError(f"Integridad comprometida: {resultado_check[0]}")
            print("[Persistencia SQLite: Autodiagnóstico PRAGMA quick_check -> OK]")
        except (sqlite3.DatabaseError, sqlite3.OperationalError) as e:
            print(f"[Persistencia SQLite: ⚠ Base de datos corrupta detectada -> {e}]")
            _restaurar_desde_backup()

    # Crear/abrir la base y aplicar el esquema
    try:
        conn = _obtener_conexion()
        cursor = conn.cursor()

        # Tabla de sesiones conversacionales
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sesiones (
                id_sesion       TEXT PRIMARY KEY,
                fecha_inicio    TEXT NOT NULL,
                fecha_fin       TEXT,
                total_turnos    INTEGER DEFAULT 0,
                resumen_topico  TEXT,
                metadatos_json  TEXT
            );
        """)

        # Tabla de turnos individuales con claves foráneas
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS turnos (
                id_turno         INTEGER PRIMARY KEY AUTOINCREMENT,
                id_sesion        TEXT NOT NULL,
                rol              TEXT NOT NULL,
                texto            TEXT,
                herramientas_json TEXT,
                timestamp        TEXT NOT NULL,
                duracion_ms      REAL,
                metadatos_json   TEXT,
                FOREIGN KEY (id_sesion) REFERENCES sesiones(id_sesion) ON DELETE CASCADE
            );
        """)

        # Índices explícitos para acelerar consultas históricas
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_turnos_sesion ON turnos(id_sesion);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_turnos_timestamp ON turnos(timestamp);")

        conn.commit()
        conn.close()
        print(f"[Persistencia SQLite: Base de datos inicializada correctamente en {RUTA_BD}]")
        
        # Migración idempotente de turnos existentes a cifrado
        migrar_turnos_planos_a_cifrado()
        return True

    except Exception as e:
        print(f"[Persistencia SQLite: Error crítico al inicializar -> {e}]")
        return False


def _restaurar_desde_backup():
    """
    Renombra el archivo de BD corrupto con sufijo _corrupta_TIMESTAMP y
    restaura la copia de seguridad más reciente disponible en .chronnos/backups/
    (soporta backups cifrados .db.enc o .db convencionales).
    """
    timestamp_err = datetime.now().strftime("%Y%m%d_%H%M%S")
    ruta_corrupta = os.path.join(DIR_CHRONNOS_DATA, f"chronnos_memoria_corrupta_{timestamp_err}.db")

    try:
        if os.path.exists(RUTA_BD):
            shutil.move(RUTA_BD, ruta_corrupta)
            # Mover también archivos WAL y SHM asociados
            for sufijo in ["-wal", "-shm"]:
                ruta_extra = RUTA_BD + sufijo
                if os.path.exists(ruta_extra):
                    shutil.move(ruta_extra, ruta_corrupta + sufijo)
            print(f"[Persistencia SQLite: Archivo corrupto renombrado a {os.path.basename(ruta_corrupta)}]")
    except OSError as e:
        print(f"[Persistencia SQLite: Error al renombrar archivo corrupto -> {e}]")

    # Buscar el backup más reciente (.db.enc o .db)
    backups = _listar_backups_ordenados()
    if backups:
        ultimo_backup = backups[0]
        try:
            if ultimo_backup.endswith(".db.enc"):
                with open(ultimo_backup, "rb") as f_enc:
                    bytes_cifrados = f_enc.read()
                bytes_descifrados = descifrar_bytes(bytes_cifrados)
                with open(RUTA_BD, "wb") as f_out:
                    f_out.write(bytes_descifrados)
            else:
                shutil.copy2(ultimo_backup, RUTA_BD)
            print(f"[Persistencia SQLite: Restaurado desde backup {os.path.basename(ultimo_backup)}]")
        except Exception as e:
            print(f"[Persistencia SQLite: Error al restaurar backup -> {e}]")
    else:
        print("[Persistencia SQLite: No hay backups disponibles. Se creará una nueva base de datos vacía.]")


def _listar_backups_ordenados() -> List[str]:
    """Devuelve la lista de archivos de backup (.db.enc o .db) ordenados del más reciente al más antiguo."""
    if not os.path.exists(DIR_BACKUPS):
        return []
    archivos = [
        os.path.join(DIR_BACKUPS, f) for f in os.listdir(DIR_BACKUPS)
        if f.startswith("memoria_backup_") and (f.endswith(".db.enc") or f.endswith(".db"))
    ]
    archivos.sort(key=os.path.getmtime, reverse=True)
    return archivos


def generar_respaldo_rotativo() -> str:
    """
    Genera un respaldo atómico de la base de datos usando VACUUM INTO en archivo temporal,
    lee sus bytes, los cifra con cifrar_bytes() guardándolos como memoria_backup_YYYYMMDD_HHMMSS.db.enc,
    y elimina inmediatamente el archivo temporal sin cifrar.
    Mantiene únicamente los últimos MAX_BACKUPS_ROTATIVOS archivos de backup (.db.enc o .db).
    Retorna la ruta del respaldo generado o cadena vacía si falla.
    """
    _asegurar_directorios()
    inicializar_seguridad()

    if not os.path.exists(RUTA_BD):
        print("[Persistencia SQLite: No hay base de datos para respaldar.]")
        return ""

    timestamp_backup = datetime.now().strftime("%Y%m%d_%H%M%S")
    nombre_backup_enc = f"memoria_backup_{timestamp_backup}.db.enc"
    ruta_backup_enc = os.path.join(DIR_BACKUPS, nombre_backup_enc)
    ruta_temp_raw = os.path.join(DIR_BACKUPS, f"temp_{timestamp_backup}.tmp.db")

    with _lock_db:
        try:
            conn = _obtener_conexion()
            conn.execute(f"VACUUM INTO '{ruta_temp_raw}';")
            conn.close()
        except Exception as e:
            print(f"[Persistencia SQLite: VACUUM INTO falló, intentando copia temporal -> {e}]")
            try:
                shutil.copy2(RUTA_BD, ruta_temp_raw)
            except OSError as e2:
                print(f"[Persistencia SQLite: Respaldo fallido completamente -> {e2}]")
                return ""

        # Cifrar archivo temporal a .db.enc y eliminar el temporal raw
        try:
            with open(ruta_temp_raw, "rb") as f_in:
                datos_raw = f_in.read()
            
            datos_cifrados = cifrar_bytes(datos_raw)
            with open(ruta_backup_enc, "wb") as f_out:
                f_out.write(datos_cifrados)
            
            print(f"[Persistencia SQLite: Respaldo rotativo cifrado generado -> {nombre_backup_enc}]")
        except Exception as e_cifrado:
            print(f"[Persistencia SQLite: Error al cifrar respaldo temporal -> {e_cifrado}]")
            ruta_backup_enc = ""
        finally:
            # Asegurar eliminación inmediata del temporal sin cifrar en Windows
            if os.path.exists(ruta_temp_raw):
                try:
                    os.remove(ruta_temp_raw)
                except OSError as e_rm:
                    print(f"[Persistencia SQLite: Advertencia al eliminar temporal {ruta_temp_raw} -> {e_rm}]")

    # Purga de backups antiguos: conservar solo los MAX_BACKUPS_ROTATIVOS más recientes
    backups = _listar_backups_ordenados()
    if len(backups) > MAX_BACKUPS_ROTATIVOS:
        for backup_viejo in backups[MAX_BACKUPS_ROTATIVOS:]:
            try:
                os.remove(backup_viejo)
                print(f"[Persistencia SQLite: Backup antiguo purgado -> {os.path.basename(backup_viejo)}]")
            except OSError as e:
                print(f"[Persistencia SQLite: Error al purgar backup antiguo -> {e}]")

    return ruta_backup_enc


def crear_sesion(metadatos: Optional[Dict[str, Any]] = None) -> str:
    """
    Crea un nuevo registro de sesión activa en SQLite y devuelve su UUID.
    """
    id_sesion = str(uuid.uuid4())
    fecha_inicio = datetime.now().isoformat()
    metadatos_str = json.dumps(metadatos, ensure_ascii=False) if metadatos else None

    with _lock_db:
        try:
            conn = _obtener_conexion()
            conn.execute(
                "INSERT INTO sesiones (id_sesion, fecha_inicio, metadatos_json) VALUES (?, ?, ?);",
                (id_sesion, fecha_inicio, metadatos_str)
            )
            conn.commit()
            conn.close()
            print(f"[Persistencia SQLite: Nueva sesión creada -> {id_sesion[:12]}...]")
        except Exception as e:
            print(f"[Persistencia SQLite: Error al crear sesión -> {e}]")
            return ""

    return id_sesion


def cerrar_sesion(id_sesion: str, resumen: Optional[str] = None):
    """
    Marca la sesión como finalizada, registra la hora de cierre y opcionalmente un resumen temático.
    """
    if not id_sesion:
        return

    fecha_fin = datetime.now().isoformat()
    with _lock_db:
        try:
            conn = _obtener_conexion()
            conn.execute(
                "UPDATE sesiones SET fecha_fin = ?, resumen_topico = ? WHERE id_sesion = ?;",
                (fecha_fin, resumen, id_sesion)
            )
            conn.commit()
            conn.close()
            print(f"[Persistencia SQLite: Sesión cerrada -> {id_sesion[:12]}...]")
        except Exception as e:
            print(f"[Persistencia SQLite: Error al cerrar sesión -> {e}]")


def volcar_buffer_a_sqlite(id_sesion: str, buffer_ram) -> int:
    """
    Volcado Asíncrono (Lazy Flush): Transfiere los turnos acumulados en la RAM
    (BufferMemoriaCortoPlazo) hacia SQLite dentro de una transacción atómica.
    Aplica Payload Pruning a las salidas de herramientas pesadas.
    Retorna la cantidad de turnos volcados exitosamente.
    """
    if not id_sesion:
        print("[Persistencia SQLite: No se puede volcar sin un id_sesion válido.]")
        return 0

    # Obtener una copia instantánea de los turnos del buffer
    try:
        with buffer_ram._lock:
            turnos_snapshot = [t.a_dict() for t in buffer_ram._turnos]
    except AttributeError:
        print("[Persistencia SQLite: El buffer proporcionado no tiene la estructura esperada.]")
        return 0

    if not turnos_snapshot:
        print("[Persistencia SQLite: Buffer vacío, nada que volcar.]")
        return 0

    turnos_volcados = 0
    turnos_para_fts = []
    inicializar_seguridad()
    with _lock_db:
        try:
            conn = _obtener_conexion()
            cursor = conn.cursor()
            cursor.execute("BEGIN TRANSACTION;")

            for turno in turnos_snapshot:
                texto_limpio = turno.get("texto", "")
                herramientas = turno.get("herramientas", [])
                metadatos = turno.get("metadatos", {})
                rol = turno.get("rol", "user")

                # Payload Pruning: truncar salidas de herramientas pesadas
                if rol == "tool":
                    texto_limpio = _truncar_payload(texto_limpio)

                herramientas_str = None
                if herramientas:
                    try:
                        dump_herramientas = json.dumps(herramientas, ensure_ascii=False)
                        herramientas_str = _truncar_payload(dump_herramientas)
                    except (TypeError, ValueError) as e:
                        herramientas_str = f"[Error de serialización: {e}]"

                metadatos_str = None
                if metadatos:
                    try:
                        dump_metadatos = json.dumps(metadatos, ensure_ascii=False)
                        metadatos_str = _truncar_payload(dump_metadatos)
                    except (TypeError, ValueError):
                        metadatos_str = None

                # Cifrado de texto y herramientas_json antes de persistir
                texto_cifrado = cifrar_texto(texto_limpio) if texto_limpio else texto_limpio
                herramientas_cifradas = cifrar_texto(herramientas_str) if herramientas_str else None

                cursor.execute(
                    """INSERT INTO turnos
                       (id_sesion, rol, texto, herramientas_json, timestamp, metadatos_json)
                       VALUES (?, ?, ?, ?, ?, ?);""",
                    (
                        id_sesion,
                        rol,
                        texto_cifrado,
                        herramientas_cifradas,
                        turno.get("timestamp", datetime.now().isoformat()),
                        metadatos_str
                    )
                )
                if rol in ("user", "assistant") and texto_limpio and len(texto_limpio) >= 15:
                    turnos_para_fts.append({
                        "id_turno": cursor.lastrowid,
                        "rol": rol,
                        "texto": texto_limpio
                    })
                turnos_volcados += 1

            # Actualizar el contador de turnos totales en la sesión
            cursor.execute(
                "UPDATE sesiones SET total_turnos = total_turnos + ? WHERE id_sesion = ?;",
                (turnos_volcados, id_sesion)
            )

            conn.commit()
            conn.close()
            print(f"[Persistencia SQLite: Volcado exitoso de {turnos_volcados} turnos a sesión {id_sesion[:12]}...]")

        except Exception as e:
            print(f"[Persistencia SQLite: Error durante volcado a SQLite -> {e}]")
            try:
                conn.rollback()
                conn.close()
            except Exception:
                pass
            turnos_para_fts = []

    if turnos_para_fts:
        try:
            from rag_memoria import sincronizar_turnos_fts
            sincronizar_turnos_fts(turnos_para_fts)
        except Exception:
            pass

    return turnos_volcados


def obtener_historial_sesion(id_sesion: str) -> List[Dict[str, Any]]:
    """
    Recupera todos los turnos almacenados en SQLite para una sesión específica,
    ordenados cronológicamente, descifrando los campos protegidos.
    """
    if not id_sesion:
        return []

    inicializar_seguridad()
    with _lock_db:
        try:
            conn = _obtener_conexion()
            cursor = conn.execute(
                "SELECT * FROM turnos WHERE id_sesion = ? ORDER BY timestamp ASC;",
                (id_sesion,)
            )
            filas = cursor.fetchall()
            conn.close()

            resultado = []
            for fila in filas:
                registro = dict(fila)
                # Descifrar texto y herramientas_json si existen
                if registro.get("texto"):
                    registro["texto"] = descifrar_texto(registro["texto"])
                
                if registro.get("herramientas_json"):
                    descifrado_h = descifrar_texto(registro["herramientas_json"])
                    try:
                        registro["herramientas_json"] = json.loads(descifrado_h)
                    except (json.JSONDecodeError, TypeError):
                        registro["herramientas_json"] = descifrado_h

                if registro.get("metadatos_json"):
                    try:
                        registro["metadatos_json"] = json.loads(registro["metadatos_json"])
                    except (json.JSONDecodeError, TypeError):
                        pass

                resultado.append(registro)

            return resultado

        except Exception as e:
            print(f"[Persistencia SQLite: Error al obtener historial de sesión -> {e}]")
            return []


def obtener_ultimas_sesiones(limite: int = 5) -> List[Dict[str, Any]]:
    """
    Consulta las últimas N sesiones registradas, ordenadas de la más reciente a la más antigua.
    """
    with _lock_db:
        try:
            conn = _obtener_conexion()
            cursor = conn.execute(
                "SELECT * FROM sesiones ORDER BY fecha_inicio DESC LIMIT ?;",
                (limite,)
            )
            filas = cursor.fetchall()
            conn.close()

            resultado = []
            for fila in filas:
                registro = dict(fila)
                if registro.get("metadatos_json"):
                    try:
                        registro["metadatos_json"] = json.loads(registro["metadatos_json"])
                    except (json.JSONDecodeError, TypeError):
                        pass
                resultado.append(registro)

            return resultado

        except Exception as e:
            print(f"[Persistencia SQLite: Error al obtener últimas sesiones -> {e}]")
            return []
