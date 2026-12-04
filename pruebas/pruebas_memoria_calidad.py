"""Pruebas de nivel 1 de la calidad de la memoria (rama fix/memoria-calidad): SIN red, con LLM, embeddings y reloj
SIMULADOS. Plan: docs/plan_memoria_calidad.md (decisiones del usuario en la sección 8).

Uso:  $env:PYTHONUTF8=1; .\\venv\\Scripts\\python.exe pruebas\\pruebas_memoria_calidad.py --nivel 1
No toca .chronnos ni la clave real. No usa red ni cuota de Gemini (no existe nivel 2 en esta suite).

Grupos por punto del plan:  Q-buffer (punto 7) ...
"""
import inspect
import subprocess
import sys
import types
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))
import memoria as memoria_nueva  # noqa: E402
import rag_memoria as rag  # noqa: E402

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


def main():
    for f in (pruebas_buffer, pruebas_verificar_contenido, pruebas_segunda_persona):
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
