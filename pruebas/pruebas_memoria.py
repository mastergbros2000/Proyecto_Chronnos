"""Pruebas de nivel 1 de la memoria entre sesiones (rama fix/memoria-sesiones): SIN red, con LLM, embeddings y reloj
SIMULADOS. Plan: docs/plan_memoria_sesiones.md.

Uso:  .\\venv\\Scripts\\python.exe pruebas\\pruebas_memoria.py
Aislamiento: cada prueba usa una carpeta temporal con su PROPIA clave maestra (DPAPI real, clave nueva) y las rutas de
seguridad_memoria / rag_memoria / persistencia_sqlite apuntan a ella: no toca .chronnos ni la clave real de Benjamin.
No necesita sentence-transformers: los embeddings son un hash determinista de palabras.
"""
import hashlib
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

import numpy as np

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
import cierre_sesion as cs  # noqa: E402
import persistencia_sqlite as ps  # noqa: E402
import rag_memoria as rag  # noqa: E402
import seguridad_memoria as seg  # noqa: E402

RESULTADOS: list[tuple[str, bool, str]] = []


def prueba(nombre: str, ok: bool, detalle: str = ""):
    RESULTADOS.append((nombre, bool(ok), detalle))


# ---------------------------------------------------------------------------------------------- infraestructura
class Reloj:
    """Reloj simulado: avanza solo cuando la prueba lo pide."""
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def avanzar(self, s: float):
        self.t += s


class Entorno:
    """Carpeta temporal con clave maestra propia y los módulos de memoria apuntando a ella. limpiar() restaura todo."""
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="_prueba_chronnos_memoria_")
        self.reloj = Reloj()
        self._orig: list[tuple[object, str, object]] = []
        self._poner(seg, "CHRONNOS_DIR", self.dir)
        self._poner(seg, "MASTER_KEY_PATH", os.path.join(self.dir, ".master_key.dpapi"))
        self._poner(seg, "_FERNET", None)
        self._poner(rag, "CHRONNOS_DIR", self.dir)
        self._poner(rag, "PERFIL_PATH", os.path.join(self.dir, "perfil_usuario.json"))
        self._poner(rag, "DB_MEMORIA_PATH", os.path.join(self.dir, "chronnos_memoria.db"))
        self._poner(rag, "PENDIENTE_PATH", os.path.join(self.dir, "consolidacion_pendiente.json"))
        for nombre, valor in (("_pendientes_de_sesion_previa", False), ("_no_consolidar_antes_de", 0.0),
                              ("_funcion_llm_registrada", None), ("_reloj", self.reloj),
                              ("_ultimo_timestamp_actividad", self.reloj()), ("_fts5_conn", None),
                              ("_fts5_poblado", False), ("_idle_worker_iniciado", True),
                              ("_almacen_listo", False), ("_modelo_embeddings", None),
                              ("_perfil_cache", None), ("_bloque_usuario_cache", None)):
            self._poner(rag, nombre, valor)
        rag._modelo_calentado.clear()
        self._orig.append((rag._turnos_pendientes, "__contenido__", list(rag._turnos_pendientes)))
        rag._turnos_pendientes[:] = []
        seg.inicializar_seguridad()

    def _poner(self, modulo, nombre, valor):
        self._orig.append((modulo, nombre, getattr(modulo, nombre)))
        setattr(modulo, nombre, valor)

    def limpiar(self):
        for obj, nombre, valor in reversed(self._orig):
            if nombre == "__contenido__":
                obj[:] = valor
            else:
                setattr(obj, nombre, valor)
        rag._modelo_calentado.clear()
        shutil.rmtree(self.dir, ignore_errors=True)


def con_entorno(funcion):
    """Decorador: la prueba recibe un Entorno limpio y siempre se restaura."""
    def envoltura():
        env = Entorno()
        try:
            funcion(env)
        finally:
            env.limpiar()
    envoltura.__name__ = funcion.__name__
    return envoltura


LLM_VACIO = lambda prompt: '{"perfil_updates": {}, "hechos": []}'   # noqa: E731  JSON válido sin nada que guardar


