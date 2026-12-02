import subprocess
import pyautogui
import time
import pyperclip
import webbrowser
import psutil
import os
import ctypes
import threading
import re
import unicodedata
import pywintypes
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
    # La propia ventana objetivo NO cuenta: su título ("*Sin título: Bloc de notas") contiene "bloc de notas"
    # y daba un falso positivo inmediato, antes de que el diálogo existiera (carrera tras WM_CLOSE).
    fg_hwnd = win32gui.GetForegroundWindow()
    if fg_hwnd and fg_hwnd != hwnd_padre and win32gui.IsWindowVisible(fg_hwnd):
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
        _fijar_pendiente(hwnd, pid, titulo)
        return f"REQUIERE_CONFIRMACION_GUARDADO: La ventana '{titulo}' contiene cambios sin guardar. {PREGUNTA_GUARDADO}"

    # Segundo intento con Alt+F4 solo si el foco está realmente en la ventana objetivo
    # (si SetForegroundWindow falló, Alt+F4 cerraría otra ventana, p. ej. VS Code).
    if win32gui.GetForegroundWindow() != hwnd:
        return f"He enviado la orden de cierre para '{titulo}', pero la ventana sigue abierta."
    pyautogui.hotkey('alt', 'f4')
    estado = _esperar_cierre_o_dialogo(hwnd, pid)
    if estado == "cerrada":
        return f"He cerrado la ventana '{titulo}' exitosamente."
    if estado == "dialogo":
        _fijar_pendiente(hwnd, pid, titulo)
        return f"REQUIERE_CONFIRMACION_GUARDADO: La ventana '{titulo}' contiene cambios sin guardar. {PREGUNTA_GUARDADO}"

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

# -------------------------------------------------------------------------
# Resolución de la confirmación de guardado SIN TECLADO: se localiza el diálogo
# (#32770) de la ventana objetivo y se pulsa el botón con BM_CLICK. Si no se
# encuentra el diálogo o el botón, se informa y NO se pulsa ninguna tecla.
# -------------------------------------------------------------------------

# Pregunta de confirmación: sin '/' ni paréntesis (el TTS lee la barra como «barra diagonal»).
PREGUNTA_GUARDADO = "¿Quieres guardar los cambios, descartarlos o cancelar?"

_ESTADO_LOCK = threading.Lock()
_CIERRE_PENDIENTE: dict | None = None   # {hwnd, pid, titulo, fase: 'confirmar'|'nombre', dialogo, ts}
_ULTIMA_RUTA_GUARDADA = ""
_PENDIENTE_TTL_S = 180

_BOTONES = {
    "guardar": {"guardar", "save", "si", "yes"},
    "descartar": {"no guardar", "don't save", "dont save", "discard", "no"},
    "cancelar": {"cancelar", "cancel"},
    "rechazar": {"no", "cancelar", "cancel"},   # 'Confirmar Guardar como' (¿reemplazar?): se responde No
}

# Cada mensaje de error con la confirmación aún abierta repite la pregunta: así el enrutador de cerebro.py
# (que exige esas frases en el último turno del asistente) sigue interpretando la siguiente respuesta del usuario.
_SUFIJO_PENDIENTE = {
    "confirmar": f" Sigue pendiente: {PREGUNTA_GUARDADO}",
    "nombre": " Sigue pendiente: ¿con qué nombre lo guardo?",
}

def _sufijo(pend: dict | None) -> str:
    return _SUFIJO_PENDIENTE.get((pend or {}).get("fase", ""), "")

def _norm_boton(texto: str) -> str:
    """Texto de botón normalizado: sin '&' (atajo), sin tildes, minúsculas."""
    t = (texto or "").replace("&", "").replace("’", "'").strip().lower()
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")

def _fijar_pendiente(hwnd: int, pid: int, titulo: str, fase: str = "confirmar", dialogo: int = 0, carpeta: str = ""):
    global _CIERRE_PENDIENTE
    with _ESTADO_LOCK:
        _CIERRE_PENDIENTE = {"hwnd": hwnd, "pid": pid, "titulo": titulo,
                             "fase": fase, "dialogo": dialogo, "carpeta": carpeta, "ts": time.time()}

def _leer_pendiente() -> dict | None:
    with _ESTADO_LOCK:
        p = _CIERRE_PENDIENTE
        if p and time.time() - p["ts"] > _PENDIENTE_TTL_S:
            return None
        return dict(p) if p else None

def _limpiar_pendiente():
    global _CIERRE_PENDIENTE
    with _ESTADO_LOCK:
        _CIERRE_PENDIENTE = None

def estado_guardado_pendiente() -> str | None:
    """'confirmar' (esperando Guardar/No guardar/Cancelar), 'nombre' (esperando nombre/carpeta) o None."""
    p = _leer_pendiente()
    return p["fase"] if p else None

def pendiente_obsoleto() -> str | None:
    """Si hay un guardado pendiente pero su ventana ya no existe, descarta ese estado y devuelve el aviso
    para el usuario (None si no hay pendiente o sigue siendo válido)."""
    pend = _leer_pendiente()
    if not pend or _ventana_sigue_abierta(pend["hwnd"]):
        return None
    _limpiar_pendiente()
    return (f"'{pend['titulo']}' ya no está abierta, así que no queda nada pendiente de guardar o descartar. "
            f"¿Qué necesitas ahora?")

