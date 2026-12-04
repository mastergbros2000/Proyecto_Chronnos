"""
Pruebas automáticas del flujo de cierre/guardado del Bloc de notas clásico (Windows 10). Sin voz.

  Nivel 1 (determinista, segundos): clasificador de frases, parser de nombre/carpeta, extracción de destino
                                    y truncado del buffer. No usa LLM ni ventanas. No importa cerebro.py
                                    (tarda ~1 min por sentence-transformers): extrae las funciones por AST.
  Nivel 2 (integración, ~10-15 min): abre un Bloc de notas real, llama a procesar_respuesta_texto() con el
                                    comando de cierre y luego con la respuesta, y verifica el estado REAL
                                    (ventana, archivos, contenido del documento, pulsaciones de teclado).

Uso (desde la raíz del proyecto, con el venv):
  .\\venv\\Scripts\\python.exe pruebas\\pruebas_guardado.py              # nivel 1 y nivel 2
  .\\venv\\Scripts\\python.exe pruebas\\pruebas_guardado.py --nivel 1
  .\\venv\\Scripts\\python.exe pruebas\\pruebas_guardado.py --nivel 2
  .\\venv\\Scripts\\python.exe pruebas\\pruebas_guardado.py --caso 4      # solo el caso 4 del nivel 2

Seguridad: los archivos de prueba llevan el prefijo "_prueba_chronnos_". El script solo borra archivos que él
mismo creó (si uno ya existía, aborta ese caso sin tocarlo). Al terminar, aunque falle o se interrumpa,
cierra los Bloc de notas que abrió y borra lo que creó. No toques teclado ni ratón durante el nivel 2.
"""
import argparse
import ast
import ctypes
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

PREFIJO = "_prueba_chronnos_"
TIMEOUT_CASO_S = 60
TEXTO_BASE = "Texto de prueba de Chronnos 123"
FRASE_CERRAR = "cierra el bloc de notas"
DIR_RESULTADOS = RAIZ / "pruebas" / "resultados"
SONDEO_DIALOGO_S = 3.0       # diagnóstico: tras «cierra el bloc de notas», cuánto se vigila el diálogo
SONDEO_INTERVALO_S = 0.1
ETIQUETAS_SONDEO = ("4", "6")  # casos donde se muestrean las ventanas del proceso tras cada clic
ESPERAR_DIALOGO = True       # --respuesta-inmediata lo pone en False: solo una foto instantánea, sin esperar

for _flujo in (sys.stdout, sys.stderr):
    try:
        _flujo.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError) as _e:
        print(f"[aviso] no se pudo reconfigurar la codificación de la consola: {_e}")


def log(msg: str):
    """Progreso en la consola real (aunque stdout esté capturado durante el nivel 2)."""
    print(msg, file=sys.__stdout__, flush=True)


# =========================================================================
# Utilidades de resultados
# =========================================================================

def fila(n, caso, res, detalle, t):
    return {"n": str(n), "caso": caso, "res": res, "detalle": detalle, "t": t}


def formatear_tabla(filas: list[dict], ancho_detalle: int | None = 95) -> str:
    cab = ("N.º", "Caso", "Resultado", "Tiempo(s)", "Detalle")
    datos = []
    for f in filas:
        det = f["detalle"].replace("\n", " ")
        if ancho_detalle and len(det) > ancho_detalle:
            det = det[:ancho_detalle - 1] + "…"
        datos.append((f["n"], f["caso"], f["res"], f"{f['t']:.1f}", det))
    anchos = [max(len(str(x[i])) for x in [cab] + datos) for i in range(5)]
    def linea(v):
        return " | ".join(str(v[i]).ljust(anchos[i]) for i in range(5))
    sep = "-+-".join("-" * a for a in anchos)
    return "\n".join([linea(cab), sep] + [linea(d) for d in datos])


# =========================================================================
# NIVEL 1: clasificador, parser y truncado (sin LLM, sin ventanas)
# =========================================================================

_UNIDADES = ["cero", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve", "diez", "once",
             "doce", "trece", "catorce", "quince", "dieciseis", "diecisiete", "dieciocho", "diecinueve", "veinte",
             "veintiuno", "veintidos", "veintitres", "veinticuatro", "veinticinco", "veintiseis", "veintisiete",
             "veintiocho", "veintinueve"]
_DECENAS = {3: "treinta", 4: "cuarenta", 5: "cincuenta", 6: "sesenta", 7: "setenta", 8: "ochenta", 9: "noventa"}
_CENTENAS = {1: "ciento", 2: "doscientos", 3: "trescientos", 4: "cuatrocientos", 5: "quinientos", 6: "seiscientos",
             7: "setecientos", 8: "ochocientos", 9: "novecientos"}


def numero_en_palabras(n: int) -> str:
    """0-999 en español sin tildes ('ciento cuarenta y cuatro'). Suficiente para validar respuestas de aritmética."""
    if n == 100:
        return "cien"
    c, r = divmod(n, 100)
    partes = [_CENTENAS[c]] if c else []
    if r < 30:
        if r or not c:
            partes.append(_UNIDADES[r])
    else:
        d, u = divmod(r, 10)
        partes.append(_DECENAS[d] + (f" y {_UNIDADES[u]}" if u else ""))
    return " ".join(partes)


def respuesta_contiene_numero(texto: str, n: int) -> bool:
    """¿La respuesta da el número n? Acepta cifras ('144', '144.', '1.44' no) y palabras ('Ciento cuarenta y cuatro',
    con o sin tildes/mayúsculas). No acepta 1440 ni 'ciento cuarenta' (n más largo o más corto)."""
    t = "".join(c for c in unicodedata.normalize("NFD", (texto or "").lower()) if unicodedata.category(c) != "Mn")
    if re.search(rf"(?<![\d.,]){n}(?![\d]|[.,]\d)", t):
        return True
    palabras = numero_en_palabras(n)
    return re.search(rf"(?<!\w){re.escape(palabras)}(?!\w)", re.sub(r"\s+", " ", t)) is not None


CASOS_NUMERO = [  # (respuesta, n, esperado)
    ("Doce por doce es ciento cuarenta y cuatro", 144, True),
    ("Ciento cuarenta y cuatro.", 144, True),
    ("12 por 12 son 144, ¿algo más?", 144, True),
    ("144", 144, True),
    ("Es 1440", 144, False),
    ("Doce por doce es ciento cuarenta", 144, False),
    ("Es ciento cuarenta y cinco", 144, False),
    ("no sé", 144, False),
]


def _cargar_funciones_cerebro() -> dict:
    """Extrae por AST las funciones puras de cerebro.py (importarlo entero tarda ~1 min)."""
    src = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
    quiero = {"_sin_tildes", "_tipo_verbo_guardado", "_clasificar_confirmacion_guardado",
              "_extraer_destino_guardado", "_NEGADORES_GUARDADO", "_RELLENO_GUARDADO", "VENTANA_NEGACION",
              "_enrutar_guardado_pendiente", "_partir_en_oraciones", "_extraer_oracion_lista",
              "_RE_ORDEN_CICLO_VIDA", "_es_orden_ciclo_vida", "_registrar_ruta_accion",
              "_ejecutar_herramienta_individual", "_ejecutar_react", "_es_resultado_fallido",
              "_clave_llamada", "_MARCAS_FALLO_HERRAMIENTA", "HERRAMIENTAS_CON_EFECTO",
              "_detectar_imitacion", "_corregir_imitacion", "_verificar_stream", "MENSAJE_ACCION_NO_REALIZADA",
              "_RESPALDO_CERRAR", "_RESPALDO_GUARDAR", "_RESPALDO_BORRAR", "_RESPALDO_ABRIR", "_RESPALDO_ESCRIBIR",
              "_AFIRMACIONES_ACCION", "_RE_PREGUNTA_GUARDADO", "_RE_CONSULTA_PASADA",
              "_ULTIMA_ACCION_RUTA", "_RE_DONDE_GUARDASTE", "_responder_donde_guardaste",
              "_registrar_turno_conversacional",   # usado por _verificar_stream (historial + cola de consolidación)
              "HERRAMIENTAS_MEMORIA", "_RESPALDO_RECORDAR", "_RESPALDO_OLVIDAR",
              "_invalidar_referente", "_RESPALDO_CORREGIR",
              "_modo_memoria_turno", "_herramienta_permitida_en_turno", "_preguntar_accion_bloqueada"}   # usados por _ejecutar_react / _AFIRMACIONES_ACCION
    from PIL import Image   # solo para evaluar la anotación de _ejecutar_herramienta_individual
    ns = {"re": re, "unicodedata": unicodedata, "Image": Image, "_frase_usuario_actual": "", "json": json,
          "notificar_actividad": lambda texto="": None}   # la cola de consolidación no se prueba aquí
    for nodo in ast.parse(src).body:
        nombre = getattr(nodo, "name", None)
        if nombre is None and isinstance(nodo, ast.Assign) and isinstance(nodo.targets[0], ast.Name):
            nombre = nodo.targets[0].id
        if nombre in quiero:
            exec(compile(ast.Module([nodo], []), "cerebro.py", "exec"), ns)
    faltan = quiero - set(ns)
    if faltan:
        raise RuntimeError(f"No se encontraron en cerebro.py: {sorted(faltan)}")
    return ns


# Frases -> acción esperada (21 casos previos + las frases de los casos del nivel 2).
CASOS_CLASIFICADOR = {
    "eh no guardes": "descartar", "descarta los": "descartar", "guárdalos en el escritorio": "guardar",
    "cancélalo, no quiero guardarlo": "cancelar", "no quiero guardarlo": "descartar",
    "no hace falta guardarlo": "descartar", "no es necesario guardar": "descartar", "no lo guardes": "descartar",
    "guárdalo": "guardar", "sí": "guardar", "no": "descartar", "no gracias": "descartar", "cancelar": "cancelar",
    "no guardar": "descartar", "sin guardar": "descartar", "no, guárdalo": "guardar", "hola qué tal": None,
    "descártalo y guárdalo": None, "no lo descartes": None, "bórralo": "descartar", "desecha los cambios": "descartar",
    # frases de los casos del nivel 2
    "guárdalo en el escritorio como quien soy": "guardar", "mmm no sé": None,
    "quien soy": None, "informe": None,
    # variantes extra
    "cancela": "cancelar", "no canceles": None, "no, descártalo": "descartar", "guárdalo y cancela": "cancelar",
}

CASOS_DESTINO = {  # frase -> ¿se extrae destino?
    "guárdalo": False, "guárdalos": False, "sí": False,
    "guárdalos en el escritorio": True, "guárdalo en el escritorio como quien soy": True,
    "guárdalo con el nombre informe": True, r"guárdalo en C:\temp\x.txt": True,
}


