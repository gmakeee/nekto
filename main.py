import eel
import asyncio
import threading
import sys
import re
import time
import subprocess
import ctypes
import os
import logging
from ctypes import wintypes
from engine_text import NektoTextEngine

try:
    import voicemeeterlib
    VM_AVAILABLE = True
    logging.getLogger("voicemeeterlib").setLevel(logging.CRITICAL)
except Exception:
    VM_AVAILABLE = False
    print("[!] БИБЛИОТЕКА ИЛИ ПРОГРАММА VOICEMEETER НЕ НАЙДЕНА!")

eel.init('web')

def log_to_ui(text, color="#ff3333"):
    eel.update_console(text, color)()

def chat_to_ui(sender_id, text):
    eel.add_chat_bubble(sender_id, text)()

def status_to_ui(text, color="#00FF00"):
    eel.update_status(text, color)()

def browsers_ready_to_ui():
    eel.set_browsers_ready()()

def ind_status_to_ui(sender_id, text):
    eel.update_individual_status(sender_id, text)()

def typing_to_ui(sender_id):
    eel.show_typing(sender_id)()

engine = NektoTextEngine(
    log_callback=log_to_ui, 
    chat_callback=chat_to_ui, 
    status_callback=status_to_ui, 
    ready_callback=browsers_ready_to_ui,
    ind_status_callback=ind_status_to_ui,
    typing_callback=typing_to_ui
)

loop = asyncio.new_event_loop()
vm_interface = None
vm_sync_active = False
last_ui_interaction = 0
is_mixer_open = False # Флаг открытого окна микшера

vm_dll = None
vm_dll_logged_in = False

def init_raw_vm_api():
    global vm_dll, vm_dll_logged_in
    if vm_dll is not None: return
    
    paths =[
        r"C:\Program Files (x86)\VB\Voicemeeter\VoicemeeterRemote64.dll",
        r"C:\Program Files (x86)\VB\Voicemeeter\VoicemeeterRemote.dll",
        r"D:\Program Files (x86)\VB\Voicemeeter\VoicemeeterRemote64.dll",
        r"D:\Program Files (x86)\VB\Voicemeeter\VoicemeeterRemote.dll"
    ]
    
    for p in paths:
        if os.path.exists(p):
            try:
                dll = ctypes.windll.LoadLibrary(p)
                dll.VBVMR_Login.restype = ctypes.c_long
                dll.VBVMR_IsParametersDirty.restype = ctypes.c_long

                res = dll.VBVMR_Login()
                if res >= 0:
                    vm_dll = dll
                    vm_dll_logged_in = True
                    log_to_ui("[SYS] Voicemeeter Remote DLL: опрос готов.", "#00FF88")
                    break
            except Exception:
                pass

def get_vm_prop(obj, prop_names, default=0):
    for p in prop_names:
        if hasattr(obj, p):
            return int(bool(getattr(obj, p)))
    return default

def _hide_voicemeeter_native_windows():
    if sys.platform != "win32": return
    user32 = ctypes.windll.user32
    SW_HIDE = 0
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd): return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0: return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        title = buf.value.lower()
        if "woyska" in title or "nekto control" in title: return True
        if "voicemeeter" in title or "voice meeter" in title:
            user32.ShowWindow(hwnd, SW_HIDE)
        return True
    user32.EnumWindows(_enum, 0)

def _hide_voicemeeter_burst(count=14, delay_s=0.1):
    for _ in range(count):
        _hide_voicemeeter_native_windows()
        try:
            if vm_interface: vm_interface.command.show = 0
        except Exception: pass
        time.sleep(delay_s)

def _dismiss_voicemeeter_about_dialog():
    if sys.platform != "win32": return False
    user32 = ctypes.windll.user32
    BM_CLICK = 0x00F5
    dialogs =[]
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_top(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd): return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0: return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        t = buf.value.lower()
        if "about" in t and "registration" in t: dialogs.append(hwnd)
        return True
    user32.EnumWindows(_enum_top, 0)
    if not dialogs: return False
    dlg = dialogs[0]
    buttons =[]
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_child(hwnd, _lp):
        ln = user32.GetWindowTextLengthW(hwnd)
        if ln > 0:
            b = ctypes.create_unicode_buffer(ln + 1)
            user32.GetWindowTextW(hwnd, b, ln + 1)
            low = b.value.lower()
            if "still evaluating" in low or "register later" in low:
                buttons.append(hwnd)
        return True
    user32.EnumChildWindows(dlg, _enum_child, 0)
    if buttons:
        user32.PostMessageW(buttons[0], BM_CLICK, 0, 0)
        time.sleep(0.2)
        return True
    try:
        user32.SetForegroundWindow(dlg)
        time.sleep(0.12)
        user32.keybd_event(0x0D, 0, 0, 0)
        user32.keybd_event(0x0D, 0, 0x0002, 0)
        time.sleep(0.1)
    except Exception: pass
    return True

