import os
os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "hide"

import speech_recognition as sr
import pygame
import io
import asyncio
import edge_tts
import re
import threading
import queue
import time as _time
import math
import struct
import wave

import rutas_voz

pygame.mixer.init()

reproduciendo_audio = False
interrupcion_solicitada = False

# Silencio (s) que cierra una frase en modo comando; evita cortar órdenes como "cierra la calculadora".
PAUSA_COMANDO_S = 1.2

# Imprime el energy_threshold en modo comando (tras calibrar y tras listen) para diagnosticar cortes de frase.
DIAGNOSTICO_AUDIO = True

# Umbral de energía en modo comando relativo al ruido ambiente: clamp(calibrado * FACTOR, MIN, MAX).
FACTOR_UMBRAL = 2.5
UMBRAL_MIN = 400
UMBRAL_MAX = 900

def _crear_chime_wav(frecuencias: list[tuple[float, float]], duracion_total: float = 0.15) -> io.BytesIO:
    """Genera en memoria RAM un micro-buffer WAV senoidal con envolvente suave para chimes en 0 ms."""
    samplerate = 22050
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(samplerate)
        
        n_muestras = int(samplerate * duracion_total)
        muestras = []
        for i in range(n_muestras):
            t = i / samplerate
            envolvente = math.exp(-4.0 * (t / duracion_total))
            muestra = 0.0
            for freq, amp in frecuencias:
                muestra += amp * math.sin(2.0 * math.pi * freq * t)
            muestra = int(max(-32767, min(32767, muestra * envolvente * 16000)))
            muestras.append(struct.pack('<h', muestra))
        wav_file.writeframes(b''.join(muestras))
    buffer.seek(0)
    return buffer

chime_activacion_sound = None
chime_ejecucion_sound = None

try:
    buf_act = _crear_chime_wav([(1046.50, 0.6), (1318.51, 0.4)], duracion_total=0.12)
    chime_activacion_sound = pygame.mixer.Sound(buf_act)
    
    buf_ejec = _crear_chime_wav([(587.33, 0.5), (880.00, 0.5)], duracion_total=0.16)
    chime_ejecucion_sound = pygame.mixer.Sound(buf_ejec)
except Exception as e:
    print(f"[Audio Chimes: Inicialización]: {e}")

def reproducir_chime_activacion():
    """Chime instantáneo en 0 ms al detectar la wake-word 'Chronnos'."""
    if chime_activacion_sound:
        try:
            chime_activacion_sound.play()
        except Exception:
            pass

def reproducir_chime_ejecucion():
    """Chime suave al concluir exitosamente una acción física o herramienta."""
    if chime_ejecucion_sound:
        try:
            chime_ejecucion_sound.play()
        except Exception:
            pass

def restaurar_puntuacion(texto: str) -> str:
    """Restaura puntuación y preguntas preservando límites de palabras."""
    if not texto:
        return ""
    
    texto = texto.strip()
    texto_lower = texto.lower()
    
    ordenes_imperativas = ("abre", "busca", "pon", "escribe", "haz", "reproduce", "cierra", "ejecuta", "inicia")
    es_orden = texto_lower.startswith(ordenes_imperativas)
    
    inicio_pregunta = (
        "qué ", "que ", "cómo ", "como ", "cuál ", "cual ", "cuánto ", "cuanto ",
        "dónde ", "donde ", "quién ", "quien ", "por qué ", "porque ", "puedes ",
        "podrías ", "sabes ", "sería ", "es "
    )
    
    es_pregunta = not es_orden and (
        texto_lower.startswith(inicio_pregunta) or 
        texto_lower.endswith(("?", "cuánto", "cuanto"))
    )
    
    # Inserción segura de comas respetando word boundary \b
    conectores = [r"\bpero\b", r"\bademás\b", r"\bsin embargo\b", r"\bya que\b", r"\bporque\b", r"\baunque\b"]
    for conector in conectores:
        texto = re.sub(rf"(?<!,)\s+({conector})", r", \1", texto, flags=re.IGNORECASE)
        
    texto = texto[0].upper() + texto[1:]
    
    if es_pregunta and not texto.endswith("?"):
        if not texto.startswith("¿"):
            texto = "¿" + texto
        texto = texto.rstrip(".") + "?"
    elif not es_pregunta and not texto.endswith((".", "?", "!")):
        texto += "."
            
    return texto