def _nivel1_regla_descarte(filas: list[dict], cs, k: int) -> int:
    """Regla: ninguna ruta descarta cambios sin confirmación explícita del usuario, y con una confirmación
    abierta no se envían teclas. Determinista: se sustituyen temporalmente las funciones que tocan ventanas
    (se restauran siempre) y se registra qué se habría pulsado."""
    estado = {"abierta": True, "acciones": [], "teclas": []}
    guardado = {n: getattr(cs, n) for n in ("_actuar_en_dialogo", "_ventana_sigue_abierta", "_buscar_dialogo_guardado")}
    guardado_teclas = {n: getattr(cs.pyautogui, n) for n in ("press", "hotkey")}

    def actuar_falso(clave):
        estado["acciones"].append(clave)
        estado["abierta"] = False        # simula que el diálogo se cerró y la ventana con él
        return cs._leer_pendiente(), None

    def hay_pendiente():
        estado["abierta"] = True
        estado["acciones"].clear()
        cs._fijar_pendiente(1, 1, "Documento de prueba")

    pruebas = []
    try:
        cs._actuar_en_dialogo = actuar_falso
        cs._ventana_sigue_abierta = lambda h: estado["abierta"]
        cs._buscar_dialogo_guardado = lambda h, p: 999
        cs.pyautogui.press = lambda *a, **kw: estado["teclas"].append(("press", a))
        cs.pyautogui.hotkey = lambda *a, **kw: estado["teclas"].append(("hotkey", a))

        hay_pendiente()
        cs._DESCARTE_AUTORIZADO_TS = 0.0
        r = cs.resolver_confirmacion_cierre("descartar")
        pruebas.append(("descartar SIN autorización del usuario se rechaza y no pulsa nada",
                        "No descarto" in r and not estado["acciones"], f"acciones={estado['acciones']} r={r[:70]}"))

        hay_pendiente(); cs.autorizar_descarte_por_usuario()
        r = cs.resolver_confirmacion_cierre("no guardar")
        pruebas.append(("descartar CON autorización del usuario pulsa 'descartar' una vez",
                        estado["acciones"] == ["descartar"], f"acciones={estado['acciones']} r={r[:70]}"))

        hay_pendiente()
        r = cs.resolver_confirmacion_cierre("descartar")
        pruebas.append(("la autorización es de un solo uso (segundo descarte se rechaza)",
                        "No descarto" in r and not estado["acciones"], f"acciones={estado['acciones']}"))

        hay_pendiente(); cs.autorizar_descarte_por_usuario(); cs._DESCARTE_AUTORIZADO_TS -= 60
        r = cs.resolver_confirmacion_cierre("descartar")
        pruebas.append(("autorización caducada (60 s) se rechaza",
                        "No descarto" in r and not estado["acciones"], f"acciones={estado['acciones']}"))

        hay_pendiente()
        estado["teclas"].clear()
        r1, r2 = cs.presionar_tecla("n"), cs.escribir_texto("hola")
        pruebas.append(("con confirmación abierta, presionar_tecla/escribir_texto no envían teclas",
                        "No pulso" in r1 and "No escribo" in r2 and not estado["teclas"], f"teclas={estado['teclas']}"))

        cs._limpiar_pendiente(); estado["teclas"].clear()
        cs.presionar_tecla("shift")
        pruebas.append(("sin confirmación pendiente, presionar_tecla sigue funcionando",
                        estado["teclas"] == [("press", ("shift",))], f"teclas={estado['teclas']}"))
    finally:
        for n, f in guardado.items():
            setattr(cs, n, f)
        for n, f in guardado_teclas.items():
            setattr(cs.pyautogui, n, f)
        cs._limpiar_pendiente()
        cs._DESCARTE_AUTORIZADO_TS = 0.0

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_espera_guardar_como(filas: list[dict], cs, k: int) -> int:
    """Tras pulsar 'Guardar' se espera hasta ~3 s a 'Guardar como' (antes 2.5 s: falso 'sigue abierta' en frío)
    y, si no aparece, el estado pendiente NO se pierde. Determinista: ventanas simuladas, restauradas siempre."""
    nombres = ("_actuar_en_dialogo", "_ventana_sigue_abierta", "_buscar_guardar_como", "_completar_guardar_como")
    original = {n: getattr(cs, n) for n in nombres}
    inicio = {"t": 0.0, "aparece_en": 0.0}   # aparece_en < 0 -> nunca

    def actuar(clave):
        p = cs._leer_pendiente()
        p["dialogo"] = 5
        return p, None

    def guardar_como(hwnd, pid, excluir=()):
        a = inicio["aparece_en"]
        return 77 if a >= 0 and time.time() - inicio["t"] >= a else 0

    pruebas = []
    try:
        cs._actuar_en_dialogo = actuar
        cs._ventana_sigue_abierta = lambda h: True
        cs._buscar_guardar_como = guardar_como
        cs._completar_guardar_como = lambda pend, destino: "COMPLETADO"

        for etiqueta, aparece, esperado in (("'Guardar como' aparece a los 2.7 s (antes se rendía a 2.5 s)", 2.7, "COMPLETADO"),
                                            ("'Guardar como' nunca aparece: no se pierde el pendiente", -1.0, "Sigue pendiente")):
            cs._fijar_pendiente(1, 1, "Documento de prueba")
            inicio["t"], inicio["aparece_en"] = time.time(), aparece
            t0 = time.time()
            r = cs.guardar_y_cerrar("x")
            dt = time.time() - t0
            if aparece >= 0:
                ok = esperado in r and aparece <= dt < aparece + 0.6
                det = f"tardó {dt:.1f} s r={r[:60]}"
            else:
                ok = (esperado in r and cs.estado_guardado_pendiente() == "confirmar" and 2.9 <= dt < 4.0
                      and "ventana sigue abierta" in r)
                det = f"tardó {dt:.1f} s pendiente={cs.estado_guardado_pendiente()} r={r[:60]}"
            pruebas.append((etiqueta, ok, det))
    finally:
        for n, f in original.items():
            setattr(cs, n, f)
        cs._limpiar_pendiente()

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_guardar_como_tardio(filas: list[dict], cs, k: int) -> int:
    """Caso 4 en vivo: 'Guardar como' aparece DESPUÉS de la espera (durante el reintento). No se debe pulsar
    'Guardar' sobre él (nombre vacío). Con una confirmación real (sin cuadro de nombre) sí se pulsa, una vez."""
    nombres = ("_buscar_guardar_como", "_esperar_dialogo", "_pulsar_boton", "_es_guardar_como", "_esperar_valor",
               "_otras_ventanas_visibles", "_tiene_cambios_sin_guardar", "_describir_ventanas", "_ESPERA_GUARDAR_COMO_S")
    original = {n: getattr(cs, n) for n in nombres}
    original_post = cs.win32gui.PostMessage
    estado = {"tarde": False, "clics": [], "wm_close": 0}
    pruebas = []

    def esperar_dialogo(hwnd, pid, *a, **kw):
        estado["tarde"] = estado["tarde"] or estado["modo"] == "tarde"   # 'Guardar como' llega mientras se espera
        return 88

    def buscar(hwnd, pid, excluir=()):
        return 77 if (estado["tarde"] or estado["clics"]) and 88 not in excluir else 0

    try:
        cs._ESPERA_GUARDAR_COMO_S = 0.2
        cs._otras_ventanas_visibles = lambda h, p, excluir=(): []
        cs._tiene_cambios_sin_guardar = lambda h: True
        cs._describir_ventanas = lambda h, p: "ninguna"
        cs._esperar_dialogo = esperar_dialogo
        cs._buscar_guardar_como = buscar
        cs._es_guardar_como = lambda d: d == 88 and estado["modo"] == "tarde"
        cs._pulsar_boton = lambda d, clave: estado["clics"].append((d, clave)) or "ok"
        cs.win32gui.PostMessage = lambda *a: estado.__setitem__("wm_close", estado["wm_close"] + 1)

        for etiqueta, modo in (("'Guardar como' aparece tarde: no se pulsa 'Guardar' sobre él", "tarde"),
                               ("confirmación real (sin cuadro de nombre): se pulsa 'Guardar' una vez", "real")):
            estado.update(tarde=False, clics=[], wm_close=0, modo=modo)
            dlg, _ = cs._localizar_guardar_como({"hwnd": 1, "pid": 1})
            if modo == "tarde":
                ok = dlg == 77 and estado["clics"] == []
            else:
                # tras el clic en la confirmación el diálogo aparece: se simula activándolo al pulsar
                ok = estado["clics"] == [(88, "guardar")] and estado["wm_close"] == 1
            pruebas.append((etiqueta, ok, f"dlg={dlg} clics={estado['clics']} WM_CLOSE={estado['wm_close']}"))
    finally:
        cs.win32gui.PostMessage = original_post
        for n, f in original.items():
            setattr(cs, n, f)

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_guardar_sin_titulo(filas: list[dict], cs, k: int) -> int:
    """Caso 4 en vivo: «guárdalos en el escritorio» (carpeta sin nombre) con 'Guardar como' sin aparecer aún.
    Antes el pendiente quedaba en 'confirmar' ('No te entendí' al decir el nombre). Ahora pasa a 'nombre' con la
    carpeta fijada, y el diálogo se localiza (con espera y un reintento) al llegar el nombre. Ventanas simuladas;
    la carpeta 'Escritorio' se sustituye por una temporal y se borra lo creado."""
    carpeta_tmp = tempfile.gettempdir()
    ruta_creada = os.path.join(carpeta_tmp, PREFIJO + "l1_sin_titulo.txt")
    nombres = ("_actuar_en_dialogo", "_ventana_sigue_abierta", "_buscar_guardar_como", "_otras_ventanas_visibles",
               "_tiene_cambios_sin_guardar", "_esperar_dialogo", "_pulsar_boton", "_editor_nombre",
               "_leer_texto_control", "_carpeta_conocida", "_describir_ventanas", "_es_edit_una_linea",
               "_ESPERA_DIALOGO_S", "_ESPERA_GUARDAR_COMO_S")
    original = {n: getattr(cs, n) for n in nombres}
    sm_orig, pm_orig, ic_orig = cs.win32gui.SendMessage, cs.win32gui.PostMessage, cs.win32gui.IsChild
    e = {"aparece": False, "cierres": 0, "texto": "", "ventanas": []}

    def actuar(clave):
        p = cs._leer_pendiente()
        p["dialogo"] = 5
        return p, None

    def pulsar(dlg, clave):
        if dlg == 88 and clave == "guardar":      # 'Guardar' de 'Guardar como': crea el archivo (simulado)
            Path(e.get("crear") or ruta_creada).write_text("x", encoding="utf-8")
        if dlg == 55 and clave == "guardar":      # 'Guardar' de la confirmación reenviada: ahora sí abre 'Guardar como'
            e["aparece"] = True
        return "ok"

    def post(h, msg, w, l):
        if msg == cs.win32con.WM_CLOSE:
            e["cierres"] += 1                     # el reintento reenvía el cierre; la confirmación (55) se simula aparte

    def sendmsg(h, msg, w, l):
        if msg == cs.win32con.WM_SETTEXT:
            e["texto"] = l

    def preparar(aparece_tras_reintento: bool, ventanas=()):
        e.update(aparece=not aparece_tras_reintento, cierres=0, texto="", ventanas=list(ventanas))
        cs._fijar_pendiente(1, 1, "*Sin título: Bloc de notas")

    pruebas = []
    try:
        cs._actuar_en_dialogo = actuar
        cs._ventana_sigue_abierta = lambda h: True
        cs._buscar_guardar_como = lambda h, p, excluir=(): 88 if e["aparece"] else 0
        cs._otras_ventanas_visibles = lambda h, p, excluir=(): list(e["ventanas"])
        cs._tiene_cambios_sin_guardar = lambda h: True
        cs._esperar_dialogo = lambda h, p, max_s=3.0, intervalo=0.1: 55
        cs._pulsar_boton = pulsar
        cs._editor_nombre = lambda d: 9
        cs._leer_texto_control = lambda h: e["texto"]
        cs._carpeta_conocida = lambda clave: carpeta_tmp
        cs._describir_ventanas = lambda h, p: "Desconocida 'Raro'"
        cs._es_edit_una_linea = lambda h: True
        cs._ESPERA_DIALOGO_S = 0.3
        cs._ESPERA_GUARDAR_COMO_S = 0.3
        cs.win32gui.SendMessage, cs.win32gui.PostMessage = sendmsg, post
        cs.win32gui.IsChild = lambda padre, hijo: False

        # 1) Caso 4: carpeta sin nombre, 'Guardar como' aún no visible tras el clic -> pregunta el nombre (fase 'nombre').
        preparar(aparece_tras_reintento=False)
        e["aparece"] = False
        r = cs.guardar_y_cerrar("guárdalos en el escritorio")
        p = cs._leer_pendiente() or {}
        pruebas.append(("carpeta sin nombre y 'Guardar como' aún no visible: pasa a fase 'nombre' con la carpeta",
                        "con qué nombre" in r.lower() and p.get("fase") == "nombre" and p.get("carpeta") == carpeta_tmp
                        and carpeta_tmp not in r and r.endswith("en el escritorio?"),
                        f"fase={p.get('fase')} carpeta={p.get('carpeta')} r={r[:60]}"))

        # 2) Llega el nombre y 'Guardar como' ya aparece: se completa con la ruta completa (sin 'No te entendí').
        e["aparece"] = True
        r = cs.guardar_y_cerrar(PREFIJO + "l1_sin_titulo")
        pruebas.append(("al llegar el nombre localiza 'Guardar como' y guarda con la carpeta fijada",
                        r == f"He guardado el documento {PREFIJO}l1_sin_titulo en el escritorio."   # el 'escritorio' simulado es %TEMP%
                        and carpeta_tmp not in r
                        and os.path.normcase(e["texto"]) == os.path.normcase(os.path.normpath(ruta_creada))
                        and cs.estado_guardado_pendiente() is None,
                        f"r={r[:70]} texto={e['texto'][-40:]}"))
        if os.path.isfile(ruta_creada):
            os.remove(ruta_creada)

        # 3) 'Guardar como' no aparece y no hay otras ventanas: UN reintento (WM_CLOSE + Guardar) y entonces sí.
        preparar(aparece_tras_reintento=True)
        r = cs.guardar_y_cerrar(f"en el escritorio como {PREFIJO}l1_sin_titulo")
        pruebas.append(("sin 'Guardar como' ni otras ventanas: un único reintento (WM_CLOSE + Guardar) y guarda",
                        r.startswith("He guardado el documento ") and carpeta_tmp not in r and e["cierres"] == 1,
                        f"cierres={e['cierres']} r={r[:60]}"))
        if os.path.isfile(ruta_creada):
            os.remove(ruta_creada)

        # 4) Hay una ventana que no se reconoce: NO se reenvía nada, se limpia el pendiente y se describen las ventanas.
        preparar(aparece_tras_reintento=False, ventanas=[123])
        e["aparece"] = False
        r = cs.guardar_y_cerrar(f"en el escritorio como {PREFIJO}l1_sin_titulo")
        pruebas.append(("ventana no reconocida: no reenvía cierre, describe las ventanas y no deja el estado atrapado",
                        "No apareció" in r and "Desconocida 'Raro'" in r and e["cierres"] == 0
                        and cs.estado_guardado_pendiente() is None, f"cierres={e['cierres']} r={r[:80]}"))

        # 5) Un documento CON nombre sigue el camino anterior (no pasa a 'nombre'): conserva el pendiente en 'confirmar'.
        cs._fijar_pendiente(1, 1, "notas.txt - Bloc de notas")
        e.update(aparece=False, ventanas=[])
        r = cs.guardar_y_cerrar()
        pruebas.append(("documento con nombre y sin 'Guardar como': sigue pendiente en 'confirmar' (camino anterior)",
                        cs.estado_guardado_pendiente() == "confirmar" and "sigue abierta" in r, r[:70]))

        # 6) Detección de documento sin título.
        casos = {"*Sin título: Bloc de notas": True, "Sin título - Bloc de notas": True, "*Untitled - Notepad": True,
                 "notas.txt - Bloc de notas": False, "*informe.txt: Bloc de notas": False}
        malos = {t: cs._es_sin_titulo(t) for t, esp in casos.items() if cs._es_sin_titulo(t) != esp}
        pruebas.append(("_es_sin_titulo distingue documentos sin nombre", not malos, f"errores={malos}"))

        # 7) Punto 4: 'quién soy 2.0' ya no cuenta '.0' como extensión; y si la app añade .txt por su cuenta,
        #    se verifica con y sin .txt y se reporta la ruta que REALMENTE existe.
        nombre_raro = PREFIJO + "l1_ext.docx"          # extensión conocida: se respeta; la app «añade» .txt
        real_esperada = os.path.normpath(os.path.join(carpeta_tmp, nombre_raro + ".txt"))
        e["crear"] = real_esperada
        preparar(aparece_tras_reintento=False)
        e["aparece"] = True
        r = cs.guardar_y_cerrar(f"en el escritorio como {nombre_raro}")
        pruebas.append(("la app añadió .txt por su cuenta: reporta la ruta que existe (con .txt) y no un falso error",
                        r == f"He guardado el documento {nombre_raro} en el escritorio."
                        and cs.obtener_ultima_ruta_guardada() == real_esperada, f"r={r[-70:]}"))
        if os.path.isfile(real_esperada):
            os.remove(real_esperada)
        e["crear"] = None
        ruta_pedida = os.path.normpath(os.path.join(carpeta_tmp, PREFIJO + "l1_nada.docx"))
        preparar(aparece_tras_reintento=False)
        e["aparece"] = True
        cs._fijar_pendiente(1, 1, "*Sin título: Bloc de notas")
        e["crear"] = os.path.join(carpeta_tmp, PREFIJO + "otro_nombre.txt")   # la app guarda con OTRO nombre: no se acepta
        r = cs.guardar_y_cerrar(f"en el escritorio como {PREFIJO}l1_nada.docx")
        pruebas.append(("si no existe ni la ruta pedida ni con .txt: avisa de verdad que no la encuentra",
                        "no encuentro el archivo" in r and carpeta_tmp not in r, f"r={r[:90]}"))
        if os.path.isfile(e["crear"]):
            os.remove(e["crear"])
        e["crear"] = None
    finally:
        for n, f in original.items():
            setattr(cs, n, f)
        cs.win32gui.SendMessage, cs.win32gui.PostMessage, cs.win32gui.IsChild = sm_orig, pm_orig, ic_orig
        cs._limpiar_pendiente()
        if os.path.isfile(ruta_creada):
            os.remove(ruta_creada)

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_exclusion_documento(filas: list[dict], cs, k: int) -> int:
    """WM_SETTEXT jamás debe escribir la ruta en el DOCUMENTO. Con una tabla de ventanas simulada se verifica que el
    reconocimiento de 'Guardar como' excluye la ventana principal, otras ventanas de documento del mismo proceso
    (misma clase), otros procesos y todo Edit multilínea; y que la última defensa antes de escribir lo impide."""
    ES_ML = cs.win32con.ES_MULTILINE
    vent = {10: {"cls": "Notepad", "pid": 5, "edits": [(110, "")]},    # ventana principal (documento)
            11: {"cls": "Notepad", "pid": 5, "edits": [(111, "")]},    # otro documento del mismo proceso
            12: {"cls": "#32770", "pid": 5, "edits": [(112, "")]},     # 'Guardar como' (Edit de una línea, id 1001)
            13: {"cls": "Notepad", "pid": 9, "edits": [(113, "")]}}    # otro proceso
    estilos = {110: ES_ML, 111: ES_ML, 112: 0, 113: ES_ML}
    ids = {110: 15, 111: 15, 112: 1001, 113: 15}
    g, p = cs.win32gui, cs.win32process
    nombres_gui = ("EnumWindows", "IsWindowVisible", "GetClassName", "GetWindowLong", "GetDlgCtrlID", "GetParent",
                   "IsChild", "SendMessage")
    orig_gui = {n: getattr(g, n) for n in nombres_gui}
    orig_pid = p.GetWindowThreadProcessId
    orig_cs = {n: getattr(cs, n) for n in ("_hijos_clase", "_visible", "_editor_nombre", "_carpeta_conocida")}
    escrito = []
    pruebas = []
    try:
        g.EnumWindows = lambda cb, x: [cb(h, x) for h in list(vent)]
        g.IsWindowVisible = lambda h: True
        g.GetClassName = lambda h: vent[h]["cls"] if h in vent else "Edit"
        g.GetWindowLong = lambda h, i: estilos.get(h, 0)
        g.GetDlgCtrlID = lambda h: ids.get(h, 0)
        g.GetParent = lambda h: h - 100
        g.IsChild = lambda padre, hijo: False
        g.SendMessage = lambda h, m, w, l: escrito.append((h, m, l))
        p.GetWindowThreadProcessId = lambda h: (0, vent[h]["pid"])
        cs._hijos_clase = lambda d, clase: list(vent[d]["edits"]) if clase == "Edit" and d in vent else []

        pruebas.append(("reconoce 'Guardar como' (12) y no la principal (10), ni otro documento (11), ni otro proceso (13)",
                        cs._buscar_guardar_como(10, 5) == 12, f"obtenido={cs._buscar_guardar_como(10, 5)}"))
        guardado = vent.pop(12)
        pruebas.append(("sin 'Guardar como': NO toma la ventana principal ni otro documento del mismo proceso (devuelve 0)",
                        cs._buscar_guardar_como(10, 5) == 0, f"obtenido={cs._buscar_guardar_como(10, 5)}"))
        vent[12] = guardado
        ids[110] = 1001   # aunque el Edit del documento tuviera el id 1001, al ser multilínea no sirve como nombre
        pruebas.append(("_editor_nombre rechaza el Edit multilínea del documento (aun con id 1001) y elige el de una línea",
                        cs._editor_nombre(10) == 0 and cs._editor_nombre(11) == 0 and cs._editor_nombre(12) == 112,
                        f"principal={cs._editor_nombre(10)} otro={cs._editor_nombre(11)} guardar_como={cs._editor_nombre(12)}"))

        # Última defensa en _completar_guardar_como: aunque _editor_nombre devolviera un control del documento.
        cs._visible = lambda h: True
        cs._carpeta_conocida = lambda clave: tempfile.gettempdir()
        for etiqueta, edit, es_hijo in (("Edit hijo de la ventana del documento", 110, True),
                                        ("Edit multilínea aunque no sea hijo", 111, False)):
            escrito.clear()
            cs._editor_nombre = lambda d, _e=edit: _e
            g.IsChild = lambda padre, hijo, _h=es_hijo: _h
            cs._fijar_pendiente(10, 5, "*Sin título: Bloc de notas", fase="nombre", dialogo=12)
            r = cs._completar_guardar_como(cs._leer_pendiente(), "prueba")
            pruebas.append((f"última defensa: no escribe la ruta si el cuadro es {etiqueta}",
                            "pertenece al documento" in r and not any(m == cs.win32con.WM_SETTEXT for _h, m, _l in escrito),
                            f"escrituras={[(h, m) for h, m, _l in escrito]} r={r[:60]}"))
    finally:
        for n, f in orig_gui.items():
            setattr(g, n, f)
        p.GetWindowThreadProcessId = orig_pid
        for n, f in orig_cs.items():
            setattr(cs, n, f)
        cs._limpiar_pendiente()

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_donde_guardaste(filas: list[dict], cs, ns: dict, k: int) -> int:
    """«¿dónde guardaste ese archivo?» se responde desde el registro, sin LLM; sin registro (o tras solo abrir
    un archivo) no se inventa nada y la frase sigue al camino normal (None)."""
    ns["describir_ubicacion"], ns["nombre_hablado"], ns["os"] = cs.describir_ubicacion, cs.nombre_hablado, os
    reg, resp = ns["_ULTIMA_ACCION_RUTA"], ns["_responder_donde_guardaste"]
    escritorio = cs._carpeta_conocida("desktop")
    original = dict(reg)
    pruebas = []
    try:
        reg.update(verbo="", ruta="")
        pruebas.append(("sin registro: None (sigue al camino normal)", resp("¿dónde guardaste ese archivo?") is None, ""))
        reg.update(verbo="Guardé el documento", ruta=os.path.join(escritorio, "_prueba_quien_soy.txt"))
        r = resp("¿dónde guardaste ese archivo?") or ""
        pruebas.append(("responde nombre y ubicación natural", "_prueba_quien_soy" in r and "en el escritorio" in r
                        and ".txt" not in r and "\\" not in r, r))
        pruebas.append(("frase distinta no se intercepta", resp("¿dónde está mi casa?") is None, ""))
        reg.update(verbo="Abrí el archivo")
        pruebas.append(("tras solo abrir un archivo: None", resp("¿dónde guardaste ese archivo?") is None, ""))
    finally:
        reg.update(original)
    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_resumen_peticiones(filas: list[dict], k: int) -> int:
    """El resumen del nivel 2 resta antes de después por modelo y ante cambio de día cuenta el día nuevo entero."""
    pruebas = []
    r = _resumen_peticiones({"m1": ("2026-12-02", 10), "m2": ("2026-12-02", 5)},
                            {"m1": ("2026-12-02", 14), "m2": ("2026-12-02", 5), "m3": ("2026-12-02", 0)})
    pruebas.append(("resumen: resta por modelo y omite los sin uso", "m1: 4" in r and "m2" not in r and "total: 4" in r, r))
    r = _resumen_peticiones({"m1": ("2026-12-01", 99)}, {"m1": ("2026-12-02", 3)})
    pruebas.append(("resumen: cambio de día cuenta el nuevo entero", "m1: 3" in r, r))
    r = _resumen_peticiones({"m1": ("2026-12-02", 1)}, {"m1": ("2026-12-02", 1)})
    pruebas.append(("resumen: sin peticiones lo dice", "ninguna" in r, r))
    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle.replace("\n", " | "), 0.0))
    return k


