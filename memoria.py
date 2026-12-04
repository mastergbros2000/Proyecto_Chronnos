"""
Módulo de Memoria a Corto Plazo (Volátil en RAM) - Proyecto Chronnos
Fase 4 (Parte 1): Almacenamiento conversacional en RAM, recorte dinámico por
ventana deslizante, desacoplamiento del System Prompt y adaptadores Multi-API.
"""

import threading
import time
import json
from datetime import datetime
from typing import List, Dict, Any, Optional

# Intentar importar types de Google GenAI para compatibilidad nativa con SDK de Google
try:
    from google.genai import types as genai_types
except ImportError:
    genai_types = None


# Máximo de caracteres de un resultado de herramienta almacenado en el buffer de RAM.
MAX_RESULTADO_HERRAMIENTA = 800
# Rama fix/memoria-calidad (punto 7): la conversación manda sobre los resultados de herramientas.
MIN_TURNOS_PROTEGIDOS = 6            # los últimos N turnos user/assistant nunca se descartan por presupuesto
MAX_CARACTERES_HERRAMIENTAS = 3000   # presupuesto propio de los resultados 'tool' (se comprimen, no se pierden)
_LARGO_LINEA_COMPRIMIDA = 80

def _truncar_texto_buffer(valor: str) -> str:
    valor = str(valor)
    if len(valor) > MAX_RESULTADO_HERRAMIENTA:
        return valor[:MAX_RESULTADO_HERRAMIENTA] + "… [truncado]"
    return valor

def _truncar_herramientas(herramientas):
    """Copia truncada de la lista de herramientas de un turno (solo para el buffer; no muta la original,
    que el ReAct sigue entregando completa al modelo en el turno actual)."""
    if not herramientas:
        return herramientas
    copia = []
    for h in herramientas:
        if isinstance(h, dict):
            h = dict(h)
            if "resultado" in h:
                h["resultado"] = _truncar_texto_buffer(h["resultado"])
            copia.append(h)
        else:
            copia.append(_truncar_texto_buffer(h))
    return copia


class TurnoConversacional:
    """Representa una unidad atómica de interacción en la memoria a corto plazo."""
    def __init__(
        self,
        rol: str,
        texto: str,
        herramientas: Optional[List[Dict[str, Any]]] = None,
        metadatos: Optional[Dict[str, Any]] = None,
        timestamp: Optional[str] = None
    ):
        self.rol = rol  # 'user', 'assistant', 'system', 'tool'
        self.texto = texto or ""
        self.herramientas = herramientas or []
        self.metadatos = metadatos or {}
        self.timestamp = timestamp or datetime.now().isoformat()

    @property
    def contenido(self) -> str:
        """Alias de compatibilidad para self.texto."""
        return self.texto

    @property
    def longitud_caracteres(self) -> int:
        """Caracteres que este turno ocupa DE VERDAD en el historial que se manda al modelo: solo `texto`.
        `herramientas` es telemetría (el turno 'tool' ya lleva el resultado en su texto, y el turno final del
        asistente repite los mismos resultados en `pasos_resumen`); contarla duplicaba hasta 3 veces cada resultado
        y expulsaba la conversación antes de tiempo."""
        return len(self.texto)

    def a_dict(self) -> Dict[str, Any]:
        return {
            "rol": self.rol,
            "texto": self.texto,
            "herramientas": self.herramientas,
            "metadatos": self.metadatos,
            "timestamp": self.timestamp,
            "longitud_caracteres": self.longitud_caracteres
        }

    def __repr__(self) -> str:
        return f"<Turno [{self.rol}] {self.timestamp} - {len(self.texto)} chars>"