def limpiar_texto_tts(texto: str) -> str:
    """Quita markdown (**, *, #, viñetas, backticks, enlaces) para que el TTS no lo lea en voz alta.
    Devuelve '' si no queda ninguna letra o número (edge-tts falla con 'No audio was received')."""
    if not texto:
        return ""
    # Red de seguridad: una ruta ABSOLUTA de Windows nunca se lee; se dice la ubicación en lenguaje natural.
    # (Los nombres sueltos con '_' y '.' no se tocan.)
    texto = rutas_voz.reemplazar_rutas_por_voz(texto)
    t = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', texto)          # [texto](url) -> texto
    t = re.sub(r'(?m)^\s*(?:[-*•]|\d+\.)\s+', '', t)             # viñetas / listas numeradas
    t = re.sub(r'(?m)^\s*#+\s*', '', t)                          # encabezados
    t = re.sub(r'[*`#~]+', '', t)                                # énfasis, backticks, almohadillas
    # Guion bajo de énfasis (_cursiva_) solo en los bordes de palabra: los internos (quien_soy.txt, rutas) se conservan.
    # (también se conservan los que siguen a '\', '/' o '.': nombres como C:\...\_prueba_x.txt).
    t = re.sub(r'(?<![\w\\/.])_+|_+(?![\w.])', '', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t if re.search(r'[^\W_]', t) else ""

async def _generar_bytes_voz(texto: str, voz: str = "es-CL-LorenzoNeural", rate: str = "+0%") -> io.BytesIO:
    texto_limpio = limpiar_texto_tts(texto)
    communicate = edge_tts.Communicate(texto_limpio, voz, rate=rate)
    buffer = io.BytesIO()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            buffer.write(chunk["data"])
    buffer.seek(0)
    return buffer

def hablar(texto: str, voz: str = "es-CL-LorenzoNeural", rate: str = None):
    """Sintetiza y reproduce audio con velocidad dinámica. Respuesta completa sin auto-interrupción por altavoces."""
    global reproduciendo_audio, interrupcion_solicitada
    interrupcion_solicitada = False
    
    texto = limpiar_texto_tts(texto)
    if not texto:
        return

    # Escalamiento dinámico: confirmaciones breves más rápidas (+15%), explicaciones a ritmo normal (+0%)
    if rate is None:
        rate = "+15%" if len(texto.split()) <= 7 else "+0%"

    print(f"Chronnos: {texto}")
    buffer_audio = None
    
    try:
        buffer_audio = asyncio.run(_generar_bytes_voz(texto, voz, rate=rate))
        
        pygame.mixer.music.load(buffer_audio)
        pygame.mixer.music.play()
        reproduciendo_audio = True
        
        # Reproducción completa sin cortes de altavoces
        while pygame.mixer.music.get_busy():
            if interrupcion_solicitada:
                pygame.mixer.music.stop()
                break
            pygame.time.wait(25)
            
    except Exception as e:
        print(f"[Error de Voz TTS]: {e}")
    finally:
        reproduciendo_audio = False
        try:
            pygame.mixer.music.stop()
            pygame.mixer.music.unload()
        except Exception:
            pass
        if buffer_audio:
            try:
                buffer_audio.close()
            except Exception:
                pass

def hablar_stream(iterador_oraciones, voz: str = "es-CL-LorenzoNeural"):
    """
    Reproduce oraciones en streaming con latencia mínima.
    Consume un iterador/generador de cadenas de texto (oraciones completas),
    sintetiza cada una con edge-tts y la reproduce en cuanto esté lista.
    El audio de la oración N+1 se prepara en un hilo de prefetch mientras
    se reproduce la oración N, eliminando el tiempo muerto entre frases.
    Respuestas completas sin auto-interrupción por altavoces.
    """
    global reproduciendo_audio, interrupcion_solicitada
    interrupcion_solicitada = False

    cola_buffers: queue.Queue = queue.Queue(maxsize=2)  # prefetch de máximo 2 oraciones adelante
    SENTINEL = object()

    def _sintetizar_worker():
        """Hilo productor: convierte cada oración a bytes MP3 y los encola."""
        try:
            for oracion in iterador_oraciones:
                oracion = limpiar_texto_tts(oracion)
                if not oracion:
                    continue
                if interrupcion_solicitada:
                    break
                try:
                    buf = asyncio.run(_generar_bytes_voz(oracion, voz))
                    while not interrupcion_solicitada:
                        try:
                            cola_buffers.put((oracion, buf), timeout=0.2)
                            break
                        except queue.Full:
                            continue
                    if interrupcion_solicitada:
                        try:
                            buf.close()
                        except Exception:
                            pass
                        break
                except Exception as e:
                    print(f"[Hablar Stream: Error al sintetizar '{oracion[:40]}': {e}]")
        finally:
            while True:
                try:
                    cola_buffers.put(SENTINEL, timeout=0.2)
                    break
                except queue.Full:
                    if interrupcion_solicitada:
                        break

    hilo_sintetizador = threading.Thread(target=_sintetizar_worker, daemon=True)
    hilo_sintetizador.start()

    reproduciendo_audio = True
    buffer_actual = None

    try:
        while True:
            if interrupcion_solicitada:
                pygame.mixer.music.stop()
                break

            item = cola_buffers.get()
            if item is SENTINEL:
                break

            oracion_texto, buffer_actual = item
            print(f"Chronnos: {oracion_texto}")

            try:
                pygame.mixer.music.load(buffer_actual)
                pygame.mixer.music.play()

                while pygame.mixer.music.get_busy():
                    if interrupcion_solicitada:
                        pygame.mixer.music.stop()
                        break
                    pygame.time.wait(25)

            except Exception as e:
                print(f"[Hablar Stream: Error al reproducir: {e}]")
            finally:
                try:
                    pygame.mixer.music.unload()
                except Exception:
                    pass
                try:
                    buffer_actual.close()
                except Exception:
                    pass
                buffer_actual = None

    except Exception as e:
        print(f"[Error en hablar_stream: {e}]")
    finally:
        reproduciendo_audio = False
        try:
            pygame.mixer.music.stop()
            pygame.mixer.music.unload()
        except Exception:
            pass
        # Drenar buffers pendientes y cerrar hilo productor limpiamente
        while not cola_buffers.empty():
            try:
                pendiente = cola_buffers.get_nowait()
                if pendiente is not SENTINEL and isinstance(pendiente, tuple):
                    _, buf_pend = pendiente
                    if buf_pend is not None:
                        buf_pend.close()
            except Exception:
                break
        if hilo_sintetizador.is_alive():
            hilo_sintetizador.join(timeout=0.5)

def detener_habla():
    global interrupcion_solicitada
    interrupcion_solicitada = True
    try:
        pygame.mixer.music.stop()
        pygame.mixer.music.unload()
    except Exception:
        pass

def escuchar(silencioso=False, es_wake_word=False) -> str | None:
    """Captura audio del micrófono bifurcando configuración entre Modo Reposo y Modo Comando Activo."""
    try:
        reconocedor = sr.Recognizer()
        
        with sr.Microphone() as fuente:
            if silencioso or es_wake_word:
                # 1. Modo Reposo: sin recalibración ambiental, umbral estático de 300 y tiempos rápidos
                reconocedor.dynamic_energy_threshold = False
                reconocedor.energy_threshold = 300
                reconocedor.pause_threshold = 0.45
                reconocedor.non_speaking_duration = 0.2
                timeout_escucha = 2.0
                limite_tiempo_frase = 3.0
            else:
                # 2. Modo Comando Activo: recalibración breve de 0.2s, dynamic activo y umbral anti-eco 1200
                reconocedor.adjust_for_ambient_noise(fuente, duration=0.2)
                umbral_calibrado = reconocedor.energy_threshold
                reconocedor.dynamic_energy_threshold = True
                reconocedor.energy_threshold = max(UMBRAL_MIN, min(UMBRAL_MAX, umbral_calibrado * FACTOR_UMBRAL))
                if DIAGNOSTICO_AUDIO:
                    print(f"[Diagnóstico audio] umbral tras adjust_for_ambient_noise={umbral_calibrado:.0f}, "
                          f"umbral aplicado={reconocedor.energy_threshold:.0f}, pausa={PAUSA_COMANDO_S}s")
                reconocedor.pause_threshold = PAUSA_COMANDO_S
                reconocedor.non_speaking_duration = 0.5
                timeout_escucha = 5.0
                limite_tiempo_frase = 10.0
                print("\n[Escuchando... Ya puedes hablar]")
            
            try:
                audio = reconocedor.listen(fuente, timeout=timeout_escucha, phrase_time_limit=limite_tiempo_frase)
                if DIAGNOSTICO_AUDIO and not (silencioso or es_wake_word):
                    dur_s = len(audio.frame_data) / (audio.sample_rate * audio.sample_width)
                    print(f"[Diagnóstico audio] umbral tras listen={reconocedor.energy_threshold:.0f}, "
                          f"audio capturado={dur_s:.2f}s")
                texto_bruto = reconocedor.recognize_google(audio, language="es-ES")
                texto_procesado = restaurar_puntuacion(texto_bruto)
                
                if not silencioso and texto_procesado:
                    print(f"Tú: {texto_procesado}")
                    
                return texto_procesado
                
            except (sr.WaitTimeoutError, sr.UnknownValueError):
                return None
            except sr.RequestError as e:
                print(f"[Audio: Error de conexión en servicio de voz]: {e}")
                return None
    except Exception as hardware_err:
        # Re-bind autónomo ante desconexiones de hardware o micro Bluetooth/USB
        print(f"[Audio: Alerta de hardware en micrófono, re-intentando enlace]: {hardware_err}")
        _time.sleep(0.4)
        return None
