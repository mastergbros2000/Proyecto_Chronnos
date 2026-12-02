"""Cuota local del nivel gratuito de Gemini (AI Studio): contador por MODELO, persistente en disco.

Los límites son por proyecto y por modelo: RPM (peticiones por minuto, ventana móvil de 60 s) y RPD (peticiones por
día; se reinicia a medianoche del Pacífico, 05:00 en Chile en verano). El contador permite decidir ANTES de llamar
(esperar lo justo, pasar al siguiente modelo o saltarlo hasta el reinicio) en vez de descubrirlo con un 429.

Módulo autónomo: no importa cerebro ni hace llamadas de red. El reloj y la espera se inyectan (pruebas con reloj simulado).
Datos en %APPDATA%\\Chronnos\\cuota_gemini.json (sin secretos), escritura atómica.
"""
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, time as hora_del_dia, timedelta
from zoneinfo import ZoneInfo

ZONA_PACIFICO = "America/Los_Angeles"
VENTANA_RPM_S = 60.0
ESPERA_MAX_COMPLEJO_S = 3.0   # espera máxima por RPM en la ruta COMPLEJO (RÁPIDO nunca espera)


@dataclass(frozen=True)
class ModeloGemini:
    """Límites documentados del nivel gratuito y capacidades verificadas (None = sin verificar)."""
    nombre: str
    rpm: int
    rpd: int | None            # None = desconocido (se completa con la autocalibración por 429)
    herramientas: bool | None
    imagen: bool | None


# Límites del nivel gratuito (AI Studio, 2026-12-02). Capacidades: ver pruebas/sondeo_gemini.py.
MODELOS: dict[str, ModeloGemini] = {m.nombre: m for m in (
    ModeloGemini("gemini-3.5-flash-lite", 15, 500, True, True),   # sondeo 2026-12-02: herramientas e imagen OK
    ModeloGemini("gemini-3.1-flash-lite", 15, None, None, None),
    ModeloGemini("gemini-2.5-flash-lite", 10, None, None, None),
    # 3.6-flash: verificado por USO HISTÓRICO (fue el modelo principal en las Fases 1-4 y llamó herramientas e imágenes
    # en uso real). El 504 del sondeo del 2026-12-02 fue saturación, no falta de soporte.
    ModeloGemini("gemini-3.6-flash", 5, 20, True, True),
    ModeloGemini("gemini-3.8-flash", 5, 20, None, None),
    ModeloGemini("gemini-4-hydrogen", 5, 20, None, None),
)}

# gemini-2.5-flash-lite quedó FUERA de la ruta: el sondeo del 2026-12-02 dio 404 («ya no está disponible para nuevos
# usuarios» con esta clave). Sigue en MODELOS por si vuelve a estar disponible: basta añadirlo aquí al final.
RUTA_RAPIDA = ("gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
ROTACION_COMPLEJA = ("gemini-3.6-flash", "gemini-3.8-flash", "gemini-4-hydrogen")
RESPALDO_COMPLEJO = "gemini-3.5-flash-lite"


def parsear_429(error) -> tuple[list[dict], float | None]:
    """(violaciones de QuotaFailure, retryDelay en s) de un 429 de google-genai (`error.details`, un dict con
    error.details[...]), de un dict ya cargado, o —si no hay estructura— del texto del error."""
    detalles = getattr(error, "details", error)
    violaciones: list[dict] = []
    retry_s: float | None = None
    items = []
    if isinstance(detalles, dict):
        items = (detalles.get("error") or detalles).get("details", []) or []
    for it in items:
        if not isinstance(it, dict):
            continue
        tipo = str(it.get("@type", ""))
        if tipo.endswith("QuotaFailure"):
            violaciones += [v for v in it.get("violations", []) if isinstance(v, dict)]
        elif tipo.endswith("RetryInfo"):
            m = re.fullmatch(r"\s*([\d.]+)s\s*", str(it.get("retryDelay", "")))
            retry_s = float(m.group(1)) if m else None
    if not violaciones:   # sin estructura: se busca en el texto ('quotaId': '...', 'quotaValue': '20')
        texto = str(error)
        for m in re.finditer(r"quotaId['\"]?\s*:\s*['\"]([^'\"]+)['\"].*?quotaValue['\"]?\s*:\s*['\"]?(\d+)", texto, re.S):
            violaciones.append({"quotaId": m.group(1), "quotaValue": m.group(2)})
        if retry_s is None:
            m = re.search(r"retryDelay['\"]?\s*:\s*['\"]([\d.]+)s", texto)
            retry_s = float(m.group(1)) if m else None
    return violaciones, retry_s


def ruta_por_defecto() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "Chronnos", "cuota_gemini.json")


def _estado_inicial(m: ModeloGemini) -> dict:
    return {"rpm": m.rpm, "rpd": m.rpd, "fuente_rpd": "documentado" if m.rpd is not None else "desconocido",
            "fuente_rpm": "documentado", "dia_pacifico": "", "usadas_hoy": 0, "ultimas_60s": [], "bloqueado_hasta": 0.0}


