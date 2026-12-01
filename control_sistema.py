import subprocess
import pyautogui
import time
import pyperclip
import webbrowser
import psutil
import os
import ctypes
import threading
import pygetwindow as gw
import win32gui
import win32con
import win32process
import win32service
import wmi
import cpuinfo

PROGRAMAS_DIRECTOS = {
    "bloc de notas": "notepad.exe",
    "notepad": "notepad.exe",
    "calculadora": "calc.exe",
    "paint": "mspaint.exe",
    "cmd": "cmd.exe",
    "terminal": "wt.exe",
    "edge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "explorador": "explorer.exe"
}

def _asegurar_escritorio_interactivo():
    """Garantiza la vinculación a la estación de ventanas interactiva (winsta0/default)."""
    try:
        hwinsta = win32service.OpenWindowStation('winsta0', False, 0x10000000)
        hwinsta.SetProcessWindowStation()
        hdesk = win32service.OpenDesktop('default', 0, False, 0x10000000)
        hdesk.SetThreadDesktop()
    except Exception:
        pass

def _opera_esta_abierto() -> bool:
    for proc in psutil.process_iter(['name']):
        try:
            if proc.info['name'] and 'opera' in proc.info['name'].lower():
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return False

def _traer_al_frente(nombre_app: str) -> bool:
    """Focus Manager: Busca una ventana existente y la trae al frente evitando duplicar procesos."""
    try:
        ventanas = gw.getAllWindows()
        nombre_min = nombre_app.lower().strip()
        for v in ventanas:
            if v.title and nombre_min in v.title.lower():
                try:
                    if v.isMinimized:
                        v.restore()
                    v.activate()
                    time.sleep(0.3)
                    return True
                except Exception as err:
                    print(f"[Focus Manager: Aviso al activar ventana]: {err}")
                    return False
    except Exception as e:
        print(f"[Focus Manager: Error general]: {e}")
    return False

# =========================================================================
# 1. CONCIENCIA SITUACIONAL DE VENTANAS
# =========================================================================

def _es_ventana_valida_barra_tareas(hwnd) -> bool:
    """Filtra ventanas para identificar aplicaciones visibles reales en la barra de tareas."""
    if not win32gui.IsWindowVisible(hwnd):
        return False
    titulo = win32gui.GetWindowText(hwnd).strip()
    if not titulo:
        return False
        
    titulos_excluidos = [
        'program manager', 'settings', 'default ime', 'msctfime ui', 
        'cicero uiwndframe', 'cicerouiwndframe', 'system resource notify window'
    ]
    if titulo.lower() in titulos_excluidos:
        return False
        
    ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
    if ex_style & win32con.WS_EX_TOOLWINDOW:
        return False
        
    owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
    if owner != 0 and not (ex_style & win32con.WS_EX_APPWINDOW):
        return False
        
    # Comprobar si la ventana está oculta por el DWM (UWP / DWMWA_CLOAKED = 14)
    cloaked = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        if cloaked.value != 0:
            return False
    except Exception:
        pass
        
    rect = win32gui.GetWindowRect(hwnd)
    ancho = rect[2] - rect[0]
    alto = rect[3] - rect[1]
    if ancho <= 50 or alto <= 50:
        return False
        
    return True

