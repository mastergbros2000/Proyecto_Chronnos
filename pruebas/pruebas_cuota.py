"""Pruebas de nivel 1 de la cuota local de Gemini (cuota_gemini.py), con RELOJ SIMULADO: sin red, sin dormir de verdad.

Uso:  .\\venv\\Scripts\\python.exe pruebas\\pruebas_cuota.py
Cubre: rotación en la ruta compleja, salto por RPD agotado, espera por RPM, reinicio a medianoche del Pacífico,
persistencia en disco y autocalibración por 429.
"""
import ast
import dataclasses
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
import cuota_gemini as cg  # noqa: E402

M36, M38, MH = "gemini-3.6-flash", "gemini-3.8-flash", "gemini-4-hydrogen"
L35, L31, L25 = "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"


def utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


class Reloj:
    """Reloj simulado: dormir() solo avanza el tiempo."""
    def __init__(self, t: float):
        self.t, self.dormidos = t, []

    def __call__(self) -> float:
        return self.t

    def dormir(self, s: float):
        self.dormidos.append(s)
        self.t += s


class Entorno:
    def __init__(self, t0: float):
        self.dir = tempfile.mkdtemp(prefix="_prueba_chronnos_cuota_")
        self.archivo = os.path.join(self.dir, "cuota_gemini.json")
        self.reloj = Reloj(t0)
        self.logs: list[str] = []

    def nueva(self) -> cg.CuotaGemini:
        return cg.CuotaGemini(self.archivo, reloj=self.reloj, dormir=self.reloj.dormir, imprimir=self.logs.append)

    def usar(self, c: cg.CuotaGemini, modelo: str, n: int, separacion_s: float = 0.0):
        for _ in range(n):
            c.registrar(modelo)
            self.reloj.t += separacion_s

    def limpiar(self):
        for f in Path(self.dir).glob("*"):
            f.unlink()
        os.rmdir(self.dir)


# Todos los modelos con herramientas e imagen CONFIRMADAS, para probar la rotación sin depender del sondeo real.
def _todos_capaces():
    return {n: dataclasses.replace(m, herramientas=True, imagen=True) for n, m in cg.MODELOS.items()}


T_BASE = utc(2026, 12, 2, 18, 0, 0)   # 10:00 en el Pacífico (PST), 15:00 en Chile (verano)

RESULTADOS: list[tuple[str, bool, str]] = []


def prueba(nombre: str, ok: bool, detalle: str = ""):
    RESULTADOS.append((nombre, bool(ok), detalle))


def con_entorno(t0: float = T_BASE):
    env = Entorno(t0)
    return env, env.nueva()


def pruebas_dia_pacifico():
    env, c = con_entorno()
    try:
        casos = [
            ("invierno: 07:59:59 UTC aún es el día anterior", utc(2026, 12, 3, 7, 59, 59), "2026-12-02"),
            ("invierno: 08:00:00 UTC (00:00 PST) cambia de día", utc(2026, 12, 3, 8, 0, 0), "2026-12-03"),
            ("verano: 06:59:59 UTC aún es el día anterior", utc(2026, 7, 16, 6, 59, 59), "2026-07-15"),
            ("verano: 07:00:00 UTC (00:00 PDT) cambia de día", utc(2026, 7, 16, 7, 0, 0), "2026-07-16"),
        ]
        for nombre, t, esperado in casos:
            obt = c.dia_pacifico(t)
            prueba(f"día del Pacífico — {nombre}", obt == esperado, f"obtenido={obt}")
        # 05:00 en Chile (verano austral) = medianoche del Pacífico
        chile = ZoneInfo("America/Santiago")
        t_reinicio = utc(2026, 12, 3, 8, 0, 0)
        hora_chile = datetime.fromtimestamp(t_reinicio, chile).strftime("%H:%M")
        prueba("el reinicio del Pacífico cae a las 05:00 en Chile (diciembre)", hora_chile == "05:00", hora_chile)
        # Segundos hasta el reinicio
        s = c.segundos_hasta_reinicio(utc(2026, 12, 3, 7, 59, 0))
        prueba("segundos hasta el reinicio: 60 s antes de medianoche", abs(s - 60) < 1e-6, f"{s}")
        s = c.segundos_hasta_reinicio(utc(2026, 12, 3, 8, 0, 0))
        prueba("segundos hasta el reinicio: justo en el reinicio faltan 24 h", abs(s - 86400) < 1e-6, f"{s}")
        # Cambio de horario (PDT -> PST el 1-nov-2026): el día tiene 25 h
        s = c.segundos_hasta_reinicio(utc(2026, 11, 1, 7, 0, 0))   # 00:00 PDT del 1-nov
        prueba("día de cambio de horario: dura 25 h hasta la medianoche siguiente", abs(s - 25 * 3600) < 1e-6, f"{s / 3600} h")
    finally:
        env.limpiar()