class CuotaGemini:
    def __init__(self, ruta: str | None = None, reloj=time.time, dormir=time.sleep, imprimir=print):
        self.archivo = ruta or ruta_por_defecto()
        self._reloj, self._dormir, self._imprimir = reloj, dormir, imprimir
        self._lock = threading.RLock()
        self._tz = ZoneInfo(ZONA_PACIFICO)
        self._modelos: dict[str, dict] = {n: _estado_inicial(m) for n, m in MODELOS.items()}
        self._cargar()

    # ------------------------------------------------------------------ persistencia
    def _cargar(self) -> None:
        try:
            with open(self.archivo, encoding="utf-8") as f:
                datos = json.load(f)
            guardados = datos["modelos"]
            if not isinstance(guardados, dict):
                raise ValueError("'modelos' no es un objeto")
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as e:   # JSON corrupto: se parte de los valores por defecto
            self._imprimir(f"[Cuota Gemini: archivo ilegible ({e}); se reinicia el contador]")
            return
        for nombre, st in self._modelos.items():
            g = guardados.get(nombre)
            if not isinstance(g, dict):
                continue
            try:
                st["dia_pacifico"] = str(g.get("dia_pacifico", ""))
                st["usadas_hoy"] = max(0, int(g.get("usadas_hoy", 0)))
                st["ultimas_60s"] = [float(x) for x in g.get("ultimas_60s", [])]
                st["bloqueado_hasta"] = float(g.get("bloqueado_hasta", 0.0))
                if g.get("fuente_rpd") == "429" and g.get("rpd") is not None:   # lo calibrado por 429 manda sobre la tabla
                    st["rpd"], st["fuente_rpd"] = int(g["rpd"]), "429"
                if g.get("fuente_rpm") == "429" and g.get("rpm") is not None:
                    st["rpm"], st["fuente_rpm"] = int(g["rpm"]), "429"
            except (TypeError, ValueError) as e:
                self._imprimir(f"[Cuota Gemini: datos de {nombre} inválidos ({e}); se reinician]")
                self._modelos[nombre] = _estado_inicial(MODELOS[nombre])

    def _guardar(self) -> None:
        tmp = self.archivo + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.archivo), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "modelos": self._modelos}, f, indent=1)
            os.replace(tmp, self.archivo)
        except OSError as e:   # no poder guardar nunca debe romper una respuesta
            self._imprimir(f"[Cuota Gemini: no se pudo guardar el contador: {e}]")

    # ------------------------------------------------------------------ tiempo (día del Pacífico)
    def dia_pacifico(self, t: float | None = None) -> str:
        t = self._reloj() if t is None else t
        return datetime.fromtimestamp(t, self._tz).date().isoformat()

    def segundos_hasta_reinicio(self, t: float | None = None) -> float:
        """Segundos hasta la próxima medianoche del Pacífico (resuelve el horario de verano)."""
        t = self._reloj() if t is None else t
        hoy = datetime.fromtimestamp(t, self._tz).date()
        medianoche = datetime.combine(hoy + timedelta(days=1), hora_del_dia(0), self._tz)
        return medianoche.timestamp() - t

    def _al_dia(self, nombre: str, t: float) -> dict:
        """Estado del modelo con el día y la ventana de 60 s ya normalizados a `t`."""
        st = self._modelos[nombre]
        dia = self.dia_pacifico(t)
        if st["dia_pacifico"] != dia:
            st["dia_pacifico"], st["usadas_hoy"] = dia, 0
        st["ultimas_60s"] = [x for x in st["ultimas_60s"] if t - x < VENTANA_RPM_S]
        return st

    # ------------------------------------------------------------------ consulta
    def estado(self, nombre: str) -> dict:
        with self._lock:
            return dict(self._al_dia(nombre, self._reloj()))

    def restante_hoy(self, nombre: str) -> float:
        """Peticiones que le quedan hoy (inf si el RPD aún es desconocido)."""
        with self._lock:
            st = self._al_dia(nombre, self._reloj())
            return float("inf") if st["rpd"] is None else max(0, st["rpd"] - st["usadas_hoy"])

    def decision(self, nombre: str, max_espera_s: float = 0.0) -> tuple[str, float | str]:
        """('ok', 0) | ('esperar', segundos) | ('saltar', motivo). No modifica el contador."""
        with self._lock:
            t = self._reloj()
            st = self._al_dia(nombre, t)
            if st["bloqueado_hasta"] > t:
                return "saltar", f"bloqueado {int(st['bloqueado_hasta'] - t)} s más"
            if st["rpd"] is not None and st["usadas_hoy"] >= st["rpd"]:
                return "saltar", f"RPD agotado ({st['usadas_hoy']}/{st['rpd']}); reinicia en {int(self.segundos_hasta_reinicio(t) // 60)} min"
            ultimas = st["ultimas_60s"]
            if len(ultimas) >= st["rpm"]:
                espera = ultimas[len(ultimas) - st["rpm"]] + VENTANA_RPM_S - t
                if espera <= max_espera_s:
                    return "esperar", max(espera, 0.0)
                return "saltar", f"RPM lleno ({len(ultimas)}/{st['rpm']}); habría que esperar {espera:.1f} s"
            return "ok", 0.0

    # ------------------------------------------------------------------ uso
    def registrar(self, nombre: str) -> None:
        """Cuenta una petición (cada llamada real a la API: también un reintento o una iteración ReAct)."""
        with self._lock:
            t = self._reloj()
            st = self._al_dia(nombre, t)
            st["usadas_hoy"] += 1
            st["ultimas_60s"].append(t)
            self._guardar()
            lim = "?" if st["rpd"] is None else st["rpd"]
            self._imprimir(f"[Cuota Gemini] {nombre}: {st['usadas_hoy']}/{lim} hoy, {len(st['ultimas_60s'])}/{st['rpm']} último minuto")

    def reservar(self, nombre: str, max_espera_s: float = 0.0) -> bool:
        """Decide, espera lo justo si se permite y cuenta la petición. False = no llamar a este modelo ahora."""
        while True:
            accion, valor = self.decision(nombre, max_espera_s)
            if accion == "ok":
                self.registrar(nombre)
                return True
            if accion == "saltar":
                self._imprimir(f"[Cuota Gemini] se salta {nombre}: {valor}")
                return False
            self._imprimir(f"[Cuota Gemini] {nombre} en su límite de RPM; espero {valor:.1f} s")
            self._dormir(valor + 0.05)

    # ------------------------------------------------------------------ autocalibración por 429
    def calibrar_429(self, nombre: str, error) -> dict:
        """Aprende del 429: si trae quotaValue actualiza el límite guardado de ese modelo (completa los 'desconocido') y
        bloquea el modelo hasta que la cuota se libere (reinicio del Pacífico si es diario; retryDelay si es por minuto).
        Devuelve lo que cambió ({} si el 429 no traía datos de cuota: queda la penalización normal de cerebro)."""
        if nombre not in self._modelos:
            return {}
        violaciones, retry_s = parsear_429(error)
        cambios: dict = {}
        with self._lock:
            t = self._reloj()
            st = self._al_dia(nombre, t)
            for v in violaciones:
                qid, valor = str(v.get("quotaId", "")), v.get("quotaValue")
                solo_peticiones = "Requests" in qid
                try:
                    valor = int(valor)
                except (TypeError, ValueError):
                    valor = None
                if solo_peticiones and "PerDay" in qid:
                    if valor is not None:
                        st["rpd"], st["fuente_rpd"] = valor, "429"
                        cambios["rpd"] = valor
                    st["usadas_hoy"] = max(st["usadas_hoy"], st["rpd"] or 0)   # el servidor dice que ya no queda hoy
                    st["bloqueado_hasta"] = max(st["bloqueado_hasta"], t + self.segundos_hasta_reinicio(t))
                    cambios["bloqueado_hasta_reinicio"] = True
                elif solo_peticiones and "PerMinute" in qid:
                    if valor is not None:
                        st["rpm"], st["fuente_rpm"] = valor, "429"
                        cambios["rpm"] = valor
                    st["bloqueado_hasta"] = max(st["bloqueado_hasta"], t + (retry_s if retry_s else VENTANA_RPM_S))
                    cambios["bloqueado_s"] = retry_s if retry_s else VENTANA_RPM_S
                elif retry_s:   # otro límite (p. ej. tokens por minuto): sin calibrar, solo se respeta el retryDelay
                    st["bloqueado_hasta"] = max(st["bloqueado_hasta"], t + retry_s)
                    cambios["bloqueado_s"] = retry_s
            if cambios:
                self._guardar()
                self._imprimir(f"[Cuota Gemini] 429 de {nombre}: calibrado {cambios}")
        return cambios

    # ------------------------------------------------------------------ rutas de la cascada
    def _soporta(self, nombre: str, herramientas: bool, imagen: bool) -> bool:
        """Solo con capacidad CONFIRMADA (True): un modelo sin verificar se usa únicamente para texto simple."""
        m = MODELOS[nombre]
        return (not herramientas or m.herramientas is True) and (not imagen or m.imagen is True)

    def ruta(self, complejo: bool, herramientas: bool = False, imagen: bool = False) -> list[str]:
        """Modelos de Gemini en orden de preferencia. RÁPIDO: fijo. COMPLEJO: rota entre los tres con más cuota
        restante hoy (empate: orden fijo) y cae a 3.5-flash-lite."""
        if complejo:
            rotacion = sorted(ROTACION_COMPLEJA, key=lambda n: (-self.restante_hoy(n), ROTACION_COMPLEJA.index(n)))
            candidatos = list(rotacion) + [RESPALDO_COMPLEJO]
        else:
            candidatos = list(RUTA_RAPIDA)
        return [n for n in candidatos if self._soporta(n, herramientas, imagen)]

    def elegir(self, complejo: bool, herramientas: bool = False, imagen: bool = False, espera_max_s: float = 0.0) -> str | None:
        """Primer modelo de la ruta con cuota disponible (ya reservada: cuenta la petición). None si ninguno."""
        for nombre in self.ruta(complejo, herramientas, imagen):
            if self.reservar(nombre, espera_max_s):
                return nombre
        return None