def _sin_tildes(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")


def embedding_falso(texto: str) -> np.ndarray:
    """Vector determinista: bolsa de palabras (raíz de 5 letras) con hash. Textos parecidos -> coseno alto."""
    v = np.zeros(64, dtype=np.float32)
    for p in re.findall(r"[a-z0-9]+", _sin_tildes(texto.lower())):
        v[int(hashlib.md5(p[:5].encode()).hexdigest(), 16) % 64] += 1.0
    n = np.linalg.norm(v)
    return v / n if n else v


_CEREBRO = None


def cerebro():
    """Importa cerebro.py UNA vez (~6 s en caliente). Sin red: no llama a ningún proveedor."""
    global _CEREBRO
    if _CEREBRO is None:
        import cerebro as c
        _CEREBRO = c
    return _CEREBRO


# ---------------------------------------------------------------------------------------------- commit 2: cierre y streaming
def _cierre_falso(consolidar_ok=True, pendientes=("[Usuario]: hola\n[Chronnos]: buenas",), eventos=None, **kw):
    """CierreSesion con dependencias de juguete que anotan el orden de llamadas en `eventos`."""
    eventos = [] if eventos is None else eventos
    cola = list(pendientes)

    def reg(nombre, valor=None):
        def f(*a):
            eventos.append(nombre)
            return valor
        return f

    def consolidar(texto):
        eventos.append("consolidar")
        if callable(consolidar_ok):
            return consolidar_ok(texto)
        return consolidar_ok

    c = cs.CierreSesion(volcar=reg("volcar", 3), finalizar=reg("finalizar"), tomar_pendientes=lambda: list(cola),
                        persistir_pendientes=reg("persistir", True), retirar_pendientes=reg("retirar"),
                        consolidar=consolidar, avisar=reg("avisar"), imprimir=lambda m: None, **kw)
    return c, eventos


def pruebas_cierre_unico():
    for motivo in ("Ctrl+C", "apagado por voz", "cierre normal"):
        c, ev = _cierre_falso()
        r1 = c.ejecutar(motivo)
        r2 = c.ejecutar(motivo)
        prueba(f"cierre por «{motivo}»: consolida exactamente una vez aunque se invoque dos veces",
               ev.count("consolidar") == 1 and r1["ejecutado"] and not r2["ejecutado"] and r1["consolidado"] is True,
               str(ev))
    c, ev = _cierre_falso()
    c.ejecutar("x")
    prueba("orden del cierre: volcar → persistir (ANTES del LLM) → avisar → consolidar → retirar → finalizar",
           ev == ["volcar", "persistir", "avisar", "consolidar", "retirar", "finalizar"], str(ev))
    prueba("`iniciado` pasa a True al empezar (un segundo Ctrl+C sale de inmediato)", c.iniciado, "")
    c, ev = _cierre_falso(pendientes=())
    r = c.ejecutar("x")
    prueba("sin turnos pendientes: ni aviso hablado ni llamada al LLM", ev == ["volcar", "finalizar"] and not r["avisado"], str(ev))


def pruebas_cierre_fallos():
    c, ev = _cierre_falso(consolidar_ok=False)
    r = c.ejecutar("x")
    prueba("el LLM no produce resultado: no se retiran los turnos (quedan en disco) y el cierre termina",
           "retirar" not in ev and "persistir" in ev and r["consolidado"] is False and ev[-1] == "finalizar", str(ev))

    def lanza(_):
        raise RuntimeError("503 simulado")
    c, ev = _cierre_falso(consolidar_ok=lanza)
    r = c.ejecutar("x")
    prueba("el LLM lanza una excepción: se registra, no se retiran los turnos y el cierre termina",
           r["consolidado"] is False and "retirar" not in ev and ev[-1] == "finalizar", str(ev))

    liberar = threading.Event()
    c, ev = _cierre_falso(consolidar_ok=lambda t: (liberar.wait(5), True)[1], plazo_s=0.4)
    t0 = time.monotonic()
    r = c.ejecutar("x")
    dt = time.monotonic() - t0
    liberar.set()
    prueba("plazo de consolidación vencido: el cierre sigue a tiempo (no espera al LLM) y conserva los turnos",
           dt < 2.0 and r["consolidado"] is False and "retirar" not in ev and ev.index("persistir") < ev.index("consolidar"),
           f"{dt:.2f} s; {ev}")

    # El aviso hablado nunca debe impedir el cierre: ni si falla ni si se cuelga (TTS sin red).
    ev2 = []
    c = cs.CierreSesion(volcar=lambda: 0, finalizar=lambda: ev2.append("finalizar"), tomar_pendientes=lambda: ["t"],
                        persistir_pendientes=lambda: True, retirar_pendientes=lambda n: ev2.append("retirar"),
                        consolidar=lambda t: (ev2.append("consolidar"), True)[1],
                        avisar=lambda t: (_ for _ in ()).throw(OSError("sin audio")), imprimir=lambda m: None)
    r = c.ejecutar("x")
    prueba("el aviso hablado falla: se consolida igual", r["avisado"] is False and "consolidar" in ev2 and "retirar" in ev2, str(ev2))
    ev3, parar = [], threading.Event()
    c = cs.CierreSesion(volcar=lambda: 0, finalizar=lambda: ev3.append("finalizar"), tomar_pendientes=lambda: ["t"],
                        persistir_pendientes=lambda: True, retirar_pendientes=lambda n: ev3.append("retirar"),
                        consolidar=lambda t: (ev3.append("consolidar"), True)[1],
                        avisar=lambda t: parar.wait(5), plazo_aviso_s=0.3, imprimir=lambda m: None)
    t0 = time.monotonic()
    r = c.ejecutar("x")
    dt = time.monotonic() - t0
    parar.set()
    prueba("el aviso hablado se cuelga: se acota a su plazo y se consolida igual", dt < 2.0 and "consolidar" in ev3, f"{dt:.2f} s; {ev3}")
    c = cs.CierreSesion(volcar=lambda: (_ for _ in ()).throw(OSError("db bloqueada")), finalizar=lambda: ev3.append("fin2"),
                        tomar_pendientes=lambda: [], persistir_pendientes=lambda: True, retirar_pendientes=lambda n: None,
                        consolidar=lambda t: True, avisar=lambda t: None, imprimir=lambda m: None)
    c.ejecutar("x")
    prueba("si el volcado a SQLite falla, el cierre continúa y cierra la sesión", "fin2" in ev3, "")


@con_entorno
def pruebas_pendientes_persistencia(env: Entorno):
    rag.notificar_actividad("[Usuario]: mi perro se llama Rocky\n[Chronnos]: Entendido")
    rag.notificar_actividad("[Usuario]: vivo en Temuco\n[Chronnos]: Anotado")
    prueba("notificar_actividad acumula los turnos en la cola", len(rag.tomar_turnos_pendientes()) == 2, "")
    prueba("tomar_turnos_pendientes devuelve una COPIA (no retira nada)",
           len(rag.tomar_turnos_pendientes()) == 2 and rag.tomar_turnos_pendientes() is not rag._turnos_pendientes, "")
    prueba("persistir_turnos_pendientes escribe el archivo", rag.persistir_turnos_pendientes() and os.path.exists(rag.PENDIENTE_PATH), "")
    crudo = Path(rag.PENDIENTE_PATH).read_text(encoding="utf-8")
    prueba("el archivo de pendientes está CIFRADO (prefijo y sin texto plano)",
           crudo.startswith(seg.PREFIX) and "Rocky" not in crudo and "Temuco" not in crudo, crudo[:30])
    # «Reinicio»: la RAM se pierde, el disco no
    rag._turnos_pendientes[:] = []
    n = rag.cargar_turnos_pendientes_persistidos()
    prueba("tras un reinicio se recuperan los 2 turnos en su orden original",
           n == 2 and rag.tomar_turnos_pendientes()[0].startswith("[Usuario]: mi perro") and rag._pendientes_de_sesion_previa, str(n))
    rag._funcion_llm_registrada = LLM_VACIO
    t0 = time.monotonic()
    ok = rag._ciclo_idle(env.reloj())   # sin esperar los 5 min de inactividad: son turnos heredados
    prueba("turnos heredados: el idle worker los consolida al arrancar, sin esperar los 300 s de inactividad",
           ok and not rag.tomar_turnos_pendientes() and not os.path.exists(rag.PENDIENTE_PATH) and time.monotonic() - t0 < 5,
           "cola vacía y archivo borrado")


@con_entorno
def pruebas_idle_reloj_simulado(env: Entorno):
    llamadas = []
    rag._funcion_llm_registrada = lambda p: (llamadas.append(p), '{"perfil_updates": {}, "hechos": []}')[1]
    rag.notificar_actividad("[Usuario]: hola\n[Chronnos]: buenas")
    env.reloj.avanzar(299)
    prueba("idle: a los 299 s de inactividad todavía no consolida", rag._ciclo_idle(env.reloj()) is False and not llamadas, "")
    env.reloj.avanzar(2)
    prueba("idle: a los 301 s de inactividad consolida y vacía la cola",
           rag._ciclo_idle(env.reloj()) is True and len(llamadas) == 1 and not rag.tomar_turnos_pendientes(), f"{len(llamadas)} llamada(s)")

    # Fallo del LLM: no se pierde nada y NO se reintenta cada 30 s (gastaría cuota): espera 300 s
    fallos = []
    rag._funcion_llm_registrada = lambda p: (fallos.append(p), "")[1]
    rag.notificar_actividad("[Usuario]: otra cosa\n[Chronnos]: ok")
    env.reloj.avanzar(301)
    prueba("idle: el LLM devuelve vacío → los turnos se conservan", rag._ciclo_idle(env.reloj()) is False and len(rag.tomar_turnos_pendientes()) == 1, "")
    env.reloj.avanzar(30)
    rag._ciclo_idle(env.reloj())
    prueba("idle: tras un fallo no reintenta a los 30 s (espera REINTENTO_CONSOLIDACION_S)", len(fallos) == 1, f"{len(fallos)} llamada(s)")
    env.reloj.avanzar(rag.REINTENTO_CONSOLIDACION_S)
    rag._ciclo_idle(env.reloj())
    prueba("idle: pasada la espera sí reintenta", len(fallos) == 2, f"{len(fallos)} llamada(s)")


@con_entorno
def pruebas_turno_durante_consolidacion(env: Entorno):
    def llm_que_recibe_un_turno_nuevo(prompt):
        rag.notificar_actividad("[Usuario]: dato llegado DURANTE la consolidación\n[Chronnos]: ok")
        return '{"perfil_updates": {}, "hechos": []}'
    rag.notificar_actividad("[Usuario]: primero\n[Chronnos]: ok")
    ok = rag.consolidar_turnos_pendientes(llm_que_recibe_un_turno_nuevo)
    restantes = rag.tomar_turnos_pendientes()
    prueba("un turno que llega mientras se consolida NO se pierde (antes el clear() lo borraba)",
           ok and len(restantes) == 1 and "DURANTE" in restantes[0], str(restantes))


@con_entorno
def pruebas_cierre_integrado(env: Entorno):
    """CierreSesion con las funciones reales de rag_memoria (cola, archivo cifrado y consolidación) y LLM simulado."""
    def armar(llm):
        ev = []
        return cs.CierreSesion(
            volcar=lambda: 0, finalizar=lambda: ev.append("finalizar"), tomar_pendientes=rag.tomar_turnos_pendientes,
            persistir_pendientes=rag.persistir_turnos_pendientes, retirar_pendientes=rag.retirar_turnos_consumidos,
            consolidar=lambda texto: rag.consolidar_sesion_cognitiva(texto, llm), avisar=lambda t: ev.append(t),
            imprimir=lambda m: None), ev

    rag.notificar_actividad("[Usuario]: quiero aprender guitarra\n[Chronnos]: genial")
    c, ev = armar(LLM_VACIO)
    r = c.ejecutar("Ctrl+C")
    prueba("cierre real con LLM correcto: avisa «Guardando lo que hablamos...», consolida, vacía la cola y borra el archivo",
           r["consolidado"] is True and cs.AVISO_GUARDANDO in ev and not rag.tomar_turnos_pendientes()
           and not os.path.exists(rag.PENDIENTE_PATH), str(ev))

    rag.notificar_actividad("[Usuario]: mi cumpleaños es en marzo\n[Chronnos]: anotado")
    c, ev = armar(lambda p: "")
    r = c.ejecutar("Ctrl+C")
    prueba("cierre real con LLM caído: los turnos QUEDAN en el archivo cifrado",
           r["consolidado"] is False and os.path.exists(rag.PENDIENTE_PATH), "")
    rag._turnos_pendientes[:] = []
    prueba("…y el siguiente arranque los recupera", rag.cargar_turnos_pendientes_persistidos() == 1
           and "marzo" in rag.tomar_turnos_pendientes()[0], "")


def pruebas_streaming_registro():
    c = cerebro()
    entregas = []
    orig = (c.agregar_turno_asistente, c.notificar_actividad)
    c.agregar_turno_asistente = lambda texto, *a, **k: entregas.append(("historial", texto))
    c.notificar_actividad = lambda texto="": entregas.append(("cola", texto))
    try:
        def crudo():
            yield "Hola Benjamin."
            yield "Esto no se llega a entregar."
        gen = c._verificar_stream("saluda", crudo(), None)
        primera = next(gen)
        gen.close()   # barge-in: el consumidor deja de leer y cierra
        prueba("streaming cortado (barge-in): se registra SOLO lo entregado, en el historial y en la cola de consolidación",
               primera == "Hola Benjamin." and ("historial", "Hola Benjamin.") in entregas
               and ("cola", "[Usuario]: saluda\n[Chronnos]: Hola Benjamin.") in entregas, str(entregas))
        entregas.clear()
        gen = c._verificar_stream("otra", crudo(), None)
        todo = list(gen)
        prueba("streaming completo: se registra la respuesta completa una sola vez en la cola",
               [e for e in entregas if e[0] == "cola"] == [("cola", "[Usuario]: otra\n[Chronnos]: Hola Benjamin. Esto no se llega a entregar.")]
               and len(todo) == 2, str(entregas))
    finally:
        c.agregar_turno_asistente, c.notificar_actividad = orig


def pruebas_main_fuente():
    """main.py no se puede importar (ejecuta todo al cargarse): se verifica su estructura sobre el código fuente."""
    src = (RAIZ / "main.py").read_text(encoding="utf-8")
    cuerpo = src[src.index("def _manejar_sigint"):src.index("signal.signal(signal.SIGINT")]
    prueba("Ctrl+C: _cerrar_memoria_sesion se llama ANTES de os._exit (antes salía sin consolidar)",
           "_cerrar_memoria_sesion(" in cuerpo and cuerpo.index("_cerrar_memoria_sesion(") < cuerpo.rindex("os._exit(0)"), "")
    prueba("Ctrl+C: un segundo Ctrl+C (cierre iniciado) sale de inmediato", "if cierre.iniciado:" in cuerpo, "")
    prueba("los tres caminos de cierre usan el cierre único (voz, Ctrl+C y KeyboardInterrupt)",
           src.count("_cerrar_memoria_sesion(") >= 4, f"{src.count('_cerrar_memoria_sesion(')} usos (1 definición + 3)")
    prueba("main ya no pasa obtener_resumen_sesion() (un dict de telemetría) a la consolidación", "obtener_resumen_sesion" not in src, "")
    i = src.index("hablar_stream(respuesta)")
    prueba("main cierra el generador de streaming tras hablar_stream (finally)", "_cerrar_generador(respuesta)" in src[i:i + 200], "")
    prueba("main no deja `except Exception: pass` en los caminos de cierre", "except Exception:\n        pass" not in cuerpo, "")


# ---------------------------------------------------------------------------------------------- commit 3: rendimiento y respaldo
class ModeloFalso:
    """Sustituye a SentenceTransformer: anota cada encode y devuelve el embedding determinista."""
    def __init__(self):
        self.llamadas: list[str] = []

    def encode(self, texto, convert_to_numpy=True, normalize_embeddings=True):
        self.llamadas.append(texto)
        return embedding_falso(texto)


@con_entorno
def pruebas_seguridad_idempotente(env: Entorno):
    llamadas = []
    original = seg._unprotect
    seg._unprotect = lambda datos: (llamadas.append(1), original(datos))[1]
    try:
        for _ in range(5):
            seg.inicializar_seguridad()
        con_clave_cargada = len(llamadas)
        seg._FERNET = None
        seg.inicializar_seguridad()
    finally:
        seg._unprotect = original
    prueba("inicializar_seguridad con la clave ya cargada NO vuelve a llamar a DPAPI (antes: en cada consulta)",
           con_clave_cargada == 0, f"{con_clave_cargada} llamadas a DPAPI en 5 invocaciones")
    prueba("sin clave cargada sí la lee una vez (el cifrado sigue funcionando)", len(llamadas) == 1
           and seg.descifrar_texto(seg.cifrar_texto("hola mundo")) == "hola mundo", f"{len(llamadas)} lectura(s)")


@con_entorno
def pruebas_almacen_una_vez(env: Entorno):
    cuentas = {"migrar": 0}
    original = rag.migrar_hechos_planos_a_cifrado
    rag.migrar_hechos_planos_a_cifrado = lambda: (cuentas.__setitem__("migrar", cuentas["migrar"] + 1), original())[1]
    try:
        rag._modelo_embeddings = ModeloFalso()
        vectores = [rag._calcular_embedding(f"texto número {i}") for i in range(5)]
    finally:
        rag.migrar_hechos_planos_a_cifrado = original
    prueba("_calcular_embedding prepara tablas/migración/FTS UNA sola vez (antes recorría todos los hechos en cada llamada)",
           cuentas["migrar"] == 1 and all(v.shape == (64,) and v.dtype == np.float32 for v in vectores),
           f"migración ejecutada {cuentas['migrar']} vez/veces en 5 embeddings")
    ps_antes = rag._almacen_listo
    rag._almacen_listo = False
    rag._inicializar_almacen()
    prueba("el almacén se puede reinicializar sin error (idempotente)", ps_antes and rag._almacen_listo, "")


@con_entorno
def pruebas_precalentamiento(env: Entorno):
    modelo = ModeloFalso()

    def cargar_lento():
        time.sleep(1.2)
        rag._modelo_embeddings = modelo
        return modelo
    env._poner(rag, "_cargar_modelo", cargar_lento)
    # Crear una BD NUEVA cuesta 1-2 s en este disco (fsync por sentencia); con la BD ya existente no escribe nada.
    # Se prepara antes para cronometrar solo lo que importa: que el MODELO no bloquee el arranque.
    rag._inicializar_almacen()
    t0 = time.monotonic()
    hilo = rag.inicializar_rag_en_segundo_plano()
    dt = time.monotonic() - t0
    prueba("el arranque NO espera al modelo: inicializar_rag_en_segundo_plano vuelve de inmediato (modelo de 1,2 s simulado)",
           dt < 0.8 and not rag.modelo_listo(), f"{dt:.2f} s")
    hilo.join(5)
    prueba("el modelo se carga y se calienta (un encode de prueba) en segundo plano",
           rag.modelo_listo() and modelo.llamadas == ["calentamiento del modelo"], str(modelo.llamadas))


@con_entorno
def pruebas_respaldo_rapido(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    rag.actualizar_perfil("identidad.nombre", "Benjamin")
    rag.indexar_hecho("El usuario tiene un perro llamado Rocky", "semantica", 4.0)

    bloque = rag.bloque_memoria_rapido("¿cómo se llama mi perro Rocky?")
    prueba("respaldo rápido: entrega el hecho hallado por búsqueda léxica (sin embeddings)",
           "Rocky" in bloque and "[MEMORIA RELEVANTE" in bloque, bloque.replace("\n", " | ")[:70])
    prueba("respaldo rápido: sin coincidencias léxicas no inventa nada", rag.bloque_memoria_rapido("zzzz qqqq") == "", "")
    prueba("respaldo rápido: una consulta de solo palabras cortas no devuelve ruido ni falla",
           rag.bloque_memoria_rapido("¿y el de mi?") == "", "")

    c = cerebro()
    original = (c.formatear_memoria_para_prompt, c._bloque_memoria_turno)
    try:
        c.formatear_memoria_para_prompt = lambda q: time.sleep(3)
        t0 = time.monotonic()
        res = c._obtener_memoria_con_timeout("¿cómo se llama mi perro Rocky?", timeout_s=0.3)
        dt = time.monotonic() - t0
        c._bloque_memoria_turno = res
        prompt = c._bloque_usuario_y_memoria()
        prueba("RAG lento (supera el plazo): el prompt conserva perfil + hecho FTS en vez de quedar vacío (antes se descartaba TODO)",
               dt < 1.5 and "Rocky" in res and "Nombre: Benjamin" in prompt and "Rocky" in prompt, f"{dt:.2f} s")

        def lanza(q):
            raise RuntimeError("modelo no disponible")
        c.formatear_memoria_para_prompt = lanza
        res = c._obtener_memoria_con_timeout("¿cómo se llama mi perro Rocky?", timeout_s=2.0)
        prueba("RAG que falla: también usa el respaldo rápido", "Rocky" in res, "")
        c.formatear_memoria_para_prompt = lambda q: "BLOQUE_NORMAL"
        prueba("RAG rápido: se usa su resultado tal cual", c._obtener_memoria_con_timeout("hola", timeout_s=2.0) == "BLOQUE_NORMAL", "")
    finally:
        c.formatear_memoria_para_prompt, c._bloque_memoria_turno = original

    import contextlib
    import io
    salida = io.StringIO()
    env._poner(rag, "_calcular_embedding", lambda t: (_ for _ in ()).throw(RuntimeError("sin modelo")))
    with contextlib.redirect_stdout(salida):
        resultados = rag.recuperar_contexto_hibrido("perro Rocky")
    prueba("canal semántico caído: la búsqueda híbrida sigue con el léxico y lo informa (antes `except: pass`)",
           any("Rocky" in r["contenido"] for r in resultados) and "Canal semántico no disponible" in salida.getvalue(), salida.getvalue().strip()[:60])


@con_entorno
def pruebas_perfil_por_defecto(env: Entorno):
    antes = rag.PERFIL_DEFAULT["identidad"]["nombre"]
    rag.actualizar_perfil("identidad.nombre", "Benjamin")
    rag.actualizar_perfil("preferencias.temas_interes", ["música"])
    prueba("actualizar_perfil NO modifica PERFIL_DEFAULT (antes la copia superficial lo contaminaba)",
           rag.PERFIL_DEFAULT["identidad"]["nombre"] == antes == "" and rag.PERFIL_DEFAULT["preferencias"]["temas_interes"] == [], "")
    prueba("el perfil guardado sí tiene el cambio", rag.cargar_perfil()["identidad"]["nombre"] == "Benjamin", "")


def pruebas_main_arranque_fuente():
    src = (RAIZ / "main.py").read_text(encoding="utf-8")
    prueba("main arranca el RAG en segundo plano (no bloquea «Sistemas en línea»)",
           "inicializar_rag_en_segundo_plano()" in src and "\ninicializar_rag()" not in src, "")


# ---------------------------------------------------------------------------------------------- commit 4: perfil y reglas
class _Frase:
    """Fija cerebro._frase_usuario_actual (la frase REAL del usuario en el turno) y la restaura al salir."""
    def __init__(self, frase: str):
        self.frase = frase

    def __enter__(self):
        self.c = cerebro()
        self.antes = self.c._frase_usuario_actual
        self.c._frase_usuario_actual = self.frase
        return self.c

    def __exit__(self, *exc):
        self.c._frase_usuario_actual = self.antes


def pruebas_limpieza_frase():
    c = cerebro()
    casos = {
        "Chronnos, cada vez que te pida música, ábrela en YouTube": "cada vez que te pida música, ábrela en YouTube",
        "Oye Cronos, de ahora en adelante háblame de tú": "de ahora en adelante háblame de tú",
        "por favor chronnos recuerda que no me gusta el ruido": "recuerda que no me gusta el ruido",
        "Cada vez que diga cronos responde rápido": "Cada vez que diga cronos responde rápido",
    }
    malos = {f: c._limpiar_frase_usuario(f) for f, esperado in casos.items() if c._limpiar_frase_usuario(f) != esperado}
    prueba("la frase literal se limpia de la palabra de activación y del relleno inicial (solo al principio)", not malos, str(malos)[:70])


@con_entorno
def pruebas_recordar_literal(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    with _Frase("Chronnos, cada vez que te pida música, ábrela en YouTube") as c:
        r = c.recordar_dato_usuario("regla", "Cuando el usuario pida música, abrir YouTube")
    reglas = rag.cargar_perfil()["reglas_permanentes"]
    prueba("regla: se guarda la FRASE LITERAL del usuario (sin «Chronnos»), no la paráfrasis del modelo",
           len(reglas) == 1 and reglas[0]["texto"] == "cada vez que te pida música, ábrela en YouTube" and r.startswith("Listo"), r)
    with _Frase("me gusta que me respondas corto y sin rodeos") as c:
        r = c.recordar_dato_usuario("preferencia", "Prefiere respuestas breves")
    prefs = rag.cargar_perfil()["preferencias"]["personales"]
    prueba("preferencia: también se guarda la frase literal", len(prefs) == 1 and prefs[0]["texto"] == "me gusta que me respondas corto y sin rodeos", r)
    with _Frase("sí, guárdala") as c:
        r = c.recordar_dato_usuario("regla", "cada vez que te pida música, ábrela en YouTube")
    prueba("regla: si la frase del turno no la contiene («sí, guárdala») NO se guarda la del modelo",
           r.startswith("No lo guardé") and len(rag.cargar_perfil()["reglas_permanentes"]) == 1, r)
    with _Frase("Chronnos, cada vez que te pida música, ábrela en YouTube") as c:
        r = c.recordar_dato_usuario("regla", "x")
    prueba("regla repetida: no se duplica", r.startswith("Ya tenía") and len(rag.cargar_perfil()["reglas_permanentes"]) == 1, r)
    with _Frase("cada vez que " + "te pida algo muy largo " * 12) as c:
        r = c.recordar_dato_usuario("regla", "x")
    prueba(f"regla de más de {rag.MAX_CARACTERES_FRASE} caracteres: no se guarda y se pide más corta",
           r.startswith("No lo guardé") and "corta" in r, r[:60])
    for i in range(2, rag.MAX_REGLAS + 1):
        rag.recordar_dato("regla", f"regla de prueba número {i} con texto distinto")
    r = rag.recordar_dato("regla", "una regla más allá del máximo permitido")
    prueba(f"tope de {rag.MAX_REGLAS} reglas: la siguiente no se guarda y se pide olvidar una",
           not r["ok"] and "máximo" in r["mensaje"] and len(rag.cargar_perfil()["reglas_permanentes"]) == rag.MAX_REGLAS, r["mensaje"][:60])


@con_entorno
def pruebas_recordar_validado(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    with _Frase("Chronnos, me llamo Benjamín") as c:
        r = c.recordar_dato_usuario("nombre", "Benjamín")
    p = rag.cargar_perfil()
    prueba("nombre presente en la frase: se guarda y queda marcado como fijado por el usuario",
           p["identidad"]["nombre"] == "Benjamín" and p["_origen"].get("identidad.nombre") == "usuario", r)
    with _Frase("me llamo Benjamín") as c:
        r = c.recordar_dato_usuario("nombre", "Pedro")
    prueba("nombre que NO está en la frase (inventado por el modelo): se rechaza y no se cambia",
           r.startswith("No lo guardé") and rag.cargar_perfil()["identidad"]["nombre"] == "Benjamín", r)
    with _Frase("mi perro se llama Rocky") as c:
        r = c.recordar_dato_usuario("dato", "El usuario tiene un perro llamado Rocky")
    prueba("dato parafraseado en tercera persona pero respaldado por la frase: se guarda como hecho",
           r.startswith("Listo") and any("Rocky" in x["contenido"] for x in rag.buscar_fts("Rocky")), r)
    with _Frase("qué hora es") as c:
        r = c.recordar_dato_usuario("dato", "El usuario es ingeniero civil")
    prueba("dato sin respaldo en la frase: se rechaza", r.startswith("No lo guardé") and not rag.buscar_fts("ingeniero"), r)
    with _Frase("me llamo Ana") as c:
        r = c.recordar_dato_usuario("nombre", "Ana")
    prueba("nombre corto (3 letras) presente en la frase: se acepta", rag.cargar_perfil()["identidad"]["nombre"] == "Ana", r)


@con_entorno
def pruebas_prompt_todos_los_proveedores(env: Entorno):
    c = cerebro()
    prueba("perfil vacío: el prompt dice que aún no sabe el nombre (y que el usuario NO es Chronnos)",
           "aún no lo sabes" in c._bloque_usuario_y_memoria() and "el usuario es otra persona" in c._bloque_usuario_y_memoria(), "")
    rag.recordar_dato("nombre", "Benjamín")
    rag.recordar_dato("regla", "cada vez que te pida música, ábrela en YouTube")
    rag.recordar_dato("preferencia", "me gusta que me respondas corto")
    bloque = c._bloque_usuario_y_memoria()
    prueba("el bloque del prompt trae nombre, preferencias y reglas permanentes (caché invalidada al guardar)",
           "Nombre: Benjamín" in bloque and "[REGLAS PERMANENTES DEL USUARIO]" in bloque and "ábrela en YouTube" in bloque
           and "Preferencias: me gusta que me respondas corto" in bloque, bloque.replace("\n", " | ")[:70])
    mensajes = c._armar_mensajes_openai("hola")
    prueba("proveedores con formato OpenAI (SambaNova, OpenRouter, GitHub, Cloudflare): el mensaje de sistema trae las reglas",
           mensajes[0]["role"] == "system" and "ábrela en YouTube" in mensajes[0]["content"] and "Nombre: Benjamín" in mensajes[0]["content"], "")
    capturado = {}
    from types import SimpleNamespace
    falso = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kw: capturado.update(kw) or "ok"))
    original = c.client_gemini
    c.client_gemini = falso
    try:
        c.llamar_api_gemini(["hola"], None, "gemini-3.5-flash-lite")
    finally:
        c.client_gemini = original
    instruccion = getattr(capturado.get("config"), "system_instruction", "") or ""
    prueba("Gemini sin configuración previa (p. ej. visión): su system_instruction también trae las reglas",
           "ábrela en YouTube" in instruccion and "Nombre: Benjamín" in instruccion, "")
    src = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
    prueba("Cohere y Hugging Face arman su sistema con _armar_prompt_sistema_actualizado (que incluye perfil y reglas)",
           src.count('{"role": "system", "content": _armar_prompt_sistema_actualizado()}') >= 3, "")
    largo = len(rag.bloque_perfil_y_reglas())
    for i in range(rag.MAX_REGLAS - 1):
        rag.recordar_dato("regla", f"regla de relleno {i} " + "x" * 170)
    for i in range(rag.MAX_PREFERENCIAS):
        rag.recordar_dato("preferencia", f"preferencia {i} " + "y" * 150)
    largo = len(rag.bloque_perfil_y_reglas())
    prueba(f"con todo lleno el bloque respeta el tope de {rag.TOPE_BLOQUE_USUARIO} caracteres y conserva TODAS las reglas",
           largo <= rag.TOPE_BLOQUE_USUARIO and rag.bloque_perfil_y_reglas().count("regla de relleno") == rag.MAX_REGLAS - 1, f"{largo} caracteres")


@con_entorno
def pruebas_perfil_robusto(env: Entorno):
    antiguo = {"identidad": {"nombre": "Benjamín", "trato": "", "tono_preferido": "natural"},
               "preferencias": {"navegador": "Opera GX"}, "proyectos_activos": ["Chronnos"], "rutinas_detectadas": {}}
    seg.guardar_json_cifrado(rag.PERFIL_PATH, antiguo)
    p = rag.cargar_perfil()
    prueba("perfil antiguo (sin reglas ni preferencias personales): recibe las claves nuevas sin perder datos",
           p["identidad"]["nombre"] == "Benjamín" and p["reglas_permanentes"] == [] and p["preferencias"]["personales"] == []
           and p["proyectos_activos"] == ["Chronnos"], "")
    Path(rag.PERFIL_PATH).write_text(seg.PREFIX + "basura-no-descifrable", encoding="utf-8")
    rag._perfil_cache = None
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        rag.actualizar_perfil("identidad.trato", "Benja")
    apartados = list(Path(env.dir).glob("perfil_usuario.corrupto_*.json"))
    prueba("perfil ilegible: se APARTA el archivo original (no se sobrescribe a ciegas, que borraba nombre y reglas)",
           len(apartados) == 1 and apartados[0].read_text(encoding="utf-8").endswith("basura-no-descifrable")
           and rag.cargar_perfil()["identidad"]["trato"] == "Benja", str([a.name for a in apartados]))


def pruebas_react_memoria():
    c = cerebro()
    llamadas_llm, habitos = [], []
    orig = (c.generar_con_respaldo, c.registrar_uso_herramienta, c.recordar_dato)
    c.generar_con_respaldo = lambda cont, conf: (llamadas_llm.append(cont), c.RespuestaFalsa("Hecho."))[1]
    c.registrar_uso_herramienta = lambda *a: habitos.append(a)
    c.recordar_dato = lambda tipo, texto: {"ok": True, "mensaje": f"Listo, guardé la regla: {texto}."}
    try:
        with _Frase("Chronnos, cada vez que te pida música, ábrela en YouTube"):
            resp = c.RespuestaFalsa("")
            resp.function_calls = [c.LectorFunctionCall("recordar_dato_usuario", {"tipo": "regla", "contenido": "x"})]
            texto = c._ejecutar_react("cada vez que te pida música, ábrela en YouTube", resp, None)
        prueba("ReAct: si solo se llamaron herramientas de memoria, su resultado se entrega SIN otra petición al LLM",
               texto == "Listo, guardé la regla: cada vez que te pida música, ábrela en YouTube." and not llamadas_llm, texto)
        prueba("ReAct: las herramientas de memoria no se registran como hábito", not habitos, str(habitos))
        with _Frase("recuerda que me llamo Benjamín y dime la hora"):
            resp = c.RespuestaFalsa("")
            resp.function_calls = [c.LectorFunctionCall("recordar_dato_usuario", {"tipo": "regla", "contenido": "x"}),
                                   c.LectorFunctionCall("obtener_fecha_y_hora_actual", {})]
            c._ejecutar_react("recuerda que me llamo Benjamín y dime la hora", resp, None)
        prueba("ReAct: con otra herramienta además de la de memoria sigue el flujo normal (una petición más)", len(llamadas_llm) == 1, "")
    finally:
        c.generar_con_respaldo, c.registrar_uso_herramienta, c.recordar_dato = orig
    prueba("afirmar «lo recordaré» sin haber llamado a recordar_dato_usuario se detecta como imitación",
           c._detectar_imitacion("recuerda esto", "Claro, lo recordaré.", (), False) is not None, "")
    prueba("…y con la herramienta ejecutada en el turno, la afirmación es legítima",
           c._detectar_imitacion("recuerda esto", "Claro, lo recordaré.", {"recordar_dato_usuario"}, False) is None, "")
    nombres = {h["function"]["name"] for h in c._convertir_herramientas_a_json()}
    src = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
    prueba("recordar_dato_usuario registrada en los 3 puntos (esquema OpenAI, lista de Gemini, despacho)",
           "recordar_dato_usuario" in nombres and "entrar_en_reposo, recordar_dato_usuario" in src
           and 'elif fn == "recordar_dato_usuario"' in src, "")


# ---------------------------------------------------------------------------------------------- commit 5: listar y olvidar
class _EstadoOlvido:
    """Reloj simulado para el olvido pendiente de cerebro; restaura todo al salir."""
    def __enter__(self):
        self.c = cerebro()
        self.reloj = Reloj()
        self.antes = (self.c._reloj_olvido, self.c._olvido_pendiente, self.c._olvido_autorizado_ts)
        self.c._reloj_olvido, self.c._olvido_pendiente, self.c._olvido_autorizado_ts = self.reloj, None, 0.0
        return self

    def __exit__(self, *exc):
        self.c._reloj_olvido, self.c._olvido_pendiente, self.c._olvido_autorizado_ts = self.antes


def _poblar_memoria(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    rag.recordar_dato("nombre", "Benjamín")
    rag.recordar_dato("regla", "cada vez que te pida música, ábrela en YouTube")
    rag.recordar_dato("regla", "de ahora en adelante háblame de tú")
    rag.recordar_dato("preferencia", "me gusta que me respondas corto")
    id_aguila = rag.indexar_hecho("mi proyecto se llama Juego de Águila", "semantica", 3.0)
    id_rocky = rag.indexar_hecho("El usuario tiene un perro llamado Rocky", "semantica", 4.0)
    return id_aguila, id_rocky


@con_entorno
def pruebas_listar(env: Entorno):
    c = cerebro()
    prueba("listar_memoria con la memoria vacía lo dice", c.listar_memoria() == "Todavía no tengo nada guardado sobre ti.", "")
    _poblar_memoria(env)
    texto = c.listar_memoria()
    prueba("listar_memoria dice nombre, reglas, preferencias y datos, NUMERADOS para poder olvidarlos",
           all(s in texto for s in ("Te llamas Benjamín", "Regla 1: cada vez que te pida música", "regla 2: de ahora en adelante",
                                    "Preferencia 1: me gusta", "Dato 1: El usuario tiene un perro llamado Rocky", "olvida la regla 1")),
           texto[:70])
    prueba("listar_memoria no usa símbolos que el TTS leería (sin markdown ni viñetas)", not re.search(r"[*#`•]|^\s*-", texto), "")


@con_entorno
def pruebas_olvidar_confirmacion(env: Entorno):
    id_aguila, _ = _poblar_memoria(env)
    with _EstadoOlvido() as eo:
        c = eo.c
        pregunta = c.olvidar_hecho("la regla 2")
        prueba("olvidar_hecho por número NO borra: pregunta con el texto exacto y deja el olvido pendiente",
               "de ahora en adelante háblame de tú" in pregunta and pregunta.endswith("Di sí o no.")
               and len(rag.cargar_perfil()["reglas_permanentes"]) == 2, pregunta)
        r = c._enrutar_olvido_pendiente("sí")
        reglas = [x["texto"] for x in rag.cargar_perfil()["reglas_permanentes"]]
        prueba("el usuario dice «sí»: se borra la regla 2 y solo esa", r == "Listo, ya lo olvidé." and reglas == ["cada vez que te pida música, ábrela en YouTube"], r)
        prueba("la regla olvidada pasa a la lista de olvidos (texto completo)",
               any(o["texto"] == "de ahora en adelante háblame de tú" for o in rag.cargar_perfil()["olvidos"]), "")

        pregunta = c.olvidar_hecho("lo del proyecto juego de águila")
        r = c._enrutar_olvido_pendiente("no")
        prueba("olvidar por texto + «no»: se cancela y el hecho sigue",
               "Juego de Águila" in pregunta and r == "De acuerdo, no lo olvido." and rag.buscar_hechos_por_texto("proyecto Águila"), pregunta)
        c.olvidar_hecho("lo del proyecto juego de águila")
        r = c._enrutar_olvido_pendiente("Chronnos, sí, olvídalo")
        prueba("olvidar por texto + «sí, olvídalo»: DELETE real del hecho (BD y FTS)",
               r == "Listo, ya lo olvidé." and not rag.buscar_hechos_por_texto("proyecto Águila")
               and rag._borrar_hecho(id_aguila) is None, r)

        c.olvidar_hecho("dato 1")
        r = c._enrutar_olvido_pendiente("pon música de los Beatles en YouTube")
        prueba("otra frase cualquiera: se cancela el olvido pendiente y la frase sigue su camino normal (None)",
               r is None and c._olvido_pendiente is None and rag.buscar_hechos_por_texto("perro Rocky"), str(r))
        c.olvidar_hecho("dato 1")
        eo.reloj.avanzar(c.TTL_OLVIDO_S + 1)
        r = c._enrutar_olvido_pendiente("sí")
        prueba(f"pasados {c.TTL_OLVIDO_S:.0f} s sin respuesta el olvido caduca: un «sí» tardío no borra nada",
               r is None and rag.buscar_hechos_por_texto("perro Rocky"), str(r))
        c.olvidar_hecho("dato 1")
        r = c._enrutar_olvido_pendiente("sí, bueno, no, mejor no")
        prueba("respuesta con negación: gana el «no» (ante la duda nunca se borra)", r == "De acuerdo, no lo olvido." and rag.buscar_hechos_por_texto("perro Rocky"), str(r))
        c.olvidar_hecho("dato 1")
        r = c._enrutar_olvido_pendiente("sí pero antes dime qué hora es ahora mismo")
        prueba("frase larga que contiene «sí»: no se toma como confirmación", r is None and rag.buscar_hechos_por_texto("perro Rocky"), str(r))

        c.olvidar_hecho("dato 1")
        r = c._ejecutar_olvido_autorizado()   # lo que haría un modelo que intentara confirmar por su cuenta
        prueba("sin la frase del usuario no hay autorización: el borrado se rechaza aunque haya un olvido pendiente",
               r.startswith("No borré nada") and rag.buscar_hechos_por_texto("perro Rocky"), r)
        llamadas = []
        orig = c.generar_con_respaldo
        c.generar_con_respaldo = lambda cont, conf: (llamadas.append(1), c.RespuestaFalsa("Ya lo olvidé."))[1]
        try:
            resp = c.RespuestaFalsa("")
            resp.function_calls = [c.LectorFunctionCall("olvidar_hecho", {"referencia": "dato 1"}),
                                   c.LectorFunctionCall("olvidar_hecho", {"referencia": "dato 1"})]
            texto = c._ejecutar_react("olvida lo de mi perro", resp, None)
        finally:
            c.generar_con_respaldo = orig
        prueba("el modelo llama olvidar_hecho dos veces: solo se PREGUNTA (sin otra petición al LLM) y nada se borra",
               texto.endswith("Di sí o no.") and texto.count("Di sí o no.") == 1 and not llamadas
               and rag.buscar_hechos_por_texto("perro Rocky"), texto[:60])
        c._olvido_pendiente = None

        r = c.olvidar_hecho("la regla 7")
        prueba("número inexistente: lo dice y no deja nada pendiente", "No tengo regla número 7" in r and c._olvido_pendiente is None, r)
        r = c.olvidar_hecho("lo de mi gato Garfield")
        prueba("algo que no está en la memoria: lo dice y no deja nada pendiente", r.startswith("No encontré") and c._olvido_pendiente is None, r[:60])
        c.olvidar_hecho("mi nombre")
        c._enrutar_olvido_pendiente("sí")
        prueba("olvidar «mi nombre» con confirmación: el nombre queda vacío", rag.cargar_perfil()["identidad"]["nombre"] == "", "")
    prueba("afirmar «ya lo olvidé» sin olvidar_hecho en el turno se detecta como imitación",
           c._detectar_imitacion("olvida eso", "Listo, ya lo olvidé.", (), False) is not None, "")
    prueba("«olvidé decirte...» NO es una afirmación de borrado de memoria",
           c._detectar_imitacion("hola", "Perdón, olvidé decirte que mañana llueve.", (), False) is None, "")


@con_entorno
def pruebas_olvidos_historial(env: Entorno):
    """Caso 9 del plan: olvidar un hecho filtra por el texto COMPLETO, nunca por palabras sueltas."""
    id_aguila, _ = _poblar_memoria(env)
    rag.sincronizar_turnos_fts([
        {"id_turno": 901, "rol": "user", "texto": "Chronnos, mi proyecto se llama Juego de Águila, anótalo"},
        {"id_turno": 902, "rol": "user", "texto": "abre el juego de ajedrez en el navegador"},
        {"id_turno": 903, "rol": "user", "texto": "quiero jugar al juego del proyecto de mi amigo"},
    ])
    rag.olvidar_elemento("hecho", id_aguila)
    textos = {r["contenido"] for r in rag.buscar_fts("juego proyecto ajedrez jugar amigo navegador", limite=20)}
    prueba("tras olvidar el hecho, el turno que lo contenía COMPLETO ya no aparece en la búsqueda",
           not any("Juego de Águila" in t for t in textos), str(sorted(textos))[:70])
    prueba("los turnos que solo comparten palabras («juego», «proyecto») siguen visibles",
           "abre el juego de ajedrez en el navegador" in textos and "quiero jugar al juego del proyecto de mi amigo" in textos, "")
    rag.sincronizar_turnos_fts([{"id_turno": 904, "rol": "user", "texto": "te repito: mi proyecto se llama juego de aguila"}])
    prueba("un turno nuevo con el texto olvidado (sin tildes ni mayúsculas) tampoco entra al índice",
           not any("aguila" in r["contenido"].lower() for r in rag.buscar_fts("aguila", limite=20)), "")
    perfil = rag.cargar_perfil()
    prueba(f"un texto de menos de {rag.MIN_CARACTERES_OLVIDO} caracteres no entra a la lista de olvidos",
           rag._agregar_olvido_en(perfil, "Rocky") is False and rag._agregar_olvido_en(perfil, "Juego") is False, "")

    # Reinicio: el índice FTS se repuebla desde la tabla `turnos` (cifrada) y los olvidos se vuelven a aplicar.
    conn = rag._obtener_conexion_db()
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS turnos (id_turno INTEGER PRIMARY KEY, rol TEXT, texto TEXT);")
        conn.executemany("INSERT INTO turnos (id_turno, rol, texto) VALUES (?, 'user', ?);",
                         [(1, seg.cifrar_texto("Chronnos, mi proyecto se llama Juego de Águila, anótalo")),
                          (2, seg.cifrar_texto("abre el juego de ajedrez en el navegador"))])
    conn.close()
    rag._almacen_listo, rag._fts5_conn, rag._fts5_poblado = False, None, False
    rag._inicializar_almacen()
    textos = {r["contenido"] for r in rag.buscar_fts("juego ajedrez proyecto", limite=20)}
    prueba("tras reiniciar, el historial repoblado tampoco trae el turno olvidado (la tabla `turnos` no se toca)",
           "abre el juego de ajedrez en el navegador" in textos and not any("Águila" in t for t in textos), str(sorted(textos))[:70])


def main():
    for f in (pruebas_cierre_unico, pruebas_cierre_fallos, pruebas_pendientes_persistencia, pruebas_idle_reloj_simulado,
              pruebas_turno_durante_consolidacion, pruebas_cierre_integrado, pruebas_streaming_registro, pruebas_main_fuente,
              pruebas_seguridad_idempotente, pruebas_almacen_una_vez, pruebas_precalentamiento, pruebas_respaldo_rapido,
              pruebas_perfil_por_defecto, pruebas_main_arranque_fuente,
              pruebas_limpieza_frase, pruebas_recordar_literal, pruebas_recordar_validado, pruebas_prompt_todos_los_proveedores,
              pruebas_perfil_robusto, pruebas_react_memoria,
              pruebas_listar, pruebas_olvidar_confirmacion, pruebas_olvidos_historial):
        try:
            f()
        except Exception as e:   # se reporta como FALLA, nunca se silencia
            prueba(f"{f.__name__} lanzó una excepción", False, f"{type(e).__name__}: {e}")
    ancho = max(len(n) for n, _, _ in RESULTADOS)
    for i, (n, ok, d) in enumerate(RESULTADOS, 1):
        print(f"M-{i:02d} | {n:<{ancho}} | {'OK' if ok else 'FALLA'} | {d[:70]}")
    malos = sum(1 for _, ok, _ in RESULTADOS if not ok)
    print(f"\nResumen: OK={len(RESULTADOS) - malos}, FALLA={malos} (total {len(RESULTADOS)})")
    sys.exit(1 if malos else 0)


if __name__ == "__main__":
    main()