MAX_FRASES_NO_ENTENDIDAS = 2

def registrar_frase_no_entendida() -> int:
    """Cuenta una frase del usuario que no se entendió como guardar/descartar/cancelar con el guardado pendiente.
    Devuelve cuántas van seguidas (0 si no hay pendiente). El contador vive en el propio pendiente: se reinicia
    al crear/actualizar el estado, al entenderse una frase o al limpiarlo."""
    with _ESTADO_LOCK:
        if not _CIERRE_PENDIENTE:
            return 0
        _CIERRE_PENDIENTE["no_entendidas"] = _CIERRE_PENDIENTE.get("no_entendidas", 0) + 1
        return _CIERRE_PENDIENTE["no_entendidas"]

def reiniciar_frases_no_entendidas():
    with _ESTADO_LOCK:
        if _CIERRE_PENDIENTE:
            _CIERRE_PENDIENTE["no_entendidas"] = 0

def cancelar_pendiente_por_orden() -> str | None:
    """Cancela el guardado pendiente sin perder datos: pulsa 'Cancelar' (BM_CLICK, sin teclado) si hay diálogo
    —el documento sigue abierto— y limpia SIEMPRE el estado, aunque falle el clic, para que nada quede atrapado.
    La usan el cierre automático por frases no entendidas y las órdenes de apagado/reposo. None si no había nada."""
    if not _leer_pendiente():
        return None
    try:
        return cancelar_cierre()
    finally:
        _limpiar_pendiente()

def cancelar_cierre_automatico() -> str:
    """Cierre automático tras MAX_FRASES_NO_ENTENDIDAS frases seguidas sin entender: cancela y avisa."""
    resultado = cancelar_pendiente_por_orden() or ""
    if "no respondió" in resultado or "No encontré el botón" in resultado or "No encuentro" in resultado:
        return "Cancelé el cierre, el documento sigue abierto, pero el diálogo sigue en pantalla: ciérralo tú."
    return "Cancelé el cierre, el documento sigue abierto."

def obtener_ultima_ruta_guardada() -> str:
    """Última ruta completa donde Chronnos guardó un documento ('' si ninguna)."""
    return _ULTIMA_RUTA_GUARDADA

def _esperar(condicion, max_s: float = 2.0, intervalo: float = 0.1) -> bool:
    limite = time.time() + max_s
    while time.time() < limite:
        if condicion():
            return True
        time.sleep(intervalo)
    return bool(condicion())

def _visible(h: int) -> bool:
    return bool(h) and win32gui.IsWindow(h) and bool(win32gui.IsWindowVisible(h))

def _hijos_clase(dialogo: int, clase: str) -> list[tuple[int, str]]:
    """Controles hijos (recursivo) de una clase dada: [(hwnd, texto_normalizado)]."""
    res = []
    def _cb(h, _):
        try:
            if win32gui.GetClassName(h).lower() == clase.lower():
                res.append((h, _norm_boton(win32gui.GetWindowText(h))))
        except win32gui.error:
            pass
        return True
    try:
        win32gui.EnumChildWindows(dialogo, _cb, None)
    except win32gui.error as e:
        print(f"[Diálogo: error al enumerar controles]: {e}")
    return res

def _dialogos_del_proceso(pid: int, excluir=()) -> list[int]:
    """Diálogos #32770 visibles del proceso indicado."""
    res = []
    def _cb(h, _):
        try:
            if h not in excluir and win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == "#32770":
                _, hp = win32process.GetWindowThreadProcessId(h)
                if hp == pid:
                    res.append(h)
        except win32gui.error:
            pass
        return True
    try:
        win32gui.EnumWindows(_cb, None)
    except win32gui.error as e:
        print(f"[Diálogo: error al enumerar ventanas]: {e}")
    return res

def _buscar_dialogo_guardado(hwnd: int, pid: int) -> int:
    """Diálogo de confirmación hijo de la ventana objetivo (popup modal o #32770 del mismo proceso). 0 si no hay."""
    if win32gui.IsWindow(hwnd):
        popup = win32gui.GetWindow(hwnd, win32con.GW_ENABLEDPOPUP)
        if popup and popup != hwnd and win32gui.IsWindowVisible(popup):
            return popup
    for d in _dialogos_del_proceso(pid):
        if _hijos_clase(d, "Button"):
            return d
    return 0

_ESPERA_DIALOGO_S = 3.0
_EM_GETMODIFY = 0x00B8

def _esperar_dialogo(hwnd: int, pid: int, max_s: float = _ESPERA_DIALOGO_S, intervalo: float = 0.1) -> int:
    """Espera hasta max_s a que exista el diálogo de confirmación (WM_CLOSE es asíncrono). 0 si no aparece."""
    limite = time.time() + max_s
    while True:
        dlg = _buscar_dialogo_guardado(hwnd, pid)
        if dlg:
            return dlg
        if time.time() >= limite or not win32gui.IsWindow(hwnd):
            return 0
        time.sleep(intervalo)

