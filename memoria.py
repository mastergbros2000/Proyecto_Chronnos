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
        longitud = len(self.texto)
        if self.herramientas:
            try:
                longitud += len(json.dumps(self.herramientas, ensure_ascii=False))
            except Exception:
                longitud += 100
        return longitud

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

    def _aplicar_recorte_dinamico_in_lock(self):
        """
        Algoritmo de ventana deslizante (Sliding Window):
        Verifica el volumen de caracteres en el buffer y descarta
        los turnos más antiguos preservando al menos los 2 últimos turnos
        para asegurar la coherencia de la conversación inmediata.
        """
        total_chars = sum(t.longitud_caracteres for t in self._turnos)
        while total_chars > self._max_caracteres and len(self._turnos) > 2:
            descartado = self._turnos.pop(0)
            self._contador_podas += 1
            total_chars = sum(t.longitud_caracteres for t in self._turnos)
            print(f"[Memoria RAM: Recorte dinámico ejecutado -> Descartado turno '{descartado.rol}'. Restan {total_chars} chars en buffer]")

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
                        herramientas_detalle.append(h.get("nombre", "desconocida"))

            return {
                "turnos_totales": len(self._turnos),
                "turnos_usuario": turnos_usuario,
                "turnos_asistente": turnos_asistente,
                "turnos_herramientas": turnos_herramientas,
                "caracteres_acumulados": caracteres,
                "tokens_estimados": tokens_aprox,
                "max_caracteres_configurados": self._max_caracteres,
                "podas_ejecutadas": self._contador_podas,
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