def listar_ventanas_activas() -> list[dict]:
    """
    Detecta dinámicamente todas las ventanas visibles en la barra de tareas de Windows
    (editores, documentos, navegadores, carpetas, apps nativas o de terceros).
    """
    ventanas = []
    
    def _worker():
        _asegurar_escritorio_interactivo()
        def _callback_enumeracion(hwnd, _):
            if _es_ventana_valida_barra_tareas(hwnd):
                titulo = win32gui.GetWindowText(hwnd).strip()
                rect = win32gui.GetWindowRect(hwnd)
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                nombre_proceso = ""
                try:
                    proc = psutil.Process(pid)
                    nombre_proceso = proc.name()
                except Exception:
                    pass
                    
                es_minimizada = bool(win32gui.IsIconic(hwnd))
                ventanas.append({
                    "hwnd": hwnd,
                    "titulo": titulo,
                    "pid": pid,
                    "proceso": nombre_proceso,
                    "ancho": rect[2] - rect[0],
                    "alto": rect[3] - rect[1],
                    "minimizada": es_minimizada
                })
            return True

        try:
            win32gui.EnumWindows(_callback_enumeracion, None)
        except Exception as e:
            # Fallback seguro con pygetwindow si la enumeración directa encuentra contención
            try:
                for w in gw.getAllWindows():
                    if w.title and w.title.strip() and not w.title.strip().lower() in ['program manager', 'default ime']:
                        if w.width > 50 and w.height > 50:
                            ventanas.append({
                                "hwnd": getattr(w, '_hWnd', 0),
                                "titulo": w.title.strip(),
                                "pid": 0,
                                "proceso": "",
                                "ancho": w.width,
                                "alto": w.height,
                                "minimizada": w.isMinimized
                            })
            except Exception:
                pass

    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=3.0)
    return ventanas

# Alias semántico: listar_ventanas_abiertas = listar_ventanas_activas
listar_ventanas_abiertas = listar_ventanas_activas

def obtener_ventana_activa() -> dict | None:
    """
    Detecta en tiempo real la ventana que tiene el foco de teclado (foreground).
    Retorna título, proceso y PID de la ventana activa, o None si no hay foco válido.
    """
    try:
        def _worker_fg():
            _asegurar_escritorio_interactivo()
            fg_hwnd = win32gui.GetForegroundWindow()
            if fg_hwnd and win32gui.IsWindowVisible(fg_hwnd):
                titulo = win32gui.GetWindowText(fg_hwnd).strip()
                if titulo:
                    _, pid = win32process.GetWindowThreadProcessId(fg_hwnd)
                    nombre_proceso = ""
                    try:
                        proc = psutil.Process(pid)
                        nombre_proceso = proc.name()
                    except Exception:
                        pass
                    result.append({
                        "hwnd": fg_hwnd,
                        "titulo": titulo,
                        "pid": pid,
                        "proceso": nombre_proceso
                    })

        result = []
        t = threading.Thread(target=_worker_fg)
        t.start()
        t.join(timeout=2.0)
        return result[0] if result else None
    except Exception as e:
        print(f"[Ventana Activa: Error]: {e}")
        return None

# =========================================================================
# 2. CONTROL UNIVERSAL Y CIERRE SEGURO "HUMAN-IN-THE-LOOP"
# =========================================================================

def _detectar_dialogo_modal(hwnd_padre: int, pid_padre: int) -> bool:
    """Inspecciona si surgió un diálogo modal hijo de confirmación de guardado."""
    if not win32gui.IsWindow(hwnd_padre):
        return False
        
    # 1. Comprobar GW_ENABLEDPOPUP nativo de Win32
    popup = win32gui.GetWindow(hwnd_padre, win32con.GW_ENABLEDPOPUP)
    if popup and popup != hwnd_padre and win32gui.IsWindowVisible(popup):
        return True
        
    # 2. Comprobar ventana en primer plano si pertenece al mismo proceso o es cuadro de diálogo
    fg_hwnd = win32gui.GetForegroundWindow()
    if fg_hwnd and win32gui.IsWindowVisible(fg_hwnd):
        _, fg_pid = win32process.GetWindowThreadProcessId(fg_hwnd)
        clase = win32gui.GetClassName(fg_hwnd)
        titulo_fg = win32gui.GetWindowText(fg_hwnd).lower()
        palabras_dialogo = ["guardar", "save", "confirmar", "¿desea", "cambios", "bloc de notas", "notepad"]
        if fg_pid == pid_padre or clase == "#32770" or any(p in titulo_fg for p in palabras_dialogo):
            if any(p in titulo_fg for p in palabras_dialogo) or clase == "#32770":
                return True
                
    # 3. Enumerar ventanas asociadas con clase de diálogo #32770
    dialogo_encontrado = False
    def _enum_dialogos(h, _):
        nonlocal dialogo_encontrado
        if win32gui.IsWindowVisible(h):
            _, h_pid = win32process.GetWindowThreadProcessId(h)
            if h_pid == pid_padre and h != hwnd_padre:
                clase_h = win32gui.GetClassName(h)
                titulo_h = win32gui.GetWindowText(h).lower()
                if clase_h == "#32770" or any(p in titulo_h for p in ["guardar", "save", "confirmar"]):
                    dialogo_encontrado = True
        return True
    try:
        win32gui.EnumWindows(_enum_dialogos, None)
    except Exception:
        pass
        
    return dialogo_encontrado