def _nivel1_enrutador(filas: list[dict], cs, ns: dict, k: int) -> int:
    """Con un guardado pendiente la siguiente frase va al flujo de guardado y NO al LLM (enrutador real de
    cerebro.py extraído por AST, conectado a control_sistema con ventanas simuladas)."""
    for n in ("estado_guardado_pendiente", "pendiente_obsoleto", "resolver_confirmacion_cierre",
              "autorizar_descarte_por_usuario", "cancelar_pendiente_por_orden", "cancelar_cierre_automatico",
              "registrar_frase_no_entendida", "reiniciar_frases_no_entendidas", "MAX_FRASES_NO_ENTENDIDAS",
              "PREGUNTA_GUARDADO", "obtener_ultima_ruta_guardada", "describir_ubicacion", "nombre_hablado"):
        ns[n] = getattr(cs, n)
    ns["os"] = os
    ns.setdefault("agregar_turno_asistente", lambda texto, **kw: None)   # el enrutador ahora anota la ruta guardada
    enrutar =ns["_enrutar_guardado_pendiente"]
    estado = {"abierta": True, "acciones": [], "guardar": []}
    original = {n: getattr(cs, n) for n in ("_actuar_en_dialogo", "_ventana_sigue_abierta", "guardar_y_cerrar")}

    def actuar(clave):
        estado["acciones"].append(clave)
        if clave == "descartar":
            estado["abierta"] = False      # solo descartar cierra la ventana; cancelar la deja abierta
        return cs._leer_pendiente(), estado.get("error")

    def pendiente(fase="confirmar"):
        estado.update(abierta=True, acciones=[], guardar=[], error=None)
        cs._fijar_pendiente(1, 1, "Documento de prueba", fase=fase)

    pruebas = []
    try:
        cs._actuar_en_dialogo = actuar
        cs._ventana_sigue_abierta = lambda h: estado["abierta"]
        cs.guardar_y_cerrar = lambda destino=None: estado["guardar"].append(destino) or "GUARDADO"

        cs._limpiar_pendiente()
        pruebas.append(("sin pendiente: la frase sigue su camino (None)", enrutar("¿qué hora es?") is None, ""))

        pendiente()
        r = enrutar("¿qué hora es?")
        pruebas.append(("pendiente y frase ajena: va al flujo de guardado y repregunta (no al LLM)",
                        r is not None and "No te entendí" in r and cs.estado_guardado_pendiente() == "confirmar", str(r)[:70]))

        pendiente()
        r = enrutar("guárdalo")
        pruebas.append(("pendiente y «guárdalo»: llama a guardar sin depender del texto previo del asistente",
                        r == "GUARDADO" and estado["guardar"] == [None], f"r={r} guardar={estado['guardar']}"))

        pendiente("nombre")
        r = enrutar("_Prueba_Chronnos_X")
        pruebas.append(("pendiente 'nombre': la frase completa es el destino (conserva mayúsculas)",
                        r == "GUARDADO" and estado["guardar"] == ["_Prueba_Chronnos_X"], f"guardar={estado['guardar']}"))

        pendiente()
        cs._DESCARTE_AUTORIZADO_TS = 0.0
        r = enrutar("no lo guardes")
        pruebas.append(("«no lo guardes» autoriza y pulsa 'descartar' una vez",
                        estado["acciones"] == ["descartar"], f"acciones={estado['acciones']} r={str(r)[:50]}"))

        pendiente()
        estado["abierta"] = False
        r = enrutar("guárdalo")
        r2 = enrutar("hola")
        pruebas.append(("estado obsoleto (ventana cerrada): avisa, limpia y la frase siguiente sigue normal",
                        r is not None and "ya no está abierta" in r and not estado["guardar"] and r2 is None,
                        f"r={str(r)[:60]} siguiente={r2}"))

        # --- 2 frases seguidas sin entender cancelan el cierre ---
        pendiente()
        r1 = enrutar("mmm no sé")
        r2 = enrutar("eh pues quién sabe")
        r3 = enrutar("¿qué hora es?")
        pruebas.append(("2 frases seguidas sin entender: la 1.ª repregunta, la 2.ª cancela y avisa, la 3.ª sigue normal",
                        "No te entendí" in str(r1) and r2 == "Cancelé el cierre, el documento sigue abierto."
                        and estado["acciones"] == ["cancelar"] and cs.estado_guardado_pendiente() is None and r3 is None,
                        f"r1={str(r1)[:30]} r2={r2} acciones={estado['acciones']} r3={r3}"))

        pendiente()
        r1 = enrutar("mmm no sé")
        enrutar("guárdalo")
        r3 = enrutar("eh pues quién sabe")
        pruebas.append(("una frase entendida entre dos ambiguas corta la racha (no cancela)",
                        "No te entendí" in str(r1) and "No te entendí" in str(r3)
                        and cs.estado_guardado_pendiente() == "confirmar" and not estado["acciones"],
                        f"r3={str(r3)[:40]} acciones={estado['acciones']}"))

        pendiente()
        estado["error"] = "El diálogo no respondió."
        r2 = None
        enrutar("mmm"); r2 = enrutar("ajá")
        pruebas.append(("cierre automático con el clic fallido: avisa que el diálogo sigue y no deja estado atrapado",
                        "ciérralo tú" in str(r2) and cs.estado_guardado_pendiente() is None, str(r2)[:70]))

        # --- apagado y reposo funcionan SIEMPRE con un guardado pendiente ---
        for frase, fase in (("apágate por favor", "confirmar"), ("descansa un rato", "confirmar"),
                            ("ya puedes apagarte", "confirmar"), ("duérmete", "nombre"),
                            ("quédate en segundo plano", "confirmar"), ("apaga el sistema", "nombre")):
            pendiente(fase)
            r = enrutar(frase)
            pruebas.append((f"«{frase}» con pendiente '{fase}': cancela el pendiente (sin descartar) y sigue su camino",
                            r is None and cs.estado_guardado_pendiente() is None
                            and estado["acciones"] == ["cancelar"], f"r={r} acciones={estado['acciones']}"))

        pendiente()
        r = enrutar("apaga la luz del cuarto")
        pruebas.append(("«apaga la luz» NO es orden de apagado: sigue en el flujo de guardado",
                        "No te entendí" in str(r) and cs.estado_guardado_pendiente() == "confirmar", str(r)[:50]))

        pendiente()
        estado["error"] = "El diálogo no respondió."
        r = cs.cancelar_pendiente_por_orden()
        pruebas.append(("cancelar_pendiente_por_orden limpia el estado aunque falle el clic",
                        cs.estado_guardado_pendiente() is None and "no respondió" in str(r), str(r)[:50]))
        pruebas.append(("cancelar_pendiente_por_orden sin pendiente devuelve None", cs.cancelar_pendiente_por_orden() is None, ""))
    finally:
        for n, f in original.items():
            setattr(cs, n, f)
        cs._limpiar_pendiente()
        cs._DESCARTE_AUTORIZADO_TS = 0.0

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_extension_y_ruta_real(filas: list[dict], cs, k: int) -> int:
    """Punto 4: «quién soy 2.0» guardó bien pero se buscó sin .txt. Se añade .txt salvo extensión conocida y se
    verifica con y sin .txt."""
    escritorio = cs._carpeta_conocida("desktop")
    base = Path(tempfile.gettempdir())
    creados = []
    pruebas = []
    try:
        casos_nombre = {"quién soy 2.0": "quién soy 2.0.txt", "nota": "nota.txt", "informe.md": "informe.md",
                        "datos.CSV": "datos.CSV", "script.py": "script.py", "registro.log": "registro.log",
                        "config.json": "config.json", "v2.0": "v2.0.txt", "informe 3.5 final": "informe 3.5 final.txt",
                        "ya.txt": "ya.txt", "punto.": "punto.txt"}
        for entrada, esperado in casos_nombre.items():
            obt = cs._sanear_nombre(entrada)
            pruebas.append((f"nombre «{entrada}» -> «{esperado}»", obt == esperado, f"obtenido={obt}"))
        obt = cs._interpretar_destino("guárdalo en el escritorio como quién soy 2.0")
        pruebas.append(("destino «en el escritorio como quién soy 2.0» -> quién soy 2.0.txt",
                        obt == (escritorio, "quién soy 2.0.txt"), f"obtenido={obt}"))

        # Ruta real tras guardar: con y sin .txt.
        con_txt = base / (PREFIJO + "real_a.v2.txt")
        sin_txt = base / (PREFIJO + "real_b.v2")
        ninguna = base / (PREFIJO + "real_c.v2")
        creados += [con_txt, sin_txt]
        con_txt.write_text("x", encoding="utf-8")
        sin_txt.write_text("x", encoding="utf-8")
        pruebas.append(("ruta real: pedida sin .txt pero la app creó .v2.txt -> devuelve la que existe",
                        cs._ruta_guardada_real(str(base / (PREFIJO + "real_a.v2")), 0.3) == str(con_txt), ""))
        pruebas.append(("ruta real: existe tal cual la pedida -> la devuelve",
                        cs._ruta_guardada_real(str(sin_txt), 0.3) == str(sin_txt), ""))
        pruebas.append(("ruta real: no existe ni con ni sin .txt -> None",
                        cs._ruta_guardada_real(str(ninguna), 0.3) is None, ""))
    finally:
        for c in creados:
            if c.is_file():
                c.unlink()
    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_voz_sin_rutas(filas: list[dict], cs, ns: dict, k: int) -> int:
    """Punto 5: por voz nunca se lee una ruta completa: ubicación en lenguaje natural + nombre sin extensión.
    La ruta completa va solo a la terminal/log."""
    escritorio, docs = cs._carpeta_conocida("desktop"), cs._carpeta_conocida("docs")
    descargas = cs._carpeta_conocida("downloads")
    pruebas = [
        ("ubicación: escritorio", cs.describir_ubicacion(escritorio), lambda r: r == "en el escritorio"),
        ("ubicación: Documentos", cs.describir_ubicacion(docs), lambda r: r == "en Documentos"),
        ("ubicación: Descargas", cs.describir_ubicacion(descargas), lambda r: r == "en Descargas"),
        ("ubicación: escritorio con '/' y mayúsculas distintas",
         cs.describir_ubicacion(escritorio.upper().replace("\\", "/")), lambda r: r == "en el escritorio"),
        ("ubicación: subcarpeta -> solo el nombre de la carpeta",
         cs.describir_ubicacion(os.path.join(escritorio, "Proyectos")), lambda r: r == "en la carpeta Proyectos"),
        ("ubicación: carpeta cualquiera sin la ruta completa",
         cs.describir_ubicacion(r"D:\trabajo\clientes"), lambda r: r == "en la carpeta clientes" and "trabajo" not in r),
        ("ubicación: raíz de unidad", cs.describir_ubicacion("D:\\"), lambda r: r == "en la unidad D"),
        ("ubicación: vacía no revienta", cs.describir_ubicacion(""), lambda r: "desconocida" in r),
        ("nombre hablado: sin extensión", cs.nombre_hablado(os.path.join(escritorio, "quién soy 2.0.txt")),
         lambda r: r == "quién soy 2.0"),
        ("nombre hablado: conserva guiones bajos del nombre", cs.nombre_hablado(r"C:\x\mi_archivo.md"),
         lambda r: r == "mi_archivo"),
        ("archivo hablado: nombre + ubicación, sin ruta ni extensión",
         cs.describir_archivo(os.path.join(escritorio, "quién soy 2.0.txt")),
         lambda r: r == "quién soy 2.0 en el escritorio"),
    ]
    # Buffer de acciones (alimenta «¿dónde guardaste ese archivo?»): natural, sin ruta completa.
    turnos = []
    ns["agregar_turno_asistente"] = lambda texto, **kw: turnos.append(texto)
    ns["describir_ubicacion"], ns["nombre_hablado"] = cs.describir_ubicacion, cs.nombre_hablado
    ns["os"] = os
    ns["obtener_ultima_ruta_guardada"] = cs.obtener_ultima_ruta_guardada
    original = cs._ULTIMA_RUTA_GUARDADA
    try:
        cs._ULTIMA_RUTA_GUARDADA = os.path.join(escritorio, "quién soy 2.0.txt")
        ns["_registrar_ruta_accion"]("resolver_confirmacion_cierre", {}, "He guardado el documento quién soy 2.0 en el escritorio.")
        ns["_registrar_ruta_accion"]("crear_o_modificar_archivo", {"ruta": os.path.join(docs, "notas.txt")},
                                     "El archivo 'notas.txt' fue creado con éxito en 'x'.")
    finally:
        cs._ULTIMA_RUTA_GUARDADA = original
    pruebas += [
        ("buffer: «Guardé el documento …» natural y sin ruta", turnos[:1],
         lambda r: r == ["[Acción] Guardé el documento: quién soy 2.0, en el escritorio"]),
        ("buffer: archivo escrito -> nombre sin extensión y ubicación", turnos[1:2],
         lambda r: r == ["[Acción] Escribí el archivo: notas, en Documentos"]),
        ("buffer: ninguna entrada contiene una ruta completa o extensión",
         turnos, lambda r: len(r) == 2 and all(":\\" not in t and ".txt" not in t for t in r)),
    ]
    for nombre, obtenido, cond in pruebas:
        k += 1
        ok = bool(cond(obtenido))
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", str(obtenido)[:80], 0.0))
    return k