def _tiene_cambios_sin_guardar(hwnd: int) -> bool:
    """True si la ventana indica cambios sin guardar: título con '*' inicial (Bloc de notas) o control de edición
    con el indicador de modificado (EM_GETMODIFY). Solo lectura, no envía nada que cambie el documento."""
    if not _ventana_sigue_abierta(hwnd):
        return False
    if (win32gui.GetWindowText(hwnd) or "").lstrip().startswith("*"):
        return True
    for clase in ("Edit", "RichEdit20W", "RichEdit50W"):
        for h, _ in _hijos_clase(hwnd, clase):
            try:
                if win32gui.SendMessage(h, _EM_GETMODIFY, 0, 0):
                    return True
            except win32gui.error as e:
                print(f"[Cierre: no pude consultar el indicador de modificado]: {e}")
    return False

def _pulsar_boton(dialogo: int, clave: str) -> str:
    """Pulsa con BM_CLICK el botón de la acción. Devuelve 'ok' | 'sin_boton' | 'sin_efecto'. Nunca usa teclado."""
    variantes = _BOTONES[clave]
    btn = next((h for h, t in _hijos_clase(dialogo, "Button") if t in variantes), 0)
    if not btn:
        return "sin_boton"
    win32gui.PostMessage(btn, win32con.BM_CLICK, 0, 0)
    return "ok" if _esperar(lambda: not _visible(dialogo), 2.0) else "sin_efecto"

def _actuar_en_dialogo(clave: str):
    """Localiza el diálogo pendiente y pulsa el botón. Devuelve (pendiente, mensaje_de_error|None)."""
    pend = _leer_pendiente()
    if not pend:
        return None, "No hay ninguna confirmación de guardado pendiente. No he pulsado nada."
    hwnd, pid, titulo, sfx = pend["hwnd"], pend["pid"], pend["titulo"], _sufijo(pend)
    # 1) Esperar hasta ~3 s al diálogo: WM_CLOSE es asíncrono y la respuesta del usuario puede llegar enseguida.
    dlg = pend["dialogo"] if _visible(pend.get("dialogo", 0)) else _esperar_dialogo(hwnd, pid)
    if not dlg:
        if not _ventana_sigue_abierta(hwnd):
            _limpiar_pendiente()
            return pend, f"'{titulo}' ya no está abierta. No he pulsado nada."
        if clave == "cancelar":
            # Cancelar sin diálogo: no hay nada que cancelar y NO se envía nada a la ventana.
            _limpiar_pendiente()
            pend["sin_dialogo"] = True
            return pend, None
        # 2) Guardar/descartar sin diálogo: si la ventana tiene cambios sin guardar se re-envía WM_CLOSE
        #    (sigue siendo cierre suave: la propia app pregunta) y se espera al diálogo antes de pulsar.
        if not _tiene_cambios_sin_guardar(hwnd):
            _limpiar_pendiente()
            return pend, f"No veo cambios sin guardar ni diálogo en '{titulo}'. No he hecho nada."
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        dlg = _esperar_dialogo(hwnd, pid)
        if not dlg:
            if not _ventana_sigue_abierta(hwnd):
                _limpiar_pendiente()
                return pend, f"'{titulo}' se cerró sin mostrar el diálogo de confirmación. No he pulsado nada."
            return pend, f"No encuentro el diálogo de confirmación de '{titulo}', ni reenviando el cierre. No he pulsado nada." + sfx
    pend["dialogo"] = dlg
    r = _pulsar_boton(dlg, clave)
    if r == "sin_boton":
        return pend, f"No encontré el botón '{clave}' en el diálogo de '{titulo}'. Lo dejo como está." + sfx
    if r == "sin_efecto":
        return pend, f"Pulsé el botón '{clave}' pero el diálogo no respondió. Lo dejo como está." + sfx
    return pend, None

# -------------------------------------------------------------------------
# REGLA: ninguna ruta puede DESCARTAR cambios sin una confirmación explícita del usuario. La única fuente de
# esa confirmación es el enrutador directo de cerebro.py (o, en el futuro, un evento de la UI), que clasifica
# la frase REAL del usuario y llama a autorizar_descarte_por_usuario() justo antes. Si el modelo (function
# calling) invoca resolver_confirmacion_cierre('descartar') por su cuenta, se rechaza. La autorización es de
# un solo uso y caduca a los 30 s.
# -------------------------------------------------------------------------
_AUTORIZACION_TTL_S = 30
_DESCARTE_AUTORIZADO_TS = 0.0

def autorizar_descarte_por_usuario():
    """Registra que el USUARIO acaba de pedir explícitamente descartar los cambios (un solo uso)."""
    global _DESCARTE_AUTORIZADO_TS
    with _ESTADO_LOCK:
        _DESCARTE_AUTORIZADO_TS = time.time()

def _consumir_autorizacion_descarte() -> bool:
    global _DESCARTE_AUTORIZADO_TS
    with _ESTADO_LOCK:
        ok = _DESCARTE_AUTORIZADO_TS > 0 and time.time() - _DESCARTE_AUTORIZADO_TS <= _AUTORIZACION_TTL_S
        _DESCARTE_AUTORIZADO_TS = 0.0
        return ok

