"""Pruebas de nivel 1 de la calidad de la memoria (rama fix/memoria-calidad): SIN red, con LLM, embeddings y reloj
SIMULADOS. Plan: docs/plan_memoria_calidad.md (decisiones del usuario en la sección 8).

Uso:  $env:PYTHONUTF8=1; .\\venv\\Scripts\\python.exe pruebas\\pruebas_memoria_calidad.py --nivel 1
No toca .chronnos ni la clave real. No usa red ni cuota de Gemini (no existe nivel 2 en esta suite).

Grupos por punto del plan:  Q-buffer (punto 7) ...
"""
import inspect
import os
import subprocess
import sys
import types
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
import memoria as memoria_nueva  # noqa: E402
import rag_memoria as rag  # noqa: E402
from pruebas_memoria import Entorno, Reloj, con_entorno, embedding_falso, cerebro, _hecho, _llm_json, _CerebroAislado  # noqa: E402  (entorno aislado de la rama anterior)

RESULTADOS: list[tuple[str, bool, str]] = []


def prueba(nombre: str, ok: bool, detalle: str = ""):
    RESULTADOS.append((nombre, bool(ok), detalle))


# ============================================================================================ punto 7: buffer de RAM
COMMIT_BUFFER_VIEJO = "424b1db"   # código del buffer ANTES de esta rama (inmutable en git)
TOOL_LARGOS = [300, 500, 800, 400, 650, 800]


def _memoria_vieja():
    """Carga memoria.py tal como estaba antes de la rama, para medir 'antes' con el mismo simulador."""
    try:
        fuente = subprocess.run(["git", "show", f"{COMMIT_BUFFER_VIEJO}:memoria.py"], cwd=RAIZ, capture_output=True,
                                check=True, timeout=30).stdout.decode("utf-8")
    except (subprocess.SubprocessError, OSError):
        return None
    modulo = types.ModuleType("memoria_vieja")
    exec(compile(fuente, "memoria_vieja.py", "exec"), modulo.__dict__)   # noqa: S102 (código propio del repo)
    return modulo


def simular_sesion(mod, vueltas: int = 30, con_herramienta: bool = True):
    """Una sesión como la de cerebro.py: user -> tool -> assistant(herramientas=pasos_resumen). Devuelve métricas."""
    buf = mod.BufferMemoriaCortoPlazo()
    expulsados_por_vuelta = []
    for n in range(vueltas):
        antes = buf._contador_podas
        buf.agregar_turno_usuario(f"pregunta {n:02d}: " + "x" * 60)
        res = ""
        if con_herramienta:
            res = f"resultado {n:02d} " + "r" * (TOOL_LARGOS[n % len(TOOL_LARGOS)])
            buf.agregar_resultado_herramienta("buscar_archivo", res, args={"q": n})
        buf.agregar_turno_asistente(f"respuesta {n:02d}: " + "y" * 150, herramientas=[res] if res else None)
        expulsados_por_vuelta.append(buf._contador_podas - antes)
    turnos = buf._turnos
    ua = [t for t in turnos if t.rol in ("user", "assistant")]
    ultimos6 = [f"{'pregunta' if i % 2 == 0 else 'respuesta'} {n:02d}" for n in range(vueltas - 3, vueltas) for i in (0, 1)]
    presentes6 = sum(1 for e in ultimos6 if any(t.texto.startswith(e) for t in ua))
    return {
        "buf": buf,
        "expulsados_total": sum(expulsados_por_vuelta),
        "expulsados_por_vuelta": sum(expulsados_por_vuelta) / vueltas,
        "vueltas_visibles": sum(1 for t in turnos if t.rol == "user"),
        "ultimos6_presentes": presentes6,
        "chars_reales": sum(len(t.texto) for t in turnos),
        "chars_contados": sum(t.longitud_caracteres for t in turnos),
    }


def pruebas_buffer():
    nueva = simular_sesion(memoria_nueva)
    vieja_mod = _memoria_vieja()
    vieja = simular_sesion(vieja_mod) if vieja_mod else None
    if vieja:
        antes_txt = (f"ANTES: {vieja['expulsados_por_vuelta']:.2f} turnos expulsados/vuelta, "
                     f"{vieja['vueltas_visibles']} vueltas visibles, {vieja['ultimos6_presentes']}/6 de los últimos turnos")
    else:
        antes_txt = "ANTES: no medido (git no disponible)"
    despues_txt = (f"DESPUÉS: {nueva['expulsados_por_vuelta']:.2f} turnos expulsados/vuelta, "
                   f"{nueva['vueltas_visibles']} vueltas visibles, {nueva['ultimos6_presentes']}/6 de los últimos turnos")
    print("MEDICIÓN buffer (30 vueltas con herramienta de 300-800 chars):", antes_txt, "|", despues_txt)

    prueba("Q-buf-01 sin duplicados: caracteres contados == suma real de los textos",
           nueva["chars_contados"] == nueva["chars_reales"], f"{nueva['chars_contados']} vs {nueva['chars_reales']}")
    if vieja:
        prueba("Q-buf-02 regresión: el buffer viejo contaba de más (>1,3x el texto real)",
               vieja["chars_contados"] > 1.3 * vieja["chars_reales"], f"{vieja['chars_contados']} vs {vieja['chars_reales']}")
        prueba("Q-buf-03 MEDIDO: el nuevo expulsa menos turnos por vuelta y conserva más vueltas",
               nueva["expulsados_por_vuelta"] < vieja["expulsados_por_vuelta"]
               and nueva["vueltas_visibles"] > vieja["vueltas_visibles"], f"{antes_txt} | {despues_txt}")
    prueba("Q-buf-04 los últimos 6 turnos user/assistant siempre presentes", nueva["ultimos6_presentes"] == 6,
           f"{nueva['ultimos6_presentes']}/6")
    prueba("Q-buf-05 se descarta por vueltas completas: el buffer empieza en un turno del usuario",
           nueva["buf"]._turnos[0].rol == "user", nueva["buf"]._turnos[0].rol)
    buf = nueva["buf"]
    tool_viejos = [t for t in buf._turnos[:6] if t.rol == "tool"]
    tool_recientes = [t for t in buf._turnos[-3:] if t.rol == "tool"]
    prueba("Q-buf-06 los resultados antiguos se comprimen a una línea; los recientes siguen completos",
           bool(tool_viejos) and all(t.metadatos.get("comprimido") and len(t.texto) < 140 for t in tool_viejos)
           and all(not t.metadatos.get("comprimido") for t in tool_recientes),
           f"{len(tool_viejos)} viejos comprimidos, {len(tool_recientes)} recientes enteros")
    tool_chars = sum(len(t.texto) for t in buf._turnos if t.rol == "tool")
    prueba("Q-buf-07 el presupuesto de herramientas se respeta salvo la vuelta en curso",
           tool_chars <= memoria_nueva.MAX_CARACTERES_HERRAMIENTAS + 900, f"{tool_chars} chars de resultados")

    # Firmas públicas y claves del resumen
    b = memoria_nueva.BufferMemoriaCortoPlazo
    firmas_ok = (list(inspect.signature(b.__init__).parameters)[1:] == ["max_caracteres", "max_tokens_estimados"]
                 and list(inspect.signature(b.ajustar_limite).parameters)[1:] == ["max_caracteres"]
                 and list(inspect.signature(b.agregar_resultado_herramienta).parameters)[1:] == ["nombre", "resultado", "args", "metadatos"]
                 and list(inspect.signature(b.agregar_turno_asistente).parameters)[1:] == ["texto", "herramientas", "metadatos"])
    claves_viejas = {"turnos_totales", "turnos_usuario", "turnos_asistente", "turnos_herramientas", "caracteres_acumulados",
                     "tokens_estimados", "max_caracteres_configurados", "podas_ejecutadas", "inicio_sesion", "ultimo_acceso",
                     "herramientas_ejecutadas", "estado_ram"}
    resumen = buf.obtener_resumen_sesion()
    prueba("Q-buf-08 firmas públicas intactas y obtener_resumen_sesion conserva sus claves (+ turnos_descartados_por_vuelta)",
           firmas_ok and claves_viejas <= set(resumen) and "turnos_descartados_por_vuelta" in resumen, "")
    prueba("Q-buf-09 obtener_resumen_sesion no falla con herramientas que son texto (pasos_resumen)",
           isinstance(resumen["herramientas_ejecutadas"], list), "")

    # Historial sin asistente huérfano al inicio
    huerfano = memoria_nueva.BufferMemoriaCortoPlazo()
    huerfano.agregar_turno_asistente("hola, soy Chronnos")
    huerfano.agregar_resultado_herramienta("x", "res")
    huerfano.agregar_turno_usuario("¿qué hora es?")
    huerfano.agregar_turno_asistente("las tres")
    g = huerfano.obtener_historial_formateado("gemini")
    o = huerfano.obtener_historial_formateado("openai", incluir_sistema=False)
    rol_g = g[0].role if hasattr(g[0], "role") else g[0]["role"]
    prueba("Q-buf-10 el historial para Gemini y OpenAI no empieza con un asistente huérfano",
           rol_g == "user" and o[0]["role"] == "user" and len(g) == 2 and len(o) == 2, f"{rol_g}/{o[0]['role']}")
    solo_asistente = memoria_nueva.BufferMemoriaCortoPlazo()
    solo_asistente.agregar_turno_asistente("hola")
    prueba("Q-buf-11 sin turnos del usuario el historial no se vacía (no se descarta nada)",
           len(solo_asistente.obtener_historial_formateado("openai", incluir_sistema=False)) == 1, "")

    # Red de seguridad: un turno gigante no bloquea el buffer.
    g2 = memoria_nueva.BufferMemoriaCortoPlazo()
    for n in range(8):
        g2.agregar_turno_usuario(f"u{n}")
        g2.agregar_turno_asistente("z" * 5000)
    prueba("Q-buf-12 turnos enormes: el buffer no crece sin límite (<= 1,5x el tope) y conserva lo último",
           sum(t.longitud_caracteres for t in g2._turnos) <= 12000 and g2._turnos[-1].texto.startswith("z"),
           f"{sum(t.longitud_caracteres for t in g2._turnos)} chars, {len(g2._turnos)} turnos")
    # El texto de la vuelta en curso (user + tool + assistant) nunca queda partido por el recorte.
    prueba("Q-buf-13 una vuelta sin herramientas tampoco pierde turnos sueltos",
           simular_sesion(memoria_nueva, 40, con_herramienta=False)["buf"]._turnos[0].rol == "user", "")


# ====================================================================== verificar_contenido_nuevo (puntos 1 y 5)
# (fuentes del usuario, contenido que propone el modelo, ¿debe aceptarse?). La primera fuente es la frase del turno;
# las siguientes son turnos previos del usuario o el texto del elemento que se corrige.
CORPUS_LEGITIMOS = [
    (["no, uno se llama Moka y la otra Cokoa", "tengo dos gatos"], "Tienes dos gatos llamados Moka y Cokoa"),
    (["no, son Moka y Cokoa", "tengo dos gatos", "Tienes dos gatos: Max y Luna"], "Tienes dos gatos llamados Moka y Cokoa"),
    (["me llamo Benjamin"], "Te llamas Benjamin"),
    (["vivo en Santiago desde hace dos años"], "Vives en Santiago"),
    (["trabajo de enfermera en un hospital"], "Trabajas de enfermera en un hospital"),
    (["me gusta el café muy cargado"], "Te gusta el café muy cargado"),
    (["tengo 25 años"], "Tienes 25 años"),
    (["mi cumpleaños es el 14 de marzo"], "Tu cumpleaños es el 14 de marzo"),
    (["estudio ingeniería informática en la Universidad de Chile"], "Estudias ingeniería informática en la Universidad de Chile"),
    (["mi perro se llama Rocky", "es un labrador"], "Tienes un perro labrador llamado Rocky"),
    (["prefiero el té verde sin azúcar"], "Prefieres el té verde sin azúcar"),
    (["no, ahora vivo en Valparaíso", "Vives en Santiago"], "Vives en Valparaíso"),
    (["súmale que también me diga el clima", "Cuando te diga buenos días, dime la hora."],
     "Cuando te diga buenos días, dime la hora; dime también el clima"),
    (["mi comida favorita es la pizza"], "Tu comida favorita es la pizza"),
    (["tengo tres hermanos, Pedro, Juan y Luis"], "Tienes tres hermanos: Pedro, Juan y Luis"),
]
CORPUS_INVENTADOS = [
    (["no, uno se llama Moka y la otra Cokoa", "tengo dos gatos"], "Tienes dos gatos llamados Moka y Cokoa de raza siamesa"),
    (["no, uno se llama Moka y la otra Cokoa", "tengo dos gatos"], "Tienes dos gatos llamados Moka y Pelusa"),
    (["tengo un gato"], "Tienes tres gatos"),
    (["me llamo Ana"], "Te llamas Ana María"),
    (["vivo en Santiago"], "Vives en Madrid"),
    (["trabajo en un banco"], "Trabajas en un banco como gerente"),
    (["tengo 25 años"], "Tienes 35 años"),
    (["me gusta el café"], "Te gusta el café con leche y mucha azúcar"),
    (["tengo un perro"], "Tienes un perro llamado Rocky"),
    (["estudio medicina"], "Estudias medicina en la Universidad de Chile"),
    (["mi hermana es profesora"], "Tu hermana es profesora de matemáticas en un colegio"),
    (["me gusta correr"], "Te gusta correr por las mañanas todos los días"),
    (["soy ingeniero"], "Eres ingeniero civil con 10 años de experiencia"),
    (["mi cumpleaños es en marzo"], "Tu cumpleaños es el 14 de marzo"),
    (["tengo dos hijos"], "Tienes dos hijos, Mateo y Sofía"),
]
# Los que inventan un nombre propio o una cifra: la exigencia es 100 %.
INVENTADOS_NOMBRES_CIFRAS = {1, 2, 3, 4, 6, 8, 9, 12, 13, 14}