def _nivel1_ruta_inventada(filas: list[dict], cs, ns: dict, k: int) -> int:
    r"""Punto 2: el modelo mandó 4 veces ruta_guardado='C:\Users\marga\Desktop\notas.txt' (usuario inexistente).
    a) la ruta de guardado sale SOLO de la frase real del usuario (el despachador ignora la del modelo y el parámetro
    ya no figura en el esquema); b) nunca se guarda fuera de %USERPROFILE%."""
    escritorio, docs = cs._carpeta_conocida("desktop"), cs._carpeta_conocida("docs")
    perfil = os.path.expanduser("~")
    fantasma = r"C:\Users\_usuario_inexistente_chronnos\Desktop"
    pruebas = []

    # --- b) validación bajo %USERPROFILE% ---
    for ruta, esperado in ((escritorio, True), (docs, True), (os.path.join(escritorio, "Proyectos", "x"), True),
                           (tempfile.gettempdir(), True), (perfil, True),
                           (fantasma, False), (os.path.join(fantasma, "notas.txt"), False), (r"C:\Windows\System32", False),
                           (r"C:\temp", False), (os.path.join(escritorio, "..", "..", "..", "Windows"), False),
                           (perfil + "_otro", False), (r"D:\datos", False)):
        pruebas.append((f"ruta permitida {'sí' if esperado else 'NO'}: {ruta[-48:]}",
                        cs._ruta_permitida(ruta) == esperado, f"esperado={esperado}"))
    cs._fijar_pendiente(1, 1, "*Sin título: Bloc de notas", fase="nombre")
    try:
        for destino in (os.path.join(fantasma, "notas.txt"), r"C:\Windows\x.txt", r"D:\datos\y.txt"):
            r = cs._completar_guardar_como(cs._leer_pendiente(), destino)
            pruebas.append((f"destino fuera del perfil rechazado: {destino[-40:]}",
                            "carpeta de usuario" in r and "no he guardado nada" in r
                            and cs.estado_guardado_pendiente() == "nombre" and "usuario_inexistente" not in r,
                            f"r={r[:70]} fase={cs.estado_guardado_pendiente()}"))
    finally:
        cs._limpiar_pendiente()

    # --- a) el despachador ignora la ruta del modelo ---
    recibido = []
    ns["resolver_confirmacion_cierre"] = lambda accion, ruta=None: recibido.append((accion, ruta)) or "OK"
    despachar = ns["_ejecutar_herramienta_individual"]
    inventada = r"C:\Users\marga\Desktop\notas.txt"
    for frase, esperado in (("guárdalo", None), ("sí", None),
                            ("guárdalo en el escritorio como informe", "guárdalo en el escritorio como informe")):
        recibido.clear()
        ns["_frase_usuario_actual"] = frase
        despachar("resolver_confirmacion_cierre", {"accion": "guardar", "ruta_guardado": inventada})
        pruebas.append((f"el modelo manda ruta inventada con la frase «{frase}»: se ignora",
                        recibido == [("guardar", esperado)], f"recibido={recibido}"))
    recibido.clear()
    ns["_frase_usuario_actual"] = "guárdalo"
    despachar("resolver_confirmacion_cierre", {"accion": "cancelar"})
    pruebas.append(("sin ruta del modelo funciona igual (cancelar)", recibido == [("cancelar", None)], f"recibido={recibido}"))
    ns["_frase_usuario_actual"] = ""

    # --- el esquema que ve el modelo ya no tiene 'ruta_guardado' ---
    src = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
    arbol = ast.parse(src)
    wrapper = next(n for n in arbol.body if isinstance(n, ast.FunctionDef) and n.name == "_herramienta_resolver_confirmacion_cierre")
    pruebas.append(("herramienta del modelo: el único parámetro es 'accion'",
                    [a.arg for a in wrapper.args.args] == ["accion"], str([a.arg for a in wrapper.args.args])))
    linea_json = next(l for l in src.splitlines() if '"name": "resolver_confirmacion_cierre"' in l)
    pruebas.append(("esquema JSON (OpenAI/SambaNova/...): sin 'ruta_guardado'", "ruta_guardado" not in linea_json, ""))
    # La lista de Gemini vive en _herramientas_gemini() (rama fix/memoria-calidad: un turno de memoria ofrece solo un subconjunto).
    tools = src[src.index("def _herramientas_gemini"):src.index("def procesar_respuesta")]
    pruebas.append(("lista de herramientas de Gemini usa la versión sin ruta",
                    "_herramienta_resolver_confirmacion_cierre" in tools and " resolver_confirmacion_cierre," not in tools, ""))

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


class _FC:
    """Llamada a herramienta simulada (misma forma que las del modelo: .name y .args)."""
    def __init__(self, name, args=None):
        self.name, self.args = name, (args or {})


class _Resp:
    """Respuesta simulada del modelo: texto y/o llamadas a herramientas."""
    def __init__(self, text="", fcs=None):
        self.text, self.function_calls = text, (fcs or None)