def _confirmacion_en_curso() -> dict | None:
    """Confirmación de guardado pendiente con su ventana abierta Y su diálogo realmente visible (None si no hay).
    Exigir el diálogo evita bloquear teclas por un pendiente viejo que el usuario ya resolvió a mano."""
    pend = _leer_pendiente()
    if not pend or not _ventana_sigue_abierta(pend["hwnd"]):
        return None
    if _visible(pend.get("dialogo", 0)) or _buscar_dialogo_guardado(pend["hwnd"], pend["pid"]):
        return pend
    return None

def descartar_cambios_cierre() -> str:
    """Resuelve la confirmación pulsando 'No guardar' (BM_CLICK). Sin teclado.
    Exige autorización explícita del usuario (autorizar_descarte_por_usuario); sin ella no pulsa nada."""
    autorizado = _consumir_autorizacion_descarte()   # siempre se consume: un solo uso
    pend = _leer_pendiente()
    if pend and pend["fase"] == "nombre":
        # En 'Guardar como' no existe 'No guardar': se cancela ese diálogo y el documento queda abierto.
        _, err = _actuar_en_dialogo("cancelar")
        if err:
            return err
        _limpiar_pendiente()
        return (f"He cancelado el guardado de '{pend['titulo']}'; el documento sigue abierto. "
                f"Si quieres descartarlo, pídeme cerrarlo de nuevo.")
    if not autorizado:
        if not pend:
            return "No hay ninguna confirmación de guardado pendiente. No he pulsado nada."
        return ("No descarto cambios sin que el usuario lo pida de forma explícita. No he pulsado nada."
                + _sufijo(pend))
    pend, err = _actuar_en_dialogo("descartar")
    if err:
        return err
    cerrada = _esperar(lambda: not _ventana_sigue_abierta(pend["hwnd"]), 2.0)
    _limpiar_pendiente()
    if cerrada:
        return f"He descartado los cambios y cerrado '{pend['titulo']}'."
    return f"Pulsé 'No guardar' pero '{pend['titulo']}' sigue abierta."

def cancelar_cierre() -> str:
    """Cancela el cierre pulsando 'Cancelar' (BM_CLICK). Sin teclado."""
    pend, err = _actuar_en_dialogo("cancelar")
    if err:
        return err
    _limpiar_pendiente()
    if pend.get("sin_dialogo"):
        return f"No había ningún diálogo abierto, así que no envié nada. '{pend['titulo']}' sigue abierta."
    return f"He cancelado el cierre de '{pend['titulo']}'; sigue abierta."

_MSG_PEDIR_NOMBRE = ("REQUIERE_NOMBRE_GUARDADO: El documento no tiene título. "
                     "¿Con qué nombre y en qué carpeta lo guardo? Si no dices carpeta, lo guardo en Documentos.")

_ALIAS_CARPETAS = {
    "escritorio": "desktop", "desktop": "desktop",
    "documentos": "docs", "mis documentos": "docs", "documents": "docs",
    "descargas": "downloads", "downloads": "downloads",
}

def _carpeta_conocida(clave: str) -> str:
    """Ruta real de Escritorio/Documentos/Descargas (respeta redirecciones como OneDrive)."""
    try:
        from win32com.shell import shell, shellcon
        csidl = {"desktop": shellcon.CSIDL_DESKTOPDIRECTORY, "docs": shellcon.CSIDL_PERSONAL}.get(clave)
        if csidl is not None:
            return shell.SHGetFolderPath(0, csidl, None, 0)
    except (ImportError, pywintypes.error, pywintypes.com_error) as e:
        print(f"[Carpetas: uso ruta por defecto del perfil]: {e}")
    base = os.path.expanduser("~")
    return os.path.join(base, {"desktop": "Desktop", "docs": "Documents", "downloads": "Downloads"}[clave])

def _misma_ruta(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))

def describir_ubicacion(carpeta: str) -> str:
    """Carpeta en lenguaje natural PARA LA VOZ: 'en el escritorio', 'en Documentos', 'en Descargas' o
    'en la carpeta X' (solo el nombre de la última carpeta). La ruta completa nunca se dice en voz alta: va al log."""
    carpeta = (carpeta or "").strip()
    if not carpeta:
        return "en una carpeta desconocida"
    for clave, frase in (("desktop", "en el escritorio"), ("docs", "en Documentos"), ("downloads", "en Descargas")):
        if _misma_ruta(carpeta, _carpeta_conocida(clave)):
            return frase
    norm = os.path.normpath(carpeta)
    nombre = os.path.basename(norm)
    if not nombre:   # raíz de unidad: 'C:\'
        return f"en la unidad {os.path.splitdrive(norm)[0].rstrip(':') or 'principal'}"
    return f"en la carpeta {nombre}"

def nombre_hablado(ruta: str) -> str:
    """Nombre del archivo sin extensión, para decirlo en voz alta ('quién soy 2.0.txt' -> 'quién soy 2.0')."""
    base = os.path.basename(os.path.normpath(ruta or ""))
    return os.path.splitext(base)[0] or base

def describir_archivo(ruta: str) -> str:
    """'quién soy 2.0 en el escritorio': nombre sin extensión + ubicación natural. Sin rutas completas."""
    return f"{nombre_hablado(ruta)} {describir_ubicacion(os.path.dirname(os.path.normpath(ruta or '')))}"