def pruebas_verificar_contenido():
    ok_leg = [rag.verificar_contenido_nuevo(c, f) for f, c in CORPUS_LEGITIMOS]
    ok_inv = [rag.verificar_contenido_nuevo(c, f) for f, c in CORPUS_INVENTADOS]
    bien = sum(r["ok"] for r in ok_leg) + sum(not r["ok"] for r in ok_inv)
    fallos = [f"L{i}:{CORPUS_LEGITIMOS[i][1]!r}->{r['motivo']}" for i, r in enumerate(ok_leg) if not r["ok"]] + \
             [f"I{i}:{CORPUS_INVENTADOS[i][1]!r}" for i, r in enumerate(ok_inv) if r["ok"]]
    prueba("Q-ver-01 corpus de 30 pares (15 legítimos, 15 inventados): todos bien clasificados", bien == 30,
           f"{bien}/30 clasificados bien; fallos: {fallos}")
    prueba("Q-ver-02 los 15 legítimos se aceptan", all(r["ok"] for r in ok_leg), f"{sum(r['ok'] for r in ok_leg)}/15")
    prueba("Q-ver-03 los inventados con nombre propio o cifra se rechazan al 100 %",
           all(not ok_inv[i]["ok"] for i in range(15) if i in INVENTADOS_NOMBRES_CIFRAS),
           f"{sum(not ok_inv[i]['ok'] for i in INVENTADOS_NOMBRES_CIFRAS)}/{len(INVENTADOS_NOMBRES_CIFRAS)}")
    prueba("Q-ver-04 el motivo del rechazo de un nombre inventado nombra el detalle",
           "pelusa" in ok_inv[1]["motivo"], ok_inv[1]["motivo"])
    # Regresión: la validación VIEJA (60 % de las raíces contra solo la frase del turno) rechaza correcciones legítimas.
    contenido = "Tienes dos gatos llamados Moka y Cokoa"
    vieja = rag.cobertura_en_texto(contenido, "no, son Moka y Cokoa")
    prueba("Q-ver-05 regresión: con la regla vieja la corrección elíptica «no, son Moka y Cokoa» NO pasa (<0,6)",
           vieja < 0.6, f"cobertura vieja={vieja:.2f}")
    prueba("Q-ver-06 ...y con la regla nueva (contexto previo) sí pasa",
           rag.verificar_contenido_nuevo(contenido, ["no, son Moka y Cokoa", "tengo dos gatos"])["ok"], "")
    prueba("Q-ver-07 sin contexto previo tampoco se acepta «dos» ni «gatos» si nadie los dijo",
           not rag.verificar_contenido_nuevo(contenido, ["no, son Moka y Cokoa"])["ok"], "")
    prueba("Q-ver-08 contenido vacío o sin fuentes: rechazado, sin excepción",
           not rag.verificar_contenido_nuevo("", ["x"])["ok"] and not rag.verificar_contenido_nuevo("algo", [])["ok"], "")
    prueba("Q-ver-09 un nombre propio al inicio de la oración no cuenta como detalle duro (solo cuenta el contenido)",
           rag.verificar_contenido_nuevo("Benjamin vive en Santiago", ["vivo en Santiago", "soy Benjamin"])["ok"], "")
    prueba("Q-ver-10 un contenido larguísimo que repite lo dicho se rechaza por longitud",
           not rag.verificar_contenido_nuevo("tengo un perro " * 12, ["tengo un perro"])["ok"], "")
    antes = rag.cobertura_en_texto("Tienes dos gatos", "tengo dos gatos")
    prueba("Q-ver-11 cobertura_en_texto (la usa la consolidación) conserva su firma y comportamiento",
           antes == 1.0 and rag.UMBRAL_EVIDENCIA == 0.6, f"{antes}")


# ====================================================================== a_segunda_persona (punto 6)
HECHOS_ANTIGUOS = [
    ("El usuario tiene dos gatos: Moka y Cokoa.", "Tienes dos gatos: Moka y Cokoa."),
    ("El usuario se llama Benjamin.", "Te llamas Benjamin."),
    ("El usuario vive en Santiago.", "Vives en Santiago."),
    ("El usuario trabaja como programador.", "Trabajas como programador."),
    ("El usuario estudia ingeniería.", "Estudias ingeniería."),
    ("El usuario prefiere el café sin azúcar.", "Prefieres el café sin azúcar."),
    ("Al usuario le gusta el rock.", "Te gusta el rock."),
    ("Al usuario le gustan los gatos.", "Te gustan los gatos."),
    ("El usuario es ingeniero.", "Eres ingeniero."),
    ("El usuario está aprendiendo inglés.", "Estás aprendiendo inglés."),
    ("El usuario quiere comprar una moto.", "Quieres comprar una moto."),
    ("El usuario usa Opera GX como navegador.", "Usas Opera GX como navegador."),
    ("El usuario juega videojuegos por la noche.", "Juegas videojuegos por la noche."),
    ("El usuario no tiene hermanos.", "No tienes hermanos."),
    ("El usuario también tiene un perro.", "También tienes un perro."),
    ("El usuario tenía un gato.", "Tenías un gato."),
    ("El usuario nació en 1999.", "Naciste en 1999."),
    ("El usuario necesita estudiar para un examen.", "Necesitas estudiar para un examen."),
    ("El usuario se dedica a la música.", "Te dedicas a la música."),
    ("El usuario se mudó a Valparaíso.", "Te mudaste a Valparaíso."),
    ("El usuario hace ejercicio cada mañana.", "Haces ejercicio cada mañana."),
    ("El usuario sabe tocar la guitarra.", "Sabes tocar la guitarra."),
    ("El usuario puede leer en inglés.", "Puedes leer en inglés."),
    ("El usuario odia madrugar.", "Odias madrugar."),
    ("el usuario se interesa por la astronomía", "Te interesas por la astronomía"),
]


def pruebas_segunda_persona():
    malos = [(a, rag.a_segunda_persona(a), esperado) for a, esperado in HECHOS_ANTIGUOS if rag.a_segunda_persona(a) != esperado]
    prueba("Q-2p-01 los 25 hechos antiguos se conjugan bien a 2.ª persona", not malos, f"{len(HECHOS_ANTIGUOS) - len(malos)}/25; {malos[:2]}")
    prueba("Q-2p-02 ninguno contiene «el usuario» (sin distinguir mayúsculas)",
           all("el usuario" not in rag.a_segunda_persona(a).lower() and "al usuario" not in rag.a_segunda_persona(a).lower()
               for a, _ in HECHOS_ANTIGUOS), "")
    desconocido = "El usuario colecciona estampillas."
    prueba("Q-2p-03 verbo desconocido sin nombre: «Sobre ti:» sin conjugar",
           rag.a_segunda_persona(desconocido) == "Sobre ti: colecciona estampillas.", rag.a_segunda_persona(desconocido))
    prueba("Q-2p-04 verbo desconocido con nombre: «<nombre> <resto>» (3.ª persona correcta)",
           rag.a_segunda_persona(desconocido, "Benjamin") == "Benjamin colecciona estampillas.", rag.a_segunda_persona(desconocido, "Benjamin"))
    sub = "El usuario escucha música mientras trabaja."
    prueba("Q-2p-05 subordinadas que no se pueden conjugar con seguridad: no se conjuga a medias",
           rag.a_segunda_persona(sub) == "Sobre ti: escucha música mientras trabaja.", rag.a_segunda_persona(sub))
    prueba("Q-2p-06 hechos nuevos (ya en 2.ª persona) y frases sin «usuario» no cambian",
           rag.a_segunda_persona("Tienes dos gatos: Moka y Cokoa.") == "Tienes dos gatos: Moka y Cokoa."
           and rag.a_segunda_persona("Max y Luna son sus gatos.") == "Max y Luna son sus gatos.", "")
    prueba("Q-2p-07 «usuario» dentro de la frase se sustituye sin conjugar",
           "usuario" not in rag.a_segunda_persona("El perro del usuario se llama Max.").lower(),
           rag.a_segunda_persona("El perro del usuario se llama Max."))
    prueba("Q-2p-08 con nombre, el prompt usa 3.ª persona con el nombre («Benjamin tiene dos gatos»)",
           rag.a_tercera_con_nombre("El usuario tiene dos gatos.", "Benjamin") == "Benjamin tiene dos gatos."
           and rag.a_tercera_con_nombre("Al usuario le gusta el rock.", "Benjamin") == "A Benjamin le gusta el rock.", "")
    prueba("Q-2p-09 sin nombre, el prompt cae a 2.ª persona",
           rag.a_tercera_con_nombre("El usuario tiene dos gatos.", "") == "Tienes dos gatos.", "")
    prueba("Q-2p-10 es pura: no modifica el texto original ni lanza con entradas raras",
           rag.a_segunda_persona("") == "" and rag.a_segunda_persona(None) == "" and rag.a_segunda_persona("usuario") != "", "")


# ====================================================================== diálogo de memoria (puntos 2 y 4)
_ESTADO_CEREBRO = ("_reloj_olvido", "_olvido_pendiente", "_olvido_autorizado_ts", "_dialogo_eleccion", "_ultimo_referente",
                   "_turno_usuario_n", "_frase_usuario_actual")


class Dialogo:
    """Reloj simulado y estado de diálogo de cerebro limpio; restaura todo al salir."""
    def __enter__(self):
        self.c = cerebro()
        self.reloj = Reloj()
        self.antes = {k: getattr(self.c, k) for k in _ESTADO_CEREBRO}
        self.c._reloj_olvido, self.c._olvido_pendiente, self.c._olvido_autorizado_ts = self.reloj, None, 0.0
        self.c._dialogo_eleccion, self.c._ultimo_referente, self.c._turno_usuario_n = None, None, 0
        memoria_nueva.memoria_activa.limpiar_buffer()
        # Determinismo: sin consultar las ventanas reales del escritorio (un VS Code con «memoria» en el título cambiaba el resultado).
        self._ventanas_orig = self.c._obtener_resumen_ventanas
        self.c._obtener_resumen_ventanas = lambda: "Ventanas abiertas: Bloc de notas"
        return self

    def __exit__(self, *exc):
        for k, v in self.antes.items():
            setattr(self.c, k, v)
        self.c._obtener_resumen_ventanas = self._ventanas_orig
        memoria_nueva.memoria_activa.limpiar_buffer()

    def decir(self, frase: str) -> None:
        """El usuario dice `frase` (turno nuevo): buffer de RAM, frase real del turno y contador de turnos."""
        memoria_nueva.agregar_turno_usuario(frase)
        self.c._frase_usuario_actual = frase
        self.c._turno_usuario_n += 1


def poblar_gatos(env: Entorno, n_gatos: int = 3) -> list[int]:
    """Memoria con n_gatos hechos de gatos y dos hechos que no tienen nada que ver. Devuelve los ids de los de gatos."""
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    textos = ["Tus gatos se llaman Max y Luna", "A tus gatos les das croquetas por la mañana", "Tus gatos duermen en el sofá",
              "Tus gatos van al veterinario en marzo", "Tus gatos odian el baño", "Tus gatos aman la caja de cartón"][:n_gatos]
    ids = [rag.indexar_hecho(t, "semantica", 4.0 - i * 0.1) for i, t in enumerate(textos)]
    rag.indexar_hecho("Tienes un perro llamado Rocky", "semantica", 3.0)
    rag.indexar_hecho("Tu proyecto se llama Juego de Águila", "semantica", 3.0)
    return ids


def _hechos_vivos() -> list[str]:
    return [h["contenido"] for h in rag.listar_memoria(limite_hechos=50)["hechos"]]