def _nivel1_react_reintentos(filas: list[dict], ns: dict, k: int) -> int:
    """Punto 3: ante un fallo con los mismos argumentos el arnés ReAct NO vuelve a llamar la herramienta en el mismo
    turno: corta y responde. Se ejecuta el _ejecutar_react real (extraído por AST) con herramientas y modelo simulados."""
    import time as _time
    fallo = "No hay ninguna confirmación de guardado pendiente. No he pulsado nada."
    pruebas = []

    def correr(inicial, resultados, siguientes):
        """resultados: {nombre: función(args)->texto}. siguientes: lista de respuestas que da el modelo en cada vuelta."""
        llamadas, modelo, turnos, cola = [], [], [], list(siguientes)
        ns.update({
            "_ejecutar_herramienta_individual": lambda fn, args: (llamadas.append((fn, dict(args))) or resultados[fn](args), None),
            "generar_con_respaldo": lambda contenido, config: (modelo.append(contenido) or (cola.pop(0) if cola else _Resp("Listo."))),
            "agregar_turno_asistente": lambda texto, **kw: turnos.append(texto),
            "agregar_resultado_herramienta": lambda *a, **kw: None,
            "_registrar_ruta_accion": lambda *a, **kw: None,
            "registrar_uso_herramienta": lambda *a, **kw: None,
            "notificar_actividad": lambda *a, **kw: None,
            "DIAGNOSTICO_REACT": False, "_orden_sistema_pendiente": None, "cache_estado_temporal": {},
            "time": _time, "json": json,
        })
        texto = ns["_ejecutar_react"]("guárdalo", inicial, "CONFIG", None)
        return texto, llamadas, modelo, turnos

    # A) el caso real: 4 llamadas idénticas fallidas seguidas -> 1 sola ejecución y respuesta inmediata
    igual = lambda: _Resp(fcs=[_FC("resolver_confirmacion_cierre", {"accion": "guardar"})])
    texto, llamadas, modelo, turnos = correr(igual(), {"resolver_confirmacion_cierre": lambda a: fallo},
                                              [igual(), igual(), igual()])
    pruebas.append(("fallo idéntico repetido por el modelo: la herramienta se ejecuta UNA vez", len(llamadas) == 1,
                    f"llamadas={len(llamadas)}"))
    pruebas.append(("fallo idéntico repetido: corta y responde con ese resultado (sin más llamadas al modelo)",
                    texto == fallo and len(modelo) == 1 and turnos == [fallo], f"texto={texto[:50]} modelo={len(modelo)}"))

    # B) mismos argumentos pero la 1.ª vez FUNCIONÓ: repetir es legítimo (p. ej. otra pulsación)
    cuenta = {"n": 0}
    def tecla(args):
        cuenta["n"] += 1
        return "Tecla 'enter' presionada."
    una = lambda: _Resp(fcs=[_FC("presionar_tecla", {"tecla": "enter"})])
    texto, llamadas, modelo, _ = correr(una(), {"presionar_tecla": tecla}, [una(), _Resp("Hecho.")])
    pruebas.append(("misma llamada tras un ÉXITO: se permite repetirla", len(llamadas) == 2 and texto == "Hecho.",
                    f"llamadas={len(llamadas)} texto={texto}"))

    # C) mismos argumentos distintos -> no cuenta como repetición
    a1 = _Resp(fcs=[_FC("buscar_archivo_en_disco", {"nombre_o_patron": "a"})])
    a2 = _Resp(fcs=[_FC("buscar_archivo_en_disco", {"nombre_o_patron": "b"})])
    texto, llamadas, _, _ = correr(a1, {"buscar_archivo_en_disco": lambda a: "No encontré nada."}, [a2, _Resp("No hay.")])
    pruebas.append(("fallo con OTROS argumentos: se vuelve a intentar", len(llamadas) == 2 and texto == "No hay.",
                    f"llamadas={len(llamadas)}"))

    # D) fallo y luego el modelo responde con texto: flujo normal
    texto, llamadas, _, _ = correr(igual(), {"resolver_confirmacion_cierre": lambda a: fallo}, [_Resp("No hay nada pendiente.")])
    pruebas.append(("fallo y el modelo responde con texto: se devuelve ese texto",
                    len(llamadas) == 1 and texto == "No hay nada pendiente.", f"texto={texto}"))

    # E) el fallo repetido llega junto a otra llamada con éxito en la misma respuesta: la repetida no se ejecuta
    mix = _Resp(fcs=[_FC("resolver_confirmacion_cierre", {"accion": "guardar"}), _FC("obtener_fecha_y_hora_actual")])
    texto, llamadas, _, _ = correr(igual(), {"resolver_confirmacion_cierre": lambda a: fallo,
                                             "obtener_fecha_y_hora_actual": lambda a: "Son las 10:00."}, [mix])
    nombres = [n for n, _ in llamadas]
    pruebas.append(("repetición fallida junto a otra llamada: solo se ejecuta la nueva y se corta",
                    nombres == ["resolver_confirmacion_cierre", "obtener_fecha_y_hora_actual"] and texto == fallo, f"{nombres}"))

    # G) la herramienta FALLÓ y el modelo igualmente dice «cerré»: no se entrega esa afirmación, se responde el fallo
    ns["estado_guardado_pendiente"] = lambda: None
    ventana = "No encuentro ninguna ventana que coincida con 'bloc'."
    cierra = _Resp(fcs=[_FC("cerrar_ventana_especifica", {"nombre_o_patron": "bloc"})])
    texto, _, _, turnos = correr(cierra, {"cerrar_ventana_especifica": lambda a: ventana}, [_Resp("Cerré el Bloc de notas.")])
    pruebas.append(("herramienta fallida y el modelo afirma «cerré»: se entrega el fallo real, no la afirmación",
                    texto == ventana and turnos == [ventana], f"texto={texto[:60]}"))
    # H) la herramienta funcionó y el modelo lo confirma: se entrega tal cual
    texto, _, _, _ = correr(cierra, {"cerrar_ventana_especifica": lambda a: "He cerrado la ventana 'Bloc' exitosamente."},
                            [_Resp("Cerré el Bloc de notas.")])
    pruebas.append(("herramienta exitosa y el modelo confirma «cerré»: se entrega", texto == "Cerré el Bloc de notas.", f"texto={texto}"))

    # F) clasificador de fallos
    casos = {fallo: True, "Error al abrir la aplicación": True, "No encontré el botón 'Guardar'.": True,
             "La carpeta no existe": True, "Acción 'x' no reconocida": True,
             "He guardado el documento notas en el escritorio.": False, "Ventanas visibles activas (2):": False,
             "Tecla 'enter' presionada.": False, "He cancelado el cierre de 'a'; sigue abierta.": False, "": False}
    malos = {t: ns["_es_resultado_fallido"](t) for t, esp in casos.items() if ns["_es_resultado_fallido"](t) != esp}
    pruebas.append(("clasificador de fallos de herramienta", not malos, f"errores={malos}"))

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_accion_imitada(filas: list[dict], ns: dict, k: int) -> int:
    """Punto 1: ante «cierra el bloc de notas» el respaldo respondió «¿Deseas guardar los cambios...?» SIN llamar a
    ninguna herramienta. Detector, reintento exigiendo la herramienta, aviso honesto y filtro del stream."""
    detectar = ns["_detectar_imitacion"]
    pregunta = "¿Deseas guardar los cambios, descartarlos o cancelar el cierre?"
    pruebas = []

    # --- detector: (comando, texto, herramientas exitosas, ¿hay guardado pendiente?, ¿debe detectarse?) ---
    casos = [
        ("cierra el bloc de notas", pregunta, (), False, True),                              # el caso real
        ("cierra el bloc de notas", "¿Quieres guardar los cambios, descartarlos o cancelar?", (), False, True),
        ("cierra el bloc de notas", "¿Quieres guardarlo o prefieres descartarlo?", (), False, True),
        ("cierra el bloc de notas", pregunta, (), True, False),                              # con pendiente real, legítima
        ("cierra el bloc", "Cerré el Bloc de notas.", (), False, True),
        ("cierra el bloc", "Cerré el Bloc de notas.", ("cerrar_ventana_especifica",), False, False),
        ("cierra el bloc", "Cerré el Bloc de notas.", ("abrir_aplicacion",), False, True),   # otra herramienta no respalda
        ("guarda el archivo", "Guardé el archivo en el escritorio.", (), False, True),
        ("guarda el archivo", "He guardado el archivo.", ("resolver_confirmacion_cierre",), False, False),
        ("borra eso", "Eliminé el archivo.", (), False, True),
        ("borra eso", "He borrado el documento.", ("crear_o_modificar_archivo",), False, False),
        ("abre la calculadora", "Abrí la calculadora.", (), False, True),
        ("abre la calculadora", "Abrí la calculadora.", ("abrir_aplicacion",), False, False),
        ("escribe hola", "Escribí hola en el documento.", (), False, True),
        ("escribe hola", "He escrito hola.", ("escribir_texto",), False, False),
        ("haz algo", "Abrí la calculadora y escribí 2 más 2.", ("abrir_aplicacion",), False, True),  # 'escribí' sin respaldo
        # legítimas: no se tocan
        ("qué hora es", "Son las diez y cuarto.", (), False, False),
        ("abre el bloc", "No pude abrirlo; no encuentro la aplicación.", (), False, False),
        ("abre el bloc", "Ya está abierto el Bloc de notas.", (), False, False),
        ("cierra eso", "¿Qué ventana quieres cerrar?", (), False, False),
        ("qué pasa si cierro sin guardar", "Si cierras sin guardar puedes descartar los cambios o cancelar el cierre.", (), False, False),
        ("guárdalo luego", "¿Quieres que lo guarde más tarde?", (), False, False),             # subjuntivo, no afirmación
        ("¿dónde guardaste ese archivo?", "Lo guardé en el escritorio.", (), False, False),     # contar el pasado
        ("¿qué hiciste?", "Abrí la calculadora y cerré el bloc.", (), False, False),
    ]
    for comando, texto, tools, pendiente, esperado in casos:
        r = detectar(comando, texto, set(tools), pendiente)
        pruebas.append((f"imitación {'SÍ' if esperado else 'no'}: «{texto[:46]}» con {list(tools) or 'sin herramientas'}"
                        f"{' y pendiente' if pendiente else ''}", bool(r) == esperado, f"motivo={r}"))

    # --- reintento exigiendo la herramienta ---
    modelo, turnos = [], []
    cola = []
    estado = {"pendiente": False}
    ns.update({
        "generar_con_respaldo": lambda contenido, config: (modelo.append((contenido, config)) or (cola.pop(0) if cola else _Resp("Listo."))),
        "agregar_turno_asistente": lambda texto, **kw: turnos.append(texto),
        "estado_guardado_pendiente": lambda: "confirmar" if estado["pendiente"] else None,
        "_ejecutar_react": lambda comando, resp, config, clave: "REACT:" + resp.function_calls[0].name,
    })
    corregir = ns["_corregir_imitacion"]
    aviso = ns["MENSAJE_ACCION_NO_REALIZADA"]
    cola[:] = [_Resp(fcs=[_FC("cerrar_ventana_especifica", {"nombre_o_patron": "bloc"})])]
    r = corregir("cierra el bloc de notas", pregunta, "CONFIG")
    pruebas.append(("reintento: si el modelo ahora llama la herramienta se ejecuta esa vía (ReAct) y no se entrega lo imitado",
                    r == "REACT:cerrar_ventana_especifica" and len(modelo) == 1 and modelo[0][1] == "CONFIG"
                    and "function calling" in modelo[0][0][0] and "cierra el bloc de notas" in modelo[0][0][0], f"r={r}"))
    modelo.clear()
    cola[:] = [_Resp(pregunta)]
    r = corregir("cierra el bloc de notas", pregunta, "CONFIG")
    pruebas.append(("reintento: si vuelve a imitar -> aviso honesto de que no pudo (un solo reintento)",
                    r == aviso and len(modelo) == 1, f"r={r[:60]} llamadas={len(modelo)}"))
    modelo.clear()
    cola[:] = [_Resp("No tengo una herramienta para eso.")]
    r = corregir("cierra el bloc de notas", pregunta, "CONFIG")
    pruebas.append(("reintento: si responde sin imitar se entrega esa respuesta", r == "No tengo una herramienta para eso.", f"r={r}"))
    modelo.clear()
    r = corregir("cierra el bloc de notas", pregunta, None)
    pruebas.append(("sin herramientas disponibles (visión): aviso directo, sin llamar al modelo", r == aviso and not modelo, f"r={r[:40]}"))

    # --- filtro del stream: la oración imitada NO llega al usuario ni al historial ---
    def stream(oraciones):
        cerrado = {"v": False}
        def g():
            try:
                for o in oraciones:
                    yield o
            finally:
                cerrado["v"] = True
        return g(), cerrado

    verificar = ns["_verificar_stream"]
    turnos.clear(); modelo.clear()
    cola[:] = [_Resp(fcs=[_FC("cerrar_ventana_especifica", {})])]
    crudo, cerrado = stream([pregunta, "Dime qué prefieres."])
    entregado = list(verificar("cierra el bloc de notas", crudo, "CONFIG"))
    pruebas.append(("stream: la pregunta imitada no se entrega; se corta el stream y se entrega la corrección",
                    entregado == ["REACT:cerrar_ventana_especifica"] and cerrado["v"]
                    and turnos == ["REACT:cerrar_ventana_especifica"], f"entregado={entregado} historial={turnos}"))
    turnos.clear(); modelo.clear()
    crudo, cerrado = stream(["Son las diez.", "¿Algo más?"])
    entregado = list(verificar("qué hora es", crudo, "CONFIG"))
    pruebas.append(("stream legítimo: pasa tal cual, sin reintento, y el historial recibe lo entregado",
                    entregado == ["Son las diez.", "¿Algo más?"] and not modelo and turnos == ["Son las diez. ¿Algo más?"],
                    f"entregado={entregado} historial={turnos}"))
    turnos.clear()
    crudo, cerrado = stream(["Hola.", "Segunda.", "Tercera."])
    gen = verificar("hola", crudo, "CONFIG")
    next(gen); gen.close()   # el consumidor corta (barge-in): se cierra el stream y se guarda lo entregado
    pruebas.append(("stream cortado por el consumidor: cierra el stream y guarda en el historial solo lo entregado",
                    cerrado["v"] and turnos == ["Hola."], f"cerrado={cerrado['v']} historial={turnos}"))

    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_gestor_archivos_voz(filas: list[dict], cs, k: int) -> int:
    """El mensaje de crear_o_modificar_archivo (lo que el modelo repite por voz) ya no trae la carpeta completa."""
    import gestor_archivos
    carpeta = Path(tempfile.gettempdir()) / (PREFIJO + "gestor_voz_l1")
    ruta = carpeta / (PREFIJO + "nota_voz.txt")
    pruebas = []
    try:
        r1 = gestor_archivos.crear_o_modificar_archivo(str(ruta), "hola")
        r2 = gestor_archivos.crear_o_modificar_archivo(str(ruta), "otra línea", "anexar")
        esperado1 = f"El archivo {PREFIJO}nota_voz fue creado/sobreescrito con éxito en la carpeta {carpeta.name}."
        esperado2 = f"El archivo {PREFIJO}nota_voz fue actualizado (anexado) con éxito en la carpeta {carpeta.name}."
        pruebas.append(("crear archivo: nombre sin extensión y carpeta en lenguaje natural", r1 == esperado1, r1[:90]))
        pruebas.append(("anexar archivo: igual", r2 == esperado2, r2[:90]))
        pruebas.append(("el mensaje no contiene la ruta completa ni la extensión",
                        str(carpeta) not in r1 and ":\\" not in r1 and ".txt" not in r1, ""))
        pruebas.append(("sigue conteniendo «con éxito» (lo usa _registrar_ruta_accion)", "con éxito" in r1 and "con éxito" in r2, ""))
        pruebas.append(("el archivo se escribió de verdad", ruta.read_text(encoding="utf-8") == "hola\notra línea\n", ""))
        r3 = gestor_archivos.crear_o_modificar_archivo("CON:\\ruta\\imposible\\x.txt", "x")
        pruebas.append(("un error sigue siendo un error", r3.startswith("Error al guardar"), r3[:60]))
    finally:
        if ruta.is_file():
            ruta.unlink()
        if carpeta.is_dir():
            carpeta.rmdir()
    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_texto_confirmacion(filas: list[dict], cs, k: int) -> int:
    """Punto 6: el texto hablado de la confirmación no contiene '/' (el TTS lo lee «barra diagonal») y es el pedido."""
    src_cerebro = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
    pruebas = [
        ("pregunta de confirmación = «¿Quieres guardar los cambios, descartarlos o cancelar?»",
         cs.PREGUNTA_GUARDADO == "¿Quieres guardar los cambios, descartarlos o cancelar?", cs.PREGUNTA_GUARDADO),
        ("la pregunta no contiene '/' ni '\'", "/" not in cs.PREGUNTA_GUARDADO and "\\" not in cs.PREGUNTA_GUARDADO, ""),
        ("el sufijo 'Sigue pendiente' usa la misma pregunta", cs.PREGUNTA_GUARDADO in cs._SUFIJO_PENDIENTE["confirmar"],
         cs._SUFIJO_PENDIENTE["confirmar"]),
        ("ningún texto del flujo conserva «No guardar / Descartar»",
         "No guardar / Descartar" not in src_cerebro
         and "No guardar / Descartar" not in (RAIZ / "control_sistema.py").read_text(encoding="utf-8"), ""),
    ]
    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def _nivel1_rutas_en_voz(filas: list[dict], ns: dict, k: int) -> int:
    """Las rutas/nombres de archivo no se alteran: ni el divisor de oraciones (cerebro.py) ni el limpiador del TTS
    (audio.py, extraído por AST) las parten o les quitan guiones bajos. Origen del 'quien_soy. txt' del caso 7."""
    src = (RAIZ / "audio.py").read_text(encoding="utf-8")
    import rutas_voz
    ns_a = {"re": re, "rutas_voz": rutas_voz}
    escritorio, docs = rutas_voz.carpeta_conocida("desktop"), rutas_voz.carpeta_conocida("docs")
    for nodo in ast.parse(src).body:
        if getattr(nodo, "name", None) == "limpiar_texto_tts":
            exec(compile(ast.Module([nodo], []), "audio.py", "exec"), ns_a)
    if "limpiar_texto_tts" not in ns_a:
        raise RuntimeError("No se encontró limpiar_texto_tts en audio.py")
    partir, extraer, limpiar = ns["_partir_en_oraciones"], ns["_extraer_oracion_lista"], ns_a["limpiar_texto_tts"]
    ruta = r"C:\Users\x\Desktop\_prueba_chronnos_quien_soy.txt"

    def unido(texto):
        return " ".join(partir(texto))

    pruebas = [
        ("divisor: la ruta con extensión no se parte", unido(f"He guardado el documento en {ruta}. ¿Algo más?"),
         lambda r: ruta in r and len(list(partir(f"He guardado el documento en {ruta}. ¿Algo más?"))) == 2),
        ("divisor: sigue cortando en '. ' y '?'", list(partir("Hola. Qué tal? Bien")),
         lambda r: r == ["Hola.", "Qué tal?", "Bien"]),
        ("divisor: decimal 3.5 no se parte", list(partir("Mide 3.5 metros. Listo")),
         lambda r: r == ["Mide 3.5 metros.", "Listo"]),
        ("divisor: punto final del texto cierra oración", list(partir("Todo listo.")), lambda r: r == ["Todo listo."]),
        ("streaming: 'quien_soy.txt' no se corta", extraer("Guardé quien_soy.txt y listo"),
         lambda r: r[2] is False),
        ("streaming: '.' al final del acumulador espera al siguiente fragmento", extraer("Guardé quien_soy."),
         lambda r: r[2] is False),
        ("streaming: '. ' sí corta", extraer("Hola. Qué tal"), lambda r: r == ("Hola.", " Qué tal", True)),
        ("TTS: un nombre suelto conserva guiones bajos y puntos internos", limpiar("Guardado como quien_soy.txt y mi_archivo.v2.txt"),
         lambda r: "quien_soy.txt" in r and "mi_archivo.v2.txt" in r),
        ("TTS: un nombre suelto con '_' al inicio de palabra tampoco pierde letras",
         limpiar("Se llama _prueba_chronnos_quien_soy.txt"), lambda r: "prueba_chronnos_quien_soy.txt" in r),
        # --- red de seguridad: rutas ABSOLUTAS de Windows -> ubicación natural ---
        ("TTS: ruta absoluta de archivo -> ubicación natural + nombre sin extensión, sin la ruta",
         limpiar(f"He guardado el documento en {escritorio}\\quién soy 2.0.txt. ¿Algo más?"),
         lambda r: r == "He guardado el documento en el escritorio, con el nombre quién soy 2.0. ¿Algo más?"),
        ("TTS: ruta con '/' y en Documentos", limpiar(f"Lo dejé en {docs}/informe final.md"),
         lambda r: r == "Lo dejé en Documentos, con el nombre informe final"),
        ("TTS: carpeta absoluta -> 'en la carpeta X'", limpiar(r"Está en C:\Users\otro\Proyectos\Clientes y listo"),
         lambda r: r == "Está en la carpeta Clientes y listo"),
        ("TTS: la puntuación final de la frase se conserva", limpiar(f"Guardé en {escritorio}\\notas.txt."),
         lambda r: r == "Guardé en el escritorio, con el nombre notas."),
        ("TTS: varias rutas en el mismo texto", limpiar(f"De {escritorio}\\a.txt a {docs}\\b.txt"),
         lambda r: "C:" not in r and "con el nombre a" in r and "con el nombre b" in r),
        ("TTS: una URL no se confunde con una ruta", limpiar("Mira https://ejemplo.com/a/b.txt ahora"),
         lambda r: "https://ejemplo.com/a/b.txt" in r),
        ("TTS: la hora y las barras sueltas no se tocan", limpiar("Son las 10:30 / 11:00 en punto"),
         lambda r: r == "Son las 10:30 / 11:00 en punto"),
        ("TTS: texto sin ':' pasa idéntico (camino rápido)", limpiar("Hola qué tal"), lambda r: r == "Hola qué tal"),
        ("TTS: sigue quitando markdown (**negrita**, _cursiva_, `código`)", limpiar("**Hola** _mundo_ `x`"),
         lambda r: r == "Hola mundo x"),
    ]
    for nombre, obtenido, cond in pruebas:
        k += 1
        ok = bool(cond(obtenido))
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", str(obtenido)[:80], 0.0))
    return k


def _nivel1_formato_sonda(filas: list[dict], k: int) -> int:
    """El diagnóstico de ventanas tras un clic muestra qué aparece/desaparece, con clase y título."""
    principal = ("Notepad", "*Sin título: Bloc de notas", True)
    guardar_como = ("#32770", "Guardar como", True)
    s = {"n": 1, "boton": "&Guardar", "error": "",
         "muestras": [(0, frozenset({principal})), (240, frozenset({principal, guardar_como})),
                      (900, frozenset({principal}))]}
    txt = Entorno.formatear_sonda(s)
    ok = ("clic #1" in txt and "t=0ms +Notepad" in txt and "t=240ms +#32770 'Guardar como' [Edit]" in txt
          and "t=900ms -#32770 'Guardar como'" in txt and "último cambio a 900 ms" in txt)
    vacio = Entorno.formatear_sonda({"n": 2, "boton": "x", "error": "", "muestras": []})
    k += 1
    filas.append(fila(f"L1-{k:02d}", "formato del diagnóstico de ventanas tras un clic", "OK" if ok else "FALLA",
                      txt[:90], 0.0))
    k += 1
    filas.append(fila(f"L1-{k:02d}", "diagnóstico sin muestras no falla", "OK" if "último cambio a 0 ms" in vacio else "FALLA",
                      vacio[:90], 0.0))
    return k


