import os
import sys
import time
import ctypes
import psutil
import win32api
import win32gui
import pywintypes
from comtypes import COMError
import win32con
import subprocess
import configparser
import win32process
from pynput import mouse
from ctypes import wintypes
from pycaw.pycaw import AudioUtilities
from pycaw.callbacks import AudioEndpointVolumeCallback
from PySide6.QtGui import QIcon, QAction
from PySide6.QtCore import Qt, QSettings, Signal, QObject, QThread, QTimer
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QApplication, QMessageBox

shutting_down = False
movable = None
flag = True
_mute_hook_id = None  # Keyboard hook handle for mute key only
_volume_callback_instance = None  # Keep reference alive to prevent GC
_mute_hook_proc = None  # Keep keyboard hook proc reference alive to prevent GC
# Windows API constants for low-level keyboard hook
WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
# noinspection SpellCheckingInspection
WM_SYSKEYDOWN = 0x0104
VK_VOLUME_MUTE = 0xAD
x_min,y_min = None,None
x_max,y_max = None,None
shortcut_thread = QThread()
shortcut_thread_running = True
wheel_thread = QThread()
wheel_thread_running = True
cycle_script = rf"{os.getcwd()}\bin\CycleAudio.ps1"
current_device_txt = rf"{os.getcwd()}\bin\Current_Device.txt"
user_32 = ctypes.WinDLL("user32.dll")
hotkeys = {}
last_trigger = {}
hotkey_repeat_delays = {}
startupinfo = subprocess.STARTUPINFO()
startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
startupinfo.wShowWindow = win32con.SW_MINIMIZE
config = configparser.ConfigParser()
config.read("custom_size.ini")
KERNEL_32 = ctypes.WinDLL("kernel32.dll")
custom_width = int(config["WindowSize"]["width"])
found_windows = []
suspended_processes = []
if custom_width > 1500:
    custom_width = 1500

VK = {
    "CTRL": 0x11,
    "ALT": 0x12,
    "LEFT": 0x25,
    "RIGHT": 0x27,
    "UP": 0x26,
    "DOWN": 0x28,
    "INSERT": 0x2D,
}

EnumWindows = user_32.EnumWindows
WND_ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

class ProcessCheckEntry32(ctypes.Structure):
    _fields_ = [
        ('dwSize', wintypes.DWORD),
        ('cntUsage', wintypes.DWORD),
        ('th32ProcessID', wintypes.DWORD),
        ('th32DefaultHeapID', ctypes.POINTER(ctypes.c_ulong)),
        ('th32ModuleID', wintypes.DWORD),
        ('cntThreads', wintypes.DWORD),
        ('th32ParentProcessID', wintypes.DWORD),
        ('pcPriClassBase', ctypes.c_long),
        ('dwFlags', wintypes.DWORD),
        ('szExeFile', wintypes.CHAR * 260),
    ]

def windows_of(pid):
    """Return (hwnd, hung) for each visible top-level window owned by pid."""
    found = []
    def cb(hwnd, _):
        p = wintypes.DWORD()
        user_32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user_32.IsWindowVisible(hwnd):
            found.append((hwnd, bool(user_32.IsHungAppWindow(hwnd))))
        return True
    EnumWindows(WND_ENUM_PROC(cb), 0)
    return found

def find_risky():
    risky = []
    for s in AudioUtilities.GetAllSessions():
        proc = s.Process
        if not proc:
            continue
        try:
            suspended = proc.status() == psutil.STATUS_STOPPED
            wins = windows_of(proc.pid)
            hung = any(h for _, h in wins)
        except psutil.Error:
            continue
        if suspended or hung:
            risky.append((proc.name(), proc.pid, suspended, hung, len(wins)))
    return risky

