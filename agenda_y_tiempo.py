import os
import json
import time
import asyncio
import requests
import threading
from datetime import datetime, timedelta

DIRECTORIO_ACTUAL = os.path.dirname(os.path.abspath(__file__))
ARCHIVO_AGENDA = os.path.join(DIRECTORIO_ACTUAL, "agenda.json")
ARCHIVO_PERFIL = os.path.join(DIRECTORIO_ACTUAL, "perfil_usuario.json")
funcion_hablar_callback = None

# Anclaje local por defecto (Escalón 3) — Villa Alemana, Valparaíso, Chile
_UBICACION_ANCLAJE_DEFAULT = {
    "ciudad": "Villa Alemana",
    "region": "Valparaíso",
    "pais": "Chile",
    "lat": -33.0458,
    "lon": -71.3733,
    "fuente": "Anclaje Local"
}

def registrar_callback_voz(funcion_hablar):
    global funcion_hablar_callback
    funcion_hablar_callback = funcion_hablar

def obtener_fecha_y_hora_actual() -> str:
    ahora = datetime.now()
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    meses = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
    dia_semana = dias[ahora.weekday()]
    mes = meses[ahora.month - 1]
    return f"Hoy es {dia_semana} {ahora.day} de {mes} de {ahora.year}, y son las {ahora.strftime('%H:%M')}."

# =========================================================================
# GEOLOCALIZACIÓN HÍBRIDA DE ALTA PRECISIÓN EN 3 ESCALONES
# =========================================================================

def _escalon1_windows_geolocation() -> dict | None:
    """
    Escalón 1 (Prioridad Máxima): API Nativa de Windows Geolocation.
    Usa el runtime nativo winrt para obtener coordenadas trianguladas por hardware/Wi-Fi.
    Retorna dict con lat, lon, precision_metros, fuente o None si falla/no permitido.
    """
    try:
        import winrt.windows.devices.geolocation as geolocation

        async def _obtener_posicion_async():
            locator = geolocation.Geolocator()
            locator.desired_accuracy = geolocation.PositionAccuracy.HIGH
            position = await locator.get_geoposition_async()
            coord = position.coordinate
            return {
                "lat": coord.point.position.latitude,
                "lon": coord.point.position.longitude,
                "precision_metros": coord.accuracy if coord.accuracy else None,
                "fuente": "Windows Geolocation API"
            }

        resultado = [None]
        excepcion = [None]

        def _run_in_thread():
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                resultado[0] = loop.run_until_complete(asyncio.wait_for(_obtener_posicion_async(), timeout=5.0))
                loop.close()
            except Exception as e:
                excepcion[0] = e

        hilo = threading.Thread(target=_run_in_thread, daemon=True)
        hilo.start()
        hilo.join(timeout=6.0)

        if resultado[0]:
            print(f"[Geolocalización: Escalón 1 (Windows API) → lat={resultado[0]['lat']:.4f}, lon={resultado[0]['lon']:.4f}, precisión={resultado[0].get('precision_metros')}m]")
            return resultado[0]
        if excepcion[0]:
            print(f"[Geolocalización: Escalón 1 (Windows API) no disponible → {excepcion[0]}]")
        return None

    except ImportError:
        print("[Geolocalización: Escalón 1 omitido — módulo 'winrt' no disponible en el entorno]")
        return None
    except Exception as e:
        print(f"[Geolocalización: Escalón 1 falló → {e}]")
        return None

def _escalon2_ip_geolocation() -> dict | None:
    """
    Escalón 2 (Respaldo Dinámico por Red): Consulta ip-api.com con timeout de 4s.
    Retorna dict con ciudad, region, pais, lat, lon, fuente o None.
    """
    try:
        res = requests.get("http://ip-api.com/json/", timeout=4).json()
        if res.get("status") == "success":
            datos = {
                "ciudad": res.get("city", "Desconocida"),
                "region": res.get("regionName", ""),
                "pais": res.get("country", "Desconocido"),
                "lat": res.get("lat", 0.0),
                "lon": res.get("lon", 0.0),
                "fuente": "IP Geolocation"
            }
            print(f"[Geolocalización: Escalón 2 (IP-API) → {datos['ciudad']}, {datos['pais']} ({datos['lat']:.4f}, {datos['lon']:.4f})]")
            return datos
    except requests.exceptions.Timeout:
        print("[Geolocalización: Escalón 2 (IP-API) → Timeout de 4s superado]")
    except requests.exceptions.ConnectionError:
        print("[Geolocalización: Escalón 2 (IP-API) → Sin conexión a Internet]")
    except Exception as e:
        print(f"[Geolocalización: Escalón 2 (IP-API) falló → {e}]")
    return None