@con_entorno
def pruebas_dialogo_eleccion(env: Entorno):
    ids = poblar_gatos(env)
    with Dialogo() as d:
        c = d.c
        prueba("Q-dlg-01 el enrutador único conserva el nombre histórico _enrutar_olvido_pendiente",
               c._enrutar_olvido_pendiente is c._enrutar_dialogo_memoria, "")
        pregunta = c.olvidar_hecho("lo de mis gatos")
        prueba("Q-dlg-02 «olvida lo de mis gatos» con 3 coincidencias: lista numerada, guarda el estado y NO borra",
               "Número 1" in pregunta and "Número 3" in pregunta and "Max y Luna" in pregunta and c._dialogo_eleccion is not None
               and c._olvido_pendiente is None and len(_hechos_vivos()) == 5, pregunta[:90])
        numeracion = [x[2] for x in c._dialogo_eleccion["candidatos"]]

        casos = [("la primera", 0), ("la segunda", 1), ("el 3", 2), ("el tres", 2), ("la última", 2), ("Chronnos, el dos", 1)]
        bien = []
        for frase, idx in casos:
            c.olvidar_hecho("lo de mis gatos")
            r = c._enrutar_dialogo_memoria(frase)
            bien.append(r is not None and f"olvide esto: {numeracion[idx]}" in r and c._olvido_pendiente is not None
                        and c._olvido_pendiente["texto"] == numeracion[idx])
            c._olvido_pendiente = None
        prueba("Q-dlg-03 «la primera / la segunda / el 3 / el tres / la última / el dos» resuelven el candidato correcto",
               all(bien), f"{sum(bien)}/{len(bien)}")

        c.olvidar_hecho("lo de mis gatos")
        r = c._enrutar_dialogo_memoria("la primera")
        r2 = c._enrutar_dialogo_memoria("sí")
        vivos = _hechos_vivos()
        prueba("Q-dlg-04 elegir y confirmar «sí» borra SOLO ese hecho (los otros gatos siguen)",
               r2 == "Listo, ya lo olvidé." and numeracion[0] not in vivos and numeracion[1] in vivos and numeracion[2] in vivos,
               f"{len(vivos)} vivos")

        # «ese» con varios candidatos no se adivina; «el 7» no borra y vuelve a preguntar.
        c.olvidar_hecho("lo de mis gatos")
        r = c._enrutar_dialogo_memoria("ese")
        prueba("Q-dlg-05 «ese» con varios candidatos: vuelve a preguntar y el diálogo sigue", "Dime el número" in r and c._dialogo_eleccion is not None, r)
        r = c._enrutar_dialogo_memoria("el 7")
        prueba("Q-dlg-06 «el 7» (fuera de rango): vuelve a preguntar, el diálogo sigue y no se borra nada",
               "No tengo el 7" in r and c._dialogo_eleccion is not None and c._olvido_pendiente is None and len(_hechos_vivos()) == 4, r)
        r = c._enrutar_dialogo_memoria("las dos primeras")
        prueba("Q-dlg-07 elegir «las dos primeras»: UNA confirmación que dice 2 cosas; aún no se borra nada",
               "Voy a olvidar 2 cosas" in r and c._dialogo_eleccion is None and len(c._olvido_pendiente["elementos"]) == 2
               and len(_hechos_vivos()) == 4, r[:70])
        c._olvido_pendiente = None
        c.olvidar_hecho("lo de mis gatos")
        r = c._enrutar_dialogo_memoria("pon música de los Beatles en YouTube")
        prueba("Q-dlg-08 una frase que no es una elección cancela el diálogo y sigue su camino normal (None)",
               r is None and c._dialogo_eleccion is None and c._olvido_pendiente is None, str(r))
        c.olvidar_hecho("lo de mis gatos")
        r = c._enrutar_dialogo_memoria("no")
        prueba("Q-dlg-09 «no» cancela la elección", r == "De acuerdo, lo dejo como está." and c._dialogo_eleccion is None, r)
        c.olvidar_hecho("lo de mis gatos")
        d.reloj.avanzar(c.TTL_OLVIDO_S + 1)
        r = c._enrutar_dialogo_memoria("la primera")
        prueba("Q-dlg-10 pasados 60 s sin respuesta la elección caduca: «la primera» tardía no hace nada",
               r is None and c._dialogo_eleccion is None and c._olvido_pendiente is None and len(_hechos_vivos()) == 4, str(r))

        # La numeración dicha en voz alta no cambia aunque la memoria cambie en medio.
        c.olvidar_hecho("lo de mis gatos")
        dichos = [x[2] for x in c._dialogo_eleccion["candidatos"]]
        rag.olvidar_elemento("hecho", c._dialogo_eleccion["candidatos"][0][1])
        r = c._enrutar_dialogo_memoria("el 2")
        prueba("Q-dlg-11 la numeración que el usuario OYÓ no se recalcula: «el 2» sigue siendo el 2 dicho",
               f"olvide esto: {dichos[1]}" in r, r[:80])
        c._olvido_pendiente = None

        # «ese» cuando solo queda un candidato sí se resuelve.
        c._dialogo_eleccion = {"accion": "olvidar", "candidatos": [c._candidatos_memoria(rag.listar_memoria())[-1]],
                               "texto_nuevo": None, "modo": None, "creado": d.reloj()}
        r = c._enrutar_dialogo_memoria("ese")
        prueba("Q-dlg-12 «ese» con un único candidato lo resuelve", r is not None and "olvide esto" in r, r)
        c._olvido_pendiente = None


@con_entorno
def pruebas_dialogo_muchos_candidatos(env: Entorno):
    poblar_gatos(env, n_gatos=6)
    with Dialogo() as d:
        c = d.c
        pregunta = c.olvidar_hecho("lo de mis gatos")
        prueba("Q-dlg-13 con 6 coincidencias se dicen 3 y «Y 3 más»; la lista guardada es la dicha",
               "Número 3" in pregunta and "Número 4" not in pregunta and "Y 3 más" in pregunta
               and len(c._dialogo_eleccion["candidatos"]) == 3, pregunta[-90:])
        prueba("Q-dlg-14 la lista numerada dicha tiene como máximo 4 elementos",
               len(c._dialogo_eleccion["candidatos"]) <= c.MAX_CANDIDATOS_DICHOS, "")
        prueba("Q-dlg-15 un candidato claro (supera al segundo por >= 0,25) NO pregunta: confirma directo",
               "olvide esto: Tienes un perro llamado Rocky" in c.olvidar_hecho("lo de mi perro Rocky")
               and c._dialogo_eleccion is None, "")


@con_entorno
def pruebas_referente(env: Entorno):
    poblar_gatos(env)
    with Dialogo() as d:
        c = d.c
        r = c.olvidar_hecho("eso")
        prueba("Q-ref-01 «olvida eso» sin referente: pregunta y no toca nada",
               r.startswith("¿A cuál te refieres?") and c._olvido_pendiente is None and len(_hechos_vivos()) == 5, r)
        c._frase_usuario_actual = "recuerda que mi color favorito es el verde esmeralda"
        c.recordar_dato_usuario("dato", "mi color favorito es el verde esmeralda")
        r = c.olvidar_hecho("eso")
        prueba("Q-ref-02 tras guardar UN dato, «olvida eso» lo resuelve (el código decide el referente)",
               "olvide esto: mi color favorito es el verde esmeralda" in r and c._olvido_pendiente is not None, r)
        c._olvido_pendiente = None
        c.listar_memoria()
        r = c.olvidar_hecho("ese")
        prueba("Q-ref-03 tras listar_memoria (varios elementos) «olvida ese» pregunta cuál",
               r.startswith("¿A cuál te refieres?") and c._olvido_pendiente is None, r)
        c._frase_usuario_actual = "recuerda que me gusta el helado de pistacho"
        c.recordar_dato_usuario("dato", "me gusta el helado de pistacho")
        d.reloj.avanzar(c.TTL_REFERENTE_S + 1)
        r = c.olvidar_hecho("eso")
        prueba("Q-ref-04 referente caducado por tiempo (>120 s): pregunta", r.startswith("¿A cuál te refieres?"), r)
        c.recordar_dato_usuario("dato", "me gusta el helado de pistacho")
        c._turno_usuario_n += c.MAX_TURNOS_REFERENTE + 1
        r = c.olvidar_hecho("eso")
        prueba("Q-ref-05 referente caducado por turnos (> 2 turnos del usuario): pregunta", r.startswith("¿A cuál te refieres?"), r)
        c.recordar_dato_usuario("dato", "me gusta el helado de pistacho")
        llamadas = []
        orig = c.generar_con_respaldo
        c.generar_con_respaldo = lambda cont, conf: (llamadas.append(1), c.RespuestaFalsa("Son las tres."))[1]
        try:
            resp = c.RespuestaFalsa("")
            resp.function_calls = [c.LectorFunctionCall("obtener_fecha_y_hora_actual", {})]
            c._ejecutar_react("qué hora es", resp, None)
        finally:
            c.generar_con_respaldo = orig
        r = c.olvidar_hecho("eso")
        prueba("Q-ref-06 tras una acción que no es de memoria «eso» ya no es de la memoria: pregunta",
               r.startswith("¿A cuál te refieres?") and c._olvido_pendiente is None, r)
        c._frase_usuario_actual = "olvida"
        r = c.olvidar_hecho("")
        prueba("Q-ref-07 «olvida» sin objeto ni referente no adivina: pregunta qué olvidar", r.startswith("¿Qué quieres que olvide?"), r)


# ====================================================================== olvidar varios (punto 3)
def _contar_aplicar_olvidos(env):
    llamadas = []
    original = rag.aplicar_olvidos
    env._poner(rag, "aplicar_olvidos", lambda: (llamadas.append(1), original())[1])
    return llamadas


@con_entorno
def pruebas_olvidar_varios(env: Entorno):
    poblar_gatos(env, n_gatos=2)
    rag.recordar_dato("regla", "siempre saluda a mis gatos por su nombre")
    rag.recordar_dato("preferencia", "me gusta que hables de mis gatos con cariño")
    rag.indexar_hecho("El gatillo de la pistola de agua está roto", "semantica", 2.0)   # «gatillo» NO es «gato»
    llamadas = _contar_aplicar_olvidos(env)
    with Dialogo() as d:
        c = d.c
        pregunta = c.olvidar_hecho("todo lo de mis gatos")
        pend = c._olvido_pendiente or {}
        tipos = {t for t, _, _ in pend.get("elementos", [])}
        prueba("Q-var-01 «olvida todo lo de mis gatos»: UNA pregunta que dice «4 cosas», de 3 tipos, sin borrar",
               "4 cosas" in pregunta and pregunta.count("Di sí o no") == 1 and tipos == {"regla", "preferencia", "hecho"}
               and len(pend["elementos"]) == 4 and len(_hechos_vivos()) == 5, pregunta[:90])
        prueba("Q-var-02 «gatillo» no entra (coincidencia por raíz, no por subcadena)",
               not any("gatillo" in x for _, _, x in pend["elementos"]), "")
        r = c._enrutar_dialogo_memoria("sí")
        vivos = _hechos_vivos()
        perfil = rag.cargar_perfil()
        prueba("Q-var-03 «sí» borra las 4 con UNA sola llamada a aplicar_olvidos",
               r == "Listo, olvidé las 4 cosas." and len(llamadas) == 1 and not perfil["reglas_permanentes"]
               and not perfil["preferencias"]["personales"] and not any("gatos" in v for v in vivos), f"{r} / {len(llamadas)} llamada(s)")
        prueba("Q-var-04 lo que no era de gatos sigue (perro, proyecto, gatillo)",
               len(vivos) == 3 and any("gatillo" in v for v in vivos) and any("Rocky" in v for v in vivos), str(vivos)[:80])

    # no / caducidad / intento sin confirmación
    rag.recordar_dato("regla", "avísame cuando mis gatos tengan hambre")
    rag.recordar_dato("preferencia", "me gusta ver fotos de mis gatos")
    with Dialogo() as d:
        c = d.c
        c.olvidar_hecho("todo lo de mis gatos")
        r = c._enrutar_dialogo_memoria("no")
        prueba("Q-var-05 «no» no borra ninguna", r == "De acuerdo, no los olvido." and rag.cargar_perfil()["reglas_permanentes"]
               and rag.cargar_perfil()["preferencias"]["personales"], r)
        c.olvidar_hecho("todo lo de mis gatos")
        d.reloj.avanzar(c.TTL_OLVIDO_S + 1)
        r = c._enrutar_dialogo_memoria("sí")
        prueba("Q-var-06 «sí» después de 60 s no borra nada", r is None and rag.cargar_perfil()["reglas_permanentes"], str(r))
        c.olvidar_hecho("todo lo de mis gatos")
        r = c._ejecutar_olvido_autorizado()   # lo que haría un modelo que intentara confirmar por su cuenta
        prueba("Q-var-07 el modelo no puede confirmar: sin la frase del usuario no se borra nada",
               r.startswith("No borré nada") and rag.cargar_perfil()["reglas_permanentes"], r)
        r = c.olvidar_hecho("todo")
        prueba("Q-var-08 «olvida todo» sin tema NO borra «todo»: pide el tema", r == "¿Sobre qué tema quieres que olvide?" and c._olvido_pendiente is None, r)
        # Frases cortadas por el micrófono: solo relleno -> pregunta el tema, no busca ni deja nada pendiente
        for frase in ("elimina toda la información que tiene sobre", "olvida todo lo que sabes de", "borra la información"):
            r = c.olvidar_hecho(frase)
            prueba(f"Q-var-10 «{frase}» sin tema: pregunta el tema y no busca",
                   r == "¿Sobre qué tema quieres que olvide?" and c._olvido_pendiente is None and c._dialogo_eleccion is None, r)
        r = c.olvidar_hecho("toda la información que tienes sobre mis tortugas")
        prueba("Q-var-11 con tema real tras quitar relleno sí busca (y no lo encuentra)", r.startswith("No encontré"), r)
        r = c.olvidar_hecho("todo lo de mis tortugas")
        prueba("Q-var-09 un tema que no está en la memoria: lo dice y no deja nada pendiente",
               r.startswith("No encontré nada") and c._olvido_pendiente is None, r)
        c._olvido_pendiente = None