def _interpretar_destino(texto: str):
    """
    Extrae (carpeta | None, nombre | None) de una frase libre o una ruta.
    'en el escritorio como quien soy' -> (Escritorio, 'quien soy.txt'); 'informe' -> (None, 'informe.txt');
    'en el escritorio' -> (Escritorio, None). Una ruta completa se respeta tal cual.
    """
    t = (texto or "").strip().strip("\"'")
    if not t:
        return None, None
    if re.match(r"^[a-zA-Z]:[\\/]", t):
        carpeta, nombre = os.path.split(t)
        return (carpeta or None), (_sanear_nombre(nombre) if nombre else None)

    low = t.lower()
    carpeta = None
    alias_usado = None
    for alias in sorted(_ALIAS_CARPETAS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(alias)}\b", low):
            carpeta = _carpeta_conocida(_ALIAS_CARPETAS[alias])
            alias_usado = alias
            break

    nombre = None
    m = re.search(r"\b(?:como|llam\w*|con el nombre(?: de)?|con nombre|de nombre|nombre)\s+(.+)$", t, re.IGNORECASE)
    if m:
        nombre = m.group(1)
        if alias_usado:  # quita una carpeta final: 'quien soy en el escritorio'
            nombre = re.sub(rf"\s+(?:en|a|dentro de)\s+(?:el|la|mi|mis)?\s*(?:carpeta de\s+)?{re.escape(alias_usado)}\b.*$",
                            "", nombre, flags=re.IGNORECASE)
    elif not alias_usado:
        nombre = t
    return carpeta, (_sanear_nombre(nombre) if nombre else None)

# Extensiones que se respetan tal cual al guardar. Cualquier otro sufijo tras un punto ('quién soy 2.0' -> '0') es
# parte del nombre, no una extensión, y se le añade .txt (antes '2.0' contaba como extensión y se buscaba sin .txt).
_EXTENSIONES_CONOCIDAS = frozenset({
    "txt", "md", "csv", "tsv", "log", "json", "xml", "yaml", "yml", "ini", "cfg", "conf", "toml", "rtf",
    "py", "js", "ts", "html", "htm", "css", "bat", "cmd", "ps1", "sql", "java", "c", "cpp", "h", "cs", "sh",
    "doc", "docx", "xls", "xlsx", "pdf", "odt",
})

def _tiene_extension_conocida(nombre: str) -> bool:
    m = re.search(r"\.([A-Za-z0-9]+)$", nombre or "")
    return bool(m) and m.group(1).lower() in _EXTENSIONES_CONOCIDAS

def _sanear_nombre(nombre: str) -> str | None:
    n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", nombre or "").strip(" .\t\"'")
    if not n:
        return None
    if not _tiene_extension_conocida(n):
        n += ".txt"
    return n

def _ruta_guardada_real(ruta: str, max_s: float = 2.0) -> str | None:
    """Ruta que REALMENTE existe tras guardar: la pedida o la misma con .txt añadido (el Bloc de notas lo añade a
    veces por su cuenta). Espera hasta max_s. None si no aparece ninguna de las dos."""
    candidatas = [ruta] if ruta.lower().endswith(".txt") else [ruta, ruta + ".txt"]
    encontrada = {"r": None}
    def _existe() -> bool:
        for c in candidatas:
            if os.path.isfile(c):
                encontrada["r"] = c
                return True
        return False
    _esperar(_existe, max_s)
    return encontrada["r"]

def _leer_texto_control(h: int) -> str:
    """Texto de un control Edit de OTRO proceso con WM_GETTEXT (GetWindowText devuelve '' en esos controles)."""
    enviar = ctypes.windll.user32.SendMessageW
    enviar.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
    enviar.restype = ctypes.c_ssize_t
    n = enviar(h, win32con.WM_GETTEXTLENGTH, 0, None)
    buf = ctypes.create_unicode_buffer(n + 1)
    enviar(h, win32con.WM_GETTEXT, n + 1, ctypes.cast(buf, ctypes.c_void_p))
    return buf.value

def _es_edit_una_linea(h: int) -> bool:
    """True si el Edit es de UNA línea (cuadro de nombre). El área de texto de un documento es multilínea
    (ES_MULTILINE): nunca debe tratarse como cuadro de nombre, o WM_SETTEXT reemplazaría el documento."""
    try:
        return not (win32gui.GetWindowLong(h, win32con.GWL_STYLE) & win32con.ES_MULTILINE)
    except win32gui.error:
        return False   # ante la duda, no es un cuadro de nombre

def _editor_nombre(dialogo: int) -> int:
    """Control Edit del nombre de archivo en 'Guardar como' (id 1001 o hijo de ComboBox), siempre de una línea. 0 si no hay."""
    editores = [h for h, _ in _hijos_clase(dialogo, "Edit") if _es_edit_una_linea(h)]
    for h in editores:
        if win32gui.GetDlgCtrlID(h) == 1001:
            return h
    for h in editores:
        if win32gui.GetClassName(win32gui.GetParent(h)).lower() in ("combobox", "comboboxex32"):
            return h
    return 0

_ESPERA_GUARDAR_COMO_S = 10.0   # 'Guardar como' en frío puede tardar bastante más que el cierre de una ventana

def _esperar_valor(funcion, max_s: float, intervalo: float = 0.1):
    """Llama a funcion() cada intervalo hasta que devuelva algo verdadero o pasen max_s; devuelve el último valor."""
    limite = time.time() + max_s
    while True:
        v = funcion()
        if v or time.time() >= limite:
            return v
        time.sleep(intervalo)