def _ventana_sigue_abierta(hwnd: int) -> bool:
    """True solo si el hwnd existe, es visible y no está oculto por DWM (cloaked).
    Descarta el marco ApplicationFrameHost residual que dejan las apps UWP al cerrarse."""
    if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
        return False
    cloaked = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        if cloaked.value != 0:
            return False
    except OSError as e:
        print(f"[Cierre: DwmGetWindowAttribute no disponible]: {e}")
    return True

def _esperar_cierre_o_dialogo(hwnd: int, pid: int, max_s: float = 2.0, intervalo: float = 0.15) -> str:
    """Polling del mismo hwnd. Devuelve 'cerrada', 'dialogo' (confirmación de guardado) o 'abierta'."""
    limite = time.time() + max_s
    while True:
        if not _ventana_sigue_abierta(hwnd):
            return "cerrada"
        if _detectar_dialogo_modal(hwnd, pid):
            return "dialogo"
        if time.time() >= limite:
            return "abierta"
        time.sleep(intervalo)

# Procesos que NINGUNA herramienta puede cerrar (editor, terminales e intérprete donde corre Chronnos).
PROCESOS_PROTEGIDOS = frozenset({
    "code.exe", "code - insiders.exe", "cursor.exe",
    "windowsterminal.exe", "wt.exe", "openconsole.exe", "conhost.exe",
    "powershell.exe", "pwsh.exe", "cmd.exe",
    "python.exe", "pythonw.exe", "py.exe",
})