def pruebas_rotacion_compleja():
    original = cg.MODELOS
    cg.MODELOS = _todos_capaces()
    env, c = con_entorno()
    try:
        prueba("sin uso: rotación en el orden fijo 3.6, 3.8, hydrogen y luego 3.5-flash-lite",
               c.ruta(True) == [M36, M38, MH, L35], str(c.ruta(True)))
        env.usar(c, M36, 10)
        env.usar(c, MH, 7)
        env.usar(c, M38, 3)
        ruta = c.ruta(True)
        prueba("rota al que tiene más cuota restante hoy (3.8:17, hydrogen:13, 3.6:10)",
               ruta == [M38, MH, M36, L35], str(ruta))
        env.usar(c, M38, 14)   # 3.8 queda con 3 restantes
        prueba("tras gastar 3.8 pasa al siguiente con más cuota (hydrogen)", c.ruta(True)[0] == MH, str(c.ruta(True)))
        # empate: orden fijo
        env2, c2 = con_entorno()
        env2.usar(c2, M36, 5); env2.usar(c2, M38, 5); env2.usar(c2, MH, 5)
        prueba("empate de cuota: se respeta el orden fijo", c2.ruta(True)[:3] == [M36, M38, MH], str(c2.ruta(True)))
        env2.limpiar()
        # se agotan las tres: cae a 3.5-flash-lite
        env3, c3 = con_entorno()
        for m in (M36, M38, MH):
            env3.usar(c3, m, 20, separacion_s=13)   # separadas para no chocar con el RPM
        elegido = c3.elegir(True)
        prueba("las tres agotadas: elige 3.5-flash-lite", elegido == L35, f"elegido={elegido}")
        env3.limpiar()
        # ruta rápida
        prueba("ruta RÁPIDA fija: 3.5-lite, 3.1-lite (2.5-lite fuera: 404 en el sondeo)", c.ruta(False) == [L35, L31], str(c.ruta(False)))
    finally:
        cg.MODELOS = original
        env.limpiar()


def pruebas_rpd():
    original = cg.MODELOS
    cg.MODELOS = _todos_capaces()
    env, c = con_entorno()
    try:
        env.usar(c, M36, 19, separacion_s=13)
        prueba("19/20: aún se puede usar", c.decision(M36)[0] == "ok", str(c.decision(M36)))
        env.usar(c, M36, 1, separacion_s=13)
        accion, motivo = c.decision(M36)
        prueba("20/20: RPD agotado -> se salta", accion == "saltar" and "RPD agotado" in motivo, f"{accion} {motivo}")
        n_antes = c.estado(M36)["usadas_hoy"]
        ok = c.reservar(M36)
        prueba("reservar un modelo con RPD agotado no llama ni cuenta", ok is False and c.estado(M36)["usadas_hoy"] == n_antes,
               f"ok={ok} usadas={c.estado(M36)['usadas_hoy']}")
        prueba("RPD desconocido (3.1-lite) no bloquea hasta calibrarse", c.restante_hoy(L31) == float("inf"), "")
        env.usar(c, L31, 600, separacion_s=5)   # sin RPD conocido nunca se salta por día
        prueba("RPD desconocido: 600 usos y sigue elegible por día", c.decision(L31)[0] in ("ok", "saltar")
               and "RPD" not in str(c.decision(L31)[1]), str(c.decision(L31)))
    finally:
        cg.MODELOS = original
        env.limpiar()