def _otras_ventanas_visibles(hwnd: int, pid: int, excluir=()) -> list[int]:
    """Ventanas visibles de nivel superior del proceso (cualquier clase), salvo la principal y las excluidas."""
    res = []
    def _cb(h, _):
        try:
            if h != hwnd and h not in excluir and win32gui.IsWindowVisible(h):
                if win32process.GetWindowThreadProcessId(h)[1] == pid:
                    res.append(h)
        except win32gui.error:
            pass   # la ventana desapareció durante la enumeración
        return True
    try:
        win32gui.EnumWindows(_cb, None)
    except win32gui.error as e:
        print(f"[Diálogo: error al enumerar ventanas del proceso]: {e}")
    return res

def _buscar_guardar_como(hwnd: int, pid: int, excluir=()) -> int:
    """'Guardar como': ventana visible del proceso, de CUALQUIER clase o título, con un Edit de UNA línea. 0 si no hay.
    No depende de que sea un #32770 ni de su título (que cambia con el idioma y la versión). Quedan fuera:
    la ventana principal (hwnd), las excluidas, otras ventanas de DOCUMENTO del mismo proceso (misma clase que la
    principal, p. ej. un segundo Bloc de notas en el mismo proceso) y cualquier Edit multilínea (texto de documento)."""
    try:
        clase_principal = win32gui.GetClassName(hwnd)
    except win32gui.error:
        clase_principal = ""
    for h in _otras_ventanas_visibles(hwnd, pid, excluir):
        try:
            if clase_principal and win32gui.GetClassName(h) == clase_principal:
                continue
        except win32gui.error:
            continue   # desapareció: se ignora
        if any(_es_edit_una_linea(e) for e, _ in _hijos_clase(h, "Edit")):
            return h
    return 0

def _describir_ventanas(hwnd: int, pid: int) -> str:
    try:
        return "; ".join(f"{win32gui.GetClassName(h)} '{win32gui.GetWindowText(h)}'"
                         for h in _otras_ventanas_visibles(hwnd, pid)) or "ninguna"
    except win32gui.error as e:
        return f"(no pude listarlas: {e})"

def _es_sin_titulo(titulo: str) -> bool:
    """¿El documento aún no tiene nombre? ('*Sin título: Bloc de notas', 'Untitled - Notepad')."""
    t = _norm_boton((titulo or "").lstrip("* "))
    return t.startswith("sin titulo") or t.startswith("untitled")

def _localizar_guardar_como(pend: dict) -> tuple[int, str]:
    """Busca 'Guardar como' esperando hasta ~10 s. Si no aparece y NO hay ninguna otra ventana del proceso, hace UN
    reintento: reenvía WM_CLOSE y pulsa 'Guardar' en la confirmación (el primer clic pudo no registrarse).
    Devuelve (hwnd | 0, descripción de las ventanas del proceso si falló). Sin teclado."""
    hwnd, pid = pend["hwnd"], pend["pid"]
    dlg = _esperar_valor(lambda: _buscar_guardar_como(hwnd, pid), _ESPERA_GUARDAR_COMO_S)
    if dlg:
        return dlg, ""
    if _otras_ventanas_visibles(hwnd, pid) or not _tiene_cambios_sin_guardar(hwnd):
        return 0, _describir_ventanas(hwnd, pid)   # hay algo que no reconozco (o no hay nada que guardar): no se toca
    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    conf = _esperar_dialogo(hwnd, pid)
    if conf and _buscar_guardar_como(hwnd, pid, excluir=(conf,)) == 0 and _pulsar_boton(conf, "guardar") != "sin_boton":
        dlg = _esperar_valor(lambda: _buscar_guardar_como(hwnd, pid, excluir=(conf,)), 5.0)
        if dlg:
            return dlg, ""
    return 0, _describir_ventanas(hwnd, pid)

def _raices_permitidas() -> list[str]:
    """Carpetas bajo las que se permite guardar: el perfil del usuario (%USERPROFILE%) y las carpetas conocidas
    (Escritorio/Documentos/Descargas, que Windows puede tener redirigidas fuera del perfil)."""
    raices = [os.path.expanduser("~"), os.environ.get("USERPROFILE", "")]
    raices += [_carpeta_conocida(c) for c in ("desktop", "docs", "downloads")]
    return [os.path.normcase(os.path.realpath(r)) for r in raices if r]

def _ruta_permitida(ruta: str) -> bool:
    """True si la ruta (resuelta: sin '..' ni enlaces) está dentro de %USERPROFILE% o de una carpeta conocida."""
    try:
        real = os.path.normcase(os.path.realpath(ruta))
    except (OSError, ValueError):
        return False
    return any(real == r or real.startswith(r.rstrip("\\/") + os.sep) for r in _raices_permitidas())

_MSG_FUERA_DE_PERFIL = ("Solo guardo dentro de tu carpeta de usuario, y esa ubicación queda fuera. "
                        "Dime otra carpeta; no he guardado nada.")