def _pids_propios() -> set[int]:
    """PID del proceso de Chronnos y de toda su cadena de procesos padre (terminal, VS Code, etc.)."""
    pids = {os.getpid()}
    try:
        for ancestro in psutil.Process(os.getpid()).parents():
            pids.add(ancestro.pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
        print(f"[Protección de ventanas: no se pudo leer la cadena de padres]: {e}")
    return pids

def _es_ventana_protegida(proceso: str, pid: int) -> bool:
    """True si la ventana pertenece a un proceso protegido o al propio Chronnos (PID o ancestros)."""
    if (proceso or "").lower() in PROCESOS_PROTEGIDOS:
        return True
    return bool(pid) and pid in _pids_propios()

def _mensaje_protegida(titulo: str) -> str:
    return (f"No puedo cerrar '{titulo}': es una ventana protegida (editor, terminal o el propio Chronnos). "
            f"No la he tocado.")

def cerrar_ventana_especifica(nombre_o_patron: str) -> str:
    """
    Cierra de forma segura una ventana coincidente con el nombre o patrón indicado.
    Implementa el protocolo Human-in-the-Loop ante cambios sin guardar.
    Nunca cierra ventanas protegidas (VS Code, terminales, Python, el propio Chronnos).
    """
    patron_min = (nombre_o_patron or "").lower().strip()
    if not patron_min:
        return "¿Qué ventana quieres que cierre?"

    ventanas = listar_ventanas_activas()

    coincidencias = [
        v for v in ventanas
        if patron_min in v["titulo"].lower() or patron_min in v["proceso"].lower()
    ]

    if not coincidencias:
        return f"No se encontró ninguna ventana activa que coincida con '{nombre_o_patron}'."

    target = coincidencias[0]
    hwnd = target["hwnd"]
    titulo = target["titulo"]
    pid = target["pid"]

    if _es_ventana_protegida(target["proceso"], pid):
        return _mensaje_protegida(titulo)

    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.1)
    except Exception:
        pass
        
    # 1. Enviar cierre suave (WM_CLOSE / Alt+F4)
    try:
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    except Exception as e:
        print(f"[Cierre: PostMessage falló, uso Alt+F4]: {e}")
        pyautogui.hotkey('alt', 'f4')

    # 2. Polling: esperar a que la ventana desaparezca o surja un diálogo modal de guardado.
    estado = _esperar_cierre_o_dialogo(hwnd, pid)
    if estado == "cerrada":
        return f"He cerrado la ventana '{titulo}' exitosamente."
    if estado == "dialogo":
        return f"REQUIERE_CONFIRMACION_GUARDADO: La ventana '{titulo}' contiene cambios sin guardar. ¿Deseas Guardar, No guardar / Descartar o Cancelar?"

    # Segundo intento con Alt+F4 solo si el foco está realmente en la ventana objetivo
    # (si SetForegroundWindow falló, Alt+F4 cerraría otra ventana, p. ej. VS Code).
    if win32gui.GetForegroundWindow() != hwnd:
        return f"He enviado la orden de cierre para '{titulo}', pero la ventana sigue abierta."
    pyautogui.hotkey('alt', 'f4')
    estado = _esperar_cierre_o_dialogo(hwnd, pid)
    if estado == "cerrada":
        return f"He cerrado la ventana '{titulo}' exitosamente."
    if estado == "dialogo":
        return f"REQUIERE_CONFIRMACION_GUARDADO: La ventana '{titulo}' contiene cambios sin guardar. ¿Deseas Guardar, No guardar / Descartar o Cancelar?"

    return f"He enviado la orden de cierre para '{titulo}'."

def cerrar_grupo_ventanas(nombre_o_patron: str) -> str:
    """
    Cierra un conjunto de ventanas coincidentes con el patrón (ej. carpetas, bloc de notas, navegadores).
    """
    ventanas = listar_ventanas_activas()
    patron_min = nombre_o_patron.lower().strip()
    
    coincidencias = [
        v for v in ventanas 
        if patron_min in v["titulo"].lower() or patron_min in v["proceso"].lower()
    ]
    
    if not coincidencias:
        return f"No se encontraron ventanas activas que coincidan con '{nombre_o_patron}'."
        
    cerradas = []
    pendientes_confirmacion = []

    candidatas = [v for v in coincidencias if not _es_ventana_protegida(v["proceso"], v["pid"])]
    if not candidatas:
        return _mensaje_protegida(coincidencias[0]["titulo"])

    for v in candidatas:
        res = cerrar_ventana_especifica(v["titulo"])
        if "REQUIERE_CONFIRMACION_GUARDADO" in res:
            pendientes_confirmacion.append(v["titulo"])
            break
        else:
            cerradas.append(v["titulo"])
            
    if pendientes_confirmacion:
        return f"REQUIERE_CONFIRMACION_GUARDADO: La ventana '{pendientes_confirmacion[0]}' requiere confirmación de guardado antes de continuar. (Ventanas cerradas previamente: {len(cerradas)})"
        
    return f"Se han cerrado {len(cerradas)} ventana(s) correspondientes a '{nombre_o_patron}'."

def descartar_cambios_cierre() -> str:
    """Resuelve diálogo modal enviando No guardar / Descartar (Alt + N / N)."""
    time.sleep(0.2)
    pyautogui.hotkey('alt', 'n')
    time.sleep(0.2)
    pyautogui.press('n')
    return "He indicado no guardar los cambios y procedido con el cierre."