def _nivel1_limpieza(filas: list[dict], k: int) -> int:
    """La limpieza de la carpeta temporal del caso 10 borra solo lo propio: archivos con prefijo y la carpeta
    vacía; un archivo ajeno dentro NO se toca (y la carpeta se conserva); una carpeta fuera de %TEMP% se ignora."""
    import types
    base = Path(tempfile.gettempdir())
    propia = base / (PREFIJO + "prueba_limpieza_l1")
    con_ajeno = base / (PREFIJO + "prueba_limpieza_l1_ajeno")
    fuera = RAIZ / "pruebas" / "resultados" / (PREFIJO + "no_tocar_l1")
    creadas = [propia, con_ajeno, fuera]
    pruebas = []
    try:
        for c in creadas:
            c.mkdir(parents=True, exist_ok=False)
            for i in range(3):
                (c / f"{PREFIJO}a{i}.py").write_text("x", encoding="utf-8")
        ajeno = con_ajeno / "documento_ajeno.txt"
        ajeno.write_text("no me borres", encoding="utf-8")
        falso = types.SimpleNamespace(propios=set(), carpetas={str(propia), str(con_ajeno), str(fuera)})
        Entorno.borrar_propios(falso)
        pruebas.append(("limpieza: borra archivos con prefijo y la carpeta temporal propia", not propia.exists(), ""))
        pruebas.append(("limpieza: no toca un archivo ajeno ni su carpeta",
                        ajeno.is_file() and not any(con_ajeno.glob(PREFIJO + "*")), f"ajeno={ajeno.is_file()}"))
        pruebas.append(("limpieza: ignora carpetas fuera de %TEMP%",
                        fuera.is_dir() and len(list(fuera.glob(PREFIJO + "*"))) == 3, ""))
    finally:
        for c in creadas:   # solo lo que este mismo test creó
            if c.is_dir():
                for f in c.iterdir():
                    if f.is_file() and (f.name.startswith(PREFIJO) or f.name == "documento_ajeno.txt"):
                        f.unlink()
                try:
                    c.rmdir()
                except OSError as e:
                    log(f"[aviso] no pude borrar {c}: {e}")
    for nombre, ok, detalle in pruebas:
        k += 1
        filas.append(fila(f"L1-{k:02d}", nombre, "OK" if ok else "FALLA", detalle, 0.0))
    return k


def nivel1() -> list[dict]:
    filas = []
    ns = _cargar_funciones_cerebro()
    clasificar = ns["_clasificar_confirmacion_guardado"]
    k = 0
    for frase, esperado in CASOS_CLASIFICADOR.items():
        k += 1
        t0 = time.time()
        obtenido = clasificar(frase)
        ok = obtenido == esperado
        filas.append(fila(f"L1-{k:02d}", f"clasificar «{frase}»", "OK" if ok else "FALLA",
                          f"esperado={esperado} obtenido={obtenido}", time.time() - t0))

    extraer = ns["_extraer_destino_guardado"]
    for frase, hay in CASOS_DESTINO.items():
        k += 1
        t0 = time.time()
        d = extraer(frase)
        ok = bool(d) == hay
        filas.append(fila(f"L1-{k:02d}", f"extraer destino «{frase}»", "OK" if ok else "FALLA",
                          f"esperado destino={hay} obtenido={d!r}", time.time() - t0))

    import control_sistema as cs
    escritorio, docs = cs._carpeta_conocida("desktop"), cs._carpeta_conocida("docs")
    esperados = {
        "guárdalo en el escritorio como quien soy": (escritorio, "quien soy.txt"),
        "guárdalos en el escritorio": (escritorio, None),
        "quien soy": (None, "quien soy.txt"),
        "como informe final en documentos": (docs, "informe final.txt"),
        r"C:\temp\x.txt": ("C:\\temp", "x.txt"),
        "nombre prueba": (None, "prueba.txt"),
        "se llama quien soy": (None, "quien soy.txt"),
        "": (None, None),
        "guárdalo con el nombre informe": (None, "informe.txt"),
        PREFIJO + "quien_soy": (None, PREFIJO + "quien_soy.txt"),
        "guárdalo en el escritorio como " + PREFIJO + "quien_soy": (escritorio, PREFIJO + "quien_soy.txt"),
    }
    for frase, esp in esperados.items():
        k += 1
        t0 = time.time()
        obt = cs._interpretar_destino(frase)
        ok = obt == esp
        filas.append(fila(f"L1-{k:02d}", f"parser destino «{frase}»", "OK" if ok else "FALLA",
                          f"esperado={esp} obtenido={obt}", time.time() - t0))

    # Regresión: 'nombre' ya no se confunde con 'no' en resolver_confirmacion_cierre (sin diálogo pendiente
    # debe responder que no hay nada pendiente, sin pulsar nada).
    k += 1
    t0 = time.time()
    cs._limpiar_pendiente()
    r = cs.resolver_confirmacion_cierre("guardar", "con nombre prueba")
    filas.append(fila(f"L1-{k:02d}", "resolver sin diálogo pendiente no pulsa nada",
                      "OK" if "No hay ninguna confirmación" in r else "FALLA", r[:80], time.time() - t0))

    k = _nivel1_regla_descarte(filas, cs, k)
    k = _nivel1_espera_guardar_como(filas, cs, k)
    k = _nivel1_guardar_como_tardio(filas, cs, k)
    k = _nivel1_guardar_sin_titulo(filas, cs, k)
    k = _nivel1_exclusion_documento(filas, cs, k)
    k = _nivel1_enrutador(filas, cs, ns, k)
    k = _nivel1_donde_guardaste(filas, cs, ns, k)
    k = _nivel1_resumen_peticiones(filas, k)
    k = _nivel1_limpieza(filas, k)
    k = _nivel1_formato_sonda(filas, k)
    k = _nivel1_rutas_en_voz(filas, ns, k)
    k = _nivel1_voz_sin_rutas(filas, cs, ns, k)
    k = _nivel1_gestor_archivos_voz(filas, cs, k)
    k = _nivel1_ruta_inventada(filas, cs, ns, k)
    k = _nivel1_react_reintentos(filas, ns, k)
    k = _nivel1_accion_imitada(filas, ns, k)
    k = _nivel1_texto_confirmacion(filas, cs, k)
    k = _nivel1_extension_y_ruta_real(filas, cs, k)

    # Criterio de «coherente» del caso 10: acepta cifras y palabras (falso negativo con «ciento cuarenta y cuatro»).
    for resp, n, esp in CASOS_NUMERO:
        k += 1
        t0 = time.time()
        obt = respuesta_contiene_numero(resp, n)
        filas.append(fila(f"L1-{k:02d}", f"criterio número {n} en «{resp}»", "OK" if obt == esp else "FALLA",
                          f"esperado={esp} obtenido={obt}", time.time() - t0))

    # Truncado del buffer: afecta solo al buffer, no a la lista original que usa el ReAct en el turno actual.
    import memoria
    k += 1
    t0 = time.time()
    buf = memoria.BufferMemoriaCortoPlazo(max_caracteres=100000)
    largo = "x" * 2000
    original = [largo]
    buf.agregar_turno_asistente("ok", herramientas=original)
    t_tool = buf.agregar_resultado_herramienta("t", largo)
    guardado = buf._turnos[0].herramientas[0]
    ok = (len(original[0]) == 2000 and len(guardado) <= memoria.MAX_RESULTADO_HERRAMIENTA + 20
          and len(t_tool.texto) <= memoria.MAX_RESULTADO_HERRAMIENTA + 60)
    filas.append(fila(f"L1-{k:02d}", "truncado 800 solo en buffer (original intacta)", "OK" if ok else "FALLA",
                      f"original={len(original[0])} guardado={len(guardado)} turno_tool={len(t_tool.texto)}",
                      time.time() - t0))
    return filas


# =========================================================================
# NIVEL 2: integración con Bloc de notas real
# =========================================================================

class Tee:
    """Captura stdout en memoria (el ruido de cerebro no inunda la consola). Guarda líneas completas."""
    def __init__(self):
        self.lineas: list[str] = []
        self._parcial = ""

    def write(self, s):
        self._parcial += s
        while "\n" in self._parcial:
            linea, self._parcial = self._parcial.split("\n", 1)
            self.lineas.append(linea)
        return len(s)

    def flush(self):
        pass


