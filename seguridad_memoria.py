# -*- coding: utf-8 -*-
"""seguridad_memoria.py

Módulo de cifrado/descifrado para Chronnos usando DPAPI de Windows y Fernet.

- La clave maestra Fernet se guarda protegida con DPAPI en ``.chronnos/.master_key.dpapi``.
- Todas las operaciones son *thread‑safe* (un único ``threading.Lock``).
- Los valores en texto o bytes cifrados llevan el prefijo ``ENC_DPAPI_V1:``.
- Funciones auxiliares para JSON cifrado y migración de datos en texto plano.

Cumple con la regla 9 de ``.antigravityrules``: si la clave ya existe y está protegida, se reutiliza sin volver a generar.
"""

import os
import json
import base64
import threading
import ctypes
from ctypes import wintypes
from typing import Any, Dict

from cryptography.fernet import Fernet

# ---------------------------------------------------------------------------
# Constantes y estado global
# ---------------------------------------------------------------------------
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
CHRONNOS_DIR = os.path.join(BASE_DIR, ".chronnos")
MASTER_KEY_PATH = os.path.join(CHRONNOS_DIR, ".master_key.dpapi")
_LOCK = threading.Lock()
_FERNET: Fernet | None = None
PREFIX = "ENC_DPAPI_V1:"

# ---------------------------------------------------------------------------
# Helpers DPAPI (wrappers around CryptProtectData / CryptUnprotectData)
# ---------------------------------------------------------------------------
class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

def _bytes_to_blob(data: bytes) -> DATA_BLOB:
    buf = (ctypes.c_byte * len(data)).from_buffer_copy(data)
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))

def _blob_to_bytes(blob: DATA_BLOB) -> bytes:
    size = blob.cbData
    ptr = blob.pbData
    return ctypes.string_at(ptr, size)

def _protect(data: bytes) -> bytes:
    """Protege *data* con DPAPI (usuario actual, sin descripción)."""
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    blob_in = _bytes_to_blob(data)
    blob_out = DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    ):
        raise OSError('CryptProtectData failed')
    protected = _blob_to_bytes(blob_out)
    # Liberar memoria asignada por DPAPI
    kernel32.LocalFree(blob_out.pbData)
    return protected

def _unprotect(data: bytes) -> bytes:
    """Desprotege datos previamente cifrados con DPAPI."""
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    blob_in = _bytes_to_blob(data)
    blob_out = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(blob_out),
    ):
        raise OSError('CryptUnprotectData failed')
    unprotected = _blob_to_bytes(blob_out)
    kernel32.LocalFree(blob_out.pbData)
    return unprotected

# ---------------------------------------------------------------------------
# Preparación del entorno (.chronnos y .gitignore)
# ---------------------------------------------------------------------------
def _asegurar_entorno() -> None:
    """Crea la carpeta ``.chronnos`` y garantiza que esté en ``.gitignore``.
    No escribe nada si ya existe.
    """
    os.makedirs(CHRONNOS_DIR, exist_ok=True)
    gitignore_path = os.path.join(BASE_DIR, ".gitignore")
    entry = ".chronnos/"
    if os.path.isfile(gitignore_path):
        with open(gitignore_path, "r", encoding="utf-8") as f:
            lines = [ln.strip() for ln in f.readlines()]
        if entry not in lines:
            with open(gitignore_path, "a", encoding="utf-8") as f:
                f.write(f"\n# Chronnos datos locales\n{entry}\n")
    else:
        # Si no hay .gitignore, lo creamos con la entrada mínima.
        with open(gitignore_path, "w", encoding="utf-8") as f:
            f.write(f"# Chronnos datos locales\n{entry}\n")

# ---------------------------------------------------------------------------
# API pública
# ---------------------------------------------------------------------------
def inicializar_seguridad() -> None:
    """Inicializa el cifrado.
    - Si no existe la clave maestra, la crea, la protege con DPAPI y la guarda.
    - Si ya existe, la lee y la descifra.
    La instancia global ``_FERNET`` queda preparada para su uso.
    Idempotente y barata: si la clave ya está cargada sale de inmediato. Antes cada llamada (cargar_perfil,
    actualizar_perfil, indexar_hecho, el RAG de CADA turno...) volvía a descifrar la clave con DPAPI y a tocar el disco.
    """
    global _FERNET
    if _FERNET is not None:
        return
    with _LOCK:
        if _FERNET is not None:   # otro hilo la cargó mientras esperábamos el cerrojo
            return
        _asegurar_entorno()
        if not os.path.isfile(MASTER_KEY_PATH):
            # Generar nueva clave Fernet y protegerla
            raw_key = Fernet.generate_key()  # bytes, base64 url‑safe
            protected = _protect(raw_key)
            with open(MASTER_KEY_PATH, "wb") as f:
                f.write(protected)
        else:
            with open(MASTER_KEY_PATH, "rb") as f:
                protected = f.read()
            raw_key = _unprotect(protected)
        _FERNET = Fernet(raw_key)