def tray_icon():
    global movable, shortcut_thread

    def notify_audio_changed(device):
        classic_tray.showMessage(
            "",
            f"Output Device changed to: {device}",
            QSystemTrayIcon.MessageIcon.Information,
            1000  # duration in ms
        )

    def run_audio_cycling(cmd):
        subprocess.call(
            cmd,
            creationflags=subprocess.CREATE_NO_WINDOW
        )

    def cycle_audio_left():
        cmd = [
            "powershell.exe",
            "-ExecutionPolicy", "Bypass",  # Allow running script
            "-File", cycle_script,
            "-Direction",
            "Prev"
        ]
        run_audio_cycling(cmd)

        with open(current_device_txt, "r") as file:
            device = file.read()

        notify_audio_changed(device)

    def cycle_audio_right():
        cmd = [
            "powershell.exe",
            "-ExecutionPolicy", "Bypass",  # Allow running script
            "-File", cycle_script,
            "-Direction",
            "Next"
        ]

        run_audio_cycling(cmd)

        with open(current_device_txt, "r") as file:
            device = file.read()

        notify_audio_changed(device)

    def install_module():
        install_script = rf"{os.getcwd()}\bin\install.ps1"

        # Run the script
        subprocess.run(
            ["powershell", "-ExecutionPolicy", "Bypass", "-File", install_script],
            creationflags=subprocess.CREATE_NO_WINDOW
        )

    def is_module_installed(module_name):
        """
        Check if a PowerShell module is installed.
        Returns True if installed, False otherwise.
        """
        try:
            # Run PowerShell command to get the module
            result = subprocess.run(
                ["powershell", "-Command", f"Get-Module -ListAvailable -Name {module_name}"],
                capture_output=True,
                text=True, creationflags=subprocess.CREATE_NO_WINDOW
            )
            return bool(result.stdout.strip())  # If output is not empty, module exists
        except Exception as e:
            signals.error_signal.emit(f"Error installing module: {e}")
            return False


    def volume_control(hex_key_code):
        user_32.keybd_event(hex_key_code, 0, 0x1, 0)
        user_32.keybd_event(hex_key_code, 0, 0x2, 0)
        time.sleep(0.1)


    def get_master_volume_percent():
        try:
            device = AudioUtilities.GetSpeakers()
            vol = device.EndpointVolume
            if vol.GetMute():
                return 0
            return int(round(vol.GetMasterVolumeLevelScalar() * 100))
        except (COMError, AttributeError, TypeError, ValueError):
            try:
                return int(round(AudioUtilities.GetSpeakers().volume_percent))
            except (COMError, AttributeError, TypeError, ValueError):
                return None

    def refresh_tray_tooltip():
        pct = get_master_volume_percent()
        if pct == 0:
            classic_tray.setToolTip(
                f"Classic Mixer v3.6 - Muted" if pct is not None
                else "Classic Mixer v3.6")
            icon_path = r'Dependency\Resources\sound_muted.ico' if pct == 0 else r'Dependency\Resources\sound.ico'
            classic_tray.setIcon(QIcon(icon_path))
        else:
            classic_tray.setToolTip(
                f"Classic Mixer v3.6 - Volume: {pct}%" if pct is not None
                else "Classic Mixer v3.6")

    def refresh_tray_icon_for_mute_state():
        """Update tray icon based on current mute state."""
        try:
            device = AudioUtilities.GetSpeakers()
            if device is None:
                return
            vol = device.EndpointVolume
            is_muted = bool(vol.GetMute())
            icon_path = r'Dependency\Resources\sound_muted.ico' if is_muted else r'Dependency\Resources\sound.ico'
            classic_tray.setIcon(QIcon(icon_path))
        except (COMError, AttributeError, TypeError, ValueError):
            pass

    # --- Audio endpoint volume change notification --------------------------
    # Event-driven: Windows notifies us when mute/volume changes (including
    # from keyboard media keys), so we can update the icon immediately.
    _volume_callback_instance = None  # keep reference alive

    class VolumeChangeCallback(AudioEndpointVolumeCallback):
        def on_notify(self, new_volume, new_mute, event_context, channels, channel_volumes):
            """Called by Windows when audio endpoint volume or mute changes."""
            # Schedule icon update on the GUI thread (COM callback may be on different thread)
            is_muted = bool(new_mute)
            QTimer.singleShot(0, lambda: _update_icon_for_mute(is_muted))

    def _update_icon_for_mute(is_muted):
        """Update tray icon for given mute state (called from GUI thread)."""
        icon_path = r'Dependency\Resources\sound_muted.ico' if is_muted else r'Dependency\Resources\sound.ico'
        classic_tray.setIcon(QIcon(icon_path))

    def register_volume_change_callback():
        """Register callback to receive audio endpoint volume/mute change notifications."""
        global _volume_callback_instance
        try:
            device = AudioUtilities.GetSpeakers()
            if device is None:
                return
            vol = device.EndpointVolume
            _volume_callback_instance = VolumeChangeCallback()
            vol.RegisterControlChangeNotify(_volume_callback_instance)
        except (COMError, AttributeError, TypeError, ValueError):
            pass

    def unregister_volume_change_callback():
        """Unregister the volume change callback."""
        global _volume_callback_instance
        if _volume_callback_instance is not None:
            try:
                device = AudioUtilities.GetSpeakers()
                if device:
                    vol = device.EndpointVolume
                    vol.UnregisterControlChangeNotify(_volume_callback_instance)
            except (COMError, AttributeError, TypeError, ValueError, Exception):
                # Silently ignore - callback may already be unregistered or device changed
                pass
            _volume_callback_instance = None

    # --- Mute-key-only keyboard hook ----------------------------------------
    # A low-level keyboard hook that ONLY reacts to VK_VOLUME_MUTE (0xAD).
    # All other keys are passed through untouched via CallNextHookEx.
    # noinspection SpellCheckingInspection
    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ('vkCode', wintypes.DWORD),
            ('scanCode', wintypes.DWORD),
            ('flags', wintypes.DWORD),
            ('time', wintypes.DWORD),
            ('dwExtraInfo', ctypes.c_void_p),
        ]

    _HOOK_PROC_TYPE = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_int, ctypes.c_uint,
        ctypes.POINTER(KBDLLHOOKSTRUCT), ctypes.c_void_p
    )
    _mute_hook_proc = None  # keep reference alive to prevent GC

    def _mute_key_hook_proc(n_code, w_param, l_param, _hook_id=None):
        """Hook callback: only acts on VK_VOLUME_MUTE, passes everything else."""
        if n_code >= 0 and w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
            if l_param:
                kb = l_param.contents
                if kb.vkCode == VK_VOLUME_MUTE:
                    QTimer.singleShot(50, refresh_tray_icon_for_mute_state)
        return user_32.CallNextHookEx(_hook_id, n_code, w_param, l_param)

    def install_mute_key_hook():
        """Install a keyboard hook that only detects the mute key."""
        global _mute_hook_id, _mute_hook_proc
        try:
            _mute_hook_proc = _HOOK_PROC_TYPE(_mute_key_hook_proc)
            _mute_hook_id = user_32.SetWindowsHookExW(WH_KEYBOARD_LL, _mute_hook_proc, 0, 0)
            if not _mute_hook_id:
                err = ctypes.get_last_error()
                signals.error_signal.emit(f"Failed to install mute key hook (error {err})")
        except Exception as e:
            signals.error_signal.emit(f"Error installing mute key hook: {e}")

    def remove_mute_key_hook():
        """Remove the mute-key-only keyboard hook."""
        global _mute_hook_id, _mute_hook_proc
        if _mute_hook_id:
            # noinspection PyBroadException
            try:
                user_32.UnhookWindowsHookEx(_mute_hook_id)
            except Exception:
                pass
            _mute_hook_id = None
            _mute_hook_proc = None

    def change_volume(hex_key_code):
        volume_control(hex_key_code)
        # Volume changes asynchronously; refresh the tooltip shortly after.
        QTimer.singleShot(150, refresh_tray_tooltip)

    # --- Tray-icon wheel volume control -------------------------------------
    # QSystemTrayIcon exposes no mouse-wheel signal, so listen for wheel
    # events globally (pynput) and only act while the cursor is over the
    # notification (tray) area of the taskbar.
    _wheel_listener: list[mouse.Listener | None] = [None]
    # (x, y, width, height) in physical pixels; refreshed on the GUI thread
    # so the pynput listener thread never queries Qt objects directly.
    _tray_rect: list[tuple[float, float, float, float] | None] = [None]

    def _refresh_tray_rect():
        try:
            rect = classic_tray.geometry()
            if not rect.isNull() and rect.width() > 0:
                # Qt geometry is in logical pixels, but the pynput listener
                # (in this DPI-aware process) reports physical pixels.
                # Convert to physical so the two coordinate systems match
                # on scaled displays (e.g. 225% => factor 2.25).
                dpr = QApplication.primaryScreen().devicePixelRatio()
                _tray_rect[0] = (rect.x() * dpr, rect.y() * dpr,
                                 rect.width() * dpr, rect.height() * dpr)
        except (RuntimeError, AttributeError, TypeError, ValueError):
            pass

    def _cursor_over_tray_area(x=None, y=None):
        try:
            if x is None or y is None:
                x, y = win32api.GetCursorPos()
            rect = _tray_rect[0]
            if rect is not None:  # (x, y, width, height) in physical pixels
                pad = 16  # px slack around the icon, any taskbar orientation
                rx, ry, rw, rh, = rect
                return (rx - pad <= x < rx + rw + pad
                        and ry - pad <= y < ry + rh + pad)
            # Fallback: find which edge the taskbar is on and test the
            # notification-area end of it (right for top/bottom, bottom
            # for left/right taskbars).
            hwnd = win32gui.FindWindow("Shell_TrayWnd", None)
            if not hwnd:
                return False
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if not (left <= x < right and top <= y < bottom):
                return False
            margin = 700
            if right - left > bottom - top:  # horizontal taskbar
                return x >= right - margin
            return y >= bottom - margin
        except (AttributeError, TypeError, ValueError, OSError, pywintypes.error):
            return False

    def _on_tray_scroll(x, y, _dx, dy):
        if not dy or not _cursor_over_tray_area(x, y):
            return
        # pynput reports one unit per wheel detent.
        for _ in range(max(1, abs(dy))):
            (signals.volume_up_signal if dy > 0
             else signals.volume_down_signal).emit()

    def tray_wheel_listener():
        global wheel_thread_running
        listener = mouse.Listener(on_scroll=_on_tray_scroll)
        _wheel_listener[0] = listener
        listener.start()
        try:
            while wheel_thread_running:
                time.sleep(0.1)
        finally:
            listener.stop()
            listener.join()
            _wheel_listener[0] = None

    def mute():
        cmd = [
            "powershell.exe",
            "-command",
            "(New-Object -ComObject WScript.Shell).SendKeys([char]173)"
        ]
        run_audio_cycling(cmd)
        # Update tray icon to reflect mute state (keyboard mute toggles, so check current state)
        QTimer.singleShot(200, refresh_tray_icon_for_mute_state)

    def toggle_mute():
        """Toggle master mute state globally via the default render endpoint."""
        try:
            device = AudioUtilities.GetSpeakers()
            if device is None:
                return
            vol = device.EndpointVolume
            current = bool(vol.GetMute())
            vol.SetMute(0 if current else 1, None)
            # Update tray icon to reflect mute state
            icon_path = r'Dependency\Resources\sound_muted.ico' if not current else r'Dependency\Resources\sound.ico'
            classic_tray.setIcon(QIcon(icon_path))
            QTimer.singleShot(150, refresh_tray_tooltip)
        except (COMError, AttributeError, TypeError, ValueError):
            pass

    def register_hotkey(keys, callback, repeat_delay=1.0):
        global hotkeys, last_trigger
        """Register a hotkey combo like ('CTRL','SHIFT','F12') with optional custom repeat delay."""
        combo = frozenset(VK[k] for k in keys)
        hotkeys[combo] = callback
        last_trigger[combo] = 0  # initialize last trigger time
        hotkey_repeat_delays[combo] = repeat_delay

    def shortcuts_listener(poll_interval=0.1, repeat_delay=1):
        global shortcut_thread_running
        register_hotkey(("CTRL", "ALT", "LEFT"), signals.cycle_left_signal.emit)
        register_hotkey(("CTRL", "ALT", "RIGHT"), signals.cycle_right_signal.emit)
        register_hotkey(("CTRL", "ALT", "UP"), signals.volume_up_signal.emit, repeat_delay=0.1)
        register_hotkey(("CTRL", "ALT", "DOWN"), signals.volume_down_signal.emit, repeat_delay=0.1)
        register_hotkey(("CTRL", "ALT", "INSERT"), signals.mute_signal.emit)

        while shortcut_thread_running:
            for combo, cb in hotkeys.items():
                if all(user_32.GetAsyncKeyState(vk) & 0x8000 for vk in combo):
                    now = time.time()
                    # Use per-hotkey repeat delay if set, otherwise use default
                    delay = hotkey_repeat_delays.get(combo, repeat_delay)
                    if now - last_trigger[combo] > delay:
                        last_trigger[combo] = now
                        cb()
            time.sleep(poll_interval)

    def close_tray_icon():
        global shortcut_thread_running, shutting_down
        global wheel_thread_running
        remove_mute_key_hook()  # Remove keyboard hook
        unregister_volume_change_callback()  # Clean up COM callback
        wheel_thread_running = False
        if wheel_thread.isRunning():
            wheel_thread.quit()
            wheel_thread.wait()
        shortcut_thread_running = False
        shortcut_thread.wait()
        move_thread.wait()
        shutting_down = True
        movable_watchdog.wait()
        classic_tray.hide()
        app.exit()
        sys.exit()

    def on_tray_activated(reason):
        global flag
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            launch_and_move_window()
            flag = True
        elif reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            signals.toggle_mute_signal.emit()

    # noinspection SpellCheckingInspection
    def get_sndvol_window(hwnd, extra):
        """
        Callback function used by EnumWindows.
        'extra' is a list used to store the found hwnd.
        """
        # Get the window title and class
        title = win32gui.GetWindowText(hwnd)
        class_name = win32gui.GetClassName(hwnd)

        # Search for "Volume Mixer" in title OR common sndvol class names
        if "Volume Mixer" in title or class_name == "VolumeMixer":
            # Only pick windows that are actually visible
            if win32gui.IsWindowVisible(hwnd):
                extra.append(hwnd)  # Store the handle in the list

    # noinspection SpellCheckingInspection
    def find_sndvol_hwnd():
        """
        Searches all open windows to find one that matches the Volume Mixer.
        """
        target_list = []  # This acts as our container for the result

        # Enumerate all top-level windows
        # Pass target_list as the 'extra' parameter to the callback
        win32gui.EnumWindows(get_sndvol_window, target_list)

        # Return the first match found, or None if empty
        return target_list[0] if target_list else None

    def detect_snd_vol_close():
        global suspended_processes
        while not shutting_down:
            # noinspection SpellCheckingInspection
            if not is_process_running("sndvol.exe"):
                for process in suspended_processes:
                    psutil.Process(process).suspend()
                suspended_processes = []
                break
            time.sleep(1)

    def on_click(x, y, _, __):
        global flag, suspended_processes
        if movable:
            flag = False
            movable_watchdog.start()
            return

        hwnd = find_sndvol_hwnd()
        if hwnd:
            # Get the current window coordinates
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)

            # Check if the click is OUTSIDE the box
            if not (left <= x <= right and top <= y <= bottom):
                # noinspection SpellCheckingInspection
                subprocess.call('taskkill /im sndvol.exe /F', creationflags=subprocess.CREATE_NO_WINDOW)
                flag = False
                for process in suspended_processes:
                    psutil.Process(process).suspend()
                suspended_processes = []
        else:
            pass

    def start_mouse_listener():
        global flag
        flag = True
        with mouse.Listener(on_click=on_click):
            while flag:
                time.sleep(1)
                continue

    def find_hwnd_by_pid(pid, timeout=5):
        hwnd_list = []

        def callback(hwnd, _):
            _, found_pid = win32process.GetWindowThreadProcessId(hwnd)
            if found_pid == pid and win32gui.IsWindowVisible(hwnd):
                hwnd_list.append(hwnd)
            return True

        # Wait until window exists or timeout
        start = time.time()
        while time.time() - start < timeout:
            # noinspection PyBroadException
            try:
                hwnd_list.clear()
                hwnd_list.clear()
                win32gui.EnumWindows(callback, None)
                if hwnd_list:
                    break
            except Exception:
                time.sleep(0.1)
        return hwnd_list

    def move_window_dynamic(hwnd, mon_info, process):
        """
        Moves the window to the corner opposite of the taskbar placement.
        """
        if not hwnd:
            return False

        # Get current window size
        placement = list(win32gui.GetWindowPlacement(hwnd))
        left, top, right, bottom = placement[4]
        width = right - left
        height = bottom - top

        # Work area (excludes taskbar), Full area (entire screen)
        # Format: (left, top, right, bottom)
        work = mon_info['Work']
        full = mon_info['Monitor']

        # Detect Taskbar Position
        taskbar_top = work[1] > full[1]
        taskbar_bottom = work[3] < full[3]
        taskbar_left = work[0] > full[0]
        taskbar_right = work[2] < full[2]

        # DEFAULT: Bottom Right
        new_x = work[2] - width
        new_y = work[3] - height

        # DYNAMIC LOGIC: Move opposite of taskbar
        if taskbar_right:
            # Taskbar is on the right -> Move to LEFT
            new_x = work[2] - width
            new_y = work[3] - height  # Keep it bottom unless top taskbar exists
        elif taskbar_left:
            # Taskbar is on the left -> Move to RIGHT
            new_x = work[1]
            new_y = work[3] - height  # Keep it bottom unless top taskbar exists
        elif taskbar_top:
            # Taskbar is on top -> Move to BOTTOM RIGHT
            new_x = work[2] - width
            new_y = work[0]
        elif taskbar_bottom:
            # Taskbar is on bottom -> Move to TOP RIGHT
            new_x = work[2] - width
            new_y = work[3] - height

        # Apply the calculated position
        placement[4] = (
            new_x,
            new_y,
            new_x + width,
            new_y + height
        )

        win32gui.SetWindowPlacement(hwnd, tuple(placement))
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)

        # Focus window
        fg = win32gui.GetForegroundWindow()
        if fg != hwnd:
            win32gui.SetForegroundWindow(hwnd)

        # Special handling for (Volume Mixer) resize logic
        # Assuming custom_width is defined globally or passed in
        global custom_width
        # noinspection SpellCheckingInspection
        if 'custom_width' in globals() and custom_width != 0 and process == "sndvol":
            win32gui.SetWindowPos(
                hwnd,
                None,
                0,
                0,
                custom_width,
                0,
                win32con.SWP_NOMOVE | win32con.SWP_NOZORDER
            )

            # Re-calculate bounds after the resize to ensure it's still on screen
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            mon_left, mon_top, mon_right, mon_bottom = work

            adj_x, adj_y = left, top

            if right > mon_right:
                adj_x -= right - mon_right
            if bottom > mon_bottom:
                adj_y -= bottom - mon_bottom
            if left < mon_left:
                adj_x += mon_left - left
            if top < mon_top:
                adj_y += mon_top - top

            if adj_x != left or adj_y != top:
                win32gui.SetWindowPos(
                    hwnd,
                    None,
                    adj_x,
                    adj_y,
                    0,
                    0,
                    win32con.SWP_NOSIZE | win32con.SWP_NOZORDER
                )

        return True

    def pid_callback(hwnd, pid):
        global found_windows
        # Get the process ID for the window (PID)
        _, found_pid = win32process.GetWindowThreadProcessId(hwnd)
        if found_pid == pid:
            found_windows.append(hwnd)

    # noinspection PyTypeHints
    def find_window_by_pid(pid):
        win32gui.EnumWindows(pid_callback, pid)
        if found_windows:
            return found_windows[0]
        else:
            return None

    def is_process_running(process_name: str) -> bool:
        # Take a snapshot of all processes
        h_snapshot = KERNEL_32.CreateToolhelp32Snapshot(0x00000002, 0)
        if h_snapshot == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())

        entry = ProcessCheckEntry32()
        entry.dwSize = ctypes.sizeof(ProcessCheckEntry32)

        found = False
        if KERNEL_32.Process32First(h_snapshot, ctypes.byref(entry)):
            while True:
                exe_name = entry.szExeFile.decode(errors='ignore')
                if exe_name.lower() == process_name.lower():
                    found = True
                    break
                if not KERNEL_32.Process32Next(h_snapshot, ctypes.byref(entry)):
                    break

        KERNEL_32.CloseHandle(h_snapshot)
        return found

    def launch_and_move_window():
        global found_windows, suspended_processes
        # noinspection SpellCheckingInspection
        if is_process_running("sndvol.exe"):
            return
        #noinspection SpellCheckingInspection
        r = find_risky()
        if not r:
            launch_normally()
        else:
            for _, pid, sus_p, _, _ in find_risky():
                if sus_p:
                    psutil.Process(pid).resume()
                    suspended_processes.append(pid)
            launch_normally()
            for sus in suspended_processes:
                handle = find_window_by_pid(sus)
                user_32.ShowWindow(handle, win32con.SW_MINIMIZE)
            found_windows = []

    def launch_normally():
        global x_min, y_min, x_max, y_max
        # noinspection SpellCheckingInspection
        proc = subprocess.Popen("sndvol", startupinfo=startupinfo, creationflags=subprocess.CREATE_NO_WINDOW)
        hw_nds = find_hwnd_by_pid(proc.pid)
        title = ""
        for hwnd in hw_nds:
            title = win32gui.GetWindowText(hwnd)
        hwnd = win32gui.FindWindow(None, title)
        monitor = win32api.MonitorFromWindow(hwnd)
        mon_info = win32api.GetMonitorInfo(monitor)
        # noinspection SpellCheckingInspection
        moved = move_window_dynamic(hwnd, mon_info, "sndvol")

        while not moved:
            # noinspection SpellCheckingInspection
            moved = move_window_dynamic(hwnd, mon_info, "sndvol")
            time.sleep(0.1)

        while True:
            window = list(win32gui.GetWindowPlacement(hwnd))
            left, top, right, bottom = window[4]
            width = right - left
            height = bottom - top
            if window:
                x_min, y_min = left, top
                x_max, y_max = left + width, top + height
                if (x_min == 0 and y_min == 0) or (x_max == 0 and y_max == 0):
                    time.sleep(0.1)
                    continue
                move_thread.start()
                break
            else:
                time.sleep(0.1)

    def about_page():
        subprocess.Popen("start https://github.com/7gxycn08/ClassicMixer",
                         shell=True, creationflags=subprocess.CREATE_NEW_CONSOLE)

    def sound_output():
        # noinspection SpellCheckingInspection
        subprocess.Popen(r"C:\Windows\System32\mmsys.cpl",startupinfo=startupinfo,
                         creationflags=subprocess.CREATE_NO_WINDOW, shell=True)

        while True:
            hwnd = user_32.FindWindowW("#32770", "Sound")

            if hwnd and user_32.IsWindowVisible(hwnd):
                user_32.ShowWindow(hwnd, 11) # Force minimize
                break

        monitor = win32api.MonitorFromWindow(hwnd)
        mon_info = win32api.GetMonitorInfo(monitor)
        # noinspection SpellCheckingInspection
        move_window_dynamic(hwnd, mon_info, "mmsys")

    def start_box_check(status):
        if status:
            add_to_startup()
        else:
            remove_start_shortcut()

    def check_task():
        task_name = "ClassicMixer"
        result = subprocess.run(
            ["schtasks", "/query", "/tn", task_name],
            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW
        )
        return result.returncode

    def remove_start_shortcut():
        result = check_task()
        if result == 0:
            # noinspection PyBroadException
            try:
                subprocess.run(["schtasks", "/delete", "/tn", "ClassicMixer", "/f"], check=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            except Exception:
                pass

    def add_to_startup():
        result = check_task()
        if result == 0:
            pass
        else:
            # noinspection PyBroadException
            try:
                work_dir = os.getcwd()
                app_path = f"{os.getcwd()}\\classicmixer.exe"
                username = os.getlogin()
                task_name = "ClassicMixer"

                ps_command = fr'''
                $action = New-ScheduledTaskAction -Execute "{app_path}" -WorkingDirectory "{work_dir}"
                $trigger = New-ScheduledTaskTrigger -AtLogOn -User "{username}"
                $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
                $principal = New-ScheduledTaskPrincipal -UserId "{username}" -LogonType Interactive -RunLevel Highest

                $params = @{{
                    TaskName  = "{task_name}"
                    Action    = $action
                    Trigger   = $trigger
                    Settings  = $settings
                    Principal = $principal
                    Force     = $true
                }}

                Register-ScheduledTask @params
                '''

                subprocess.run(
                    ["powershell", "-NonInteractive", "-Command", ps_command],
                    check=True,
                    creationflags=subprocess.CREATE_NO_WINDOW
                )
            except Exception:
                pass

    def start_box_clicked(checked):
        app_settings.setValue("Start_at_boot", checked)
        if start_box.isChecked():
            add_to_startup()
        else:
            remove_start_shortcut()

    def shortcut_box_clicked(checked):
        global shortcut_thread_running, shortcut_thread
        app_settings.setValue("Enable_Shortcuts", checked)
        try:
            if checked:
                if shortcut_thread is None or not shortcut_thread.isRunning():
                    shortcut_thread.run = shortcuts_listener
                    shortcut_thread.start()
                    shortcut_thread_running = True
            if not checked:
                shortcut_thread_running = False
                shortcut_thread.wait()
                shortcut_thread = QThread()
        except Exception as e:
            signals.error_signal.emit(f"Error in shortcut_box_clicked: {e}")

    def movable_box_trigger(checked):
        global movable
        app_settings.setValue("Movable_Window", checked)
        if movable_box.isChecked():
            movable = True
        else:
            movable = False

    def on_error_show_msg(message):
        warning_message_box = QMessageBox()
        warning_message_box.setWindowTitle("ClassicMixer Error")
        warning_message_box.setWindowIcon(QIcon(r"Dependency\Resources\sound.ico"))
        warning_message_box.setFixedSize(400, 200)
        warning_message_box.setIcon(QMessageBox.Icon.Critical)
        warning_message_box.setText(message)
        warning_message_box.exec()

    class Signals(QObject):
        cycle_left_signal = Signal()
        cycle_right_signal = Signal()
        volume_up_signal = Signal()
        volume_down_signal = Signal()
        mute_signal = Signal()
        toggle_mute_signal = Signal()
        error_signal = Signal(str)

    app = QApplication(sys.argv)
    move_thread = QThread()
    move_thread.run = start_mouse_listener
    movable_watchdog = QThread()
    movable_watchdog.run = detect_snd_vol_close
    app.setStyle("Fusion")
    app_settings = QSettings("7gxycn08@Github", "ClassicMixer")
    classic_tray = QSystemTrayIcon()
    classic_tray.setToolTip("Classic Mixer v3.6")
    classic_tray.setIcon(QIcon(r'Dependency\Resources\sound.ico'))
    module_available = is_module_installed("AudioDeviceCmdlets")
    signals = Signals()
    signals.cycle_left_signal.connect(cycle_audio_left)
    signals.cycle_right_signal.connect(cycle_audio_right)
    signals.volume_up_signal.connect(lambda: change_volume(0xAF))
    signals.volume_down_signal.connect(lambda: change_volume(0xAE))
    signals.error_signal.connect(on_error_show_msg)
    signals.mute_signal.connect(mute)
    signals.toggle_mute_signal.connect(toggle_mute)

    if not module_available:
        install_module()

    menu = QMenu()
    menu.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
    menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.FramelessWindowHint)

    sound_output_button = QAction(QIcon(r"Dependency\Resources\gear.ico"), 'Sound Output')
    sound_output_button.triggered.connect(sound_output)

    start_box =  QAction("Start at login", menu)
    start_box.setCheckable(True)
    start_check = bool(app_settings.value("Start_at_boot", defaultValue=False, type=bool))
    start_box.setChecked(start_check)
    start_box.toggled.connect(lambda: start_box_clicked(start_box.isChecked()))
    start_box_check(start_box.isChecked())

    shortcuts_box = QAction("Enable Shortcuts", menu)
    shortcuts_box.setCheckable(True)
    shortcuts_check = bool(app_settings.value("Enable_Shortcuts", defaultValue=False, type=bool))
    shortcuts_box.setChecked(shortcuts_check)
    shortcuts_box.toggled.connect(lambda: shortcut_box_clicked(shortcuts_box.isChecked()))

    movable_box = QAction("Movable Audio Window", menu)
    movable_box.setCheckable(True)
    movable_check = bool(app_settings.value("Movable_Window", defaultValue=False, type=bool))
    movable_box.setChecked(movable_check)
    movable_box.toggled.connect(lambda: movable_box_trigger(movable_box.isChecked()))
    # Set movable value initially to load it's state.
    movable = movable_box.isChecked()

    menu.addSeparator()

    about_button = QAction(QIcon(r"Dependency\Resources\about.ico"), 'About')
    about_button.triggered.connect(about_page)

    action_exit = QAction(QIcon(r"Dependency\Resources\exit.ico"), 'Exit')
    action_exit.triggered.connect(close_tray_icon)

    menu.addActions([sound_output_button, start_box, shortcuts_box, movable_box, about_button, action_exit])

    classic_tray.activated.connect(on_tray_activated)
    classic_tray.setContextMenu(menu)

    # Initial start if checked
    if shortcuts_box.isChecked():
        shortcut_thread.run = shortcuts_listener
        shortcut_thread.start()

    wheel_thread.run = tray_wheel_listener
    wheel_thread.start()

    classic_tray.show()
    refresh_tray_tooltip()
    register_volume_change_callback()  # Listen for system-wide mute/volume changes
    install_mute_key_hook()  # Detect hardware mute key (VK_VOLUME_MUTE only)
    tray_rect_timer = QTimer()
    tray_rect_timer.timeout.connect(_refresh_tray_rect)
    tray_rect_timer.start(250)
    _refresh_tray_rect()
    volume_timer = QTimer()
    volume_timer.timeout.connect(refresh_tray_tooltip)
    volume_timer.start(1000)

    app.exec()

if __name__ == '__main__':
    tray_icon()