@con_entorno
def pruebas_olvidar_categoria(env: Entorno):
    poblar_gatos(env, n_gatos=2)
    for nombre in ("alfa", "beta", "gamma", "delta", "epsilon"):
        rag.recordar_dato("regla", f"regla de prueba {nombre} sobre cafe")
    rag.recordar_dato("preferencia", "me gusta el te verde")
    for i, t in enumerate(("Vives en Valparaiso", "Trabajas de noche", "Estudias ingenieria", "Corres los domingos",
                           "Cocinas pasta con frecuencia", "Tocas la guitarra", "Odias el invierno", "Naciste en marzo",
                           "Manejas una bicicleta azul", "Lees novelas historicas")):
        rag.indexar_hecho(t, "semantica", 1.0 + i * 0.01)
    llamadas = _contar_aplicar_olvidos(env)
    with Dialogo() as d:
        c = d.c
        r = c.olvidar_hecho("todas las reglas")
        pend = c._olvido_pendiente or {}
        n_reglas = len([x for x in pend.get("elementos", []) if x[0] == "regla"])
        prueba("Q-cat-01 «todas las reglas»: UNA confirmación que dice 5 y lee solo 3; nada se borra aún",
               "5 cosas" in r and r.count("Di sí o no") == 1 and r.count(";") == 2 and n_reglas == 5
               and len(pend["elementos"]) == 5 and len(rag.cargar_perfil()["reglas_permanentes"]) == 5, r[:110])
        r = c._enrutar_dialogo_memoria("sí")
        perfil = rag.cargar_perfil()
        prueba("Q-cat-02 «sí» borra las 5 reglas con UNA pasada y deja la preferencia",
               "5 cosas" in r and len(llamadas) == 1 and not perfil["reglas_permanentes"] and perfil["preferencias"]["personales"], r)
        r = c.olvidar_hecho("todas las reglas")
        prueba("Q-cat-03 sin reglas: lo dice y no deja nada pendiente", r.startswith("No tengo ninguna regla") and c._olvido_pendiente is None, r)
        r = c.olvidar_hecho("elimina todos los datos")
        pend = c._olvido_pendiente or {}
        prueba("Q-cat-04 «todos los datos» incluye TODOS los hechos (más de los 8 que se dicen al listar): los cuenta",
               len(pend.get("elementos", [])) >= 12 and all(x[0] == "hecho" for x in pend["elementos"])
               and f"{len(pend['elementos'])} cosas" in r, r[:80])
        c._olvido_pendiente = None
        r = c.olvidar_hecho("todas mis preferencias")
        prueba("Q-cat-05 una sola preferencia: confirmación simple (no dice «cosas»)",
               "olvide esto" in r and c._olvido_pendiente["tipo"] == "preferencia", r)
        c._olvido_pendiente = None
        rag.recordar_dato("regla", "avisame cuando mis gatos tengan hambre")
        rag.recordar_dato("regla", "habla de cafe con entusiasmo")
        r = c.olvidar_hecho("todas las reglas de mis gatos")
        prueba("Q-cat-06 «todas las reglas de mis gatos» lleva tema: NO es la categoría completa",
               "gatos" in r.lower() and "cafe" not in r.lower(), r[:100])
        c._olvido_pendiente = None
        c.olvidar_hecho("todas las reglas")
        r = c._enrutar_dialogo_memoria("no")
        prueba("Q-cat-07 «no» no borra ninguna regla", r == "De acuerdo, no los olvido." and len(rag.cargar_perfil()["reglas_permanentes"]) == 2, r)

        # Q-cat-08..: reconocimiento de categorías (singular/plural, con y sin «todas», con artículo), con una frase real de usuario
        rag.recordar_dato("preferencia", "me gusta el te verde")   # (la prueba 05 la pudo dejar en pendiente; se repone si hace falta)
        frases = ["Borra todas las preferencias", "Ya borra todas las preferencia", "borra las preferencias", "olvida la preferencia",
                  "borra los datos", "elimina todo el dato", "borra todas las reglas", "borra la regla", "olvida el hecho"]
        fallos = []
        for f in frases:
            c._olvido_pendiente = None
            c._frase_usuario_actual = f
            r = c.olvidar_hecho(f)
            if MSG_TEMA in r:
                fallos.append(f)
        prueba("Q-cat-08 ninguna forma de nombrar una categoría pregunta «¿Sobre qué tema…?»", not fallos, str(fallos))
        c._olvido_pendiente = None
        c._frase_usuario_actual = "Ya borra todas las preferencia"
        r = c.olvidar_hecho("preferencias")   # el modelo pasó solo la palabra suelta
        prueba("Q-cat-09 referencia suelta «preferencias»: es la categoría y pide confirmación",
               "olvide" in r.lower() and (c._olvido_pendiente or {}).get("tipo") in ("preferencia", "multiple"), r[:80])
        c._olvido_pendiente = None
        c._frase_usuario_actual = "borra las preferencias de mis gatos"
        r = c.olvidar_hecho("las preferencias de mis gatos")
        prueba("Q-cat-10 con un tema («de mis gatos») NO es la categoría completa", (c._olvido_pendiente or {}).get("tipo") != "multiple"
               or all("gatos" in x[2].lower() for x in c._olvido_pendiente["elementos"]), r[:80])


        # Q-conf-*: confirmación de lista cerrada
        def _pend():
            c._olvido_pendiente = None
            rag.recordar_dato("regla", "regla temporal para confirmar")
            c.olvidar_hecho("la regla temporal para confirmar")
            return c._olvido_pendiente is not None
        malos = []
        for f in ("Sí guárdalos", "sí guárdalo", "sí conserva eso", "sí mantenlo", "guárdalos"):
            if not _pend():
                malos.append("sin pendiente"); break
            r = c._enrutar_dialogo_memoria(f)
            if r != "¿Seguro que quieres borrarlo? Di sí o no." or c._olvido_pendiente is None:
                malos.append(f)
        prueba("Q-conf-01 un verbo contrario (guarda, conserva, mantén) no confirma: repregunta y el pendiente sigue", not malos, str(malos))
        r = c._enrutar_dialogo_memoria("sí")
        prueba("Q-conf-02 tras la repregunta, «sí» sí borra", r.startswith("Listo"), r)
        malos = []
        for f in ("sí", "si", "ok", "dale", "claro", "confirmo", "adelante", "hazlo", "elimínalo", "elimínalos", "olvídalo", "olvídalos",
                  "bórralo", "bórralos", "Sí sí bórralos", "sí sí", "ok ok dale", "Chronnos, sí, por favor"):
            if not _pend():
                malos.append("sin pendiente"); break
            r = c._enrutar_dialogo_memoria(f)
            if not r.startswith("Listo"):
                malos.append(f)
        prueba("Q-conf-03 toda la lista cerrada y sus repeticiones confirman", not malos, str(malos))
        _pend()
        r = c._enrutar_dialogo_memoria("sí no")
        prueba("Q-conf-04 «sí no» cancela", r.startswith("De acuerdo") and c._olvido_pendiente is None, r)
        _pend()
        r = c._enrutar_dialogo_memoria("sí bueno quizá")
        prueba("Q-conf-05 palabra fuera de la lista («sí bueno quizá») no confirma", not r or not r.startswith("Listo"), str(r))
        _pend()
        r1 = c._enrutar_dialogo_memoria("mmm")
        r2 = c._enrutar_dialogo_memoria("eh")
        prueba("Q-conf-06 frase corta ininteligible: «No te escuché. ¿Sí o no?» una sola vez; la segunda cancela",
               r1 == "No te escuché. ¿Sí o no?" and r2 is None and c._olvido_pendiente is None, f"{r1} / {r2}")
        c._olvido_pendiente = None

MSG_TEMA = "¿Sobre qué tema quieres que olvide?"
REGLAS_DISTINTAS = ("saluda siempre con entusiasmo", "responde las cuentas en euros", "evita mencionar la politica",
                    "resume los correos largos", "habla despacio por las noches")


def _poblar_reglas(n: int = 5) -> list[str]:
    for t in REGLAS_DISTINTAS[:n]:
        rag.recordar_dato("regla", t)
    return [r["texto"] for r in rag.cargar_perfil()["reglas_permanentes"]]


@con_entorno
def pruebas_olvidar_lista_numeros(env: Entorno):
    poblar_gatos(env, n_gatos=2)
    textos = _poblar_reglas(5)
    llamadas = _contar_aplicar_olvidos(env)
    with Dialogo() as d:
        c = d.c
        for frase in ("la regla uno, dos y tres", "reglas 1, 2, 3", "regla 1 2 3", "elimina las reglas uno, dos y tres"):
            r = c.olvidar_hecho(frase)
            pend = c._olvido_pendiente or {}
            ok = [x[2] for x in pend.get("elementos", [])] == textos[:3] and "3 cosas" in r and r.count("Di sí o no") == 1
            prueba(f"Q-lis-01 «{frase}»: UNA confirmación con las 3 reglas, sin borrar", ok and len(rag.cargar_perfil()["reglas_permanentes"]) == 5, r[:70])
        r = c.olvidar_hecho("las reglas 1 y 3")
        prueba("Q-lis-02 «las reglas 1 y 3»: 2 cosas", "2 cosas" in r and [x[2] for x in c._olvido_pendiente["elementos"]] == [textos[0], textos[2]], r[:70])
        r = c.olvidar_hecho("regla 2, 2 y 3")
        prueba("Q-lis-03 un número repetido cuenta una vez", len(c._olvido_pendiente["elementos"]) == 2, r[:70])
        r = c.olvidar_hecho("regla 1, 2 y 9")
        prueba("Q-lis-04 un número que no existe: no resuelve ninguno, no deja nada pendiente y lo dice",
               "No tengo regla número 9" in r and "No borro nada" in r and c._olvido_pendiente is None and c._dialogo_eleccion is None, r)
        r = c.olvidar_hecho("regla 2")
        prueba("Q-lis-05 un solo número sigue como antes (confirmación simple)", "olvide esto" in r and c._olvido_pendiente["texto"] == textos[1], r)
        d.decir("elimina la regla uno, dos y tres")
        r = c.olvidar_hecho("regla 1")   # el modelo solo pasó el primero
        prueba("Q-lis-06 si el modelo pasa solo «regla 1», la frase real del usuario aporta la lista completa",
               "3 cosas" in r and len(c._olvido_pendiente["elementos"]) == 3, r[:70])
        r = c._enrutar_dialogo_memoria("sí")
        resto = [x["texto"] for x in rag.cargar_perfil()["reglas_permanentes"]]
        prueba("Q-lis-07 «sí» borra las 3 con UNA pasada; las reglas 4 y 5 siguen",
               "3 cosas" in r and len(llamadas) == 1 and resto == textos[3:], f"{r} / {len(llamadas)} / {resto}")
        c._frase_usuario_actual = ""
        d.decir("hola")
        r = c.olvidar_hecho("preferencia 1, 2")
        prueba("Q-lis-08 sin preferencias guardadas: no inventa nada", "No tengo preferencia número 1" in r and c._olvido_pendiente is None, r)


@con_entorno
def pruebas_numeracion_estable(env: Entorno):
    poblar_gatos(env, n_gatos=2)
    textos = _poblar_reglas(5)
    llamadas = _contar_aplicar_olvidos(env)
    with Dialogo() as d:
        c = d.c
        r = c.olvidar_hecho("regla 1, 3 y 5")
        elegidos = [x[2] for x in c._olvido_pendiente["elementos"]]
        prueba("Q-est-01 «regla 1, 3 y 5» resuelve contra la MISMA lista: son las reglas 1, 3 y 5 originales (no renumeradas)",
               elegidos == [textos[0], textos[2], textos[4]], str(elegidos)[:90])
        c._enrutar_dialogo_memoria("sí")
        resto = [x["texto"] for x in rag.cargar_perfil()["reglas_permanentes"]]
        prueba("Q-est-02 tras borrar quedan exactamente la 2 y la 4 y fue una sola pasada", resto == [textos[1], textos[3]] and len(llamadas) == 1, str(resto)[:80])

    textos = _poblar_reglas(5)
    textos = [r["texto"] for r in rag.cargar_perfil()["reglas_permanentes"]]
    with Dialogo() as d:
        c = d.c
        c.olvidar_hecho("lo de la politica y los correos")   # varios candidatos -> pregunta cuál (lista dicha, fija)
        dichos = [x[2] for x in (c._dialogo_eleccion or {"candidatos": []})["candidatos"]]
        if len(dichos) >= 2:
            rag.olvidar_elemento(*c._dialogo_eleccion["candidatos"][0][:2])   # la memoria cambia mientras el usuario piensa
            r = c._enrutar_dialogo_memoria("uno, dos")
            prueba("Q-est-03 en una elección «uno, dos» se resuelve contra la lista que el usuario OYÓ, aunque la memoria cambie",
                   [x[2] for x in c._olvido_pendiente["elementos"]] == dichos[:2], r[:80])
        else:
            prueba("Q-est-03 (preparación) la frase produjo varios candidatos", False, str(dichos))
    with Dialogo() as d:
        c = d.c
        c.olvidar_hecho("lo de mis gatos")
        n = len(c._dialogo_eleccion["candidatos"])
        for frase in ("1, 2", "uno, dos", "el uno y el dos", "1 y 2"):
            c._dialogo_eleccion = {"accion": "olvidar", "candidatos": c._candidatos_memoria(rag.listar_memoria())[:3], "texto_nuevo": None,
                                   "modo": None, "creado": d.reloj()}
            r = c._enrutar_dialogo_memoria(frase)
            prueba(f"Q-est-04 elección «{frase}»: una confirmación con 2 elementos", r is not None and "2 cosas" in r, str(r)[:60])
        c._olvido_pendiente = None