def cancelar_cierre() -> str:
    """Cancela el cierre de la ventana enviando Escape."""
    time.sleep(0.2)
    pyautogui.press('escape')
    return "He cancelado el cierre de la ventana."

def guardar_y_cerrar(ruta_o_nombre: str = None) -> str:
    """
    Guarda los cambios y procede con el cierre enviando Enter / Alt + G.
    Si se abre 'Guardar como...', escribe la ruta/nombre con pyperclip y confirma.
    """
    time.sleep(0.2)
    pyautogui.hotkey('alt', 'g')
    time.sleep(0.2)
    pyautogui.press('enter')
    time.sleep(0.5)
    
    if ruta_o_nombre:
        pyperclip.copy(ruta_o_nombre)
        pyautogui.hotkey('ctrl', 'v')
        time.sleep(0.3)
        pyautogui.press('enter')
        time.sleep(0.3)
        
    return "He enviado la orden de guardar y cerrar el documento."

def resolver_confirmacion_cierre(accion: str, ruta_guardado: str = None) -> str:
    """
    Enrutador para resolver el diálogo de confirmación de guardado.
    Acciones soportadas: 'guardar', 'descartar' / 'no guardar', 'cancelar'.
    """
    accion_min = accion.lower().strip()
    if any(k in accion_min for k in ["descartar", "no guardar", "no", "desechar"]):
        return descartar_cambios_cierre()
    elif "cancelar" in accion_min:
        return cancelar_cierre()
    elif "guardar" in accion_min:
        return guardar_y_cerrar(ruta_guardado)
    else:
        return f"Acción de resolución '{accion}' no reconocida. Opciones: Guardar, No guardar o Cancelar."

# =========================================================================
# 3. TELEMETRÍA PROFUNDA DE HARDWARE Y TEMPERATURAS
# =========================================================================

