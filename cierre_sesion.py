"""Cierre de la sesión de Chronnos: una sola ejecución, con la consolidación acotada en el tiempo.

Lo usan los tres caminos de cierre de main.py (apagado por voz, Ctrl+C y KeyboardInterrupt). Vive en un módulo propio
porque main.py ejecuta todo al importarse y no se puede probar; aquí las dependencias se inyectan (pruebas sin red).

Orden (docs/plan_memoria_sesiones.md, sección 2):
  1. volcar el buffer de RAM a SQLite (local y rápido);
  2. tomar los turnos sin consolidar y PERSISTIRLOS cifrados ANTES de llamar al LLM;
  3. si hay turnos, avisar «Guardando lo que hablamos...» (acotado: un TTS colgado no bloquea el cierre);
  4. consolidar por tandas con un plazo TOTAL máximo (15 s); tras cada tanda se retiran los turnos consumidos y se
     actualiza la copia en disco (lo que no alcance queda cifrado para la próxima sesión);
  5. cerrar la sesión y liberar el buffer.
Si la consolidación falla o vence el plazo, los turnos quedan en disco y se consolidan en el próximo arranque.
"""
import threading
import time
from typing import Callable, List, Optional

PLAZO_CONSOLIDACION_S = 15.0
PLAZO_AVISO_S = 8.0
AVISO_GUARDANDO = "Guardando lo que hablamos..."


def _esperar(hilo: threading.Thread, plazo_s: float) -> bool:
    """True si el hilo terminó dentro del plazo. Espera en tramos cortos para que Ctrl+C (que en Windows no interrumpe
    un join largo) se atienda cada 0,2 s."""
    fin = time.monotonic() + plazo_s
    while hilo.is_alive():
        restante = fin - time.monotonic()
        if restante <= 0:
            return False
        hilo.join(min(0.2, restante))
    return True


class CierreSesion:
    def __init__(self, *, volcar: Callable[[], object], finalizar: Callable[[], object],
                 tomar_pendientes: Callable[[], list], persistir_pendientes: Callable[[], object],
                 retirar_pendientes: Callable[[int], object], consolidar: Callable[[str], bool],
                 avisar: Callable[[str], object], plazo_s: float = PLAZO_CONSOLIDACION_S,
                 plazo_aviso_s: float = PLAZO_AVISO_S, imprimir: Callable[[str], object] = print,
                 dividir: Optional[Callable[[List[str]], List[List[str]]]] = None):
        self._volcar, self._finalizar = volcar, finalizar
        self._tomar, self._persistir, self._retirar = tomar_pendientes, persistir_pendientes, retirar_pendientes
        self._consolidar, self._avisar = consolidar, avisar
        self._plazo_s, self._plazo_aviso_s, self._imprimir = plazo_s, plazo_aviso_s, imprimir
        self._dividir = dividir   # None: todo en una sola tanda
        self._lock = threading.Lock()
        self._iniciado = False

    @property
    def iniciado(self) -> bool:
        """True desde que empezó el cierre: un segundo Ctrl+C debe salir de inmediato (nada se pierde: ya está en disco)."""
        return self._iniciado

    def ejecutar(self, motivo: str) -> dict:
        """Cierra la sesión UNA sola vez (las demás llamadas devuelven {'ejecutado': False}). Nunca lanza."""
        with self._lock:
            if self._iniciado:
                return {"ejecutado": False, "motivo": motivo}
            self._iniciado = True
        res = {"ejecutado": True, "motivo": motivo, "volcados": None, "pendientes": 0, "avisado": False,
               "consolidado": None}
        self._imprimir(f"[Cierre de sesión: motivo = {motivo}]")
        try:
            res["volcados"] = self._volcar()
        except Exception as e:   # el cierre sigue: lo demás no depende del volcado
            self._imprimir(f"[Cierre de sesión: no se pudo volcar el buffer a SQLite: {e}]")
        turnos = []
        try:
            turnos = list(self._tomar())
        except Exception as e:
            self._imprimir(f"[Cierre de sesión: no se pudieron leer los turnos pendientes: {e}]")
        res["pendientes"] = len(turnos)
        if turnos:
            try:
                self._persistir()
            except Exception as e:
                self._imprimir(f"[Cierre de sesión: no se pudo persistir los turnos pendientes: {e}]")
            res["avisado"] = self._avisar_acotado()
            res["consolidado"] = self._consolidar_acotado(turnos)
        try:
            self._finalizar()
        except Exception as e:
            self._imprimir(f"[Cierre de sesión: error al cerrar la sesión: {e}]")
        return res

    def _correr_acotado(self, funcion: Callable[[], object], plazo_s: float, nombre: str):
        """Ejecuta funcion() en un hilo daemon. Devuelve (terminó_a_tiempo, resultado, error)."""
        caja: dict = {}

        def _worker():
            try:
                caja["ok"] = funcion()
            except Exception as e:
                caja["err"] = e

        hilo = threading.Thread(target=_worker, daemon=True, name=f"Chronnos_Cierre_{nombre}")
        hilo.start()
        if not _esperar(hilo, plazo_s):
            return False, None, None
        return True, caja.get("ok"), caja.get("err")

    def _avisar_acotado(self) -> bool:
        terminado, _, err = self._correr_acotado(lambda: self._avisar(AVISO_GUARDANDO), self._plazo_aviso_s, "aviso")
        if not terminado:
            self._imprimir(f"[Cierre de sesión: el aviso hablado tardó más de {self._plazo_aviso_s:.0f} s; se sigue sin él]")
            return False
        if err is not None:
            self._imprimir(f"[Cierre de sesión: no se pudo decir el aviso: {err}]")
            return False
        return True

    def _consolidar_acotado(self, turnos: list) -> bool:
        """Consolida por tandas dentro de UN plazo total. Tras cada tanda correcta retira sus turnos (y la copia en
        disco), así lo no consolidado al vencer el plazo queda cifrado para la próxima sesión. True si no quedó nada."""
        tandas = self._dividir(turnos) if self._dividir else [turnos]
        estado = {"hechas": 0, "cancelado": False}

        def _consolidar_todas() -> bool:
            for tanda in tandas:
                if estado["cancelado"]:   # venció el plazo: no se empieza otra tanda
                    return False
                if not self._consolidar("\n---\n".join(tanda)):
                    return False
                try:
                    self._retirar(len(tanda))
                except Exception as e:
                    self._imprimir(f"[Cierre de sesión: no se pudo retirar los turnos consolidados: {e}]")
                estado["hechas"] += 1
            return True

        terminado, ok, err = self._correr_acotado(lambda: bool(_consolidar_todas()), self._plazo_s, "consolidacion")
        estado["cancelado"] = True
        hechas, total = estado["hechas"], len(tandas)
        if not terminado:
            self._imprimir(f"[Cierre de sesión: la consolidación superó {self._plazo_s:.0f} s ({hechas}/{total} tandas); "
                           f"los turnos restantes quedan en disco y se consolidan en el próximo arranque]")
            return False
        if err is not None:
            self._imprimir(f"[Cierre de sesión: la consolidación falló ({err}; {hechas}/{total} tandas); los turnos restantes quedan en disco]")
            return False
        if not ok:
            self._imprimir(f"[Cierre de sesión: la consolidación no produjo resultado ({hechas}/{total} tandas); los turnos restantes quedan en disco]")
            return False
        return True