def _escalon3_anclaje_local() -> dict:
    """
    Escalón 3 (Anclaje Local Persistente): Lee de perfil_usuario.json o usa default.
    Siempre retorna un dict válido con coordenadas garantizadas.
    """
    if os.path.exists(ARCHIVO_PERFIL):
        try:
            with open(ARCHIVO_PERFIL, "r", encoding="utf-8") as f:
                perfil = json.load(f)
            if perfil.get("lat") and perfil.get("lon"):
                perfil["fuente"] = perfil.get("fuente", "Anclaje Local (Perfil)")
                print(f"[Geolocalización: Escalón 3 (Perfil local) → {perfil.get('ciudad', '?')}, lat={perfil['lat']}, lon={perfil['lon']}]")
                return perfil
        except (json.JSONDecodeError, KeyError) as e:
            print(f"[Geolocalización: Escalón 3 — Error al leer perfil_usuario.json: {e}]")

    print(f"[Geolocalización: Escalón 3 (Anclaje default) → {_UBICACION_ANCLAJE_DEFAULT['ciudad']}, {_UBICACION_ANCLAJE_DEFAULT['pais']}]")
    return dict(_UBICACION_ANCLAJE_DEFAULT)

def obtener_ubicacion_actual() -> dict:
    """
    Geolocalización Híbrida de Alta Precisión en 3 Escalones con fallback silencioso:
      1. Windows Geolocation API (hardware/Wi-Fi, coords exactas)
      2. IP-API (red, ciudad aproximada)
      3. Anclaje Local Persistente (perfil_usuario.json o default)
    Si el Escalón 1 obtiene coordenadas exactas, complementa con el nombre de ciudad del Escalón 2.
    """
    win_geo = _escalon1_windows_geolocation()
    ip_geo = _escalon2_ip_geolocation()

    if win_geo:
        resultado = {
            "lat": win_geo["lat"],
            "lon": win_geo["lon"],
            "precision_metros": win_geo.get("precision_metros"),
            "fuente": win_geo["fuente"]
        }
        if ip_geo:
            resultado["ciudad"] = ip_geo.get("ciudad", "Desconocida")
            resultado["region"] = ip_geo.get("region", "")
            resultado["pais"] = ip_geo.get("pais", "Desconocido")
        else:
            anclaje = _escalon3_anclaje_local()
            resultado["ciudad"] = anclaje.get("ciudad", "Desconocida")
            resultado["region"] = anclaje.get("region", "")
            resultado["pais"] = anclaje.get("pais", "Desconocido")
        return resultado

    if ip_geo:
        return ip_geo

    return _escalon3_anclaje_local()

def consultar_clima(dias_adelante: int = 0) -> str:
    ubicacion = obtener_ubicacion_actual()
    if ubicacion["lat"] == 0.0:
        return "No pude determinar tu ubicación actual para consultar el clima."

    try:
        url = f"https://api.open-meteo.com/v1/forecast?latitude={ubicacion['lat']}&longitude={ubicacion['lon']}&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&current_weather=true&timezone=auto"
        datos = requests.get(url, timeout=5).json()
        ciudad = ubicacion["ciudad"]
        
        if dias_adelante == 0:
            actual = datos.get("current_weather", {})
            temp = actual.get("temperature")
            if temp is not None:
                return f"En {ciudad} la temperatura actual es de {temp}°C."
        else:
            diario = datos.get("daily", {})
            if len(diario.get("time", [])) > dias_adelante:
                t_max = diario["temperature_2m_max"][dias_adelante]
                t_min = diario["temperature_2m_min"][dias_adelante]
                prob_lluvia = diario["precipitation_probability_max"][dias_adelante]
                etiqueta_dia = "mañana" if dias_adelante == 1 else f"en {dias_adelante} días"
                return f"El pronóstico para {etiqueta_dia} en {ciudad} indica una temperatura máxima de {t_max}°C, mínima de {t_min}°C y {prob_lluvia}% de probabilidad de lluvia."
    except Exception as e:
        print(f"[Error Clima: {e}]")
        
    return "Ocurrió un error al consultar el servicio meteorológico."