def obtener_especificaciones_hardware() -> str:
    """
    Lee de forma silenciosa especificaciones profundas de hardware usando WMI y py-cpuinfo:
    modelo/frecuencia de CPU, placa madre, velocidad/capacidad de RAM, GPU y discos instalados.
    """
    partes = []
    try:
        # 1. Procesador (CPU)
        cpu_modelo = "Desconocido"
        cpu_frec = ""
        try:
            info_cpu = cpuinfo.get_cpu_info()
            cpu_modelo = info_cpu.get('brand_raw', '') or info_cpu.get('brand', '')
            cpu_frec = info_cpu.get('hz_advertised_friendly', '')
        except Exception:
            pass
            
        c = wmi.WMI()
        if not cpu_modelo or cpu_modelo == "Desconocido":
            for proc in c.Win32_Processor():
                cpu_modelo = proc.Name.strip() if proc.Name else "CPU Genérica"
                if getattr(proc, 'MaxClockSpeed', None):
                    cpu_frec = f"{round(proc.MaxClockSpeed / 1000, 2)} GHz"
                break
                
        partes.append(f"Procesador: {cpu_modelo} ({cpu_frec})" if cpu_frec else f"Procesador: {cpu_modelo}")
        
        # 2. Placa Madre / Sistema
        mb_desc = ""
        for cs in c.Win32_ComputerSystem():
            mb_desc = f"{cs.Manufacturer.strip()} {cs.Model.strip()}"
            break
        for bb in c.Win32_BaseBoard():
            bb_prod = bb.Product.strip() if bb.Product else ""
            if bb_prod and bb_prod not in mb_desc:
                mb_desc += f" (Placa base: {bb_prod})"
            break
        if mb_desc:
            partes.append(f"Equipo/Placa: {mb_desc}")
            
        # 3. Memoria RAM
        modulos_ram = []
        ram_total_gb = 0.0
        for r in c.Win32_PhysicalMemory():
            cap_gb = round(int(r.Capacity) / (1024**3), 1) if r.Capacity else 0.0
            ram_total_gb += cap_gb
            velocidad = f"{r.Speed} MHz" if getattr(r, 'Speed', None) else ""
            modulos_ram.append(f"{cap_gb} GB {velocidad}".strip())
            
        if modulos_ram:
            detalle_modulos = ", ".join(modulos_ram)
            partes.append(f"Memoria RAM: {round(ram_total_gb, 1)} GB instalados ({len(modulos_ram)} módulos: {detalle_modulos})")
            
        # 4. Tarjetas Gráficas (GPU)
        gpus = []
        for g in c.Win32_VideoController():
            nombre_gpu = g.Name.strip() if g.Name else ""
            driver = f"Driver v{g.DriverVersion}" if getattr(g, 'DriverVersion', None) else ""
            if nombre_gpu and "virtual" not in nombre_gpu.lower():
                gpus.append(f"{nombre_gpu} ({driver})".strip())
            elif nombre_gpu:
                gpus.append(nombre_gpu)
        if gpus:
            partes.append(f"Gráficos (GPU): {'; '.join(gpus)}")
            
        # 5. Almacenamiento / Discos Físicos
        discos = []
        for d in c.Win32_DiskDrive():
            modelo_d = d.Model.strip() if d.Model else "Disco Local"
            tam_d = f"{round(int(d.Size) / (1024**3), 1)} GB" if getattr(d, 'Size', None) and d.Size else ""
            tipo_media = getattr(d, 'MediaType', '') or ""
            info_disco = f"{modelo_d} [{tam_d}]".strip()
            if tipo_media:
                info_disco += f" ({tipo_media})"
            discos.append(info_disco)
        if discos:
            partes.append(f"Discos instalados: {'; '.join(discos)}")
            
        return "Especificaciones de Hardware detectadas:\n• " + "\n• ".join(partes)
    except Exception as e:
        print(f"[Hardware: Error al consultar especificaciones]: {e}")
        return f"Error al consultar especificaciones de hardware: {e}"

def consultar_estado_pc() -> str:
    r"""
    Telemetría PC completa: Combina métricas de psutil (CPU%, RAM%, batería, disco)
    con consulta WMI silenciosa a root\LibreHardwareMonitor o root\OpenHardwareMonitor
    para leer temperaturas de CPU, GPU, placa base y ventiladores.
    Si los sensores térmicos están inactivos, devuelve las métricas sin error.
    """
    try:
        uso_cpu = psutil.cpu_percent(interval=0.4)
        memoria = psutil.virtual_memory()
        disco_c = psutil.disk_usage("C:\\")
        
        ram_usada_gb = round(memoria.used / (1024**3), 1)
        ram_total_gb = round(memoria.total / (1024**3), 1)
        disco_libre_gb = round(disco_c.free / (1024**3), 1)
        
        resumen = (
            f"Telemetría del sistema: Uso de CPU al {uso_cpu}%, "
            f"memoria RAM al {memoria.percent}% ({ram_usada_gb} GB de {ram_total_gb} GB), "
            f"espacio libre en disco C: {disco_libre_gb} GB."
        )
        
        bateria = psutil.sensors_battery()
        if bateria is not None:
            estado_bat = "conectado a corriente" if bateria.power_plugged else "usando batería"
            resumen += f" Batería al {int(bateria.percent)}% ({estado_bat})."
            
        # Consulta silenciosa a sensores térmicos vía WMI
        datos_termicos = []
        sensores_activos = False
        try:
            for ns in ['root\\LibreHardwareMonitor', 'root\\OpenHardwareMonitor']:
                try:
                    w_mon = wmi.WMI(namespace=ns)
                    sensores = w_mon.Sensor()
                    if sensores:
                        sensores_activos = True
                        for s in sensores:
                            tipo = getattr(s, 'SensorType', '').lower()
                            nombre_s = getattr(s, 'Name', '')
                            val = getattr(s, 'Value', None)
                            if tipo == 'temperature' and val is not None:
                                datos_termicos.append(f"{nombre_s}: {round(float(val), 1)}°C")
                            elif tipo == 'fan' and val is not None:
                                datos_termicos.append(f"Ventilador {nombre_s}: {int(val)} RPM")
                        break
                except Exception:
                    continue
        except Exception:
            pass
            
        if sensores_activos and datos_termicos:
            resumen += f" Sensores térmicos: {', '.join(datos_termicos[:6])}."
        else:
            resumen += " Sensores térmicos: Inactivos en segundo plano (requiere LibreHardwareMonitor/OpenHardwareMonitor)."
            
        return resumen
    except Exception as e:
        print(f"[Telemetría: Error al consultar estado de la PC]: {e}")
        return "No pude obtener la telemetría del sistema en este momento."