def _ensure_initialized() -> None:
    if _FERNET is None:
        raise RuntimeError("seguridad_memoria no inicializada: llame a inicializar_seguridad() primero")

# ---------------------------------------------------------------------------
# Cifrado / Descifrado de textos y bytes
# ---------------------------------------------------------------------------
def cifrar_texto(texto: str) -> str:
    """Devuelve el texto cifrado con prefijo ``PREFIX``.
    Si ``texto`` ya está cifrado (empieza con ``PREFIX``) o está vacío, se devuelve tal cual.
    """
    if not texto or texto.startswith(PREFIX):
        return texto
    _ensure_initialized()
    encrypted = _FERNET.encrypt(texto.encode())
    # Fernet devuelve bytes en base64, lo convertimos a str
    return PREFIX + encrypted.decode()

def descifrar_texto(valor: str) -> str:
    """Descifra un texto que empezó con ``PREFIX``. Si no tiene prefijo, lo devuelve sin cambios."""
    if not valor.startswith(PREFIX):
        return valor
    _ensure_initialized()
    enc_bytes = valor[len(PREFIX) :].encode()
    decrypted = _FERNET.decrypt(enc_bytes)
    return decrypted.decode()

def cifrar_bytes(data: bytes) -> bytes:
    """Cifra bytes y devuelve ``PREFIX`` + base64‑string como *bytes*.
    Mantiene idempotencia.
    """
    if not data:
        return data
    # Si ya tiene prefijo, el valor será str, no bytes – tratamos como ya cifrado.
    try:
        txt = data.decode()
        if txt.startswith(PREFIX):
            return data
    except Exception:
        pass
    _ensure_initialized()
    encrypted = _FERNET.encrypt(data)
    return (PREFIX + encrypted.decode()).encode()

def descifrar_bytes(valor: bytes) -> bytes:
    """Descifra bytes con prefijo ``PREFIX``; si no lo tiene, los devuelve tal cual."""
    try:
        txt = valor.decode()
    except Exception:
        return valor
    if not txt.startswith(PREFIX):
        return valor
    _ensure_initialized()
    enc = txt[len(PREFIX) :].encode()
    return _FERNET.decrypt(enc)

# ---------------------------------------------------------------------------
# JSON cifrado (almacenamiento persistente)
# ---------------------------------------------------------------------------
def guardar_json_cifrado(ruta: str, datos: Dict[str, Any]) -> None:
    """Guarda ``datos`` como JSON cifrado en ``ruta``.
    - Se escribe primero a un archivo temporal y luego se reemplaza atomícamente.
    - Si el directorio no existe, se crea.
    """
    _ensure_initialized()
    texto = json.dumps(datos, ensure_ascii=False, indent=2)
    valor_cifrado = cifrar_texto(texto)
    dir_name = os.path.dirname(ruta)
    if dir_name:
        os.makedirs(dir_name, exist_ok=True)
    tmp_path = ruta + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(valor_cifrado)
    os.replace(tmp_path, ruta)

def cargar_json_cifrado(ruta: str, defecto: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Carga un JSON previamente cifrado.
    - Si el archivo no existe, devuelve ``defecto`` (o `{}` si es ``None``).
    - Si el contenido no lleva prefijo, se asume JSON plano, se cifra y sobrescribe (migración).
    """
    if not os.path.isfile(ruta):
        return defecto or {}
    with open(ruta, "r", encoding="utf-8") as f:
        contenido = f.read()
    if contenido.startswith(PREFIX):
        texto = descifrar_texto(contenido)
        return json.loads(texto)
    # Migración: texto plano → cifrado
    try:
        datos = json.loads(contenido)
    except json.JSONDecodeError:
        # Si no es JSON válido, devolvemos defecto
        return defecto or {}
    guardar_json_cifrado(ruta, datos)
    return datos

# ---------------------------------------------------------------------------
# Utilidades auxiliares (para pruebas rápidas)
# ---------------------------------------------------------------------------
def _demo() -> None:
    """Ejecuta una demostración rápida cuando el módulo se ejecuta directamente."""
    inicializar_seguridad()
    txt = "texto de prueba"
    enc = cifrar_texto(txt)
    print("Cifrado:", enc)
    dec = descifrar_texto(enc)
    print("Descifrado:", dec)
    assert dec == txt
    # JSON demo
    demo_path = os.path.join(CHRONNOS_DIR, "demo.json.enc")
    data = {"hola": 123, "lista": [1, 2, 3]}
    guardar_json_cifrado(demo_path, data)
    rec = cargar_json_cifrado(demo_path)
    print("JSON cargado:", rec)
    assert rec == data

if __name__ == "__main__":
    _demo()
