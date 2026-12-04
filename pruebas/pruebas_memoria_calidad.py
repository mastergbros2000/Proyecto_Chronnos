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


def main():
    for f in (pruebas_buffer,):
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