# =========================================================================
# FUNCIONES NATIVAS DE CONTROL DEL SISTEMA (PRESERVADAS)
# =========================================================================

def _esperar_ventana(nombre_app: str, max_s: float = 1.5, intervalo: float = 0.15) -> bool:
    """Espera activamente hasta que aparezca la ventana solicitada o venza max_s."""
    limite = time.time() + max_s
    while time.time() < limite:
        if _traer_al_frente(nombre_app):
            return True
        time.sleep(intervalo)
    return False


def abrir_aplicacion(aplicacion: str) -> str:
    app_min = aplicacion.lower().strip()
    print(f"\n[Sistema: Procesando apertura para '{aplicacion}'...]")
    
    if _traer_al_frente(app_min):
        return f"He traído '{aplicacion}' al frente de tu pantalla."
    
    palabras_configuracion = ["configuracion", "configuración", "ajustes", "settings", "panel de configuracion", "panel de configuración"]
    if any(termino in app_min for termino in palabras_configuracion):
        try:
            subprocess.Popen("start ms-settings:", shell=True)
            _esperar_ventana("configuración", max_s=1.2)
            return "He abierto la Configuración de Windows."
        except Exception as e:
            print(f"[Error al abrir configuración]: {e}")

    if "http://" in app_min or "https://" in app_min or "wikipedia" in app_min:
        url = aplicacion if aplicacion.startswith("http") else f"https://es.wikipedia.org/wiki/{aplicacion.replace('wikipedia', '').strip()}"
        webbrowser.open(url)
        return f"He abierto la página {url} en tu navegador."

    # Enrutamiento Web Inteligente: Detecta menciones a sitios/plataformas web
    # para derivarlos al navegador en lugar del Menú Inicio.
    SITIOS_WEB_CONOCIDOS = {
        "youtube": "https://www.youtube.com",
        "instagram": "https://www.instagram.com",
        "twitter": "https://x.com",
        "x.com": "https://x.com",
        "reddit": "https://www.reddit.com",
        "facebook": "https://www.facebook.com",
        "whatsapp": "https://web.whatsapp.com",
        "whatsapp web": "https://web.whatsapp.com",
        "gmail": "https://mail.google.com",
        "google maps": "https://maps.google.com",
        "spotify": "https://open.spotify.com",
        "twitch": "https://www.twitch.tv",
        "tiktok": "https://www.tiktok.com",
        "linkedin": "https://www.linkedin.com",
        "github": "https://github.com",
        "chatgpt": "https://chat.openai.com",
        "mercado libre": "https://www.mercadolibre.cl",
        "mercadolibre": "https://www.mercadolibre.cl",
        "amazon": "https://www.amazon.com",
        "netflix": "https://www.netflix.com",
        "google drive": "https://drive.google.com",
        "google docs": "https://docs.google.com",
        "discord": "https://discord.com/app",
        "pinterest": "https://www.pinterest.com",
        "notion": "https://www.notion.so",
        "canva": "https://www.canva.com",
    }
    for nombre_sitio, url_sitio in SITIOS_WEB_CONOCIDOS.items():
        if nombre_sitio in app_min:
            webbrowser.open(url_sitio)
            return f"He abierto {nombre_sitio.capitalize()} en tu navegador ({url_sitio})."

    if "opera" in app_min:
        if _opera_esta_abierto():
            if _traer_al_frente("opera"):
                return "Opera GX ya se encontraba abierto y lo traje al frente."
            return "Opera GX ya se encuentra abierto en tu pantalla."
        else:
            perfil_usuario = os.path.expanduser("~")
            ruta_opera = os.path.join(perfil_usuario, r"AppData\Local\Programs\Opera GX\launcher.exe")
            if os.path.exists(ruta_opera):
                subprocess.Popen([ruta_opera])
            else:
                webbrowser.open("https://www.google.com")
            _esperar_ventana("opera", max_s=1.8)
            return "He abierto Opera GX."

    for nombre, ejecutable in PROGRAMAS_DIRECTOS.items():
        if nombre in app_min:
            try:
                subprocess.Popen(ejecutable)
                _esperar_ventana(nombre, max_s=1.2)
                return f"He abierto {aplicacion}."
            except Exception:
                pass

    if any(web_term in app_min for web_term in ["pestaña", "pestana", "chrome", "navegador", "internet"]):
        webbrowser.open("https://www.google.com")
        return "He abierto tu navegador web por defecto."

    pyautogui.press('win')
    time.sleep(0.35)
    pyperclip.copy(aplicacion)
    pyautogui.hotkey('ctrl', 'v')
    time.sleep(0.5)
    pyautogui.press('enter')
    _esperar_ventana(aplicacion, max_s=1.5)
    return f"He intentado abrir {aplicacion}."

