"""Rutas en lenguaje natural PARA LA VOZ. Módulo ligero (sin win32gui/wmi): lo usan control_sistema, gestor_archivos
y el limpiador del TTS. La ruta completa nunca se dice en voz alta: va a la terminal/log."""
import ntpath
import os
import re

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


# Ruta absoluta de Windows dentro de una frase: unidad + segmentos (con espacios permitidos si les sigue '\').
# El último segmento termina en su extensión ('quién soy 2.0.txt') o, si no la tiene, en el primer espacio.
# '(?<![A-Za-z0-9])' evita confundir 'https://...' con una unidad.
_SEG = r'[^\\/:*?"<>|\r\n]'
_RE_RUTA_ABSOLUTA = re.compile(
    r'(?P<en>\b[Ee]n\s+)?(?<![A-Za-z0-9])(?P<ruta>[A-Za-z]:[\\/](?:' + _SEG + r'+?[\\/])*'
    r'(?:' + _SEG + r'*?\.[A-Za-z0-9]{1,5}(?![A-Za-z0-9_]|\.[A-Za-z0-9])|[^\s\\/:*?"<>|]*))')
_PUNTUACION_FINAL = ".,;:!?)]»\"'"


def reemplazar_rutas_por_voz(texto: str, resolver=carpeta_conocida) -> str:
    r"""Red de seguridad del TTS: sustituye SOLO las rutas absolutas de Windows ('C:\Users\x\Desktop\notas.txt') por la
    ubicación en lenguaje natural ('en el escritorio, con el nombre notas'); una carpeta -> 'en la carpeta X'. Los nombres
    sueltos ('quien_soy.txt') no se tocan. Un 'en' justo antes se absorbe ('en C:\...' -> 'en el escritorio...')."""
    if not texto or ":" not in texto:
        return texto

    def _sub(m: re.Match) -> str:
        ruta, cola = m.group("ruta"), ""
        while ruta and ruta[-1] in _PUNTUACION_FINAL:
            cola, ruta = ruta[-1] + cola, ruta[:-1]
        if len(ruta) <= 3 and not os.path.basename(os.path.normpath(ruta)):   # 'C:\' a secas: la unidad
            frase = describir_ubicacion(ruta, resolver)
        elif re.search(r"\.[A-Za-z0-9]{1,5}$", os.path.basename(ruta.replace("/", "\\"))):
            frase = (f"{describir_ubicacion(ntpath.dirname(ruta), resolver)}, "
                     f"con el nombre {os.path.splitext(ntpath.basename(ruta))[0]}")
        else:
            frase = describir_ubicacion(ruta, resolver)
        return frase + cola

    return _RE_RUTA_ABSOLUTA.sub(_sub, texto)