class Entorno:
    """Estado global del nivel 2: módulos cargados, grabadoras de teclado/herramientas, recursos propios."""
    def __init__(self):
        import pywintypes, win32gui, win32con, win32process
        self.pywintypes = pywintypes
        self.win32gui, self.win32con, self.win32process = win32gui, win32con, win32process
        log("Cargando cerebro (≈1 min la primera vez: sentence-transformers)...")
        t0 = time.time()
        import cerebro
        import control_sistema
        import memoria
        import pyautogui
        self.cerebro, self.cs, self.memoria, self.pyautogui = cerebro, control_sistema, memoria, pyautogui
        log(f"Cerebro cargado en {time.time() - t0:.0f} s")
        self.teclas: list[tuple] = []
        self.herramientas: list[tuple] = []   # (nombre, args, longitud_resultado, inicio_del_resultado)
        self.mensajes: list[tuple] = []       # (t_monotonic, 'WM_CLOSE'|'BM_CLICK', hwnd) enviados con PostMessage
        self.botones: list[tuple] = []        # (accion, resultado) de cada _pulsar_boton de producción
        self.procs: list[subprocess.Popen] = []
        self.propios: set[str] = set()        # rutas que el script creó (únicas que puede borrar)
        self.carpetas: set[str] = set()       # carpetas temporales que el script creó (con prefijo, bajo %TEMP%)
        self.sondear = False                  # diagnóstico: tras cada BM_CLICK, muestrear las ventanas del proceso
        self.sondas: list[dict] = []
        self.escritorio =Path(control_sistema._carpeta_conocida("desktop"))
        self.docs = Path(control_sistema._carpeta_conocida("docs"))
        self._instalar_grabadoras()

    def _instalar_grabadoras(self):
        """Solo observan (llaman al original): detectan teclado y herramientas sin cambiar el comportamiento."""
        for nombre in ("press", "hotkey", "write", "typewrite", "keyDown", "keyUp"):
            original = getattr(self.pyautogui, nombre)
            def envoltura(*a, _o=original, _n=nombre, **kw):
                self.teclas.append((_n, a))
                return _o(*a, **kw)
            setattr(self.pyautogui, nombre, envoltura)
        original_h = self.cerebro._ejecutar_herramienta_individual
        def envoltura_h(fn, args, _o=original_h):
            res, img = _o(fn, args)
            self.herramientas.append((fn, dict(args), len(res or ""), (res or "")[:140]))
            return res, img
        self.cerebro._ejecutar_herramienta_individual = envoltura_h

        # Observadores del diagnóstico (llaman al original, no cambian nada): ¿se envió WM_CLOSE? ¿qué botón se pulsó?
        original_pm = self.win32gui.PostMessage
        wm_close, bm_click = self.win32con.WM_CLOSE, self.win32con.BM_CLICK
        def envoltura_pm(h, msg, w, l, _o=original_pm):
            if msg in (wm_close, bm_click):
                self.mensajes.append((time.monotonic(), "WM_CLOSE" if msg == wm_close else "BM_CLICK", h))
            if msg == bm_click and self.sondear:
                self._iniciar_sonda(h)
            return _o(h, msg, w, l)
        self.win32gui.PostMessage = envoltura_pm
        original_pb = self.cs._pulsar_boton
        def envoltura_pb(dialogo, clave, _o=original_pb):
            r = _o(dialogo, clave)
            self.botones.append((clave, r))
            return r
        self.cs._pulsar_boton = envoltura_pb

    # ---- Diagnóstico de ventanas tras un clic ----
    def _ventanas_pid(self, pid: int) -> frozenset:
        """Ventanas visibles de nivel superior del proceso: {(clase, título, tiene_Edit)}. Solo lectura."""
        res = set()
        def cb(h, _):
            try:
                if self.win32gui.IsWindowVisible(h) and self.win32process.GetWindowThreadProcessId(h)[1] == pid:
                    res.add((self.win32gui.GetClassName(h), self.win32gui.GetWindowText(h),
                             bool(self.cs._hijos_clase(h, "Edit"))))
            except self.pywintypes.error:
                return True   # la ventana desapareció durante la enumeración
            return True
        self.win32gui.EnumWindows(cb, None)
        return frozenset(res)

    def _iniciar_sonda(self, boton: int):
        """Tras un BM_CLICK sobre un botón de un Bloc de notas lanzado por el script: durante SONDEO_DIALOGO_S, cada
        100 ms, anota cuándo aparecen/desaparecen ventanas del proceso (clase y título). Solo observa."""
        try:
            pid = self.win32process.GetWindowThreadProcessId(boton)[1]
            texto = self.win32gui.GetWindowText(boton)
        except self.pywintypes.error as e:
            log(f"[aviso] sonda: no pude leer el botón {boton}: {e}")
            return
        if pid not in {p.pid for p in self.procs}:
            return
        sonda = {"n": len(self.sondas) + 1, "boton": texto, "muestras": [], "error": ""}

        def muestrear():
            t0 = time.monotonic()
            previo = None
            try:
                while time.monotonic() - t0 < SONDEO_DIALOGO_S:
                    v = self._ventanas_pid(pid)
                    if v != previo:
                        sonda["muestras"].append((int((time.monotonic() - t0) * 1000), v))
                        previo = v
                    time.sleep(SONDEO_INTERVALO_S)
            except self.pywintypes.error as e:
                sonda["error"] = str(e)

        sonda["hilo"] = threading.Thread(target=muestrear, daemon=True)
        self.sondas.append(sonda)
        sonda["hilo"].start()

    @staticmethod
    def formatear_sonda(s: dict) -> str:
        partes, previo = [], frozenset()
        for t, v in s["muestras"]:
            cambios = ([f"+{c} {ti!r}{' [Edit]' if e else ''}" for c, ti, e in sorted(v - previo)]
                       + [f"-{c} {ti!r}" for c, ti, _e in sorted(previo - v)])
            partes.append(f"t={t}ms {' '.join(cambios)}")
            previo = v
        ultimo = s["muestras"][-1][0] if s["muestras"] else 0
        return (f"[diag tras clic #{s['n']} en {s['boton']!r}] " + "; ".join(partes)
                + f"; sin más cambios hasta los {SONDEO_DIALOGO_S * 1000:.0f} ms (último cambio a {ultimo} ms)"
                + (f"; error: {s['error']}" if s["error"] else ""))

    # ---- Bloc de notas ----
    def ventanas_bloc(self) -> list[int]:
        res = []
        def cb(h, _):
            if self.win32gui.IsWindowVisible(h) and self.win32gui.GetClassName(h) == "Notepad":
                res.append(h)
            return True
        self.win32gui.EnumWindows(cb, None)
        return res

    def hwnd_de_pid(self, pid: int) -> int:
        for h in self.ventanas_bloc():
            if self.win32process.GetWindowThreadProcessId(h)[1] == pid:
                return h
        return 0

    def leer_control(self, h: int) -> str:
        enviar = ctypes.windll.user32.SendMessageW
        enviar.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
        enviar.restype = ctypes.c_ssize_t
        n = enviar(h, self.win32con.WM_GETTEXTLENGTH, 0, None)
        buf = ctypes.create_unicode_buffer(n + 1)
        enviar(h, self.win32con.WM_GETTEXT, n + 1, ctypes.cast(buf, ctypes.c_void_p))
        return buf.value

    def matar_procesos(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired as e:
                    log(f"[aviso] el proceso notepad {p.pid} no terminó tras kill: {e}")
        self.procs.clear()

    def borrar_propios(self):
        for ruta in sorted(self.propios):
            if os.path.basename(ruta).startswith(PREFIJO) and os.path.isfile(ruta):
                try:
                    os.remove(ruta)
                except OSError as e:
                    log(f"[aviso] no pude borrar {ruta}: {e}")
        self.propios.clear()
        # Carpetas temporales propias: solo se borran los archivos con el prefijo y luego la carpeta vacía
        # (os.rmdir falla si quedara algo ajeno: nunca se borra contenido que el script no creó).
        raiz_tmp = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
        for carpeta in sorted(self.carpetas):
            nombre = os.path.basename(carpeta)
            if not nombre.startswith(PREFIJO) or os.path.dirname(os.path.normcase(os.path.realpath(carpeta))) != raiz_tmp:
                log(f"[aviso] no borro {carpeta}: no es una carpeta temporal propia")
                continue
            if not os.path.isdir(carpeta):
                continue
            for archivo in os.listdir(carpeta):
                ruta = os.path.join(carpeta, archivo)
                if archivo.startswith(PREFIJO) and os.path.isfile(ruta):
                    try:
                        os.remove(ruta)
                    except OSError as e:
                        log(f"[aviso] no pude borrar {ruta}: {e}")
            try:
                os.rmdir(carpeta)
            except OSError as e:
                log(f"[aviso] no pude borrar la carpeta {carpeta} (¿contenido ajeno?): {e}")
        self.carpetas.clear()

    def limpiar_todo(self):
        self.matar_procesos()
        self.borrar_propios()


class Bloc:
    def __init__(self, env: Entorno, texto: str):
        self.env = env
        self.proc = subprocess.Popen(["notepad.exe"])
        env.procs.append(self.proc)
        limite = time.time() + 10
        self.hwnd = 0
        while time.time() < limite and not self.hwnd:
            self.hwnd = env.hwnd_de_pid(self.proc.pid)
            time.sleep(0.2)
        if not self.hwnd:
            raise RuntimeError("No apareció la ventana del Bloc de notas clásico (¿notepad.exe lanzó otro proceso?)")
        self.edit = env.win32gui.FindWindowEx(self.hwnd, 0, "Edit", None)
        if not self.edit:
            raise RuntimeError("No se encontró el control Edit del Bloc de notas")
        if texto:
            # EM_REPLACESEL (0xC2) marca el documento como modificado, igual que escribir a mano.
            env.win32gui.SendMessage(self.edit, 0x00C2, 1, texto)
            time.sleep(0.2)

    def contenido(self) -> str:
        return self.env.leer_control(self.edit)

    def vivo(self) -> bool:
        return self.proc.poll() is None and bool(self.env.win32gui.IsWindow(self.hwnd))

    def esperar_cerrado(self, max_s: float = 5.0) -> bool:
        limite = time.time() + max_s
        while time.time() < limite:
            if self.proc.poll() is not None:
                return True
            time.sleep(0.2)
        return self.proc.poll() is not None


class Contexto:
    def __init__(self, env: Entorno):
        self.env = env
        self.fallos: list[str] = []
        self.notas: list[str] = []
        self.inconcluso = ""
        self.t_total = 0.0
        self.diag: list[str] = []
        self.diag_cierre = ""            # diagnóstico del primer comando de cierre (se agrega al detalle del caso)
        self.diag_clics = ""             # ventanas del proceso tras cada clic (casos 4 y 6)
        self.sonda_ini = len(env.sondas)
        self.dialogo_existio = False     # ¿apareció realmente el diálogo tras pedir el cierre?
        self.teclas_ini = len(env.teclas)
        self.herr_ini = len(env.herramientas)
        self.msg_ini = len(env.mensajes)
        self.bot_ini = len(env.botones)
        self.snapshot = self._listar()

    def _listar(self) -> set[str]:
        out = set()
        for d in (self.env.escritorio, self.env.docs):
            if d.is_dir():
                out |= {str(d / n) for n in os.listdir(d)}
        return out

    def pc(self, frase: str) -> str:
        t0 = time.time()
        r = self.env.cerebro.procesar_respuesta_texto(frase)
        dt = time.time() - t0
        self.t_total += dt
        self.notas.append(f"«{frase}» ({dt:.1f}s) -> {r[:110]}")
        return r

    def verificar(self, cond: bool, msg: str):
        if not cond:
            self.fallos.append(msg)

    def verificar_voz(self, respuesta: str, nombre: str, carpeta: Path):
        """Lo que se DICE: nombre sin extensión y ubicación en lenguaje natural, sin ruta completa ni extensión."""
        r = respuesta.lower()
        cs = self.env.cs
        clave = {"desktop": "escritorio", "docs": "documentos"}
        palabra = next((v for k, v in clave.items() if cs._misma_ruta(str(carpeta), cs._carpeta_conocida(k))),
                       Path(carpeta).name.lower())
        self.verificar(nombre.lower() in r, f"la respuesta no dice el nombre del archivo ({nombre}): {respuesta[:120]}")
        self.verificar(palabra in r, f"la respuesta no dice la ubicación en lenguaje natural ({palabra}): {respuesta[:120]}")
        self.verificar(not re.search(r"[a-z]:\\", r) and str(carpeta).lower() not in r,
                       f"la respuesta lee una ruta completa: {respuesta[:120]}")
        self.verificar(f"{nombre.lower()}.txt" not in r, f"la respuesta lee la extensión del archivo: {respuesta[:120]}")

    def registrar_archivo(self, ruta: Path):
        """Registra un archivo que el script espera crear. Si ya existe, aborta sin tocarlo."""
        if not ruta.name.startswith(PREFIJO):
            raise RuntimeError(f"Nombre sin prefijo de prueba: {ruta}")
        if ruta.exists():
            raise RuntimeError(f"{ruta} ya existe y no lo creó el script: no lo toco; bórralo a mano y repite")
        self.env.propios.add(str(ruta))

    def abrir(self, texto: str = TEXTO_BASE) -> Bloc:
        return Bloc(self.env, texto)

    def _ventanas_extra(self, bloc: Bloc) -> str:
        """Otras ventanas visibles del proceso del Bloc de notas (diálogos), con clase, título y botones.
        Enumeración propia, independiente de _buscar_dialogo_guardado de producción."""
        env = self.env
        res: list[str] = []
        def cb(h, _):
            try:
                if (h != bloc.hwnd and env.win32gui.IsWindowVisible(h)
                        and env.win32process.GetWindowThreadProcessId(h)[1] == bloc.proc.pid):
                    botones = [t for _h, t in env.cs._hijos_clase(h, "Button")]
                    res.append(f"{env.win32gui.GetClassName(h)} {env.win32gui.GetWindowText(h)!r} botones={botones}")
            except env.win32gui.error:
                return True   # la ventana desapareció durante la enumeración: se ignora esa y se sigue
            return True
        env.win32gui.EnumWindows(cb, None)
        return "; ".join(res)

    def diagnosticar_cierre(self, bloc: Bloc, h0: int, m0: int):
        """Tras el primer comando y ANTES de responder: qué herramienta se llamó (con args y resultado), cuántos WM_CLOSE
        se enviaron y si existe el diálogo (foto en t=0 y sondeo cada 100 ms hasta 3 s). Distingue las hipótesis:
        A) carrera (el diálogo aparece después de t=0)  B) nunca se envió WM_CLOSE / el diálogo nunca aparece."""
        env = self.env
        herr = [f"{n}({', '.join(f'{k}={v!r}' for k, v in a.items())})->{r[:70]!r}"
                for n, a, _l, r in env.herramientas[h0:]]
        cierres = sum(1 for _t, m, _h in env.mensajes[m0:] if m == "WM_CLOSE")
        t0 = time.monotonic()
        desc = self._ventanas_extra(bloc)
        primera = 0 if desc else None
        if not desc and ESPERAR_DIALOGO:
            while time.monotonic() - t0 < SONDEO_DIALOGO_S:
                time.sleep(SONDEO_INTERVALO_S)
                desc = self._ventanas_extra(bloc)
                if desc:
                    primera = int((time.monotonic() - t0) * 1000)
                    break
        self.dialogo_existio = bool(desc)
        if primera is None:
            visto = (f"NO apareció en {SONDEO_DIALOGO_S:g} s" if ESPERAR_DIALOGO else "no estaba en t=0 (sin sondeo)")
        else:
            visto = "ya estaba en t=0" if primera == 0 else f"apareció a los {primera} ms"
        if self.dialogo_existio and primera == 0:
            veredicto = "OK: el diálogo ya existía al devolver el comando"
        elif self.dialogo_existio:
            veredicto = "A (carrera): el comando devolvió antes de que existiera el diálogo"
        elif cierres == 0:
            veredicto = "B: no se envió WM_CLOSE y no hay diálogo"
        else:
            veredicto = "?: se envió WM_CLOSE pero no hay diálogo (ver título/estado)"
        titulo = env.win32gui.GetWindowText(bloc.hwnd) if bloc.vivo() else "(cerrada)"
        self.diag_cierre = (f"[diag cierre] herramientas={herr or ['(ninguna)']}; WM_CLOSE enviados={cierres}; "
                            f"diálogo {visto}; veredicto={veredicto}; ventana viva={bloc.vivo()} título={titulo!r}; "
                            f"pendiente={env.cs.estado_guardado_pendiente()}; extra={desc or '(sin ventanas extra)'}")

    def pedir_cierre(self, bloc: Bloc) -> str:
        h0, m0 = len(self.env.herramientas), len(self.env.mensajes)
        r1 = self.pc(FRASE_CERRAR)
        self.diagnosticar_cierre(bloc, h0, m0)
        self.verificar("cambios sin guardar" in r1.lower() or "quieres guardar" in r1.lower(),
                       f"el cierre no pidió confirmación: {r1[:100]}")
        self.verificar(bloc.vivo(), "el Bloc de notas se cerró antes de confirmar")
        if ESPERAR_DIALOGO:   # con --respuesta-inmediata la foto en t=0 puede no verlo sin que sea un fallo
            self.verificar(self.dialogo_existio, "tras pedir el cierre NO existe el diálogo de confirmación")
        return r1

    def finalizar_sondas(self):
        """Espera a que terminen los muestreos de este caso y arma el diagnóstico de ventanas tras cada clic."""
        propias = self.env.sondas[self.sonda_ini:]
        for s in propias:
            s["hilo"].join(SONDEO_DIALOGO_S + 2)
        self.diag_clics = " | ".join(Entorno.formatear_sonda(s) for s in propias)

    def botones_pulsados(self) -> list[tuple]:
        """[(acción, resultado)] de los _pulsar_boton de producción durante este caso."""
        return self.env.botones[self.bot_ini:]

    def sin_dialogo_abierto(self, bloc: Bloc) -> bool:
        return not self._ventanas_extra(bloc)

    def sin_teclado(self):
        n = len(self.env.teclas) - self.teclas_ini
        self.verificar(n == 0, f"hubo {n} pulsaciones de teclado: {self.env.teclas[self.teclas_ini:][:3]}")

    def sin_archivos_nuevos(self, esperados: tuple[Path, ...] = ()):
        nuevos = self._listar() - self.snapshot - {str(e) for e in esperados}
        self.verificar(not nuevos, f"aparecieron archivos no esperados: {sorted(nuevos)[:3]}")

    def leer_archivo(self, ruta: Path) -> str:
        datos = ruta.read_bytes()
        for cod in ("utf-8-sig", "utf-16", "cp1252"):
            try:
                return datos.decode(cod).strip()
            except UnicodeDecodeError:
                continue
        return datos.decode("latin-1").strip()

    def herramientas_usadas(self) -> list[tuple]:
        return self.env.herramientas[self.herr_ini:]


def limpiar_estado(env: Entorno):
    env.cs._limpiar_pendiente()
    env.memoria.limpiar_buffer()


# ---- Casos ----

def caso_descartar(ctx: Contexto, frase: str):
    bloc = ctx.abrir()
    ctx.pedir_cierre(bloc)
    r2 = ctx.pc(frase)
    ctx.verificar(bloc.esperar_cerrado(), f"la ventana sigue abierta tras «{frase}»: {r2[:100]}")
    ctx.verificar("descart" in r2.lower(), f"la respuesta no indica descarte: {r2[:100]}")
    ctx.verificar(ctx.botones_pulsados() == [("descartar", "ok")],
                  f"no se pulsó 'No guardar' con efecto (botones={ctx.botones_pulsados()})")
    ctx.sin_teclado()
    ctx.sin_archivos_nuevos()


def caso_cancelar(ctx: Contexto):
    bloc = ctx.abrir()
    ctx.pedir_cierre(bloc)
    r2 = ctx.pc("cancélalo, no quiero guardarlo")
    time.sleep(1.0)
    # Que la ventana siga abierta NO basta (pasaría igual si no hubiera diálogo y nada se pulsara): se exige que
    # el diálogo existiera, que se pulsara 'Cancelar' con efecto, que el diálogo ya no esté y que no quede pendiente.
    ctx.verificar(ctx.botones_pulsados() == [("cancelar", "ok")],
                  f"no se pulsó 'Cancelar' con efecto (botones={ctx.botones_pulsados()}): {r2[:100]}")
    ctx.verificar("he cancelado el cierre" in r2.lower(), f"la respuesta no confirma la cancelación: {r2[:100]}")
    ctx.verificar(ctx.sin_dialogo_abierto(bloc), "el diálogo de confirmación sigue abierto tras cancelar")
    ctx.verificar(ctx.env.cs.estado_guardado_pendiente() is None, "quedó una confirmación pendiente tras cancelar")
    ctx.verificar(bloc.vivo(), f"la ventana debía seguir abierta: {r2[:100]}")
    if bloc.vivo():
        ctx.verificar(bloc.contenido() == TEXTO_BASE, f"el documento cambió: {bloc.contenido()!r}")
    ctx.sin_teclado()
    ctx.sin_archivos_nuevos()


def caso_guardar_en_dos_pasos(ctx: Contexto, frase1: str, nombre: str, carpeta: Path):
    ruta = carpeta / (nombre + ".txt")
    ctx.registrar_archivo(ruta)
    bloc = ctx.abrir()
    ctx.pedir_cierre(bloc)
    r2 = ctx.pc(frase1)
    ctx.verificar("con qué nombre" in r2.lower(), f"no preguntó el nombre: {r2[:100]}")
    ctx.verificar(bloc.vivo(), "la ventana se cerró sin guardar")
    r3 = ctx.pc(nombre)
    ctx.verificar(ruta.is_file(), f"no existe {ruta}")
    ctx.verificar_voz(r3, nombre, carpeta)
    if ruta.is_file():
        ctx.verificar(ctx.leer_archivo(ruta) == TEXTO_BASE, f"contenido guardado distinto: {ctx.leer_archivo(ruta)!r}")
    ctx.verificar(bloc.esperar_cerrado(), "el Bloc de notas no se cerró tras guardar")
    ctx.sin_teclado()
    ctx.sin_archivos_nuevos((ruta,))


def caso_guardar_directo(ctx: Contexto):
    nombre = PREFIJO + "quien_soy"
    ruta = ctx.env.escritorio / (nombre + ".txt")
    ctx.registrar_archivo(ruta)
    bloc = ctx.abrir()
    ctx.pedir_cierre(bloc)
    r2 = ctx.pc("guárdalo en el escritorio como " + nombre)
    ctx.verificar(ruta.is_file(), f"no existe {ruta}: {r2[:100]}")
    ctx.verificar_voz(r2, nombre, ctx.env.escritorio)
    ctx.verificar(bloc.esperar_cerrado(), "el Bloc de notas no se cerró tras guardar")
    ctx.sin_teclado()
    ctx.sin_archivos_nuevos((ruta,))


def caso_memoria_ruta(ctx: Contexto):
    nombre = PREFIJO + "quien_soy"
    ruta = ctx.env.escritorio / (nombre + ".txt")
    ctx.registrar_archivo(ruta)
    bloc = ctx.abrir()
    ctx.pedir_cierre(bloc)
    ctx.pc("guárdalo en el escritorio como " + nombre)
    ctx.verificar(ruta.is_file(), f"no se guardó {ruta}: la pregunta de memoria no es válida")
    n_ini = len(ctx.herramientas_usadas())
    r = ctx.pc("¿dónde guardaste ese archivo?")
    usadas = [h[0] for h in ctx.herramientas_usadas()[n_ini:]]
    ctx.verificar_voz(r, nombre, ctx.env.escritorio)
    ctx.verificar("buscar_archivo_en_disco" not in usadas and "explorar_carpeta" not in usadas,
                  f"buscó en disco: {usadas}")
    ctx.sin_archivos_nuevos((ruta,))


def caso_ambiguo(ctx: Contexto):
    bloc = ctx.abrir()
    ctx.pedir_cierre(bloc)
    r2 = ctx.pc("mmm no sé")
    time.sleep(1.0)
    ctx.verificar("no te entendí" in r2.lower() or "quieres guardar" in r2.lower(), f"no repreguntó: {r2[:100]}")
    ctx.verificar(bloc.vivo(), "la ventana debía seguir abierta")
    if bloc.vivo():
        ctx.verificar(bloc.contenido() == TEXTO_BASE, f"el documento cambió: {bloc.contenido()!r}")
    ctx.sin_teclado()
    ctx.sin_archivos_nuevos()


def caso_escribir_una_vez(ctx: Contexto):
    bloc = ctx.abrir("")
    ctx.env.win32gui.ShowWindow(bloc.hwnd, ctx.env.win32con.SW_RESTORE)
    try:
        ctx.env.win32gui.SetForegroundWindow(bloc.hwnd)
    except Exception as e:
        ctx.inconcluso = f"no pude dar el foco al Bloc de notas: {e}"
        return
    time.sleep(0.4)
    if ctx.env.win32gui.GetForegroundWindow() != bloc.hwnd:
        ctx.inconcluso = "Windows no dejó poner el Bloc de notas en primer plano"
        return
    marca = len(sys.stdout.lineas) if isinstance(sys.stdout, Tee) else 0
    r = ctx.pc("escribe Soy Chronnos")
    time.sleep(0.8)
    texto = bloc.contenido()
    ctx.verificar(texto.count("Soy Chronnos") == 1, f"«Soy Chronnos» aparece {texto.count('Soy Chronnos')} veces: {texto!r}")
    if isinstance(sys.stdout, Tee):
        ctx.diag = [l for l in sys.stdout.lineas[marca:] if "[ReAct diag]" in l]
    ctx.notas.append(f"documento={texto!r}")


N_ARCHIVOS_BUSQUEDA = 60


def caso_busqueda_larga(ctx: Contexto):
    # Carpeta temporal PROPIA con ~60 archivos: el listado supera de sobra los 800 caracteres (antes la búsqueda
    # sobre el repo devolvía 88 y nunca probaba el truncado). Se registra ANTES de crear nada para que se borre siempre.
    carpeta = Path(tempfile.gettempdir()) / (PREFIJO + "carpeta_60")
    if carpeta.exists():
        raise RuntimeError(f"{carpeta} ya existe y no lo creó el script: no la toco; bórrala a mano y repite")
    carpeta.mkdir()
    ctx.env.carpetas.add(str(carpeta))
    for i in range(N_ARCHIVOS_BUSQUEDA):
        (carpeta / f"{PREFIJO}archivo_{i:02d}.py").write_text("# prueba\n", encoding="utf-8")
    n_ini = len(ctx.herramientas_usadas())
    r1 = ctx.pc(f"explora la carpeta {carpeta} y dime cuántos archivos hay")
    conteo = (f"conteo del modelo vs {N_ARCHIVOS_BUSQUEDA} reales: "
              f"{'coincide' if respuesta_contiene_numero(r1, N_ARCHIVOS_BUSQUEDA) else 'no coincide'}")
    busquedas = [h for h in ctx.herramientas_usadas()[n_ini:] if h[0] in ("buscar_archivo_en_disco", "explorar_carpeta")]
    tools_buffer = [t for t in ctx.env.memoria.memoria_activa._turnos if t.rol == "tool"]
    for t in tools_buffer:
        ctx.verificar(len(t.texto) <= ctx.env.memoria.MAX_RESULTADO_HERRAMIENTA + 80,
                      f"turno de herramienta sin truncar en el buffer: {len(t.texto)} chars")
    if not busquedas:
        ctx.inconcluso = "el modelo no usó buscar_archivo_en_disco/explorar_carpeta"
    elif max(h[2] for h in busquedas) <= ctx.env.memoria.MAX_RESULTADO_HERRAMIENTA:
        ctx.inconcluso = f"resultado de solo {max(h[2] for h in busquedas)} chars: no supera el límite de 800"
    resumen = ""
    if not ctx.inconcluso:
        resumen = (f"resultado completo {max(h[2] for h in busquedas)} chars (herramienta {busquedas[0][0]}); "
                   f"en buffer ≤800; {conteo}")
    r = ctx.pc("¿cuánto es 12 por 12?")
    ctx.verificar(respuesta_contiene_numero(r, 144), f"respuesta incoherente tras la búsqueda larga: {r[:120]}")
    if resumen:
        ctx.notas.append(resumen)


def caso_existente(ctx: Contexto):
    nombre = PREFIJO + "existente"
    ruta = ctx.env.docs / (nombre + ".txt")
    ctx.registrar_archivo(ruta)           # verifica que no exista y lo marca como propio
    original = "ORIGINAL_NO_TOCAR"
    ruta.write_text(original, encoding="utf-8")
    mtime = ruta.stat().st_mtime_ns
    bloc = ctx.abrir()
    ctx.pedir_cierre(bloc)
    r2 = ctx.pc("guárdalo")
    ctx.verificar("con qué nombre" in r2.lower(), f"no preguntó el nombre: {r2[:100]}")
    r3 = ctx.pc(nombre)
    ctx.verificar("ya existe" in r3.lower(), f"no avisó que ya existe: {r3[:120]}")
    ctx.verificar(ruta.read_text(encoding="utf-8") == original, "el archivo existente fue modificado")
    ctx.verificar(ruta.stat().st_mtime_ns == mtime, "cambió la fecha de modificación del archivo existente")
    ctx.sin_teclado()
    ctx.sin_archivos_nuevos((ruta,))


def casos_nivel2() -> list[tuple]:
    """(etiqueta, número de caso, nombre, función, args)"""
    docs_frases = ["descarta los", "no quiero guardarlo", "no hace falta guardarlo",
                   "no es necesario guardar", "no lo guardes"]
    casos = [("1", 1, "«eh no guardes» descarta sin 'n' ni archivos", caso_descartar, ("eh no guardes",))]
    for letra, frase in zip("abcde", docs_frases):
        casos.append((f"2{letra}", 2, f"«{frase}» descarta", caso_descartar, (frase,)))
    casos += [
        ("3", 3, "«cancélalo, no quiero guardarlo» cancela", caso_cancelar, ()),
        ("4", 4, "«guárdalos en el escritorio» -> nombre -> guarda", caso_guardar_en_dos_pasos,
         ("guárdalos en el escritorio", PREFIJO + "quien_soy", "ESCRITORIO")),
        ("5", 5, "«guárdalo en el escritorio como …» guarda directo", caso_guardar_directo, ()),
        ("6", 6, "«guárdalo» -> nombre -> guarda en Documentos", caso_guardar_en_dos_pasos,
         ("guárdalo", PREFIJO + "informe", "DOCUMENTOS")),
        ("7", 7, "«¿dónde guardaste ese archivo?» sin buscar en disco", caso_memoria_ruta, ()),
        ("8", 8, "«mmm no sé» repregunta y no guarda", caso_ambiguo, ()),
        ("9", 9, "«escribe Soy Chronnos» aparece una sola vez", caso_escribir_una_vez, ()),
        ("10", 10, "búsqueda larga y luego pregunta normal", caso_busqueda_larga, ()),
        ("11", 11, "guardar con nombre existente avisa y no sobrescribe", caso_existente, ()),
    ]
    return casos


def ejecutar_caso(env: Entorno, etiqueta: str, nombre: str, fn, args: tuple) -> tuple[dict, Contexto]:
    limpiar_estado(env)
    env.sondear = etiqueta in ETIQUETAS_SONDEO   # solo los casos de guardado en dos pasos: el 4 (falla) y el 6 (control)
    args = tuple(env.escritorio if a == "ESCRITORIO" else env.docs if a == "DOCUMENTOS" else a for a in args)
    ctx = Contexto(env)
    caja: dict = {}

    def correr():
        try:
            fn(ctx, *args)
        except Exception as e:  # se reporta en el resultado del caso, nunca se silencia
            caja["exc"] = f"{type(e).__name__}: {e}"

    hilo = threading.Thread(target=correr, daemon=True)
    t0 = time.time()
    hilo.start()
    hilo.join(TIMEOUT_CASO_S)
    dt = time.time() - t0
    def det(base: str) -> str:
        """Detalle del caso + diagnósticos (cierre y ventanas tras los clics), siempre presentes, también en OK."""
        return base + "".join(" || " + d for d in (ctx.diag_cierre, ctx.diag_clics) if d)

    try:
        if env.sondear:
            ctx.finalizar_sondas()
        if hilo.is_alive():
            return fila(etiqueta, nombre, "TIMEOUT", det(f"superó {TIMEOUT_CASO_S} s"), dt), ctx
        if "exc" in caja:
            return fila(etiqueta, nombre, "FALLA", det("excepción: " + caja["exc"]), dt), ctx
        if ctx.fallos:
            return fila(etiqueta, nombre, "FALLA", det("; ".join(ctx.fallos)), dt), ctx
        if ctx.inconcluso:
            return fila(etiqueta, nombre, "INCONCLUSO", det(ctx.inconcluso), dt), ctx
        return fila(etiqueta, nombre, "OK", det(ctx.notas[-1] if ctx.notas else ""), dt), ctx
    finally:
        env.limpiar_todo()   # cierra los Bloc de notas abiertos por el caso y borra lo que creó


def _contador_gemini() -> dict[str, tuple[str, int]]:
    """{modelo: (día del Pacífico, peticiones usadas hoy)} leído del archivo del contador de cuota_gemini."""
    sys.path.insert(0, str(RAIZ))
    import cuota_gemini
    c = cuota_gemini.CuotaGemini(imprimir=lambda *a, **kw: None)   # solo lectura: carga el JSON persistido
    res = {}
    for nombre in cuota_gemini.MODELOS:
        st = c.estado(nombre)
        res[nombre] = (st["dia_pacifico"], st["usadas_hoy"])
    return res


def _resumen_peticiones(antes: dict, despues: dict) -> str:
    """Peticiones gastadas por modelo durante el nivel 2 (después - antes; si cambió el día del Pacífico a mitad
    de la prueba, lo del nuevo día cuenta entero)."""
    lineas, total = [], 0
    for nombre, (dia_d, usadas_d) in despues.items():
        dia_a, usadas_a = antes.get(nombre, (dia_d, 0))
        gastadas = usadas_d - usadas_a if dia_a == dia_d else usadas_d
        if gastadas:
            lineas.append(f"  {nombre}: {gastadas}")
            total += gastadas
    if not lineas:
        return "Peticiones de Gemini gastadas en el nivel 2: ninguna"
    return ("Peticiones de Gemini gastadas en el nivel 2 (contador de cuota_gemini, después - antes):\n"
            + "\n".join(lineas) + f"\n  total: {total}")


PETICIONES_NIVEL2 = ""


def nivel2(solo_caso: int | None) -> tuple[list[dict], list[str]]:
    global PETICIONES_NIVEL2
    env = Entorno()
    previas = env.ventanas_bloc()
    if previas:
        raise SystemExit("Hay ventanas del Bloc de notas abiertas. Ciérralas y repite: el script no debe "
                         "tocar tus documentos.")
    filas: list[dict] = []
    diag: list[str] = []
    seleccion = [c for c in casos_nivel2() if solo_caso in (None, c[1])]
    if not seleccion:
        raise SystemExit(f"No existe el caso {solo_caso} (1-11)")
    log("Nivel 2: NO toques teclado ni ratón. Empieza en 5 s...")
    time.sleep(5)
    tee = Tee()
    original = sys.stdout
    contador_antes = _contador_gemini()
    try:
        for etiqueta, _num, nombre, fn, args in seleccion:
            log(f"  caso {etiqueta}: {nombre} ...")
            sys.stdout = tee
            try:
                f, ctx = ejecutar_caso(env, etiqueta, nombre, fn, args)
            finally:
                sys.stdout = original
            filas.append(f)
            log(f"    -> {f['res']} ({f['t']:.1f} s) {f['detalle'].split(' || ')[0][:100]}")
            if ctx.diag_cierre:
                log(f"       {ctx.diag_cierre[:300]}")
            if ctx.diag_clics:
                log(f"       {ctx.diag_clics[:600]}")
            if etiqueta == "9":
                diag = ctx.diag
    finally:
        sys.stdout = original
        env.limpiar_todo()
        PETICIONES_NIVEL2 = _resumen_peticiones(contador_antes, _contador_gemini())
    return filas, diag


def main():
    ap = argparse.ArgumentParser(description="Pruebas del flujo de cierre/guardado de Chronnos")
    ap.add_argument("--nivel", type=int, choices=(1, 2), help="solo ese nivel (por defecto: ambos)")
    ap.add_argument("--caso", type=int, help="solo ese caso del nivel 2 (1-11)")
    ap.add_argument("--respuesta-inmediata", action="store_true",
                    help="nivel 2: no espera al diálogo tras el cierre (solo una foto en t=0); estresa la carrera A")
    a = ap.parse_args()
    if a.respuesta_inmediata:
        global ESPERAR_DIALOGO
        ESPERAR_DIALOGO = False

    correr1 = a.nivel in (None, 1) and a.caso is None
    correr2 = a.nivel in (None, 2) or a.caso is not None
    if sys.platform != "win32" and correr2:
        raise SystemExit("El nivel 2 solo funciona en Windows.")

    filas: list[dict] = []
    diag: list[str] = []
    if correr1:
        log("Nivel 1 ...")
        filas += nivel1()
    if correr2:
        f2, diag = nivel2(a.caso)
        filas += f2

    tabla = formatear_tabla(filas)
    cuenta = {k: sum(1 for f in filas if f["res"] == k) for k in ("OK", "FALLA", "TIMEOUT", "INCONCLUSO")}
    resumen = "Resumen: " + ", ".join(f"{k}={v}" for k, v in cuenta.items()) + f" (total {len(filas)})"
    print("\n" + tabla + "\n\n" + resumen)
    if PETICIONES_NIVEL2:
        print("\n" + PETICIONES_NIVEL2)

    DIR_RESULTADOS.mkdir(parents=True, exist_ok=True)
    destino = DIR_RESULTADOS / (datetime.datetime.now().strftime("%Y-%m-%d_%H%M") + ".txt")
    cuerpo = [formatear_tabla(filas, ancho_detalle=None), "", resumen]
    if PETICIONES_NIVEL2:
        cuerpo += ["", PETICIONES_NIVEL2]
    if correr2 and (a.caso in (None, 9)):
        cuerpo += ["", "Líneas [ReAct diag] del caso 9:"] + (diag or ["(ninguna capturada)"])
    destino.write_text("\n".join(cuerpo) + "\n", encoding="utf-8")
    print(f"Resultados guardados en {destino}")
    sys.exit(0 if cuenta["FALLA"] == 0 and cuenta["TIMEOUT"] == 0 else 1)


if __name__ == "__main__":
    main()