def _ejecutar_alerta_temporizador(minutos: float, motivo: str):
    time.sleep(minutos * 60)
    mensaje = f"¡Atención! Ha finalizado el temporizador de {minutos} minutos para: {motivo}."
    print(f"\n🔔 [SISTEMA TEMPORIZADOR]: {mensaje}")
    if funcion_hablar_callback:
        funcion_hablar_callback(mensaje)

def establecer_temporizador(minutos: float, motivo: str = "Temporizador") -> str:
    hilo = threading.Thread(target=_ejecutar_alerta_temporizador, args=(minutos, motivo), daemon=True)
    hilo.start()
    return f"Temporizador programado para {minutos} minutos ({motivo})."

def _cargar_agenda() -> list:
    if os.path.exists(ARCHIVO_AGENDA):
        try:
            with open(ARCHIVO_AGENDA, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def _guardar_agenda(agenda: list):
    with open(ARCHIVO_AGENDA, "w", encoding="utf-8") as f:
        json.dump(agenda, f, ensure_ascii=False, indent=2)

def _programar_alarma_evento(evento: dict):
    try:
        fecha_evento = datetime.strptime(f"{evento['fecha']} {evento['hora']}", "%Y-%m-%d %H:%M")
        segundos_restantes = (fecha_evento - datetime.now()).total_seconds()
        
        if segundos_restantes > 0:
            def _alerta():
                time.sleep(segundos_restantes)
                mensaje = f"Recordatorio: Tienes programado '{evento['titulo']}' a esta hora ({evento['hora']})."
                print(f"\n📅 [SISTEMA AGENDA]: {mensaje}")
                if funcion_hablar_callback:
                    funcion_hablar_callback(mensaje)
                    
            threading.Thread(target=_alerta, daemon=True).start()
    except Exception as e:
        print(f"[Error programando alarma de agenda: {e}]")

def agendar_evento(titulo: str, fecha: str, hora: str) -> str:
    ahora = datetime.now()
    if fecha.lower() == "hoy":
        fecha_str = ahora.strftime("%Y-%m-%d")
    elif fecha.lower() == "mañana":
        fecha_str = (ahora + timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        fecha_str = fecha

    nuevo_evento = {"titulo": titulo, "fecha": fecha_str, "hora": hora}
    agenda = _cargar_agenda()
    agenda.append(nuevo_evento)
    _guardar_agenda(agenda)
    _programar_alarma_evento(nuevo_evento)
    return f"He guardado en tu agenda '{titulo}' para el {fecha_str} a las {hora}."

def consultar_agenda(fecha_busqueda: str = "hoy") -> str:
    ahora = datetime.now()
    if fecha_busqueda.lower() == "hoy":
        fecha_target = ahora.strftime("%Y-%m-%d")
    elif fecha_busqueda.lower() == "mañana":
        fecha_target = (ahora + timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        fecha_target = fecha_busqueda

    agenda = _cargar_agenda()
    eventos_dia = [e for e in agenda if e.get("fecha") == fecha_target]
    if not eventos_dia:
        return f"No tienes ningún compromiso ni recordatorio agendado para {fecha_busqueda}."
    
    res = f"Eventos en tu agenda para {fecha_busqueda}:\n"
    for e in eventos_dia:
        res += f"- {e['hora']}: {e['titulo']}\n"
    return res

def cargar_y_reprogramar_recordatorios_existentes():
    agenda = _cargar_agenda()
    ahora = datetime.now()
    for e in agenda:
        try:
            f_evt = datetime.strptime(f"{e['fecha']} {e['hora']}", "%Y-%m-%d %H:%M")
            if f_evt > ahora:
                _programar_alarma_evento(e)
        except Exception:
            pass