def pruebas_rpm():
    original = cg.MODELOS
    cg.MODELOS = _todos_capaces()
    env, c = con_entorno()
    try:
        t0 = env.reloj.t
        env.usar(c, M36, 5, separacion_s=1.0)   # 5 en 5 s: RPM lleno (límite 5)
        # el más antiguo (t0) sale de la ventana en t0+60; ahora es t0+5
        accion, valor = c.decision(M36, max_espera_s=3.0)
        prueba("RPM lleno y la espera (55 s) supera el máximo: se pasa al siguiente modelo", accion == "saltar", f"{accion} {valor}")
        env.reloj.t = t0 + 58.0
        accion, valor = c.decision(M36, max_espera_s=3.0)
        prueba("RPM lleno y faltan 2 s: espera exactamente lo justo", accion == "esperar" and abs(valor - 2.0) < 1e-6, f"{accion} {valor}")
        accion, _ = c.decision(M36, max_espera_s=0.0)
        prueba("ruta RÁPIDA (espera máxima 0): nunca espera", accion == "saltar", accion)
        env.reloj.dormidos.clear()
        ok = c.reservar(M36, max_espera_s=3.0)
        prueba("reservar espera con dormir() simulado y luego cuenta la petición",
               ok and len(env.reloj.dormidos) == 1 and abs(env.reloj.dormidos[0] - 2.05) < 1e-6
               and env.reloj.t >= t0 + 60.0, f"ok={ok} dormidos={env.reloj.dormidos} t={env.reloj.t - t0:.2f}")
        prueba("tras esperar hay otra vez 5 en la ventana (la del t0 salió, entró la nueva)",
               len(c.estado(M36)["ultimas_60s"]) == 5, str(len(c.estado(M36)["ultimas_60s"])))
        # la ventana es móvil de 60 s
        env.reloj.t += 61
        prueba("pasados 60 s la ventana queda vacía", len(c.estado(M36)["ultimas_60s"]) == 0, "")
        # RÁPIDO: 3.5-lite lleno (15/min) -> pasa a 3.1-lite sin esperar
        env4, c4 = con_entorno()
        env4.usar(c4, L35, 15, separacion_s=0.5)
        elegido = c4.elegir(False)
        prueba("RÁPIDO con 3.5-lite en su RPM (15/15): pasa a 3.1-lite sin esperar",
               elegido == L31 and not env4.reloj.dormidos, f"elegido={elegido} dormidos={env4.reloj.dormidos}")
        env4.limpiar()
        # COMPLEJO: el primero está en RPM con 1 s de espera -> espera en vez de saltar a un modelo con menos cuota
        env5, c5 = con_entorno()
        for m in (M38, MH):
            env5.usar(c5, m, 10, separacion_s=7)    # los otros dos quedan con menos cuota
        env5.reloj.t = env5.reloj.t   # 3.6 intacto: es el de más cuota
        t_ini = env5.reloj.t
        for i in range(5):
            c5.registrar(M36); env5.reloj.t += 0.01
        env5.reloj.t = t_ini + 59.0   # los registros de 3.6 salen de la ventana en t_ini+60 -> faltan ~1 s
        elegido = c5.elegir(True, espera_max_s=3.0)
        prueba("COMPLEJO: espera ≤3 s por el modelo con más cuota en vez de saltarlo", elegido == M36 and env5.reloj.dormidos,
               f"elegido={elegido} dormidos={env5.reloj.dormidos}")
        env5.limpiar()
    finally:
        cg.MODELOS = original
        env.limpiar()


def pruebas_reinicio_medianoche():
    original = cg.MODELOS
    cg.MODELOS = _todos_capaces()
    t_antes = utc(2026, 12, 3, 7, 30, 0)    # 23:30 PST del 2-dic
    env, c = con_entorno(t_antes)
    try:
        env.usar(c, M36, 20, separacion_s=13.0)   # agota el RPD (y el minuto queda libre) antes de medianoche
        env.reloj.t = utc(2026, 12, 3, 7, 59, 59)
        accion, _ = c.decision(M36)
        prueba("23:59:59 PT: sigue agotado", accion == "saltar" and c.estado(M36)["usadas_hoy"] == 20, accion)
        env.reloj.t = utc(2026, 12, 3, 8, 0, 0)
        accion, _ = c.decision(M36)
        st = c.estado(M36)
        prueba("00:00:00 PT (05:00 Chile): el contador diario vuelve a 0 y el modelo está disponible",
               accion == "ok" and st["usadas_hoy"] == 0 and st["dia_pacifico"] == "2026-12-03", f"{accion} {st['usadas_hoy']} {st['dia_pacifico']}")
        # el reinicio también ocurre si la app estuvo cerrada (carga desde disco al día siguiente)
        env.reloj.t = utc(2026, 12, 3, 7, 59, 0)
        env.usar(c, L35, 3)
        env.reloj.t = utc(2026, 12, 4, 20, 0, 0)
        c2 = env.nueva()
        prueba("app cerrada y reabierta al día siguiente: uso diario en 0", c2.estado(L35)["usadas_hoy"] == 0, str(c2.estado(L35)["usadas_hoy"]))
        # verano: medianoche = 07:00 UTC
        env.reloj.t = utc(2026, 7, 16, 6, 30, 0)
        c3 = env.nueva()
        env.usar(c3, M38, 20, separacion_s=13.0)
        env.reloj.t = utc(2026, 7, 16, 6, 59, 59)
        prueba("verano 23:59:59 PDT: agotado", c3.decision(M38)[0] == "saltar", c3.decision(M38)[0])
        env.reloj.t = utc(2026, 7, 16, 7, 0, 0)
        prueba("verano 00:00:00 PDT (04:00 Chile en invierno austral): disponible", c3.decision(M38)[0] == "ok", c3.decision(M38)[0])
    finally:
        cg.MODELOS = original
        env.limpiar()