def _completar_guardar_como(pend: dict, destino: str) -> str:
    """Escribe el nombre con WM_SETTEXT y pulsa 'Guardar' con BM_CLICK. Devuelve la ruta completa. Sin teclado.
    Con carpeta y sin nombre recuerda la carpeta y pregunta el nombre (fase 'nombre') sin necesitar aún el diálogo:
    éste se localiza, con espera, solo cuando llega el nombre."""
    global _ULTIMA_RUTA_GUARDADA
    dlg = pend.get("dialogo", 0)
    carpeta, nombre = _interpretar_destino(destino)
    carpeta = carpeta or pend.get("carpeta") or None   # carpeta dicha en un turno anterior
    if carpeta and not _ruta_permitida(carpeta):
        # Ni siquiera se consulta si existe: una ruta fuera del perfil (p. ej. de un usuario inexistente) se rechaza.
        print(f"[Seguridad guardado] Carpeta fuera de %USERPROFILE% rechazada: {carpeta}")
        return _MSG_FUERA_DE_PERFIL + _sufijo(pend)
    if not nombre:
        _fijar_pendiente(pend["hwnd"], pend["pid"], pend["titulo"], fase="nombre",
                         dialogo=dlg if _visible(dlg) else 0, carpeta=carpeta or "")
        if carpeta:
            return f"REQUIERE_NOMBRE_GUARDADO: ¿Con qué nombre lo guardo {describir_ubicacion(carpeta)}?"
        return _MSG_PEDIR_NOMBRE
    if not _visible(dlg):
        dlg, ventanas = _localizar_guardar_como(pend)
        if not dlg:
            _limpiar_pendiente()
            return (f"No apareció el diálogo 'Guardar como' (esperé {_ESPERA_GUARDAR_COMO_S:.0f} s; ventanas del "
                    f"proceso: {ventanas}). No he guardado nada; pídeme cerrar el documento de nuevo.")
        _fijar_pendiente(pend["hwnd"], pend["pid"], pend["titulo"], fase="nombre", dialogo=dlg, carpeta=carpeta or "")
        pend = _leer_pendiente()
    carpeta = carpeta or _carpeta_conocida("docs")
    if not os.path.isdir(carpeta):
        print(f"[Guardado] La carpeta no existe: {carpeta}")   # ruta completa solo al log, nunca a la voz
        return f"Esa carpeta no existe ({describir_ubicacion(carpeta)}). Dime otra carpeta; no he guardado nada."
    ruta = os.path.normpath(os.path.join(carpeta, nombre))
    if not _ruta_permitida(ruta):
        print(f"[Seguridad guardado] Ruta fuera de %USERPROFILE% rechazada: {ruta}")
        return _MSG_FUERA_DE_PERFIL + _sufijo(pend)

    sfx = _sufijo(pend)
    edit = _editor_nombre(dlg)
    if not edit:
        return "No encontré el cuadro de nombre en 'Guardar como'. Lo dejo como está." + sfx
    # Última defensa antes de escribir: jamás sobre un control de la ventana del documento ni sobre un Edit multilínea.
    if win32gui.IsChild(pend["hwnd"], edit) or not _es_edit_una_linea(edit):
        return "El cuadro que encontré pertenece al documento, no a 'Guardar como'. No escribí nada." + sfx
    win32gui.SendMessage(edit, win32con.WM_SETTEXT, 0, ruta)
    if _leer_texto_control(edit) != ruta:
        return "No pude escribir el nombre en 'Guardar como'. Lo dejo como está." + sfx

    r = _pulsar_boton(dlg, "guardar")
    if r == "sin_boton":
        return "No encontré el botón 'Guardar' en 'Guardar como'. Lo dejo como está." + sfx
    if r == "sin_efecto":
        extras = [d for d in _dialogos_del_proceso(pend["pid"], excluir=(dlg,)) if _hijos_clase(d, "Button")]
        if extras:
            # 'Confirmar Guardar como' (¿reemplazar?): se responde No para NO sobrescribir y dejar libre 'Guardar como'.
            for d in extras:
                _pulsar_boton(d, "rechazar")
            print(f"[Guardado] Ya existía, no se reemplazó: {ruta}")
            return (f"Ya existe un archivo llamado {describir_archivo(ruta)}. No lo reemplacé. "
                    f"Dime otro nombre: ¿con qué nombre lo guardo?")
        return "Pulsé 'Guardar' pero el diálogo no respondió. Lo dejo como está." + sfx

    real = _ruta_guardada_real(ruta)
    if real:
        _ULTIMA_RUTA_GUARDADA = real
        _limpiar_pendiente()
        print(f"[Guardado] Ruta completa: {real}")   # la ruta completa va solo a la terminal/log
        return f"He guardado el documento {describir_archivo(real)}."
    print(f"[Guardado] No existe ni {ruta} ni {ruta}.txt")
    return f"Pulsé 'Guardar' pero no encuentro el archivo {describir_archivo(ruta)}."