class BufferMemoriaCortoPlazo:
    """
    Buffer volátil en memoria RAM con concurrencia protegida (Thread-Safe),
    recorte dinámico por ventana deslizante (Sliding Window),
    desacoplamiento de System Prompt y adaptadores de formato Multi-API.
    """
    def __init__(self, max_caracteres: int = 8000, max_tokens_estimados: int = 2500):
        self._turnos: List[TurnoConversacional] = []
        self._max_caracteres: int = max_caracteres
        self._max_tokens_estimados: int = max_tokens_estimados
        self._lock = threading.Lock()
        self._inicio_sesion: datetime = datetime.now()
        self._ultimo_acceso: datetime = datetime.now()
        self._contador_podas: int = 0
        self._turnos_descartados: int = 0
        self._descartes_por_recorte: List[int] = []   # turnos descartados en cada recorte que descartó algo
        self._min_turnos_protegidos: int = MIN_TURNOS_PROTEGIDOS
        self._max_caracteres_herramientas: int = MAX_CARACTERES_HERRAMIENTAS
        # «Deshaz eso»: solo la ÚLTIMA corrección de memoria, solo en RAM y solo durante la sesión abierta. Vive aquí
        # porque limpiar_buffer() se ejecuta al cerrar la sesión y así se vacía sin tocar main.py.
        self._accion_deshacer: Optional[Dict[str, Any]] = None

    def agregar_turno_usuario(self, texto: str, metadatos: Optional[Dict[str, Any]] = None) -> TurnoConversacional:
        """Registra el mensaje o comando enviado por el usuario."""
        with self._lock:
            self._ultimo_acceso = datetime.now()
            turno = TurnoConversacional(
                rol="user",
                texto=texto,
                metadatos=metadatos
            )
            self._turnos.append(turno)
            self._aplicar_recorte_dinamico_in_lock()
            return turno

    def agregar_turno_asistente(
        self,
        texto: str,
        herramientas: Optional[List[Dict[str, Any]]] = None,
        metadatos: Optional[Dict[str, Any]] = None
    ) -> TurnoConversacional:
        """Registra la respuesta verbal o textual emitida por Chronnos."""
        herramientas = _truncar_herramientas(herramientas)
        with self._lock:
            self._ultimo_acceso = datetime.now()
            turno = TurnoConversacional(
                rol="assistant",
                texto=texto,
                herramientas=herramientas,
                metadatos=metadatos
            )
            self._turnos.append(turno)
            self._aplicar_recorte_dinamico_in_lock()
            return turno

    def agregar_resultado_herramienta(
        self,
        nombre: str,
        resultado: str,
        args: Optional[Dict[str, Any]] = None,
        metadatos: Optional[Dict[str, Any]] = None
    ) -> TurnoConversacional:
        """Registra la ejecución y retorno de una herramienta física."""
        # Un resultado largo (búsquedas de disco, lecturas) desplazaría todo el contexto: se trunca en el buffer.
        resultado = _truncar_texto_buffer(resultado)
        with self._lock:
            self._ultimo_acceso = datetime.now()
            meta = dict(metadatos or {})
            meta.update({"nombre_herramienta": nombre, "argumentos": args or {}})
            turno = TurnoConversacional(
                rol="tool",
                texto=f"[Resultado '{nombre}']: {resultado}",
                herramientas=[{"nombre": nombre, "args": args or {}, "resultado": resultado}],
                metadatos=meta
            )
            self._turnos.append(turno)
            self._aplicar_recorte_dinamico_in_lock()
            return turno

    @staticmethod
    def _comprimir_turno_tool(t: TurnoConversacional):
        """Deja un resultado 'tool' como una sola línea '[Acción] nombre: ...' (libera caracteres sin perder el rastro)."""
        nombre = t.metadatos.get("nombre_herramienta", "herramienta")
        prefijo = f"[Resultado '{nombre}']: "
        cuerpo = t.texto[len(prefijo):] if t.texto.startswith(prefijo) else t.texto
        linea = " ".join(cuerpo.split())[:_LARGO_LINEA_COMPRIMIDA]
        t.texto = f"[Acción] {nombre}: {linea}"
        t.herramientas = []
        t.metadatos["comprimido"] = True

    def _inicio_protegido_in_lock(self) -> int:
        """Índice del primer turno protegido: el más antiguo de los últimos N turnos user/assistant."""
        restantes = self._min_turnos_protegidos
        for i in range(len(self._turnos) - 1, -1, -1):
            if self._turnos[i].rol in ("user", "assistant", "model"):
                restantes -= 1
                if restantes <= 0:
                    return i
        return 0

    def _fin_primera_vuelta_in_lock(self) -> int:
        """Índice (exclusivo) donde termina la vuelta más antigua: la siguiente intervención del usuario."""
        for i in range(1, len(self._turnos)):
            if self._turnos[i].rol == "user":
                return i
        return len(self._turnos)

    def _aplicar_recorte_dinamico_in_lock(self):
        """
        Ventana deslizante en tres pasos (de menos a más pérdida):
          1. Los resultados 'tool' tienen su PROPIO presupuesto: si lo exceden, los más antiguos se comprimen a una línea.
          2. Si el total excede el tope, se comprimen los 'tool' (el más antiguo primero; los de los turnos protegidos al final, nunca los de la vuelta en curso).
          3. Si aún excede, se descartan VUELTAS completas (user + sus tool + su assistant), la más antigua primero, sin tocar
             nunca los últimos MIN_TURNOS_PROTEGIDOS turnos user/assistant ni dejar un asistente huérfano.
        Red de seguridad: si lo protegido solo ya pasa de 1,5 veces el tope, se descarta también lo protegido (siempre se
        conservan los 2 últimos turnos).
        """
        antes = len(self._turnos)
        ultimo_user = max((i for i, t in enumerate(self._turnos) if t.rol == "user"), default=-1)

        def chars_tool():
            return sum(len(t.texto) for t in self._turnos if t.rol == "tool")

        # Paso 1: presupuesto propio de herramientas (la vuelta en curso no se comprime).
        for i, t in enumerate(self._turnos):
            if chars_tool() <= self._max_caracteres_herramientas:
                break
            if t.rol == "tool" and not t.metadatos.get("comprimido") and i < ultimo_user:
                self._comprimir_turno_tool(t)

        total = sum(t.longitud_caracteres for t in self._turnos)
        # Paso 2: comprimir resultados antes de perder conversación: primero los anteriores a lo protegido (los recientes
        # son los que el modelo acaba de usar) y, solo si no basta, también los recientes, salvo la vuelta en curso.
        for solo_antiguos in (True, False):
            if total <= self._max_caracteres:
                break
            limite = self._inicio_protegido_in_lock() if solo_antiguos else max(ultimo_user, 0)
            for i, t in enumerate(self._turnos[:limite]):
                if t.rol == "tool" and not t.metadatos.get("comprimido"):
                    self._comprimir_turno_tool(t)
                    total = sum(x.longitud_caracteres for x in self._turnos)
                    if total <= self._max_caracteres:
                        break

        # Paso 3: descartar vueltas completas respetando los turnos protegidos.
        while total > self._max_caracteres and len(self._turnos) > 2:
            fin = self._fin_primera_vuelta_in_lock()
            if fin >= len(self._turnos) or fin > self._inicio_protegido_in_lock():
                break
            self._descartar_in_lock(fin)
            total = sum(t.longitud_caracteres for t in self._turnos)

        # Red de seguridad: lo protegido solo es desproporcionado -> se sigue descartando por vueltas.
        limite_duro = int(self._max_caracteres * 1.5)
        while total > limite_duro and len(self._turnos) > 2:
            fin = self._fin_primera_vuelta_in_lock()
            fin = fin if fin < len(self._turnos) else 1
            fin = min(fin, len(self._turnos) - 2)
            self._descartar_in_lock(max(fin, 1))
            total = sum(t.longitud_caracteres for t in self._turnos)

        descartados = antes - len(self._turnos)
        if descartados > 0:
            self._descartes_por_recorte.append(descartados)
            print(f"[Memoria RAM: Recorte dinámico -> descartados {descartados} turnos (vuelta completa). Restan {total} chars en buffer]")

    def _descartar_in_lock(self, hasta: int):
        """Descarta los turnos [0:hasta)."""
        del self._turnos[:hasta]
        self._contador_podas += hasta
        self._turnos_descartados += hasta

    def obtener_historial_formateado(
        self,
        proveedor: str = "openai",
        system_prompt: Optional[str] = None,
        incluir_sistema: bool = True,
        limite_turnos: Optional[int] = None
    ) -> List[Any]:
        """
        Exporta el buffer al esquema nativo requerido por cada API.
        Soporta Google GenAI, OpenAI, SambaNova, OpenRouter, GitHub Models, Cohere, Cloudflare, HuggingFace.
        """
        with self._lock:
            self._ultimo_acceso = datetime.now()
            turnos_a_procesar = list(self._turnos)
            if limite_turnos and limite_turnos > 0:
                turnos_a_procesar = turnos_a_procesar[-limite_turnos:]
            # Un historial no puede empezar por la respuesta de alguien que ya no está (asistente/herramienta huérfanos).
            primer_user = next((i for i, t in enumerate(turnos_a_procesar) if t.rol == "user"), None)
            if primer_user:
                turnos_a_procesar = turnos_a_procesar[primer_user:]

            proveedor_limpio = (proveedor or "openai").lower().strip()

            # 1. Adaptador para Google GenAI SDK (types.Content o dicts compatibles)
            if proveedor_limpio in ["gemini", "google", "genai"]:
                formato_gemini = []
                for t in turnos_a_procesar:
                    rol_gemini = "model" if t.rol in ["assistant", "model"] else "user"
                    contenido_texto = t.texto
                    if t.rol == "tool":
                        contenido_texto = f"[Acción ejecutada: {t.texto}]"

                    if genai_types:
                        try:
                            content_obj = genai_types.Content(
                                role=rol_gemini,
                                parts=[genai_types.Part.from_text(text=contenido_texto)]
                            )
                            formato_gemini.append(content_obj)
                            continue
                        except Exception:
                            pass
                    # Fallback a diccionario estructurado
                    formato_gemini.append({
                        "role": rol_gemini,
                        "parts": [{"text": contenido_texto}]
                    })
                return formato_gemini

            # 2. Adaptador estándar OpenAI / Chat Completions
            formato_openai = []
            if incluir_sistema and system_prompt:
                formato_openai.append({
                    "role": "system",
                    "content": system_prompt
                })

            for t in turnos_a_procesar:
                if t.rol == "user":
                    formato_openai.append({"role": "user", "content": t.texto})
                elif t.rol in ["assistant", "model"]:
                    formato_openai.append({"role": "assistant", "content": t.texto})
                elif t.rol == "tool":
                    formato_openai.append({"role": "system", "content": t.texto})
                elif t.rol == "system":
                    formato_openai.append({"role": "system", "content": t.texto})

            return formato_openai

    def guardar_accion_deshacer(self, accion: Optional[Dict[str, Any]]) -> None:
        """Guarda (reemplazando la anterior) la última acción reversible, o None para olvidarla."""
        with self._lock:
            self._accion_deshacer = dict(accion) if accion else None

    def tomar_accion_deshacer(self) -> Optional[Dict[str, Any]]:
        """Devuelve y vacía la última acción reversible (un solo uso)."""
        with self._lock:
            accion, self._accion_deshacer = self._accion_deshacer, None
            return accion

    def hay_accion_deshacer(self) -> bool:
        with self._lock:
            return self._accion_deshacer is not None

    def obtener_ultimos_turnos(self, n: int = 3) -> List[TurnoConversacional]:
        """
        Devuelve una copia de los últimos n turnos conversacionales en RAM de forma thread-safe.
        """
        with self._lock:
            if n <= 0:
                return []
            return list(self._turnos[-n:])

    def limpiar_buffer(self):
        """Libera de forma total y limpia todos los turnos almacenados en memoria RAM."""
        with self._lock:
            cantidad = len(self._turnos)
            self._turnos.clear()
            self._contador_podas = 0
            self._turnos_descartados = 0
            self._descartes_por_recorte = []
            self._accion_deshacer = None
            self._ultimo_acceso = datetime.now()
            print(f"[Memoria RAM: Buffer volátil vaciado completamente ({cantidad} turnos liberados)]")

    def obtener_resumen_sesion(self) -> Dict[str, Any]:
        """Devuelve telemetría y métricas del estado actual de la memoria a corto plazo."""
        with self._lock:
            caracteres = sum(t.longitud_caracteres for t in self._turnos)
            tokens_aprox = caracteres // 4
            turnos_usuario = sum(1 for t in self._turnos if t.rol == "user")
            turnos_asistente = sum(1 for t in self._turnos if t.rol in ["assistant", "model"])
            turnos_herramientas = sum(1 for t in self._turnos if t.rol == "tool")

            herramientas_detalle = []
            for t in self._turnos:
                if t.herramientas:
                    for h in t.herramientas:
                        herramientas_detalle.append(h.get("nombre", "desconocida") if isinstance(h, dict) else "resumen")

            return {
                "turnos_totales": len(self._turnos),
                "turnos_usuario": turnos_usuario,
                "turnos_asistente": turnos_asistente,
                "turnos_herramientas": turnos_herramientas,
                "caracteres_acumulados": caracteres,
                "tokens_estimados": tokens_aprox,
                "max_caracteres_configurados": self._max_caracteres,
                "podas_ejecutadas": self._contador_podas,
                "turnos_descartados": self._turnos_descartados,
                "turnos_descartados_por_vuelta": list(self._descartes_por_recorte),
                "inicio_sesion": self._inicio_sesion.isoformat(),
                "ultimo_acceso": self._ultimo_acceso.isoformat(),
                "herramientas_ejecutadas": herramientas_detalle,
                "estado_ram": "activo" if self._turnos else "vacio"
            }

    def ajustar_limite(self, max_caracteres: int):
        with self._lock:
            self._max_caracteres = max(1000, max_caracteres)
            self._max_tokens_estimados = self._max_caracteres // 4
            self._aplicar_recorte_dinamico_in_lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._turnos)