def pruebas_persistencia():
    original = cg.MODELOS
    cg.MODELOS = _todos_capaces()
    env, c = con_entorno()
    try:
        env.usar(c, M36, 7, separacion_s=13)
        c2 = env.nueva()
        prueba("el uso sobrevive al reinicio (otra instancia, mismo archivo)", c2.estado(M36)["usadas_hoy"] == 7, str(c2.estado(M36)["usadas_hoy"]))
        prueba("el archivo es JSON válido con versión y modelos", json.loads(Path(env.archivo).read_text(encoding="utf-8"))["version"] == 1, "")
        prueba("la escritura es atómica: no queda .tmp", not os.path.exists(env.archivo + ".tmp"), "")
        # JSON corrupto
        Path(env.archivo).write_text("{no es json", encoding="utf-8")
        c3 = env.nueva()
        prueba("JSON corrupto: arranca con valores por defecto sin lanzar", c3.estado(M36)["usadas_hoy"] == 0
               and c3.estado(M36)["rpd"] == 20 and any("ilegible" in l for l in env.logs), "")
        # estructura inesperada
        Path(env.archivo).write_text(json.dumps({"version": 1, "modelos": {M36: {"usadas_hoy": "abc"}}}), encoding="utf-8")
        c4 = env.nueva()
        prueba("dato inválido de un modelo: solo ese modelo se reinicia", c4.estado(M36)["usadas_hoy"] == 0, "")
        # carpeta inexistente se crea
        sub = os.path.join(env.dir, "nueva", "carpeta", "cuota.json")
        c5 = cg.CuotaGemini(sub, reloj=env.reloj, dormir=env.reloj.dormir, imprimir=env.logs.append)
        c5.registrar(L35)
        prueba("crea la carpeta de datos si no existe", os.path.isfile(sub), "")
        os.remove(sub); os.rmdir(os.path.dirname(sub)); os.rmdir(os.path.dirname(os.path.dirname(sub)))
    finally:
        cg.MODELOS = original
        env.limpiar()


def pruebas_capacidades():
    original = cg.MODELOS
    base = _todos_capaces()
    base[M38] = dataclasses.replace(base[M38], herramientas=False)
    base[MH] = dataclasses.replace(base[MH], imagen=False)
    base[L31] = dataclasses.replace(base[L31], herramientas=None, imagen=None)
    cg.MODELOS = base
    env, c = con_entorno()
    try:
        prueba("con herramientas: se excluye el modelo que NO las soporta", M38 not in c.ruta(True, herramientas=True), str(c.ruta(True, herramientas=True)))
        prueba("con imagen: se excluye el que no la soporta", MH not in c.ruta(True, imagen=True), str(c.ruta(True, imagen=True)))
        prueba("sin verificar (None) solo sirve para texto simple",
               L31 not in c.ruta(False, herramientas=True) and L31 in c.ruta(False), f"{c.ruta(False, herramientas=True)} / {c.ruta(False)}")
        prueba("texto simple: el modelo sin herramientas sí participa", M38 in c.ruta(True), str(c.ruta(True)))
    finally:
        cg.MODELOS = original
        env.limpiar()


