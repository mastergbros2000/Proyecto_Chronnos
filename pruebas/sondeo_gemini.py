"""Sondeo de capacidades de los modelos de Gemini: ¿aceptan herramientas (function calling) e imágenes?

Hace UNA petición por modelo (6 en total) que combina una imagen roja de 32x32 y una herramienta de prueba. Las
peticiones pasan por la cuota local (cuota_gemini.py), así que cuentan en el contador y un 429 calibra el límite.
Imprime el resultado y la línea sugerida para MODELOS; no modifica ningún archivo. La clave se lee del .env sin mostrarla.

Uso:  .\\venv\\Scripts\\python.exe pruebas\\sondeo_gemini.py [modelo ...]
"""
import io
import os
import sys
import time
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from dotenv import load_dotenv  # noqa: E402
from google import genai  # noqa: E402
from google.genai import errors, types  # noqa: E402
from PIL import Image  # noqa: E402

import cuota_gemini as cg  # noqa: E402

load_dotenv(RAIZ / ".env")
PROMPT = ("Mira la imagen adjunta y llama a la herramienta registrar_color indicando en español el color dominante "
          "de la imagen. No respondas con texto: usa la herramienta.")


def registrar_color(color: str) -> str:
    """Registra el color dominante de una imagen. 'color' es el nombre del color en español."""
    return "ok"


def imagen_roja() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def sondear(cliente, cuota: cg.CuotaGemini, modelo: str) -> dict:
    if not cuota.reservar(modelo, max_espera_s=5.0):
        return {"modelo": modelo, "veredicto": "OMITIDO (cuota local agotada)", "herramientas": None, "imagen": None}
    config = types.GenerateContentConfig(
        tools=[registrar_color], automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
    contenido = [PROMPT, types.Part.from_bytes(data=imagen_roja(), mime_type="image/png")]
    t0 = time.monotonic()
    try:
        r = cliente.models.generate_content(model=modelo, contents=contenido, config=config)
    except errors.APIError as e:
        dt = time.monotonic() - t0
        msg = str(e).lower()
        if e.code == 429:
            cuota.calibrar_429(modelo, e)
            return {"modelo": modelo, "veredicto": f"429 cuota agotada ({dt:.1f} s): {str(e)[:140]}", "herramientas": None, "imagen": None}
        if e.code == 404:
            return {"modelo": modelo, "veredicto": f"NO DISPONIBLE (404): {str(e)[:120]}", "herramientas": None, "imagen": None}
        herr = False if any(k in msg for k in ("function", "tool")) else None
        img = False if any(k in msg for k in ("image", "modalit", "mime", "inline_data")) else None
        return {"modelo": modelo, "veredicto": f"ERROR {e.code} ({dt:.1f} s): {str(e)[:160]}", "herramientas": herr, "imagen": img}
    dt = time.monotonic() - t0
    llamadas = getattr(r, "function_calls", None) or []
    if llamadas:
        color = str((llamadas[0].args or {}).get("color", "")).lower()
        vio = any(k in color for k in ("rojo", "red", "roja"))
        return {"modelo": modelo, "veredicto": f"OK ({dt:.1f} s): llamó {llamadas[0].name}(color={color!r})",
                "herramientas": True, "imagen": True if vio else None}
    try:
        texto = (r.text or "")[:80]
    except (AttributeError, ValueError):
        texto = ""
    return {"modelo": modelo, "veredicto": f"SIN LLAMADA a herramienta ({dt:.1f} s); texto={texto!r}", "herramientas": None,
            "imagen": True if "roj" in texto.lower() else None}


def main():
    clave = os.getenv("GOOGLE_API_KEY")
    if not clave:
        raise SystemExit("Falta GOOGLE_API_KEY en el .env")
    modelos = sys.argv[1:] or list(cg.MODELOS)
    cliente = genai.Client(api_key=clave, http_options=types.HttpOptions(timeout=30000))
    cuota = cg.CuotaGemini()
    resultados = []
    for m in modelos:
        print(f"-> {m} ...", flush=True)
        res = sondear(cliente, cuota, m)
        resultados.append(res)
        print(f"   {res['veredicto']}", flush=True)
    print("\nResumen (herramientas / imagen; None = no concluyente):")
    for r in resultados:
        print(f"  {r['modelo']:<24} herramientas={r['herramientas']}  imagen={r['imagen']}")


if __name__ == "__main__":
    main()