def init_vm():
    global vm_interface, vm_sync_active
    if not VM_AVAILABLE: return False
    if vm_interface is not None: return True
    try:
        api = voicemeeterlib.api("potato")
        api.login()
        vm_interface = api
        try: vm_interface.command.show = 0
        except Exception: pass
        log_to_ui("[SYS] Voicemeeter API подключен!", "#00FF00")
        vm_sync_active = True
        init_raw_vm_api()
        return True
    except Exception as e:
        vm_interface = None
        vm_sync_active = False
        log_to_ui(f"[VM] Нет связи с Potato. Ошибка: {e}", "#FFCC00")
        return False

def build_vm_ui_state():
    init_raw_vm_api()
    state = {"s0": {}, "s5": {}, "s6": {}, "s7": {}, "out": {}}

    if vm_interface:
        try:
            state["s0"].update({"g": vm_interface.strip[0].gain, "a1": get_vm_prop(vm_interface.strip[0], ['A1']), "b1": get_vm_prop(vm_interface.strip[0], ['B1']), "b2": get_vm_prop(vm_interface.strip[0], ['B2', 'B0_2']), "b3": get_vm_prop(vm_interface.strip[0],['B3', 'B0_3'])})
        except: pass
        try:
            state["s5"].update({"g": vm_interface.strip[5].gain, "a1": get_vm_prop(vm_interface.strip[5], ['A1']), "b1": get_vm_prop(vm_interface.strip[5], ['B1']), "b2": get_vm_prop(vm_interface.strip[5], ['B2', 'B0_2']), "b3": get_vm_prop(vm_interface.strip[5],['B3', 'B0_3'])})
        except: pass
        try:
            state["s6"].update({"g": vm_interface.strip[6].gain, "a1": get_vm_prop(vm_interface.strip[6], ['A1']), "b1": get_vm_prop(vm_interface.strip[6], ['B1']), "b2": get_vm_prop(vm_interface.strip[6], ['B2', 'B0_2']), "b3": get_vm_prop(vm_interface.strip[6],['B3', 'B0_3'])})
        except: pass
        try:
            state["s7"].update({"g": vm_interface.strip[7].gain, "a1": get_vm_prop(vm_interface.strip[7], ['A1']), "b1": get_vm_prop(vm_interface.strip[7], ['B1']), "b2": get_vm_prop(vm_interface.strip[7], ['B2', 'B0_2']), "b3": get_vm_prop(vm_interface.strip[7],['B3', 'B0_3'])})
        except: pass
        try:
            state["out"].update({"g": vm_interface.bus[0].gain})
        except: pass

    return state

def vm_sync_thread_worker():
    while True:
        if vm_sync_active and vm_interface:
            try:
                # 1.5: Only push UI when VoiceMeeter parameters actually changed.
                # VBVMR_IsParametersDirty() returns >0 when dirty, then resets itself.
                is_dirty = False
                if vm_dll_logged_in and vm_dll:
                    try:
                        result = vm_dll.VBVMR_IsParametersDirty()
                        is_dirty = result > 0
                    except Exception:
                        pass
                else:
                    # Fallback: always push if no raw DLL available
                    is_dirty = True

                if is_dirty:
                    state = build_vm_ui_state()
                    if state:
                        try: eel.sync_vm_ui(state)()
                        except Exception: pass
            except Exception:
                pass
        time.sleep(0.04)

def start_asyncio_loop():
    asyncio.set_event_loop(loop)
    try: loop.run_forever()
    except Exception: pass

threading.Thread(target=start_asyncio_loop, daemon=True).start()
threading.Thread(target=vm_sync_thread_worker, daemon=True).start()

@eel.expose
def open_mixer_window_py():
    global is_mixer_open
    if is_mixer_open:
        log_to_ui("[SYS] Окно микшера уже запущено.", "#FFCC00")
        return
        
    if not VM_AVAILABLE:
        log_to_ui("[VM] voicemeeterlib не установлен — открою панель без связи с Potato.", "#FFCC00")
        is_mixer_open = True
        eel.show("mixer.html")
        return

    is_mixer_open = True
    def _bg_open():
        _dismiss_voicemeeter_about_dialog()
        time.sleep(0.15)
        ok = init_vm()
        if not ok:
            log_to_ui("[SYS] Potato не отвечает — запускаю скрытый процесс…", "#FFCC00")
            engine.launch_voicemeeter()
            for _ in range(16):
                time.sleep(0.85)
                _dismiss_voicemeeter_about_dialog()
                time.sleep(0.35)
                if init_vm(): break
        _hide_voicemeeter_burst(10, 0.08)
        eel.show("mixer.html")
        threading.Thread(target=lambda: _hide_voicemeeter_burst(18, 0.12), daemon=True).start()

    threading.Thread(target=_bg_open, daemon=True).start()

@eel.expose
def mixer_ready_sync_py():
    def push():
        if vm_interface:
            try: _ = getattr(vm_interface, "dirty", getattr(vm_interface, "pdirty", False))
            except: pass
        st = build_vm_ui_state()
        if st:
            try: eel.sync_vm_ui(st)()
            except: pass
    push()
    for delay in (0.06, 0.15, 0.35, 0.7, 1.2, 2.0):
        threading.Timer(delay, push).start()

