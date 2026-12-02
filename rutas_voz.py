"""Rutas en lenguaje natural PARA LA VOZ. Módulo ligero (sin win32gui/wmi): lo usan control_sistema, gestor_archivos
y el limpiador del TTS. La ruta completa nunca se dice en voz alta: va a la terminal/log."""
import os

import pywintypes


def carpeta_conocida(clave: str) -> str:
    """Ruta real de Escritorio/Documentos/Descargas (respeta redirecciones como OneDrive)."""
    try:
        from win32com.shell import shell, shellcon
        csidl = {"desktop": shellcon.CSIDL_DESKTOPDIRECTORY, "docs": shellcon.CSIDL_PERSONAL}.get(clave)
        if csidl is not None:
            return shell.SHGetFolderPath(0, csidl, None, 0)
    except (ImportError, pywintypes.error, pywintypes.com_error) as e:
        print(f"[Carpetas: uso ruta por defecto del perfil]: {e}")
    base = os.path.expanduser("~")
    return os.path.join(base, {"desktop": "Desktop", "docs": "Documents", "downloads": "Downloads"}[clave])


def misma_ruta(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def describir_ubicacion(carpeta: str, resolver=carpeta_conocida) -> str:
    """Carpeta en lenguaje natural: 'en el escritorio', 'en Documentos', 'en Descargas' o 'en la carpeta X' (solo el
    nombre de la última carpeta). `resolver` devuelve la ruta real de 'desktop'/'docs'/'downloads'."""
    carpeta = (carpeta or "").strip()
    if not carpeta:
        return "en una carpeta desconocida"
    for clave, frase in (("desktop", "en el escritorio"), ("docs", "en Documentos"), ("downloads", "en Descargas")):
        if misma_ruta(carpeta, resolver(clave)):
            return frase
    norm = os.path.normpath(carpeta)
    nombre = os.path.basename(norm)
    if not nombre:   # raíz de unidad: 'C:\'
        return f"en la unidad {os.path.splitdrive(norm)[0].rstrip(':') or 'principal'}"
    return f"en la carpeta {nombre}"


def nombre_hablado(ruta: str) -> str:
    """Nombre del archivo sin extensión, para decirlo en voz alta ('quién soy 2.0.txt' -> 'quién soy 2.0')."""
    base = os.path.basename(os.path.normpath(ruta or ""))
    return os.path.splitext(base)[0] or base


def describir_archivo(ruta: str, resolver=carpeta_conocida) -> str:
    """'quién soy 2.0 en el escritorio': nombre sin extensión + ubicación natural. Sin rutas completas."""
    return f"{nombre_hablado(ruta)} {describir_ubicacion(os.path.dirname(os.path.normpath(ruta or '')), resolver)}"