def pruebas_cerebro():
    """Piezas de cerebro.py extraídas por AST (importarlo entero tarda ~1 min): orden por último sano y cableado."""
    src = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
    arbol = ast.parse(src)
    ns = {"_segundos_penalizacion": lambda n: 5.0 if n == "Penalizado" else 0.0}
    for nodo in arbol.body:
        if getattr(nodo, "name", None) == "_ordenar_por_sano":
            exec(compile(ast.Module([nodo], []), "cerebro.py", "exec"), ns)
    ordenar = ns["_ordenar_por_sano"]
    apis = [{"nombre": n} for n in ("Gemini (a)", "Gemini (b)", "GitHub Models (x)", "SambaNova (y)", "Penalizado")]
    nombres = lambda r: [a["nombre"] for a in r]
    prueba("último sano = GitHub: sube al frente (comportamiento previo de los demás proveedores)",
           nombres(ordenar(apis, "GitHub Models (x)"))[0] == "GitHub Models (x)", str(nombres(ordenar(apis, "GitHub Models (x)"))))
    prueba("último sano = un Gemini: NO reordena (manda la cuota)", nombres(ordenar(apis, "Gemini (b)")) == nombres(apis), "")
    prueba("último sano penalizado: no reordena", nombres(ordenar(apis, "Penalizado")) == nombres(apis), "")
    prueba("sin último sano: no reordena", nombres(ordenar(apis, None)) == nombres(apis), "")
    fn = next(n for n in arbol.body if getattr(n, "name", "") == "generar_con_respaldo")
    cuerpo = ast.get_source_segment(src, fn)
    prueba("generar_con_respaldo arma los Gemini con cuota.ruta y reserva con cuota.reservar antes de llamar",
           "cuota.ruta(" in cuerpo and "cuota.reservar(" in cuerpo, "")
    prueba("ya no existen MODELO_GEMINI_PRINCIPAL/RESPALDO fijos en cerebro.py",
           "MODELO_GEMINI_PRINCIPAL" not in src and "MODELO_GEMINI_RESPALDO" not in src, "")
    llamar = ast.get_source_segment(src, next(n for n in arbol.body if getattr(n, "name", "") == "llamar_api_gemini"))
    prueba("el reintento sin historial de llamar_api_gemini también cuenta como petición", "cuota.registrar(modelo)" in llamar, "")
    for nombre in ("procesar_respuesta", "generar_stream_oraciones"):
        seg = ast.get_source_segment(src, next(n for n in arbol.body if getattr(n, "name", "") == nombre))
        prueba(f"{nombre}: el stream elige modelo con _elegir_modelo_gemini (cuota) y no uno fijo", "_elegir_modelo_gemini(" in seg, "")


def _error_429(quota_id: str, valor: str, modelo: str, retry: str | None = "23s"):
    """429 con la forma real de google-genai (ClientError.details = cuerpo JSON de la respuesta)."""
    from google.genai import errors
    detalles = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                 "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                                 "quotaId": quota_id, "quotaDimensions": {"location": "global", "model": modelo},
                                 "quotaValue": valor}]},
                {"@type": "type.googleapis.com/google.rpc.Help", "links": []}]
    if retry:
        detalles.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry})
    return errors.ClientError(429, {"error": {"code": 429, "message": "You exceeded your current quota",
                                              "status": "RESOURCE_EXHAUSTED", "details": detalles}})