def escribir_texto(texto: str) -> str:
    print(f"\n[Sistema: Escribiendo texto en la ventana activa...]")
    obtener_ventana_activa()
    time.sleep(0.15)
    pyperclip.copy(texto)
    pyautogui.hotkey('ctrl', 'v')
    return "He escrito el texto solicitado."

def presionar_tecla(tecla: str) -> str:
    print(f"\n[Sistema: Presionando tecla '{tecla}'...]")
    time.sleep(0.1)
    pyautogui.press(tecla.lower())
    return f"He presionado la tecla {tecla}."

def cerrar_ventana(nombre_ventana: str = None) -> str:
    """
    Cierra la ventana cuyo título o proceso coincida con nombre_ventana (OBLIGATORIO).
    Nunca cierra la ventana activa por defecto: si falta el nombre, devuelve una pregunta.
    """
    if nombre_ventana and nombre_ventana.strip():
        return cerrar_ventana_especifica(nombre_ventana)
    return "¿Qué ventana quieres que cierre?"

def subir_volumen() -> str:
    """Aumenta el volumen general del sistema."""
    try:
        for _ in range(3):
            pyautogui.press('volumeup')
            time.sleep(0.04)
        return "He subido el volumen."
    except Exception as e:
        return f"Error al subir volumen: {e}"

def bajar_volumen() -> str:
    """Disminuye el volumen general del sistema."""
    try:
        for _ in range(3):
            pyautogui.press('volumedown')
            time.sleep(0.04)
        return "He bajado el volumen."
    except Exception as e:
        return f"Error al bajar volumen: {e}"

def silenciar_audio() -> str:
    """Alterna el silencio de audio del sistema."""
    try:
        pyautogui.press('volumemute')
        return "He alternado el estado de silencio del sistema."
    except Exception as e:
        return f"Error al silenciar audio: {e}"

def pausar_multimedia() -> str:
    """Pausa o reanuda la reproducción multimedia activa."""
    try:
        pyautogui.press('playpause')
        return "He alternado la reproducción multimedia."
    except Exception as e:
        return f"Error en control multimedia: {e}"