@con_entorno
def pruebas_captura_vacia_con_pendiente(env: Entorno):
    poblar_gatos(env, n_gatos=3)
    with Dialogo() as d:
        c = d.c
        env._poner(c, "estado_guardado_pendiente", lambda: None)
        prueba("Q-vac-01 sin nada pendiente, una captura vacía (None, «» o «  ») entra en reposo",
               all(c.decidir_captura_vacia(t, False) == "reposo" for t in (None, "", "  ")), "")
        prueba("Q-vac-02 con texto, sigue", c.decidir_captura_vacia("sí", False) == "seguir", "")
        c.olvidar_hecho("lo de mi perro Rocky")
        creado = c._olvido_pendiente["creado"]
        prueba("Q-vac-03 olvido pendiente + captura vacía: la 1.ª vez vuelve a escuchar (None y «»)",
               c.decidir_captura_vacia(None, False) == "reintentar" and c.decidir_captura_vacia("", False) == "reintentar", "")
        prueba("Q-vac-04 la 2.ª captura vacía seguida sí entra en reposo (solo se reintenta una vez)",
               c.decidir_captura_vacia(None, True) == "reposo", "")
        d.reloj.avanzar(30)
        conservo_hora = c._olvido_pendiente["creado"] == creado
        r = c._enrutar_dialogo_memoria("sí")
        prueba("Q-vac-05 tras reintentar, el «sí» a los 30 s sigue confirmando (el TTL no se renovó: misma hora de creación)",
               r == "Listo, ya lo olvidé." and conservo_hora, r)
        c.olvidar_hecho("lo de mi perro Rocky")
        d.reloj.avanzar(c.TTL_OLVIDO_S + 1)
        prueba("Q-vac-06 pasados 60 s el reintento NO se concede (el TTL no se renueva): reposo",
               c.decidir_captura_vacia(None, False) == "reposo", "")
        c._olvido_pendiente = None
        c.olvidar_hecho("lo de mis gatos")
        prueba("Q-vac-07 elección pendiente: reintenta", c._dialogo_eleccion is not None and c.decidir_captura_vacia(None, False) == "reintentar", "")
        c._dialogo_eleccion = None
        c._accion_bloqueada = {"nombre": "abrir_aplicacion", "args": {}, "creado": d.reloj()}
        try:
            prueba("Q-vac-08 acción bloqueada pendiente: reintenta", c.decidir_captura_vacia("", False) == "reintentar", "")
        finally:
            c._accion_bloqueada = None
        env._poner(c, "estado_guardado_pendiente", lambda: "guardar")
        prueba("Q-vac-09 guardado de ventana pendiente: reintenta", c.decidir_captura_vacia(None, False) == "reintentar", "")
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "main.py"), encoding="utf-8").read()
    prueba("Q-vac-10 main.py usa decidir_captura_vacia en el bucle de escucha", "decidir_captura_vacia(comando, reintento_vacio)" in src, "")