def guardar_y_cerrar(ruta_o_nombre: str = None) -> str:
    """
    Guarda pulsando 'Guardar' (BM_CLICK) en el diálogo de confirmación. Sin teclado.
    Si el documento no tiene título se abre 'Guardar como': se pide nombre/carpeta (o se usan los dados).
    """
    pend = _leer_pendiente()
    if not pend:
        return "No hay ninguna confirmación de guardado pendiente. No he pulsado nada."
    if pend["fase"] == "nombre":
        return _completar_guardar_como(pend, ruta_o_nombre)

    pend, err = _actuar_en_dialogo("guardar")
    if err:
        return err
    confirm = pend.get("dialogo", 0)   # diálogo de confirmación que se acaba de pulsar (se excluye al buscar 'Guardar como')

    # Resultado: la ventana se cierra (ya tenía nombre) o aparece 'Guardar como' (tiene un cuadro Edit).
    resultado = {"d": 0}
    def _evaluar():
        if not _ventana_sigue_abierta(pend["hwnd"]):
            return True
        d = _buscar_guardar_como(pend["hwnd"], pend["pid"], excluir=(confirm,))   # cualquier clase/título con un Edit
        if d:
            resultado["d"] = d
            return True
        return False
    # 'Guardar como' (o el cierre de la ventana) puede tardar en aparecer tras el clic: se espera hasta ~3 s,
    # consultando cada 100 ms, ANTES de decidir (con 2.5 s/0.15 s un arranque en frío daba un falso 'sigue abierta').
    _esperar(_evaluar, _ESPERA_DIALOGO_S, 0.1)

    if resultado["d"]:
        _fijar_pendiente(pend["hwnd"], pend["pid"], pend["titulo"], fase="nombre", dialogo=resultado["d"])
        return _completar_guardar_como(_leer_pendiente(), ruta_o_nombre)
    if not _ventana_sigue_abierta(pend["hwnd"]):
        _limpiar_pendiente()
        return f"He guardado los cambios y cerrado '{pend['titulo']}'."
    if _es_sin_titulo(pend["titulo"]):
        # Documento sin nombre: tras 'Guardar' SOLO puede venir 'Guardar como'; si aún no lo vemos (arranque en
        # frío) se pasa igualmente a la fase 'nombre' (con la carpeta dicha, si la hubo): se pregunta el nombre y
        # el diálogo se localiza, con espera y un reintento, cuando llegue. Antes el pendiente quedaba en
        # 'confirmar' y el nombre del archivo recibía 'No te entendí'.
        _fijar_pendiente(pend["hwnd"], pend["pid"], pend["titulo"], fase="nombre", dialogo=0)
        return _completar_guardar_como(_leer_pendiente(), ruta_o_nombre)
    # No se pierde el estado: el pendiente sigue vivo (sin diálogo guardado), así que la siguiente respuesta del
    # usuario vuelve a este flujo y _actuar_en_dialogo reenviará WM_CLOSE para recuperar el diálogo.
    _fijar_pendiente(pend["hwnd"], pend["pid"], pend["titulo"])
    return (f"Pulsé 'Guardar' en '{pend['titulo']}', pero la ventana sigue abierta y no apareció 'Guardar como'."
            + _sufijo({"fase": "confirmar"}))

def resolver_confirmacion_cierre(accion: str, ruta_guardado: str = None) -> str:
    """
    Enrutador para resolver el diálogo de confirmación de guardado.
    Acciones soportadas: 'guardar', 'descartar' / 'no guardar', 'cancelar'.
    """
    palabras = set(re.findall(r"\w+", (accion or "").lower()))
    # Prioridad: lo que no pierde datos ni guarda sin querer. Comparación por palabra completa
    # (antes 'no' como subcadena confundía 'nombre' con 'no').
    if palabras & {"cancelar", "cancela", "cancelo"}:
        return cancelar_cierre()
    if palabras & {"descartar", "descarta", "desechar", "desecha"} or ("no" in palabras and palabras & {"guardar", "guardo", "guardes"}):
        return descartar_cambios_cierre()
    if palabras & {"guardar", "guarda", "guardo"}:
        return guardar_y_cerrar(ruta_guardado)
    if palabras == {"no"}:
        return descartar_cambios_cierre()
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

def _rechazo_por_confirmacion_pendiente(accion: str) -> str | None:
    """Con una confirmación de guardado abierta NO se envían teclas: una 'n' o un Alt+N descartarían el documento
    sin confirmación del usuario. Devuelve el mensaje de rechazo, o None si se puede continuar."""
    pend = _confirmacion_en_curso()
    if not pend:
        return None
    return (f"No {accion}: hay una confirmación de guardado pendiente en '{pend['titulo']}'. No he pulsado nada."
            + _sufijo(pend))

def escribir_texto(texto: str) -> str:
    rechazo = _rechazo_por_confirmacion_pendiente("escribo")
    if rechazo:
        return rechazo
    print(f"\n[Sistema: Escribiendo texto en la ventana activa...]")
    activa = obtener_ventana_activa()
    time.sleep(0.15)
    pyperclip.copy(texto)
    pyautogui.hotkey('ctrl', 'v')
    # Se devuelve QUÉ se escribió y DÓNDE: sin ese dato el ReAct no puede confirmar la acción y la repite.
    destino = f" en '{activa['titulo']}'" if activa else ""
    muestra = texto if len(texto) <= 60 else texto[:60] + "…"
    return f'He escrito{destino}: "{muestra}". Ya está hecho; no lo repitas.'

def presionar_tecla(tecla: str) -> str:
    rechazo = _rechazo_por_confirmacion_pendiente(f"pulso '{tecla}'")
    if rechazo:
        return rechazo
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