@eel.expose
def update_vm_toggle_py(strip_idx, param, is_active):
    global last_ui_interaction
    last_ui_interaction = time.time()
    if vm_interface:
        try: 
            target_strip = vm_interface.strip[strip_idx]
            if param == 'B2' and not hasattr(target_strip, 'B2') and hasattr(target_strip, 'B0_2'): param = 'B0_2'
            if param == 'B3' and not hasattr(target_strip, 'B3') and hasattr(target_strip, 'B0_3'): param = 'B0_3'
            setattr(target_strip, param, bool(is_active))
        except: pass

@eel.expose
def update_vm_slider_py(idx, gain_val, is_bus=False):
    global last_ui_interaction
    last_ui_interaction = time.time()
    if vm_interface:
        try:
            if is_bus: vm_interface.bus[idx].gain = float(gain_val)
            else: vm_interface.strip[idx].gain = float(gain_val)
        except: pass

def _normalize_vm_wdm_name(device_name: str) -> str:
    if not device_name: return device_name
    return re.sub(r"\s*\([0-9a-fA-F]{4}:[0-9a-fA-F]{4}\)\s*$", "", device_name.strip())

@eel.expose
def set_vm_device_py(is_bus, idx, device_name):
    if not vm_interface or not device_name: return
    name = _normalize_vm_wdm_name(device_name)
    try:
        if is_bus: vm_interface.bus[idx].device.wdm = name
        else: vm_interface.strip[idx].device.wdm = name
        log_to_ui(f"[VM] {'A' + str(idx + 1) if is_bus else 'Strip ' + str(idx)} WDM: {name}", "#00FF88")
    except Exception as e:
        log_to_ui(f"[VM ERROR] Ошибка: {e}", "#FFCC00")

@eel.expose
def init_browsers_py():
    log_to_ui("Отправлена команда на запуск профилей...")
    asyncio.run_coroutine_threadsafe(engine.init_browsers(), loop)

@eel.expose
def start_hijack_py(mode, f1, f2, mic1="", spk1="", mic2="", spk2=""):
    log_to_ui(f"Запуск режима: {mode}. Внедряем кросс-роутинг...")
    def _bg_hijack():
        if mode == "MODE_VC":
            _dismiss_voicemeeter_about_dialog()
            time.sleep(0.2)
            init_vm()
            threading.Thread(target=lambda: _hide_voicemeeter_burst(14, 0.1), daemon=True).start()
        asyncio.run_coroutine_threadsafe(engine.connect(mode, f1, f2, mic1, spk1, mic2, spk2), loop)
    threading.Thread(target=_bg_hijack, daemon=True).start()

@eel.expose
def next_target_py():
    asyncio.run_coroutine_threadsafe(engine.next_target(), loop)

@eel.expose
def end_call_py():
    asyncio.run_coroutine_threadsafe(engine.end_call(), loop)

# 3. Привязка индивидуального сброса и скипа
@eel.expose
def stop_target_single_py(target_id):
    asyncio.run_coroutine_threadsafe(engine.stop_target_single(target_id), loop)

@eel.expose
def next_target_single_py(target_id):
    asyncio.run_coroutine_threadsafe(engine.next_target_single(target_id), loop)

@eel.expose
def send_direct_py(target_id, text):
    asyncio.run_coroutine_threadsafe(engine.send_direct(target_id, text), loop)

engine.vm_hide_callback = _hide_voicemeeter_native_windows
engine.vm_about_dismiss_callback = _dismiss_voicemeeter_about_dialog

def _shutdown_voicemeeter_processes():
    global vm_interface, vm_sync_active, vm_dll_logged_in, vm_dll
    vm_sync_active = False
    
    if vm_dll_logged_in and vm_dll:
        try: vm_dll.VBVMR_Logout()
        except: pass

    iface = vm_interface
    vm_interface = None
    if iface:
        def _try_logout():
            try: iface.logout()
            except: pass
        t = threading.Thread(target=_try_logout, daemon=True)
        t.start()
        t.join(timeout=1.2)
        
    if sys.platform != "win32": return
    cw = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for exe in ("voicemeeter8x64.exe", "voicemeeter8.exe", "voicemeeter.exe"):
        try:
            subprocess.run(["taskkill", "/F", "/IM", exe], check=False, creationflags=cw, capture_output=True, timeout=5)
        except: pass

def _eel_close_callback(page, sockets):
    # 2. Правильно отслеживаем закрытие окна микшера
    global is_mixer_open
    if page and "mixer.html" in page:
        is_mixer_open = False
        _shutdown_voicemeeter_processes()
        return

    if sockets: return
    def force_exit():
        _shutdown_voicemeeter_processes()
        os._exit(0)
    threading.Thread(target=force_exit, daemon=True).start()

if __name__ == "__main__":
    eel.start("index.html", size=(1250, 850), mode="chrome", close_callback=_eel_close_callback)