@con_entorno
def pruebas_olvidar_tope_y_evidencia(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    temas = ["comen croquetas", "duermen en el sofá", "van al veterinario", "odian el baño", "aman las cajas", "juegan con lana",
             "rasguñan el sillón", "persiguen moscas", "miran por la ventana", "cazan ratones", "suben al armario", "maúllan de madrugada"]
    for t in temas:
        rag.indexar_hecho(f"Tus gatos {t}", "semantica", 3.0)
    llamadas = _contar_aplicar_olvidos(env)
    with Dialogo() as d:
        c = d.c
        r = c.olvidar_hecho("todo lo de mis gatos")
        prueba("Q-var-10 con 12 coincidencias pide afinar y no borra ni deja nada pendiente",
               "12 cosas" in r and "demasiadas" in r and c._olvido_pendiente is None and len(_hechos_vivos()) == 12 and not llamadas, r[:80])

    # Evidencia: borrar un hecho oculta del historial el turno literal en que el usuario lo dijo.
    rag.sincronizar_turnos_fts([{"id_turno": 701, "rol": "user", "texto": "mis gatos se llaman Moka y Cokoa, recuérdalo"},
                                {"id_turno": 702, "rol": "user", "texto": "abre la calculadora por favor"}])
    id_h, _ = rag.indexar_hecho_detallado("Tus gatos se llaman Moka y Cokoa", "semantica", 4.0, "alta",
                                          evidencia="mis gatos se llaman Moka y Cokoa, recuérdalo")
    for t in temas:   # dejar solo 2 coincidencias para que el olvido múltiple sea posible
        for h in rag.listar_memoria(limite_hechos=50)["hechos"]:
            if h["contenido"] == f"Tus gatos {t}":
                rag.olvidar_elemento("hecho", h["id"])
    rag.indexar_hecho("Tus gatos duermen en el sofá", "semantica", 3.0)
    with Dialogo() as d:
        c = d.c
        c.olvidar_hecho("todo lo de mis gatos")
        c._enrutar_dialogo_memoria("sí")
        visibles = {r["contenido"] for r in rag.buscar_fts("gatos Moka Cokoa calculadora", limite=20)}
        prueba("Q-var-11 tras un olvido múltiple el turno que contenía el dato (evidencia) ya no aparece en el historial",
               not any("Moka" in t for t in visibles) and any("calculadora" in t for t in visibles), str(sorted(visibles))[:80])
        c.olvidar_hecho("lo de mis gatos")
        prueba("Q-var-12 con la memoria ya vacía de gatos no hay nada que olvidar", c._olvido_pendiente is None, "")


@con_entorno
def pruebas_olvidar_desde_eleccion(env: Entorno):
    poblar_gatos(env)
    llamadas = _contar_aplicar_olvidos(env)
    with Dialogo() as d:
        c = d.c
        c.olvidar_hecho("lo de mis gatos")
        r = c._enrutar_dialogo_memoria("todos")
        prueba("Q-var-13 «todos» en la elección: UNA confirmación que dice 3 cosas", "Voy a olvidar 3 cosas" in r, r[:60])
        c._enrutar_dialogo_memoria("sí")
        prueba("Q-var-14 «sí» borra los 3 con una sola pasada (aplicar_olvidos 1 vez)",
               len(llamadas) == 1 and not any("gatos" in v for v in _hechos_vivos()) and len(_hechos_vivos()) == 2, f"{len(llamadas)} llamada(s)")
        r = c.olvidar_hecho("todo lo de mi perro Rocky")
        prueba("Q-var-15 una sola coincidencia en «todo lo de X»: confirmación normal de un elemento",
               "olvide esto: Tienes un perro llamado Rocky" in r, r)
        c._olvido_pendiente = None


# ====================================================================== corregir_dato (punto 1)
def _hecho_gatos(env: Entorno, texto="Tienes dos gatos: Max y Luna", evidencia="tengo dos gatos, Max y Luna") -> int:
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    return rag.indexar_hecho_detallado(texto, "semantica", 4.0, "alta", evidencia=evidencia)[0]


@con_entorno
def pruebas_corregir_dato(env: Entorno):
    id_h = _hecho_gatos(env)
    rag.sincronizar_turnos_fts([{"id_turno": 801, "rol": "user", "texto": "tengo dos gatos, Max y Luna"},
                                {"id_turno": 802, "rol": "user", "texto": "no, uno se llama Moka y la otra Cokoa"}])
    with Dialogo() as d:
        c = d.c
        d.decir("tengo dos gatos")
        d.decir("no, son Moka y Cokoa")   # corrección elíptica: la regla vieja (60 % de la frase sola) la rechazaría
        r = c.corregir_dato("mis gatos", "Tienes dos gatos llamados Moka y Cokoa")
        hechos = rag.listar_memoria(limite_hechos=50)["hechos"]
        prueba("Q-cor-01 corrección elíptica con contexto previo: se reemplaza EN EL SITIO y dice «Cambié X por Y»",
               r == "Cambié Tienes dos gatos: Max y Luna por Tienes dos gatos llamados Moka y Cokoa."
               and [h["id"] for h in hechos] == [id_h] and hechos[0]["contenido"] == "Tienes dos gatos llamados Moka y Cokoa", r)
        prueba("Q-cor-02 el FTS devuelve el texto nuevo y ya no el viejo",
               rag.buscar_hechos_por_texto("Moka Cokoa") and not rag.buscar_hechos_por_texto("Max Luna"), "")
        visibles = {x["contenido"] for x in rag.buscar_fts("gatos Moka Cokoa Max Luna", limite=20)}
        prueba("Q-cor-03 el turno viejo (con el dato equivocado) queda oculto en el historial y el de la corrección NO",
               not any("Max y Luna" in t for t in visibles) and any("Moka y la otra Cokoa" in t for t in visibles), str(sorted(visibles))[:90])
        prueba("Q-cor-04 el texto viejo quedó en la lista de olvidos (completo)",
               any("Max y Luna" in o["texto"] for o in rag.cargar_perfil()["olvidos"]), "")
        prueba("Q-cor-05 la corrección fija el referente y guarda la acción para deshacer",
               len(c._referente_vigente()) == 1 and memoria_nueva.memoria_activa.hay_accion_deshacer(), "")

    # Rechazos: el dato no cambia.
    with Dialogo() as d:
        c = d.c
        d.decir("tengo dos gatos")
        d.decir("no, uno se llama Moka y la otra Cokoa")
        antes = rag.listar_memoria()["hechos"][0]["contenido"]
        r1 = c.corregir_dato("mis gatos", "Tienes dos gatos llamados Moka y Cokoa de raza siamesa")
        r2 = c.corregir_dato("mis gatos", "Tienes dos gatos llamados Moka y Pelusa")
        r3 = c.corregir_dato("mis gatos", "Tienes tres gatos llamados Moka y Cokoa")
        prueba("Q-cor-06 el modelo añade «de raza siamesa», inventa «Pelusa» o cambia a «tres»: se rechaza y el hecho no cambia",
               all(x.startswith("No logré entender") for x in (r1, r2, r3)) and rag.listar_memoria()["hechos"][0]["contenido"] == antes,
               f"{r1[:30]}|{r2[:30]}|{r3[:30]}")
        prueba("Q-cor-07 un rechazo no deja acción de deshacer", not memoria_nueva.memoria_activa.hay_accion_deshacer(), "")


@con_entorno
def pruebas_corregir_tipos(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    rag.recordar_dato("nombre", "Benjamin")
    rag.recordar_dato("trato", "jefe")
    rag.recordar_dato("regla", "cuando te diga buenos días dime el clima")
    rag.recordar_dato("preferencia", "me gusta el café con leche")
    with Dialogo() as d:
        c = d.c
        d.decir("no, me llamo Mateo")
        r = c.corregir_dato("mi nombre", "Mateo")
        prueba("Q-cor-08 corregir el nombre", rag.cargar_perfil()["identidad"]["nombre"] == "Mateo" and r.startswith("Cambié Benjamin por Mateo"), r)
        d.decir("mejor llámame capitán")
        r = c.corregir_dato("mi trato", "capitán")
        prueba("Q-cor-09 corregir el trato", rag.cargar_perfil()["identidad"]["trato"] == "capitán", r)
        d.decir("cambia la regla 1: cuando te diga buenos días dime la hora")
        r = c.corregir_dato("regla 1", "cuando te diga buenos días dime la hora")
        reglas = rag.cargar_perfil()["reglas_permanentes"]
        prueba("Q-cor-10 corregir una regla por número (mismo id, una sola regla)",
               len(reglas) == 1 and reglas[0]["texto"] == "cuando te diga buenos días dime la hora", r)
        d.decir("no, me gusta el café con crema")
        r = c.corregir_dato("preferencia 1", "me gusta el café con crema")
        prueba("Q-cor-11 corregir una preferencia", rag.cargar_perfil()["preferencias"]["personales"][0]["texto"] == "me gusta el café con crema", r)
        r = c.corregir_dato("regla 1", "cuando te diga buenos días dime el clima de Marte")
        prueba("Q-cor-12 una corrección de regla con palabras que el usuario no dijo se rechaza",
               r.startswith("No logré entender") and rag.cargar_perfil()["reglas_permanentes"][0]["texto"].endswith("la hora"), r)
        r = c.corregir_dato("regla 9", "cuando te diga buenos días dime la hora")
        prueba("Q-cor-13 un número que no existe no corrige nada", r.startswith("No tengo regla número 9"), r)


@con_entorno
def pruebas_corregir_desambiguar(env: Entorno):
    ids = poblar_gatos(env)
    with Dialogo() as d:
        c = d.c
        d.decir("no, mis gatos duermen en la cama grande")
        pregunta = c.corregir_dato("mis gatos", "Tus gatos duermen en la cama grande")
        prueba("Q-cor-14 con varios candidatos PREGUNTA (no corrige) y dice qué se corregiría",
               "Número 1" in pregunta and "¿Cuál quieres corregir?" in pregunta and c._dialogo_eleccion["accion"] == "corregir"
               and len(_hechos_vivos()) == 5, pregunta[:80])
        r = c._enrutar_dialogo_memoria("la tercera")
        vivos = _hechos_vivos()
        prueba("Q-cor-15 «la tercera» aplica la corrección SOLO al tercero y la dice en voz alta",
               r.startswith("Cambié") and "Tus gatos duermen en la cama grande" in vivos and len(vivos) == 5
               and sum("gatos" in v for v in vivos) == 3, r[:80])
        c.corregir_dato("mis gatos", "Tus gatos duermen en la cama grande")
        r = c._enrutar_dialogo_memoria("todos")
        prueba("Q-cor-16 corregir exige UN elemento: «todos» no corrige nada y vuelve a preguntar",
               "un solo número" in r and c._dialogo_eleccion is not None, r)
        c._dialogo_eleccion = None

        # Parecido débil (un único candidato con cobertura 0,5): confirma antes de tocar nada.
        d.decir("no, a mis gatos les das croquetas negras por la mañana")
        r = c.corregir_dato("croquetas negras", "A tus gatos les das croquetas negras por la mañana")
        prueba("Q-cor-17 parecido débil (un candidato con cobertura 0,5): pregunta «¿Te refieres a esto?» y no cambia nada todavía",
               r.startswith("¿Te refieres a esto") and c._dialogo_eleccion.get("confirmar") and len(_hechos_vivos()) == 5
               and "A tus gatos les das croquetas por la mañana" in _hechos_vivos(), r[:80])
        r_no = c._enrutar_dialogo_memoria("no")
        prueba("Q-cor-18 «no» a «¿te refieres a esto?» lo deja como está", r_no == "De acuerdo, lo dejo como está." and c._dialogo_eleccion is None
               and "A tus gatos les das croquetas por la mañana" in _hechos_vivos(), r_no)
        c.corregir_dato("croquetas negras", "A tus gatos les das croquetas negras por la mañana")
        r_si = c._enrutar_dialogo_memoria("sí")
        prueba("Q-cor-18b «sí» a «¿te refieres a esto?» corrige y lo dice en voz alta",
               r_si.startswith("Cambié") and "A tus gatos les das croquetas negras por la mañana" in _hechos_vivos(), r_si[:80])


@con_entorno
def pruebas_corregir_referente_y_registro(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    with Dialogo() as d:
        c = d.c
        r = c.corregir_dato("eso", "mi color favorito es el rojo")
        prueba("Q-cor-19 «corrige eso» sin referente: pregunta a cuál", r.startswith("¿A cuál te refieres?"), r)
        d.decir("recuerda que mi color favorito es el verde esmeralda")
        c.recordar_dato_usuario("dato", "mi color favorito es el verde esmeralda")
        d.decir("no, mi color favorito es el azul marino")
        r = c.corregir_dato("eso", "mi color favorito es el azul marino")
        prueba("Q-cor-20 «corrige eso» tras guardar un dato lo corrige (el referente lo decide el código)",
               r.startswith("Cambié mi color favorito es el verde esmeralda por mi color favorito es el azul marino"), r)
    nombres = {h["function"]["name"]: h["function"] for h in c._convertir_herramientas_a_json()}
    src = (RAIZ / "cerebro.py").read_text(encoding="utf-8")
    esquema = nombres.get("corregir_dato", {}).get("parameters", {})
    prueba("Q-cor-21 corregir_dato registrada en los 4 puntos (esquema OpenAI, lista de Gemini, despacho y conjuntos de memoria)",
           "corregir_dato" in nombres and set(esquema.get("required", [])) == {"referencia", "contenido_nuevo"}
           and "olvidar_hecho, corregir_dato\n" in src.replace("\r\n", "\n") and 'elif fn == "corregir_dato"' in src
           and "corregir_dato" in c.HERRAMIENTAS_MEMORIA and "corregir_dato" in c.HERRAMIENTAS_CON_EFECTO, "")
    prueba("Q-cor-22 los esquemas existentes no cambiaron (recordar_dato_usuario/olvidar_hecho/listar_memoria)",
           set(nombres["recordar_dato_usuario"]["parameters"]["required"]) == {"tipo", "contenido"}
           and nombres["olvidar_hecho"]["parameters"]["required"] == ["referencia"]
           and nombres["listar_memoria"]["parameters"]["properties"] == {}, "")
    prueba("Q-cor-23 afirmar «lo corregí» sin corregir_dato en el turno se detecta como imitación; con la herramienta, es legítimo",
           c._detectar_imitacion("cambia eso", "Listo, ya lo corregí.", (), False) is not None
           and c._detectar_imitacion("cambia eso", "Listo, ya lo corregí.", {"corregir_dato"}, False) is None, "")
    # Un turno de ReAct con solo corregir_dato entrega su resultado sin otra petición al LLM.
    llamadas = []
    orig = c.generar_con_respaldo
    c.generar_con_respaldo = lambda cont, conf: (llamadas.append(1), c.RespuestaFalsa("Hecho."))[1]
    try:
        with Dialogo() as d:
            d.decir("no, mi color favorito es el rojo")
            resp = c.RespuestaFalsa("")
            resp.function_calls = [c.LectorFunctionCall("corregir_dato", {"referencia": "eso", "contenido_nuevo": "mi color favorito es el rojo"})]
            texto = c._ejecutar_react("no, mi color favorito es el rojo", resp, None)
    finally:
        c.generar_con_respaldo = orig
    prueba("Q-cor-24 ReAct: corregir_dato es herramienta de memoria (su resultado es la respuesta, sin otra petición al LLM)",
           not llamadas and texto.startswith("¿A cuál te refieres?"), texto[:60])


# ====================================================================== reglas limpias (punto 5)
FRASES_REGLA = [
    ("Chronnos, eh, pues recuerda que cuando te diga buenos días, o sea, me digas la hora, ¿vale?", "cuando te diga buenos días, me digas la hora"),
    ("Oye Chronnos recuerda que siempre me hables de tú", "siempre me hables de tú"),
    ("mmm, de ahora en adelante háblame más despacio, por favor", "háblame más despacio"),
    ("cuando cuando te pida música ábrela en YouTube", "cuando te pida música ábrela en YouTube"),
    ("pues quiero que cuando diga hola me saludes por mi nombre, gracias", "cuando diga hola me saludes por mi nombre"),
    ("eh ehm siempre respóndeme corto", "siempre respóndeme corto"),
    ("bueno, a ver, ten en cuenta que no quiero spoilers", "no quiero spoilers"),
    ("a partir de ahora, este, llámame jefe", "llámame jefe"),
    ("recuerda que prefiero que que el volumen esté bajo", "prefiero que el volumen esté bajo"),
    ("Chronnos recuerda que mis respuestas sean cortas ¿ok?", "mis respuestas sean cortas"),
    ("quiero que me avises cuando sean las seis, ¿me entiendes?", "me avises cuando sean las seis"),
    ("oye, pues, bueno, siempre usa Opera para abrir YouTube", "siempre usa Opera para abrir YouTube"),
    ("No abras Instagram nunca, ¿sí?", "No abras Instagram nunca"),
    ("cuando te pida el clima dime también la temperatura gracias", "cuando te pida el clima dime también la temperatura"),
    ("este archivo siempre ábrelo con el bloc de notas", "este archivo siempre ábrelo con el bloc de notas"),
    ("mi hermano es bueno en matemáticas, recuérdalo", "mi hermano es bueno en matemáticas, recuérdalo"),
    ("eh mmm pues siempre dime la hora al empezar", "siempre dime la hora al empezar"),
    ("Chronnos, ehm, recuerda que odio los anuncios, o sea, quiero que los cierres", "odio los anuncios, quiero que los cierres"),
    ("siempre que diga buenas noches apaga las luces por favor", "siempre que diga buenas noches apaga las luces"),
    ("pues bueno recuerda que háblame de usted", "háblame de usted"),
]


@con_entorno
def pruebas_reglas_limpias(env: Entorno):
    c = cerebro()
    malas = [(f, c.limpiar_regla(f), e) for f, e in FRASES_REGLA if c.limpiar_regla(f) != e]
    prueba("Q-reg-01 20 frases con muletillas del reconocimiento de voz: comparación EXACTA con lo esperado",
           not malas, f"{len(FRASES_REGLA) - len(malas)}/20; primera mala: {malas[:1]}")
    prueba("Q-reg-02 «este archivo» (demostrativo) y «bueno» (adjetivo) NO se tratan como muletillas",
           c.limpiar_regla("este archivo siempre ábrelo con el bloc de notas").startswith("este archivo")
           and "es bueno en" in c.limpiar_regla("mi hermano es bueno en matemáticas"), "")
    prueba("Q-reg-03 limpiar es idempotente", all(c.limpiar_regla(c.limpiar_regla(f)) == c.limpiar_regla(f) for f, _ in FRASES_REGLA), "")
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    with Dialogo() as d:
        d.decir("eh, pues recuerda que cuando te diga buenos días, o sea, dime la hora, ¿vale?")
        r = c.recordar_dato_usuario("regla", "cuando te diga buenos días dime la hora")
        guardada = rag.cargar_perfil()["reglas_permanentes"][0]["texto"]
        prueba("Q-reg-04 el modelo ordena la regla SOLO con palabras del usuario y más corta: se usa; sin muletillas",
               guardada == "cuando te diga buenos días dime la hora", guardada)
        prueba("Q-reg-05 la confirmación hablada es CORTA (<= 8 palabras) y NO repite la regla",
               len(r.split()) <= 8 and "buenos" not in r and r == "Listo, guardé la regla número 1.", r)
        d.decir("de ahora en adelante háblame más despacio")
        r2 = c.recordar_dato_usuario("regla", "háblame más despacio y con calma")   # añade «calma»: se descarta
        prueba("Q-reg-06 si el modelo añade palabras que el usuario no dijo, se guarda la limpieza determinista",
               rag.cargar_perfil()["reglas_permanentes"][1]["texto"] == "háblame más despacio" and r2.endswith("número 2."), r2)
        d.decir("no abras Instagram nunca")
        c.recordar_dato_usuario("regla", "abras Instagram nunca")   # quita el «no»: invertiría la regla
        prueba("Q-reg-07 una reescritura que quita un «no» NO se acepta (se guarda la frase del usuario)",
               rag.cargar_perfil()["reglas_permanentes"][2]["texto"] == "no abras Instagram nunca", "")
        d.decir("eh pues recuerda que cuando te diga buenos días dime la hora")
        r3 = c.recordar_dato_usuario("regla", "x")
        prueba("Q-reg-08 la regla repetida (tras limpiar) se detecta como duplicada",
               r3 == "Ya tenía guardada esa regla." and len(rag.cargar_perfil()["reglas_permanentes"]) == 3, r3)
        d.decir("eh, me gusta que respondas corto, o sea, sin rodeos")
        c.recordar_dato_usuario("preferencia", "x")
        prueba("Q-reg-09 las preferencias también se limpian",
               rag.cargar_perfil()["preferencias"]["personales"][0]["texto"] == "me gusta que respondas corto, sin rodeos",
               rag.cargar_perfil()["preferencias"]["personales"][0]["texto"])
    # Reglas viejas con muletillas: no se reescriben solas.
    rag.recordar_dato("regla", "eh, pues siempre dime la hora, ¿vale?")
    with Dialogo() as d:
        d.decir("recuerda que siempre me digas el clima al empezar")
        c.recordar_dato_usuario("regla", "x")
        prueba("Q-reg-10 una regla ya guardada con muletillas NO se reescribe automáticamente",
               any(x["texto"] == "eh, pues siempre dime la hora, ¿vale?" for x in rag.cargar_perfil()["reglas_permanentes"]), "")


@con_entorno
def pruebas_reglas_ampliar_y_tope(env: Entorno):
    c = cerebro()
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    with Dialogo() as d:
        d.decir("recuerda que cuando te diga buenos días me digas la hora")
        c.recordar_dato_usuario("regla", "x")
        d.decir("súmale a esa regla que también me digas el clima")
        r = c.corregir_dato("esa regla", "también me digas el clima", "ampliar")
        regla = rag.cargar_perfil()["reglas_permanentes"][0]["texto"]
        prueba("Q-reg-11 «súmale a esa regla...» amplía la regla que se acaba de guardar (no crea otra)",
               regla == "cuando te diga buenos días me digas la hora; también me digas el clima"
               and len(rag.cargar_perfil()["reglas_permanentes"]) == 1 and r.startswith("Cambié esa regla: ahora además"), f"{regla} | {r}")
        d.decir("súmale que también me cuentes un chiste")
        c.corregir_dato("esa regla", "también me cuentes un chiste de Marte", "ampliar")
        prueba("Q-reg-12 un añadido con palabras que el usuario no dijo se rechaza y la regla no cambia",
               rag.cargar_perfil()["reglas_permanentes"][0]["texto"] == regla, "")
        c._ultimo_referente = None
        r = c.corregir_dato("eso", "también me cuentes un chiste", "ampliar")
        prueba("Q-reg-13 sin referente pregunta a cuál regla (no adivina)", r.startswith("¿A cuál te refieres?"), r)
        # Tope de 300 al ampliar
        rag.recordar_dato("regla", "regla larga " + "palabra " * 33)
        d.decir("súmale a la regla 2 que también me avises de todo")
        r = c.corregir_dato("regla 2", "también me avises de todo", "ampliar")
        prueba("Q-reg-14 si la regla ampliada pasaría de 300 caracteres: «quedaría muy larga» y no se cambia",
               "quedaría muy larga" in r and "avises" not in rag.cargar_perfil()["reglas_permanentes"][1]["texto"], r)
        # Ampliar un dato (hecho) no se permite
        rag.indexar_hecho("Tienes un perro llamado Rocky", "semantica", 3.0)
        d.decir("súmale que también tiene un gato")
        r = c.corregir_dato("perro Rocky", "también tiene un gato", "ampliar")
        prueba("Q-reg-15 ampliar solo vale para reglas y preferencias", r.startswith("Solo puedo ampliar reglas"), r)

    # Tope de 300 caracteres y 10 reglas, y cuánto crece el prompt.
    largo300 = "x" * 300
    ok300 = rag.recordar_dato("regla", "a" + largo300[1:])["ok"]
    no301 = not rag.recordar_dato("regla", "b" * 301)["ok"]
    prueba(f"Q-reg-16 el tope de una regla es {rag.MAX_CARACTERES_REGLA}: 300 se guarda y 301 no", ok300 and no301 and rag.MAX_CARACTERES_REGLA == 300, "")
    for i in range(30):
        rag.olvidar_elemento("regla", i)   # vaciar
    def _llenar_reglas(largo: int) -> None:
        for t in list(rag.cargar_perfil()["reglas_permanentes"]):
            rag.olvidar_elemento("regla", t["id"])
        for i in range(rag.MAX_REGLAS):
            rag.recordar_dato("regla", f"regla {i:02d} " + "z" * (largo - 10))
    for p in list(rag.cargar_perfil()["preferencias"]["personales"]):
        rag.olvidar_elemento("preferencia", p["id"])
    bloque_vacio = len(rag.bloque_perfil_y_reglas())
    _llenar_reglas(200)
    bloque200 = len(rag.bloque_perfil_y_reglas())
    _llenar_reglas(300)
    bloque300 = len(rag.bloque_perfil_y_reglas())
    r11 = rag.recordar_dato("regla", "una regla más allá del máximo permitido")
    sin_recortar = all(f"regla {i:02d} " + "z" * 290 in rag.bloque_perfil_y_reglas() for i in range(rag.MAX_REGLAS))
    for i in range(rag.MAX_PREFERENCIAS):
        rag.recordar_dato("preferencia", f"preferencia {i} " + "y" * 120)
    bloque_con_prefs = len(rag.bloque_perfil_y_reglas())
    print(f"MEDICIÓN prompt: bloque [USUARIO]+[REGLAS] sin reglas = {bloque_vacio} chars; con 10 reglas de 200 = {bloque200}; "
          f"con 10 reglas de 300 = {bloque300} (crece {bloque300 - bloque200} chars, ~{(bloque300 - bloque200) // 4} tokens, solo si el usuario llena las 10 al máximo); "
          f"con 10 de 300 y 20 preferencias largas = {bloque_con_prefs} (tope {rag.TOPE_BLOQUE_USUARIO})")
    prueba("Q-reg-17 máximo 10 reglas: la 11.ª se rechaza", not r11["ok"] and "máximo" in r11["mensaje"], r11["mensaje"][:50])
    prueba(f"Q-reg-18 MEDIDO: 10 reglas de 300 caben enteras en el bloque (<= {rag.TOPE_BLOQUE_USUARIO}) y no se recortan; las preferencias respetan el tope",
           bloque300 <= rag.TOPE_BLOQUE_USUARIO and sin_recortar and bloque_con_prefs <= rag.TOPE_BLOQUE_USUARIO,
           f"vacío={bloque_vacio}, 10x200={bloque200}, 10x300={bloque300} (+{bloque300 - bloque200}), con prefs={bloque_con_prefs}")


# ====================================================================== deshacer (decisión 2)
@con_entorno
def pruebas_deshacer(env: Entorno):
    id_h = _hecho_gatos(env)
    with Dialogo() as d:
        c = d.c
        d.decir("tengo dos gatos")
        d.decir("no, son Moka y Cokoa")
        c.corregir_dato("mis gatos", "Tienes dos gatos llamados Moka y Cokoa")
        r = c._enrutar_dialogo_memoria("Chronnos, deshaz eso")
        h = rag.listar_memoria()["hechos"]
        prueba("Q-und-01 «deshaz eso» restaura el texto anterior EN EL SITIO (mismo id)",
               r.startswith("Listo, volví a dejar: Tienes dos gatos: Max y Luna") and h[0]["id"] == id_h
               and h[0]["contenido"] == "Tienes dos gatos: Max y Luna", r)
        prueba("Q-und-02 el texto restaurado vuelve a ser legítimo (sale de olvidos) y el corregido queda olvidado",
               not any("Max y Luna" in o["texto"] for o in rag.cargar_perfil()["olvidos"])
               and any("Moka y Cokoa" in o["texto"] for o in rag.cargar_perfil()["olvidos"]), "")
        r2 = c._enrutar_dialogo_memoria("deshaz eso")
        prueba("Q-und-03 solo UNA acción: un segundo «deshaz eso» no hace nada", r2 == "No tengo nada reciente que deshacer.", r2)

        # Solo la última de dos correcciones.
        d.decir("no, son Moka y Cokoa")
        c.corregir_dato("mis gatos", "Tienes dos gatos llamados Moka y Cokoa")
        d.decir("no, son Tom y Jerry, tengo dos gatos")
        c.corregir_dato("mis gatos", "Tienes dos gatos llamados Tom y Jerry")
        c._enrutar_dialogo_memoria("deshazlo")
        actual = rag.listar_memoria()["hechos"][0]["contenido"]
        r3 = c._enrutar_dialogo_memoria("deshaz eso")
        prueba("Q-und-04 con dos correcciones, «deshaz eso» revierte SOLO la última (queda la primera)",
               actual == "Tienes dos gatos llamados Moka y Cokoa" and r3 == "No tengo nada reciente que deshacer.", actual)

        # El elemento cambió después: no se pisa.
        d.decir("no, son Tom y Jerry, tengo dos gatos")
        c.corregir_dato("mis gatos", "Tienes dos gatos llamados Tom y Jerry")
        rag.corregir_elemento("hecho", id_h, "Tienes tres gatos")
        r4 = c._enrutar_dialogo_memoria("deshaz eso")
        prueba("Q-und-05 si el elemento cambió después, no se pisa: «ya no puedo deshacerlo»",
               r4 == "Ya no puedo deshacerlo: eso cambió después." and rag.listar_memoria()["hechos"][0]["contenido"] == "Tienes tres gatos", r4)

        # Cerrar la sesión (limpiar_buffer) vacía el deshacer.
        rag.corregir_elemento("hecho", id_h, "Tienes dos gatos: Max y Luna")
        d.decir("no, son Moka y Cokoa, tengo dos gatos")
        c.corregir_dato("mis gatos", "Tienes dos gatos llamados Moka y Cokoa")
        memoria_nueva.limpiar_buffer()   # lo que hace main.py al cerrar la sesión
        r5 = c._enrutar_dialogo_memoria("deshaz eso")
        prueba("Q-und-06 al cerrar la sesión (limpiar_buffer) el buffer de deshacer se vacía",
               r5 == "No tengo nada reciente que deshacer." and rag.listar_memoria()["hechos"][0]["contenido"].startswith("Tienes dos gatos llamados"), r5)
        prueba("Q-und-07 una frase parecida pero de otra cosa («deshaz el commit») NO se intercepta (None: va al modelo)",
               c._enrutar_dialogo_memoria("deshaz el commit") is None and c._enrutar_dialogo_memoria("deshaz todo lo que hicimos hoy") is None, "")
        prueba("Q-und-08 el buffer de deshacer es solo de RAM: no hay ningún archivo nuevo en .chronnos de la prueba",
               not any("deshacer" in n.lower() for n in os.listdir(env.dir)), "")


# ====================================================================== sin «El usuario» (punto 6)
@con_entorno
def pruebas_sin_el_usuario(env: Entorno):
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    c = cerebro()
    antiguos = [a for a, _ in HECHOS_ANTIGUOS]
    for t in antiguos:
        rag.indexar_hecho(t, "semantica", 3.0)
    en_base_antes = sorted(h["contenido"] for h in rag.listar_memoria(limite_hechos=100)["hechos"])
    habla = c.listar_memoria()
    prueba("Q-usr-01 listar_memoria con hechos antiguos («El usuario ...») no dice «el usuario»",
           "el usuario" not in habla.lower() and "Dato 1:" in habla, habla[:110])
    for nombre in ("", "Benjamin"):
        bloque = rag._bloque_recuerdos([{"fuente": "hecho", "contenido": a} for a in antiguos])
        if nombre:
            rag.recordar_dato("nombre", nombre)
            bloque = rag._bloque_recuerdos([{"fuente": "hecho", "contenido": a} for a in antiguos])
        prueba(f"Q-usr-02{'b' if nombre else 'a'} el bloque de recuerdos del prompt de los 25 hechos antiguos no dice «el usuario» "
               f"({'con nombre' if nombre else 'sin nombre'})", "el usuario" not in bloque.lower() and bloque.count("- [Hecho]") == 25, bloque[:90])
    prueba("Q-usr-03 con nombre el prompt usa 3.ª persona con el nombre («Benjamin tiene dos gatos»)",
           "- [Hecho] Benjamin tiene dos gatos: Moka y Cokoa." in bloque, "")
    prueba("Q-usr-04 el texto GUARDADO de los hechos antiguos no cambia (solo se traduce al mostrar)",
           sorted(h["contenido"] for h in rag.listar_memoria(limite_hechos=100)["hechos"]) == en_base_antes
           and all(t.startswith(("El usuario", "Al usuario", "el usuario")) for t in en_base_antes), "")
    prueba("Q-usr-05 los turnos del historial ([Historial]) no se tocan",
           "- [Historial] El usuario dijo hola" in rag._bloque_recuerdos([{"fuente": "turno", "contenido": "El usuario dijo hola"}]), "")
    prueba("Q-usr-06 la plantilla de consolidación pide 2.ª persona y ya no la 3.ª; la instrucción 1 no cambió",
           "tercera persona" not in rag.PLANTILLA_CONSOLIDACION and "segunda persona" in rag.PLANTILLA_CONSOLIDACION
           and "Usa SOLO lo que dijo el usuario (líneas [Usuario])" in rag.PLANTILLA_CONSOLIDACION, "")
    prueba("Q-usr-07 el bloque [USUARIO] del prompt le dice al modelo que no lo llame «el usuario»",
           "nunca lo llames «el usuario»" in rag.bloque_perfil_y_reglas(), "")

    # Un hecho nuevo del extractor, ya en 2.ª persona, se guarda y se muestra tal cual.
    rag.notificar_actividad("[Usuario]: tengo dos gatos, Moka y Cokoa" + chr(10) + "[Chronnos]: ¡Qué bien!")
    turnos = chr(10).join(rag.tomar_turnos_pendientes())
    llm = _llm_json({"perfil_updates": {}, "hechos": [_hecho("Tienes dos gatos: Moka y Cokoa", "tengo dos gatos, Moka y Cokoa", "alta", 4)]})
    ok = rag.consolidar_sesion_cognitiva(turnos, llm)
    textos = [h["contenido"] for h in rag.listar_memoria(limite_hechos=100)["hechos"]]
    prueba("Q-usr-08 hecho nuevo del extractor en 2.ª persona: se valida contra la evidencia, se guarda y se muestra igual",
           ok and "Tienes dos gatos: Moka y Cokoa" in textos and "Tienes dos gatos: Moka y Cokoa" in c.listar_memoria(), str(ok))
    with Dialogo() as d:
        pregunta = d.c.olvidar_hecho("dato 1")
        prueba("Q-usr-09 la pregunta de olvidar un hecho antiguo tampoco dice «el usuario»",
               "el usuario" not in pregunta.lower() and pregunta.startswith("¿Quieres que olvide esto:"), pregunta)


# ====================================================================== hablar de la memoria no ejecuta otras acciones (punto 8)
DEBEN_ACTIVAR = [
    "edita mi memoria", "abre mi memoria", "qué recuerdas de mí", "qué sabes de mí", "muéstrame tu memoria", "cambia la regla 2",
    "corrige la regla 1", "borra lo de mis gatos", "olvida lo de mis gatos", "olvida todo lo de mi perro", "olvida eso", "olvídalo",
    "elimina la preferencia 3", "súmale a esa regla que también diga hola", "agrégale a la regla 2 el clima", "léeme mis reglas",
    "dime mis preferencias", "qué reglas tengo guardadas", "cambia mi nombre a Mateo", "corrige mi nombre", "revisa mi memoria",
    "quiero ver mi memoria", "lista mis preferencias", "qué guardas de mí", "Chronnos, borra mi regla 2",
]
NO_DEBEN_ACTIVAR = [
    "borra el archivo notas", "abre la calculadora", "busca recetas de gatos", "qué hora es", "abre mi carpeta de documentos",
    "borra la carpeta temporal", "cambia el volumen", "edita el archivo notas.txt", "abre YouTube", "pon música de los Beatles",
    "recuerda que mañana tengo dentista", "cuánta memoria RAM tengo", "muéstrame el uso de memoria del equipo",
    "abre el administrador de tareas", "cierra la ventana", "qué clima hace hoy", "lee el archivo informe.pdf",
    "no olvides apagar la luz", "borra mi historial del navegador", "borra todo lo de la carpeta descargas", "qué sabes hacer",
    "qué sabes de física cuántica", "actualiza el sistema", "edita mi currículum", "muestra mi memoria ram",
]
HERR_MEMORIA = {"recordar_dato_usuario", "listar_memoria", "olvidar_hecho", "corregir_dato"}


@con_entorno
def pruebas_modo_memoria_clasificador(env: Entorno):
    with Dialogo() as d:
        c = d.c
        mal_pos = [f for f in DEBEN_ACTIVAR if not c._es_intencion_memoria(f)]
        mal_neg = [f for f in NO_DEBEN_ACTIVAR if c._es_intencion_memoria(f)]
        total = len(DEBEN_ACTIVAR) + len(NO_DEBEN_ACTIVAR)
        bien = total - len(mal_pos) - len(mal_neg)
        prueba(f"Q-mem-01 clasificador: {len(DEBEN_ACTIVAR)} frases que SÍ activan el modo memoria y {len(NO_DEBEN_ACTIVAR)} que NO: {total}/{total}",
               not mal_pos and not mal_neg, f"{bien}/{total}; sí-activan falladas: {mal_pos}; no-activan falladas: {mal_neg}")
        prueba("Q-mem-02 sin referente reciente, «no, son Moka y Cokoa» NO activa el modo memoria; con referente (tras guardar un dato) sí",
               not c._es_intencion_memoria("no, son Moka y Cokoa"), "")
        c._fijar_referente([("hecho", 1, "Tienes dos gatos")])
        prueba("Q-mem-03 ...con un dato recién tratado, la corrección elíptica activa el modo memoria",
               c._es_intencion_memoria("no, son Moka y Cokoa") and c._es_intencion_memoria("corrige eso"), "")
        c._ultimo_referente = None
        prueba("Q-mem-04 «abre la memoria» sin ventana que lo aclare es ambigua; «abre la memoria USB» no",
               c._es_apertura_ambigua_memoria("abre la memoria") is True and not c._es_apertura_ambigua_memoria("abre la memoria USB"), "")
        orig = c._obtener_resumen_ventanas
        c._obtener_resumen_ventanas = lambda: "'Memoria - Administrador de tareas' (proceso: taskmgr.exe)"
        try:
            prueba("Q-mem-05 con una ventana «Memoria» abierta, «abre la memoria» ya no es ambigua",
                   not c._es_apertura_ambigua_memoria("abre la memoria"), "")
        finally:
            c._obtener_resumen_ventanas = orig


@con_entorno
def pruebas_modo_memoria_herramientas(env: Entorno):
    from types import SimpleNamespace
    c = cerebro()
    nombres_gemini = lambda: {f.__name__ for f in c._herramientas_gemini()}   # noqa: E731
    nombres_json = lambda: {h["function"]["name"] for h in c._convertir_herramientas_a_json()}   # noqa: E731
    with Dialogo() as d:
        completa_g, completa_j = nombres_gemini(), nombres_json()
        prueba("Q-mem-06 sin modo memoria la lista COMPLETA sigue intacta (Gemini y OpenAI-compatibles)",
               len(completa_g) > 35 and "navegar_a_url" in completa_g and len(completa_j) > 35 and "navegar_a_url" in completa_j
               and HERR_MEMORIA <= completa_g and HERR_MEMORIA <= completa_j, f"{len(completa_g)}/{len(completa_j)}")
        c._modo_memoria_turno = True
        try:
            prueba("Q-mem-07 en modo memoria Gemini solo recibe las 4 herramientas de memoria",
                   nombres_gemini() == HERR_MEMORIA, str(sorted(nombres_gemini())))
            prueba("Q-mem-08 en modo memoria los demás proveedores (esquema OpenAI) solo reciben las 4 de memoria",
                   nombres_json() == HERR_MEMORIA, str(sorted(nombres_json())))
            orig = c.estado_guardado_pendiente
            c.estado_guardado_pendiente = lambda: "confirmar"
            try:
                prueba("Q-mem-09 con un guardado pendiente, resolver_confirmacion_cierre sigue disponible (no se bloquea el cierre)",
                       nombres_gemini() == HERR_MEMORIA | {"resolver_confirmacion_cierre"}
                       and nombres_json() == HERR_MEMORIA | {"resolver_confirmacion_cierre"}, "")
            finally:
                c.estado_guardado_pendiente = orig
            # Los proveedores reales de la cascada arman su lista con _convertir_herramientas_a_json(): lo capturamos.
            vistos = {}

            def falso(nombre):
                def create(**kw):
                    vistos[nombre] = {t["function"]["name"] for t in kw.get("tools", [])}
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))])
                return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
            cohere = SimpleNamespace(chat=lambda **kw: (vistos.__setitem__("cohere", {t["function"]["name"] for t in kw.get("tools", [])}),
                                                        SimpleNamespace(message=SimpleNamespace(content=[SimpleNamespace(text="ok")], tool_calls=None)))[1])
            originales = {n: getattr(c, n) for n in ("client_sambanova", "client_openrouter", "client_github", "client_cohere")}
            c.client_sambanova, c.client_openrouter, c.client_github, c.client_cohere = (
                falso("sambanova"), falso("openrouter"), falso("github"), cohere)
            try:
                for f, m in ((c.llamar_api_sambanova, "m"), (c.llamar_api_openrouter, "m"), (c.llamar_api_github, "m"), (c.llamar_api_cohere, "m")):
                    f(["edita mi memoria"], object(), m)
            finally:
                for n, v in originales.items():
                    setattr(c, n, v)
            prueba("Q-mem-10 SambaNova, OpenRouter, GitHub Models y Cohere (los que reciben tools) reciben SOLO las de memoria en ese turno",
                   len(vistos) == 4 and all(v == HERR_MEMORIA for v in vistos.values()), str({k: len(v) for k, v in vistos.items()}))
        finally:
            c._modo_memoria_turno = False
        prueba("Q-mem-11 al terminar el modo, la lista vuelve a ser completa", nombres_gemini() == completa_g and nombres_json() == completa_j, "")