# Instancia global única para el ciclo de vida de la aplicación en RAM
memoria_activa = BufferMemoriaCortoPlazo()

# Funciones de conveniencia expuestas directamente a nivel de módulo
def agregar_turno_usuario(texto: str, metadatos: Optional[Dict[str, Any]] = None) -> TurnoConversacional:
    return memoria_activa.agregar_turno_usuario(texto, metadatos)

def agregar_turno_asistente(
    texto: str,
    herramientas: Optional[List[Dict[str, Any]]] = None,
    metadatos: Optional[Dict[str, Any]] = None
) -> TurnoConversacional:
    return memoria_activa.agregar_turno_asistente(texto, herramientas, metadatos)

def agregar_resultado_herramienta(
    nombre: str,
    resultado: str,
    args: Optional[Dict[str, Any]] = None,
    metadatos: Optional[Dict[str, Any]] = None
) -> TurnoConversacional:
    return memoria_activa.agregar_resultado_herramienta(nombre, resultado, args, metadatos)

def obtener_historial_formateado(
    proveedor: str = "openai",
    system_prompt: Optional[str] = None,
    incluir_sistema: bool = True,
    limite_turnos: Optional[int] = None
) -> List[Any]:
    return memoria_activa.obtener_historial_formateado(proveedor, system_prompt, incluir_sistema, limite_turnos)

def limpiar_buffer():
    memoria_activa.limpiar_buffer()

def obtener_ultimos_turnos(n: int = 3) -> List[TurnoConversacional]:
    return memoria_activa.obtener_ultimos_turnos(n)

def obtener_resumen_sesion() -> Dict[str, Any]:
    return memoria_activa.obtener_resumen_sesion()

def guardar_accion_deshacer(accion: Optional[Dict[str, Any]]) -> None:
    memoria_activa.guardar_accion_deshacer(accion)

def tomar_accion_deshacer() -> Optional[Dict[str, Any]]:
    return memoria_activa.tomar_accion_deshacer()

def hay_accion_deshacer() -> bool:
    return memoria_activa.hay_accion_deshacer()