def pruebas_autocalibracion():
    original = cg.MODELOS
    cg.MODELOS = _todos_capaces()
    env, c = con_entorno()
    try:
        t0 = env.reloj.t
        prueba("3.1-lite arranca con RPD desconocido", c.estado(L31)["rpd"] is None and c.estado(L31)["fuente_rpd"] == "desconocido", "")
        ca = c.calibrar_429(L31, _error_429("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "250", L31))
        st = c.estado(L31)
        prueba("429 por día con quotaValue: completa el RPD desconocido (250) y lo marca como '429'",
               st["rpd"] == 250 and st["fuente_rpd"] == "429" and ca.get("rpd") == 250, f"{st['rpd']} {st['fuente_rpd']}")
        accion, motivo = c.decision(L31)
        prueba("tras el 429 diario el modelo queda saltado hasta el reinicio del Pacífico",
               accion == "saltar" and st["bloqueado_hasta"] - t0 <= c.segundos_hasta_reinicio(t0) + 1e-6
               and st["bloqueado_hasta"] - t0 > c.segundos_hasta_reinicio(t0) - 1, f"{accion} {motivo}")
        prueba("y se considera agotado hoy (usadas = límite)", st["usadas_hoy"] == 250, str(st["usadas_hoy"]))
        # se persiste y sobrevive al reinicio
        c2 = env.nueva()
        prueba("lo calibrado persiste en disco y se recupera al reiniciar", c2.estado(L31)["rpd"] == 250 and c2.estado(L31)["fuente_rpd"] == "429", "")
        # tras el reinicio del día vuelve a estar disponible, con el límite aprendido
        env.reloj.t = t0 + c.segundos_hasta_reinicio(t0) + 1
        prueba("al día siguiente vuelve a estar disponible con el límite aprendido",
               c2.decision(L31)[0] == "ok" and c2.estado(L31)["rpd"] == 250, str(c2.decision(L31)))
        env.reloj.t = t0
        # el límite documentado se corrige si el 429 dice otra cosa (20 -> 25)
        c.calibrar_429(M36, _error_429("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "25", M36))
        prueba("429 con otro valor corrige el límite documentado (20 -> 25)", c.estado(M36)["rpd"] == 25 and c.estado(M36)["fuente_rpd"] == "429", "")
        # por minuto
        ca = c.calibrar_429(M38, _error_429("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "4", M38, retry="17s"))
        st = c.estado(M38)
        prueba("429 por minuto: actualiza el RPM (5 -> 4) y bloquea el retryDelay (17 s)",
               st["rpm"] == 4 and st["fuente_rpm"] == "429" and abs((st["bloqueado_hasta"] - t0) - 17) < 1e-6
               and st["rpd"] == 20 and st["usadas_hoy"] == 0, f"rpm={st['rpm']} bloq={st['bloqueado_hasta'] - t0}")
        prueba("el bloqueo por minuto expira solo", (env.reloj.__setattr__("t", t0 + 18) or c.decision(M38)[0]) == "ok", "")
        env.reloj.t = t0
        # límite que NO es de peticiones (tokens): no se calibra, solo se respeta retryDelay
        ca = c.calibrar_429(MH, _error_429("GenerateContentInputTokensPerMinutePerProjectPerModel-FreeTier", "250000", MH, retry="9s"))
        prueba("límite de tokens: no toca RPM/RPD, solo bloquea el retryDelay",
               c.estado(MH)["rpm"] == 5 and c.estado(MH)["rpd"] == 20 and abs(c.estado(MH)["bloqueado_hasta"] - t0 - 9) < 1e-6, str(ca))
        # 429 sin detalles de cuota: no cambia nada (queda la penalización normal de cerebro)
        from google.genai import errors
        ca = c.calibrar_429(L25, errors.ClientError(429, {"error": {"code": 429, "message": "Resource exhausted", "status": "RESOURCE_EXHAUSTED"}}))
        prueba("429 sin quotaValue: no cambia el límite ni bloquea", ca == {} and c.estado(L25)["rpd"] is None, str(ca))
        # solo con texto (sin estructura)
        class Texto(Exception):
            pass
        e = Texto("429 RESOURCE_EXHAUSTED. {'error': {'details': [{'violations': [{'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier', 'quotaValue': '1500'}]}]}}")
        ca = c.calibrar_429(L25, e)
        prueba("sin estructura: se extrae quotaId/quotaValue del texto del error", c.estado(L25)["rpd"] == 1500, str(ca))
        # modelo desconocido
        prueba("modelo desconocido: se ignora sin lanzar", c.calibrar_429("gpt-x", _error_429("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "1", "x")) == {}, "")
        # el enlace con cerebro: _penalizar_proveedor llama a la calibración solo para Gemini y 429
        src = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
        prueba("cerebro._penalizar_proveedor llama a cuota.calibrar_429 para 'Gemini (…)' con HTTP 429",
               'nombre.startswith("Gemini (")' in src and "cuota.calibrar_429(" in src, "")
    finally:
        cg.MODELOS = original
        env.limpiar()


def main():
    for f in (pruebas_autocalibracion, pruebas_cerebro, pruebas_dia_pacifico, pruebas_rotacion_compleja, pruebas_rpd, pruebas_rpm, pruebas_reinicio_medianoche,
              pruebas_persistencia, pruebas_capacidades):
        try:
            f()
        except Exception as e:   # se reporta como FALLA, nunca se silencia
            prueba(f"{f.__name__} lanzó una excepción", False, f"{type(e).__name__}: {e}")
    ancho = max(len(n) for n, _, _ in RESULTADOS)
    for i, (n, ok, d) in enumerate(RESULTADOS, 1):
        print(f"C-{i:02d} | {n:<{ancho}} | {'OK' if ok else 'FALLA'} | {d[:70]}")
    malos = sum(1 for _, ok, _ in RESULTADOS if not ok)
    print(f"\nResumen: OK={len(RESULTADOS) - malos}, FALLA={malos} (total {len(RESULTADOS)})")
    sys.exit(1 if malos else 0)


if __name__ == "__main__":
    main()