@con_entorno
def pruebas_modo_memoria_turno_completo(env: Entorno):
    """Turno entero por procesar_respuesta con el LLM simulado pidiendo abrir el navegador cuando se habla de la memoria."""
    from types import SimpleNamespace
    import contextlib
    import io
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    with _CerebroAislado() as ca, Dialogo() as d, contextlib.redirect_stdout(io.StringIO()):
        c = ca.c
        capturas, navegador = [], []
        pide = {"nombre": "navegar_a_url"}   # lo que el modelo simulado intenta hacer

        def stream(**kw):
            capturas.append(kw)
            frase = c._frase_usuario_actual.lower()
            if "memoria" not in frase and "google" not in frase:   # solo pide la acción cuando la frase la motiva
                return iter([SimpleNamespace(text="Entendido.", function_calls=[])])
            fc = c.LectorFunctionCall(pide["nombre"], {"url": "https://www.google.com/search?q=mi+memoria"})
            return iter([SimpleNamespace(text="", function_calls=[fc])])
        c.client_gemini = SimpleNamespace(models=SimpleNamespace(generate_content_stream=stream, generate_content=lambda **kw: None))
        orig = (c.navegar_a_url, c.generar_con_respaldo)
        c.navegar_a_url = lambda url: (navegador.append(url), "Navegación completada.")[1]
        c.generar_con_respaldo = lambda cont, conf: c.RespuestaFalsa("Listo, abrí la página.")
        try:
            r = c.procesar_respuesta("edita mi memoria")
            herramientas_turno = {getattr(f, "__name__", "") for f in capturas[0]["config"].tools}
            prueba("Q-mem-12 «edita mi memoria»: Gemini solo recibe herramientas de memoria y el navegador NO se abre (0 llamadas)",
                   herramientas_turno == HERR_MEMORIA and not navegador, f"{sorted(herramientas_turno)} / navegador={len(navegador)}")
            prueba("Q-mem-13 el modelo pidió abrir una web de todos modos: no se ejecuta y se PREGUNTA al usuario (no se ignora)",
                   isinstance(r, str) and "Hablabas de mi memoria" in r and "abrir una página web" in r and r.endswith("Di sí o no.")
                   and c._accion_bloqueada is not None, str(r)[:100])
            r_no = c.procesar_respuesta("no")
            prueba("Q-mem-14 «no» descarta la acción bloqueada: el navegador sigue sin abrirse", r_no == "De acuerdo, no hago nada." and not navegador, str(r_no))
            c.procesar_respuesta("edita mi memoria")
            r_si = c.procesar_respuesta("sí")
            prueba("Q-mem-15 «sí» (frase real del usuario) ejecuta SOLO esa acción: el navegador se abre 1 vez",
                   len(navegador) == 1 and "Navegación completada" in str(r_si), f"navegador={len(navegador)} r={str(r_si)[:50]}")
            c.procesar_respuesta("edita mi memoria")
            r_otra = c.procesar_respuesta("cuéntame un chiste")
            prueba("Q-mem-16 otra frase en vez de sí/no descarta la acción pendiente (no queda colgada) y el navegador no se abre más",
                   c._accion_bloqueada is None and len(navegador) == 1, f"navegador={len(navegador)}")
            d.reloj.avanzar(0)
            c.procesar_respuesta("edita mi memoria")
            d.reloj.avanzar(c.TTL_OLVIDO_S + 1)
            c.procesar_respuesta("sí")
            prueba("Q-mem-17 un «sí» pasados 60 s no ejecuta la acción bloqueada", len(navegador) == 1, f"navegador={len(navegador)}")
            # Sin hablar de la memoria el comportamiento es el de siempre: toda la lista y el navegador SÍ se usa.
            capturas.clear()
            c.procesar_respuesta("abre google")
            todas = {getattr(f, "__name__", "") for f in capturas[0]["config"].tools}
            prueba("Q-mem-18 regresión: un turno normal ofrece todas las herramientas y ejecuta navegar_a_url", len(todas) > 35 and len(navegador) == 2,
                   f"{len(todas)} herramientas, navegador={len(navegador)}")
            prueba("Q-mem-19 el modo memoria dura UN turno (el siguiente vuelve a evaluarse)", c._modo_memoria_turno is False, "")
            r_amb = c.procesar_respuesta("abre la memoria")
            prueba("Q-mem-20 «abre la memoria» ambigua: pregunta a qué se refiere y no abre nada",
                   r_amb == "¿Te refieres a lo que recuerdo de ti o a abrir algo en el equipo?" and len(navegador) == 2, str(r_amb))
            # La segunda barrera también vale si el modelo mezcla una herramienta de memoria con otra que no lo es.
            pide["nombre"] = "abrir_aplicacion"
        finally:
            c.navegar_a_url, c.generar_con_respaldo = orig
    c2 = cerebro()
    prueba("Q-mem-21 «te abrí tu memoria» sin herramienta de memoria es imitación; con navegar_a_url en modo memoria tampoco la respalda",
           c2._detectar_imitacion("edita mi memoria", "Listo, te abrí tu memoria.", (), False) is not None
           and c2._detectar_imitacion("abre google", "Listo, abrí la página.", {"navegar_a_url"}, False) is None, "")
    c2._modo_memoria_turno = True
    try:
        prueba("Q-mem-22 en modo memoria, navegar_a_url ya no respalda «abrí»",
               c2._detectar_imitacion("edita mi memoria", "Listo, abrí la página.", {"navegar_a_url"}, False) is not None, "")
    finally:
        c2._modo_memoria_turno = False


