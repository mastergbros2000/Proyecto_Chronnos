import cv2
import time
import os
import io
import base64
import threading
from pathlib import Path
from PIL import Image, ImageGrab

def _asegurar_escritorio_interactivo():
    """Garantiza la vinculación a la estación de ventanas interactiva (winsta0/default)."""
    try:
        import win32service
        hwinsta = win32service.OpenWindowStation('winsta0', False, 0x10000000)
        hwinsta.SetProcessWindowStation()
        hdesk = win32service.OpenDesktop('default', 0, False, 0x10000000)
        hdesk.SetThreadDesktop()
    except Exception:
        pass

def capturar_imagen() -> str | None:
    """Enciende la cámara, calibra la exposición, toma una fotografía y la guarda temporalmente."""
    print("\n[Sistema: Encendiendo cámara para observar...]")
    camara = cv2.VideoCapture(0, cv2.CAP_DSHOW)
    
    if not camara.isOpened():
        camara = cv2.VideoCapture(0)
        
    if not camara.isOpened():
        print("[Sistema: Error al acceder a la cámara]")
        return None

    # Descarta los primeros cuadros para permitir la calibración de exposición y balance
    for _ in range(5):
        camara.read()
        time.sleep(0.05)
        
    ret, frame = camara.read()
    camara.release()
    
    if ret:
        ruta = "captura_temporal.jpg"
        cv2.imwrite(ruta, frame)
        print("[Sistema: Fotografía capturada con éxito. Apagando cámara]")
        return ruta
    else:
        print("[Sistema: Error al capturar imagen del sensor]")
        return None

def capturar_pantalla(en_base64: bool = True, ruta_guardado: str = "captura_pantalla_temporal.jpg") -> str | None:
    """
    Captura la pantalla del monitor activo usando PIL.ImageGrab / pyautogui.screenshot()
    y codifica la imagen a Base64 lista para envío multimodal.
    Guarda además la captura en 'captura_pantalla_temporal.jpg' para persistencia local.
    """
    try:
        print("\n[Visión: Capturando pantalla completa...]")
        captura = None
        
        # Intentar captura en un hilo dedicado con vinculación al escritorio interactivo
        def _worker_grab():
            nonlocal captura
            _asegurar_escritorio_interactivo()
            try:
                captura = ImageGrab.grab()
            except Exception:
                try:
                    import pyautogui
                    captura = pyautogui.screenshot()
                except Exception:
                    pass

        t = threading.Thread(target=_worker_grab)
        t.start()
        t.join(timeout=3.0)
        
        # Fallback en el hilo principal si fue necesario
        if captura is None:
            try:
                captura = ImageGrab.grab()
            except Exception:
                import pyautogui
                captura = pyautogui.screenshot()
                
        if captura is None:
            raise RuntimeError("No se pudo inicializar el buffer de captura de pantalla.")
            
        captura_rgb = captura.convert("RGB")
        
        # Persistencia en disco para respaldo local
        captura_rgb.save(ruta_guardado, format="JPEG", quality=85)
        
        # Codificación directa a Base64 para consumo multimodal
        buffer = io.BytesIO()
        captura_rgb.save(buffer, format="JPEG", quality=85)
        buffer.seek(0)
        b64_str = base64.b64encode(buffer.getvalue()).decode("utf-8")
        
        print("[Visión: Captura de pantalla completada y codificada a Base64]")
        return b64_str if en_base64 else ruta_guardado
    except Exception as e:
        print(f"[Visión: Error al capturar pantalla]: {e}")
        return None

def capturar_pantalla_base64() -> str | None:
    """Atajo explícito para captura de pantalla codificada en Base64."""
    return capturar_pantalla(en_base64=True)

def inspeccionar_imagen_local(ruta: str) -> dict | None:
    """Obtiene metadatos detallados de una imagen local sin bloquear el archivo."""
    try:
        ruta_p = Path(ruta).expanduser()
        if not ruta_p.exists() or not ruta_p.is_file():
            return None
            
        stats = ruta_p.stat()
        with Image.open(ruta_p) as img:
            datos = {
                "nombre": ruta_p.name,
                "ruta_absoluta": str(ruta_p.resolve()),
                "formato": img.format or ruta_p.suffix.replace('.', '').upper(),
                "ancho": img.width,
                "alto": img.height,
                "modo": img.mode,
                "tamano_kb": round(stats.st_size / 1024, 2)
            }
        return datos
    except Exception as e:
        print(f"[Visión: Error al inspeccionar imagen {ruta}]: {e}")
        return None

def cargar_imagen_segura(ruta: str) -> Image.Image | None:
    """Carga una imagen en memoria RAM desconectándola del descriptor de archivo en disco."""
    try:
        ruta_p = Path(ruta).expanduser()
        if not ruta_p.exists() or not ruta_p.is_file():
            return None
        with Image.open(ruta_p) as img:
            return img.copy()
    except Exception as e:
        print(f"[Visión: Error al cargar imagen en memoria {ruta}]: {e}")
        return None