# ====================================================================== transversal de extremo a extremo
@con_entorno
def pruebas_transversal(env: Entorno):
    """gatos -> consolidación -> corrección -> qué recuerdas -> olvidar todo -> sí -> vacío tras «reiniciar». LLM simulado."""
    import subprocess
    env._poner(rag, "_calcular_embedding", embedding_falso)
    rag._inicializar_almacen()
    with Dialogo() as d:
        c = d.c
        d.decir("tengo dos gatos, Moka y Cokoa")
        rag.notificar_actividad("[Usuario]: tengo dos gatos, Moka y Cokoa" + chr(10) + "[Chronnos]: ¡Qué bien!")
        turnos = chr(10).join(rag.tomar_turnos_pendientes())
        llm = _llm_json({"perfil_updates": {}, "hechos": [_hecho("Tienes dos gatos: Moka y Cokoa", "tengo dos gatos, Moka y Cokoa", "alta", 4)]})
        ok = rag.consolidar_sesion_cognitiva(turnos, llm)
        prueba("Q-e2e-01 la consolidación guarda el hecho de los gatos", ok and "Moka y Cokoa" in c.listar_memoria(), str(ok))
        d.decir("corrige lo de mis gatos, tengo tres gatos: Moka, Cokoa y Nube")
        r = c.corregir_dato("mis gatos", "Tienes tres gatos: Moka, Cokoa y Nube")
        prueba("Q-e2e-02 corregir un único candidato claro se aplica y dice «Cambié X por Y»",
               "Cambié" in r and "Nube" in c.listar_memoria() and "dos gatos" not in c.listar_memoria(), r[:100])
        d.decir("qué recuerdas de mí")
        habla = c.listar_memoria()
        prueba("Q-e2e-03 «qué recuerdas» lista el dato corregido, sin «el usuario»", "tres gatos" in habla and "el usuario" not in habla.lower(), habla[:100])
        d.decir("olvida todo lo de mis gatos")
        pregunta = c.olvidar_hecho("todo lo de mis gatos")
        prueba("Q-e2e-04 olvidar pide UNA confirmación y aún no borra", "¿" in pregunta and "tres gatos" in c.listar_memoria(), pregunta[:100])
        d.decir("sí")
        r_si = c._enrutar_dialogo_memoria("sí")
        prueba("Q-e2e-05 el «sí» real del usuario ejecuta el borrado", r_si is not None and "tres gatos" not in c.listar_memoria(), str(r_si)[:100])
        rag._inicializar_almacen()   # reinicio simulado: se vuelve a abrir el almacén
        vacio = [h for h in rag.listar_memoria(limite_hechos=100)["hechos"] if "gato" in h["contenido"].lower()]
        busqueda = rag.buscar_fts("gatos Moka Cokoa Nube", 5)
        prueba("Q-e2e-06 tras reiniciar no queda nada de los gatos ni en la lista ni en la búsqueda",
               not vacio and not any("gato" in str(x).lower() for x in busqueda), f"{len(vacio)} / {len(busqueda)}")
    raiz = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run(["git", "ls-files"], cwd=raiz, capture_output=True, text=True, encoding="utf-8")
    versionados = r.stdout.splitlines()
    malos = [f for f in versionados if f.startswith(".chronnos/") or f.endswith((".enc", ".db", ".dpapi")) or ".corrupto_" in f
             or os.path.basename(f) == ".env"]
    prueba("Q-e2e-07 git no versiona .chronnos, .enc, .db, .corrupto_*.json ni claves", r.returncode == 0 and not malos, str(malos[:3]))


def main():
    for f in (pruebas_buffer, pruebas_verificar_contenido, pruebas_segunda_persona,
              pruebas_dialogo_eleccion, pruebas_dialogo_muchos_candidatos, pruebas_referente,
              pruebas_olvidar_varios, pruebas_olvidar_categoria, pruebas_olvidar_lista_numeros,
              pruebas_numeracion_estable, pruebas_captura_vacia_con_pendiente, pruebas_olvidar_tope_y_evidencia, pruebas_olvidar_desde_eleccion,
              pruebas_corregir_dato, pruebas_corregir_tipos, pruebas_corregir_desambiguar,
              pruebas_corregir_referente_y_registro, pruebas_reglas_limpias, pruebas_reglas_ampliar_y_tope, pruebas_deshacer,
              pruebas_sin_el_usuario, pruebas_modo_memoria_clasificador, pruebas_modo_memoria_herramientas,
              pruebas_modo_memoria_turno_completo, pruebas_transversal):
        try:
            f()
        except Exception as e:   # se reporta como FALLA, nunca se silencia
            prueba(f"{f.__name__} lanzó una excepción", False, f"{type(e).__name__}: {e}")
    ancho = max(len(n) for n, _, _ in RESULTADOS)
    for n, ok, d in RESULTADOS:
        print(f"{n:<{ancho}} | {'OK' if ok else 'FALLA'} | {d[:90]}")
    malos = sum(1 for _, ok, _ in RESULTADOS if not ok)
    print(f"\nResumen: OK={len(RESULTADOS) - malos}, FALLA={malos} (total {len(RESULTADOS)})")
    sys.exit(1 if malos else 0)


if __name__ == "__main__":
    main()
