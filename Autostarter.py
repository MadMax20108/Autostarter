import re
import socket
from functools import partial
import customtkinter as ctk
from tkinter import filedialog, Menu, messagebox
import psutil
import subprocess
import json
import threading
import time
import os
import win32api
import win32com.client
import pystray
import win32event
import winerror
from PIL import Image, ImageDraw, ImageTk
import win32gui, win32con, win32ui
import sys
import ctypes
import shutil
from pathlib import Path
import winreg
from pyrr.rectangle import left

# ----------------------------
APP_DATA_DIR = os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Autostarter")
os.makedirs(APP_DATA_DIR, exist_ok=True)
CONFIG_FILE = os.path.join(APP_DATA_DIR, "config.json")
# Einmalige Übernahme der bisherigen Konfiguration aus dem Programmordner.
_legacy_config = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "config.json")
if not os.path.exists(CONFIG_FILE) and os.path.isfile(_legacy_config):
    try: shutil.copy2(_legacy_config, CONFIG_FILE)
    except OSError: CONFIG_FILE = _legacy_config
ICON_DIR = "icons"
os.makedirs(ICON_DIR, exist_ok=True)
app_buttons_left = {}
app_buttons_right = {}
PORT = 65432
tray_icon = None
is_autostart = "--autostart" in sys.argv
edit_index = None
editing_label = None

# ----------------------------
# CONFIG
def load_config():
    if os.path.exists(CONFIG_FILE):
        cfg = json.load(open(CONFIG_FILE))
        cfg.setdefault("rules", [])
        cfg.setdefault("hidden_apps", [])
        cfg.setdefault("is_open", False)
        cfg.setdefault("mqtt", False)
        cfg.setdefault("mqtt_host", "")
        # Migration: remove the old example IP that was previously prefilled.
        if cfg.get("mqtt_host") == "192.168.1.10":
            cfg["mqtt_host"] = ""
        cfg.setdefault("mqtt_port", 1883)
        old_topic = cfg.get("mqtt_topic", "autostarter/pc/power")
        if old_topic == "autostarter/pc/power":
            old_topic = "autostarter"
        cfg["mqtt_topic"] = old_topic
        cfg.setdefault("mqtt_device_name", socket.gethostname())
        cfg.setdefault("mqtt_username", "")
        cfg.setdefault("mqtt_password", "")
        cfg.setdefault("auto_updates", False)
        cfg.setdefault("auto_update_interval_hours", 24)
        cfg.setdefault("update_exclusions", [])
        cfg.setdefault("last_auto_update", 0)
        return cfg
    return {
        "theme":"dark", "rules":[], "hidden_apps":[], "is_open":False,
        "mqtt":False, "mqtt_host":"", "mqtt_port":1883,
        "mqtt_topic":"autostarter", "mqtt_device_name":socket.gethostname(),
        "mqtt_username":"", "mqtt_password":"",
        "auto_updates":False, "auto_update_interval_hours":24,
        "update_exclusions":[], "last_auto_update":0
    }

def save_config():
    with open(CONFIG_FILE,"w") as f:
        json.dump(config,f,indent=4)

config = load_config()
_device_slug = re.sub(r"[^a-z0-9_]+", "_", str(config.get("mqtt_device_name", socket.gethostname())).lower()).strip("_") or "windows_pc"
_topic_prefix = str(config.get("mqtt_topic", "autostarter")).strip().strip("/")
response_topic = f"{_topic_prefix}/{_device_slug}/response"
auto_updates_topic = f"{_topic_prefix}/{_device_slug}/auto_updates"

SERVICE_HOST, SERVICE_PORT = "127.0.0.1", 65433
def service_command(command):
    """Steuert den lokalen Autostarter-Dienst über die nur lokal gebundene IPC."""
    try:
        with socket.create_connection((SERVICE_HOST, SERVICE_PORT), timeout=2) as sock:
            sock.sendall(command.encode("utf-8"))
        return True
    except OSError:
        return False

def ensure_service_started():
    # Die Installationsroutine konfiguriert den Dienst auf automatischen Start.
    # Bei einem erneuten GUI-Start nach Tray-Beenden wird er wieder gestartet.
    try:
        subprocess.run(["sc.exe", "start", "AutostarterService"], capture_output=True, timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass

# ----------------------------
# SINGLE INSTANCE LOCK
def notify_existing_instance():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("127.0.0.1", PORT))
        s.send(b"SHOW")
        s.close()
    except:
        pass

mutex_name = "Autostarter_Mutex_12345"

mutex = win32event.CreateMutex(None, False, mutex_name)
last_error = win32api.GetLastError()

if last_error == winerror.ERROR_ALREADY_EXISTS:
    notify_existing_instance()
    sys.exit()
# ----------------------------
# ADMIN CHECK
def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin()
    except:
        return False

def needs_admin():
    exe_path = os.path.abspath(sys.argv[0])
    program_files = os.environ.get("ProgramFiles","")
    program_files_x86 = os.environ.get("ProgramFiles(x86)","")
    if exe_path.startswith(program_files) or exe_path.startswith(program_files_x86):
        return True
    try:
        test_file = os.path.join(ICON_DIR,"test.tmp")
        with open(test_file,"w") as f: f.write("test")
        os.remove(test_file)
        return False
    except:
        return True

def restart_as_admin():
    ctypes.windll.shell32.ShellExecuteW(None,"runas",sys.executable," ".join(sys.argv),None,1)

# ----------------------------
# SUBPROCESS HELPER
def hidden_subprocess_kwargs():
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "creationflags": subprocess.CREATE_NO_WINDOW,
        "startupinfo": startupinfo
    }


# Autostarter startet absichtlich ohne Administratorrechte.
# Nur ein lokales Update darf bei erkanntem Bedarf gezielt UAC anfordern.
# ----------------------------
# SHORTCUT RESOLVE
def resolve_shortcut(path):
    try:
        shell = win32com.client.Dispatch("WScript.Shell")
        shortcut = shell.CreateShortCut(path)
        return shortcut.Targetpath
    except:
        return None

# ----------------------------
# AUTOSTART
def add_to_startup():
    startup_folder = os.path.join(os.environ["APPDATA"], r"Microsoft\Windows\Start Menu\Programs\Startup")
    script_path = os.path.abspath(sys.argv[0])
    shortcut_path = os.path.join(startup_folder, "Autostarter.lnk")
    if config.get("autostart", True):
        if not os.path.exists(shortcut_path):
            shell = win32com.client.Dispatch("WScript.Shell")
            shortcut = shell.CreateShortCut(shortcut_path)
            shortcut.Arguments = "--autostart"
            shortcut.Targetpath = script_path
            shortcut.WorkingDirectory = os.path.dirname(script_path)
            shortcut.save()
    else:
        if os.path.exists(shortcut_path):
            try:
                os.remove(shortcut_path)  # Datei oder Symlink löschen
            except Exception as e:
                print(f"Fehler beim Löschen von '{shortcut_path}': {e}")


# ----------------------------
# APP LIST
BLACKLIST = []


def find_steam_exe():
    candidates = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for key_path in (r"Software\Valve\Steam", r"Software\WOW6432Node\Valve\Steam"):
            try:
                with winreg.OpenKey(hive, key_path) as key:
                    for value_name in ("SteamExe", "InstallPath"):
                        try:
                            value, _ = winreg.QueryValueEx(key, value_name)
                            candidates.append(value)
                        except OSError:
                            pass
            except OSError:
                pass
    candidates += [
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Steam", "steam.exe"),
        r"C:\Program Files\Steam\steam.exe",
    ]
    for candidate in candidates:
        candidate = os.path.expandvars(str(candidate).strip().strip('"'))
        if os.path.isdir(candidate):
            candidate = os.path.join(candidate, "steam.exe")
        if os.path.isfile(candidate) and os.path.basename(candidate).lower() == "steam.exe":
            return os.path.abspath(candidate)
    return None


def get_steam_games():
    steam_exe = find_steam_exe()
    if not steam_exe:
        return []
    root = os.path.dirname(steam_exe)
    libraries = [root]
    vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
    try:
        text_vdf = Path(vdf).read_text(encoding="utf-8", errors="replace")
        for raw in re.findall(r'"path"\s*"((?:[^"\\]|\\.)*)"', text_vdf):
            path = os.path.normpath(raw.replace("\\\\", "\\"))
            if os.path.isdir(path) and path not in libraries:
                libraries.append(path)
    except OSError:
        pass

    games, seen = [], set()
    for library in libraries:
        steamapps = os.path.join(library, "steamapps")
        if not os.path.isdir(steamapps):
            continue
        for manifest in Path(steamapps).glob("appmanifest_*.acf"):
            try:
                data = manifest.read_text(encoding="utf-8", errors="replace")
                appid = re.search(r'"appid"\s*"(\d+)"', data)
                name = re.search(r'"name"\s*"([^"]+)"', data)
                folder = re.search(r'"installdir"\s*"([^"]+)"', data)
                if not (appid and name and folder):
                    continue
                appid = appid.group(1)
                install_dir = os.path.join(steamapps, "common", folder.group(1))
                if appid in seen or not os.path.isdir(install_dir):
                    continue
                target = f"steam://rungameid/{appid}"
                games.append({
                    "name": f"Steam · {name.group(1)}", "path": target,
                    "exe": steam_exe, "launch_target": target,
                    "app_id": appid, "install_dir": os.path.abspath(install_dir),
                    "process_name": f"steam:{appid}", "is_steam": True,
                })
                seen.add(appid)
            except (OSError, UnicodeError):
                continue
    return games


def get_apps_names():
    paths = [
        os.path.join(os.environ["PROGRAMDATA"], "Microsoft\\Windows\\Start Menu\\Programs"),
        os.path.join(os.environ["APPDATA"], "Microsoft\\Windows\\Start Menu\\Programs")
    ]
    apps=[]
    seen=set()
    for path in paths:
        for root, dirs, files in os.walk(path):
            for file in files:
                if file.endswith(".lnk"):
                    name = file.replace(".lnk","")
                    if name.lower() in seen: continue
                    full_path = os.path.join(root,file)
                    exe_path = resolve_shortcut(full_path)
                    if not exe_path: continue
                    exe_name = os.path.basename(exe_path).lower()
                    if exe_name in BLACKLIST: continue
                    apps.append({"name":name,"path":full_path,"exe":exe_path})
                    seen.add(name.lower())
    for game in get_steam_games():
        if game["name"].casefold() not in seen:
            apps.append(game)
            seen.add(game["name"].casefold())
    return sorted(apps,key=lambda x:x["name"].lower())

apps_list = get_apps_names()

# ----------------------------
# ICON CACHING
def icon_path_for_app(exe_path):
    name = os.path.basename(exe_path)
    return os.path.join(ICON_DIR,f"{name}.png")

def extract_icon(exe_path,path):
    try:
        large,_ = win32gui.ExtractIconEx(exe_path,0)
        if not large: return False
        hicon = large[0]
        hdc = win32gui.GetDC(0)
        hdc_mem = win32gui.CreateCompatibleDC(hdc)
        width,height=32,32
        hbmp=win32gui.CreateCompatibleBitmap(hdc,width,height)
        win32gui.SelectObject(hdc_mem,hbmp)
        win32gui.DrawIconEx(hdc_mem,0,0,hicon,width,height,0,None,win32con.DI_NORMAL)
        bmp = win32ui.CreateBitmapFromHandle(hbmp)
        bmpinfo = bmp.GetInfo()
        bmpstr = bmp.GetBitmapBits(True)
        image = Image.frombuffer('RGB',(bmpinfo['bmWidth'],bmpinfo['bmHeight']),bmpstr,'raw','BGRX',0,1)
        image.save(path)
        win32gui.DestroyIcon(hicon)
        win32gui.DeleteDC(hdc_mem)
        win32gui.ReleaseDC(0,hdc)
        win32gui.DeleteObject(hbmp)
        return True
    except:
        return False

def get_icon(exe_path):
    path = icon_path_for_app(exe_path)
    if os.path.exists(path):
        return ctk.CTkImage(Image.open(path),size=(20,20))
    if extract_icon(exe_path,path):
        return ctk.CTkImage(Image.open(path),size=(20,20))
    img = Image.new("RGBA",(20,20),(200,200,200,255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0,0,19,19),fill=(150,150,150,255))
    return ctk.CTkImage(img,size=(20,20))

# ----------------------------
# FILTER HIDDEN & EXISTING
def filtered_apps_list():
    return [a for a in apps_list if a["name"] not in config["hidden_apps"] and os.path.exists(a["exe"])]

# ----------------------------
# MAIN APP
app = ctk.CTk()

def socket_listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", PORT))
    s.listen(1)
    while True:
        conn, _ = s.accept()
        data = conn.recv(1024)
        if data == b"SHOW":
            app.after(0, restore_window)
        elif data.startswith(b"SERVICE|"):
            payload = data[8:].decode("utf-8", "replace").strip()
            if payload.startswith(("UPDATE_", "AUTO_UPDATES_")):
                app.after(0, lambda value=payload: handle_service_update_command(value))
        conn.close()
def restore_window():
    app.deiconify()
    app.lift()
    app.attributes('-topmost', True)
    app.after(100, lambda: app.attributes('-topmost', False))
    app.focus_force()

threading.Thread(target=socket_listener, daemon=True).start()
app.geometry("1100x700")
app.title("Autostarter")
img = Image.open("logo_dark.png").convert("RGBA")
img = img.resize((1100,700))
tk_img = ImageTk.PhotoImage(img)
app.iconphoto(False, tk_img)
app.withdraw()  # bis Ladefenster fertig
# ----------------------------
# LADEFENSTER
def load_icons_with_progress(callback):
    splash = ctk.CTkToplevel(app)
    splash.geometry("300x100")
    splash.overrideredirect(True)
    splash.grab_set()
    label = ctk.CTkLabel(splash, text="Lade Icons...", font=("Segoe UI",16))
    label.pack(expand=True,pady=20)
    app.update()
    total = len(apps_list)
    for i, app_info in enumerate(apps_list):
        get_icon(app_info["exe"])
        label.configure(text=f"Lade Icons... {i+1}/{total}")
        splash.update()
    splash.destroy()
    app.after(0, callback)

def on_icons_loaded():
    if is_autostart:
        minimize_to_tray()   # nur Tray
    else:
        app.deiconify()      # GUI öffnen

    populate_scrollframes()
    refresh_list()

# ----------------------------
# HEADER
header = ctk.CTkFrame(app)
header.pack(fill="x",padx=10,pady=10)
logo = ctk.CTkImage(Image.open("logo_dark.png"),size=(45,45))
ctk.CTkLabel(header,image=logo,text="").pack(side="left",padx=10)
ctk.CTkLabel(header,text="Autostarter",font=("Segoe UI",28,"bold")).pack(side="left")

def change_theme(choice):
    config["theme"]=choice.lower()
    ctk.set_appearance_mode(choice.lower())
    save_config()


# ----------------------------
# SETTINGS PANEL
settings_visible = False
settings_frame = ctk.CTkFrame(app)
settings_frame.place(relx=0.5, rely=0.5, anchor="center")
settings_frame.lower()  # erstmal verstecken

def toggle_settings():
    global settings_visible
    settings_visible = not settings_visible

    if settings_visible:
        mqtt_settings_frame.place_forget()
        settings_frame.lift()
    else:
        settings_frame.lower()
ctk.CTkLabel(settings_frame, text="Einstellungen", font=("Segoe UI", 20, "bold")).pack(pady=10)

# ----------------------------
# MQTT SETTINGS PANEL
mqtt_settings_frame = ctk.CTkScrollableFrame(app, width=520, height=530, fg_color="transparent", corner_radius=0, border_width=0)
# Nicht mit lower() verstecken: nachträglich erzeugte Child-Widgets können
# sonst je nach Tk/CustomTkinter-Stacking teilweise sichtbar bleiben.
mqtt_settings_frame.place_forget()
mqtt_settings_visible = False

def toggle_mqtt_settings():
    global mqtt_settings_visible
    mqtt_settings_visible = not mqtt_settings_visible
    if mqtt_settings_visible:
        mqtt_settings_frame.place(relx=0.5, rely=0.5, anchor="center")
        mqtt_settings_frame.lift()
    else:
        mqtt_settings_frame.place_forget()

ctk.CTkLabel(mqtt_settings_frame, text="MQTT Einstellungen", font=("Segoe UI", 20, "bold")).pack(pady=(12, 8))

# ----------------------------
# SCROLLFRAMES
selected_app1=None
selected_app2=None
selected_button1=None
selected_button2=None
scroll_frame1=ctk.CTkScrollableFrame(app,width=220,height=180)
scroll_frame1.pack(padx=10,pady=5,side="left",fill="y")
scroll_frame2=ctk.CTkScrollableFrame(app,width=220,height=180)
scroll_frame2.pack(padx=10,pady=5,side="right",fill="y")

# ----------------------------
# APP SELECTION + FAVORITE + RECHTSKLICK-MENU
def select_app(path, target, button):
    global selected_app1, selected_app2, selected_button1, selected_button2

    if target == 1:
        selected_app1 = path
        # Alte Auswahl zurücksetzen
        if selected_button1:
            # Prüfen ob Favorit -> dunkelblau, sonst Standard
            name = selected_button1.cget("text")
            if "favorites" in config and name in config["favorites"]:
                selected_button1.configure(fg_color="#1a3a5f")  # Favorit dunkelblau
            else:
                selected_button1.configure(fg_color="#1f6aa5")
        selected_button1 = button
        button.configure(fg_color="#2a3f5f")  # Ausgewählte Farbe
    else:
        selected_app2 = path
        if selected_button2:
            name = selected_button2.cget("text")
            if "favorites" in config and name in config["favorites"]:
                selected_button2.configure(fg_color="#1a3a5f")
            else:
                selected_button2.configure(fg_color="#1f6aa5")
        selected_button2 = button
        button.configure(fg_color="#2a3f5f")

def hide_app(name):
    if name not in config["hidden_apps"]:
        config["hidden_apps"].append(name)
        save_config()
        path = icon_path_for_app([a["exe"] for a in apps_list if a["name"]==name][0])
        if os.path.exists(path):
            os.remove(path)
        populate_scrollframes()

def create_right_click_menu(button, name):
    menu = Menu(button, tearoff=0)
    menu.add_command(label="Ausblenden", command=lambda:[hide_app(name), menu.destroy()])
    menu.add_command(label="Favorit markieren", command=lambda:[print(f"{name} favorisiert!"), menu.destroy()])
    def show_menu(e):
        menu.tk_popup(e.x_root, e.y_root)
    button.bind("<Button-3>", show_menu)

# ----------------------------
# SCROLLFRAMES + RECHTSKLICK-MENÜ

current_menu = None

def populate_scrollframes():
    global current_menu
    global app_buttons_left
    global app_buttons_right
    # Clear frames
    for w in scroll_frame1.winfo_children(): w.destroy()
    for w in scroll_frame2.winfo_children(): w.destroy()
    app_buttons_left.clear()
    app_buttons_right.clear()
    # Apps filtern
    filtered = filtered_apps_list()

    # Favoriten oben sortieren
    favorites = config.get("favorites", [])
    filtered.sort(key=lambda a: (a["name"] not in favorites, a["name"].lower()))

    for a in filtered:
        icon = get_icon(a["exe"])

        # Farbe für Favoriten
        btn_color = "#1a3a5f" if a["name"] in favorites else None

        # LEFT BUTTON
        btn1 = ctk.CTkButton(scroll_frame1, text=a["name"], image=icon,
                             compound="left", anchor="w", fg_color=btn_color)
        btn1.configure(command=lambda path=a.get("launch_target", a["exe"]), b=btn1: select_app(path, 1, b))
        btn1.pack(fill="x", pady=2)

        # RIGHT BUTTON
        btn2 = ctk.CTkButton(scroll_frame2, text=a["name"], image=icon,
                             compound="left", anchor="w", fg_color=btn_color)
        btn2.configure(command=lambda path=a.get("launch_target", a["exe"]), b=btn2: select_app(path, 2, b))
        btn2.pack(fill="x", pady=2)

        # Mapping
        if a["name"] not in favorites:
            first_letter = a["name"][0].lower()
            if first_letter not in app_buttons_left:
                app_buttons_left[first_letter] = btn1
            if first_letter not in app_buttons_right:
                app_buttons_right[first_letter] = btn2

        # Scroll to Letter
        def smooth_scroll(canvas, target, duration=200):
            start = canvas.yview()[0]
            distance = target - start

            # Wenn sehr weit → erst vorspringen (fix gegen Glitches)
            if abs(distance) > 0.6:
                canvas.yview_moveto(target)
                return

            start_time = time.time()

            def animate():
                elapsed = (time.time() - start_time) * 1000
                progress = min(1, elapsed / duration)

                # Smooth easing
                ease = 1 - (1 - progress) ** 3

                new_pos = start + distance * ease
                canvas.yview_moveto(new_pos)

                # wichtig: Canvas neu zeichnen
                canvas.update_idletasks()

                if progress < 1:
                    app.after(15, animate)  # langsamer = stabiler

            animate()

        def scroll_to_letter(letter):
            letter = letter.lower()

            def scroll(frame, btn):
                canvas = frame._parent_canvas

                # WICHTIG: alles aktualisieren
                frame.update_idletasks()

                # echte Höhen
                content_height = frame.winfo_reqheight()
                visible_height = canvas.winfo_height()

                # Zielposition korrekt berechnen
                y = btn.winfo_y()

                max_scroll = max(1, content_height - visible_height)
                target = y / max_scroll

                target = max(0, min(1, target))  # clamp

                smooth_scroll(canvas, target)

            if letter in app_buttons_left:
                scroll(scroll_frame1, app_buttons_left[letter])

            if letter in app_buttons_right:
                scroll(scroll_frame2, app_buttons_right[letter])

        def on_key(event):
            if event.char.isalpha():
                scroll_to_letter(event.char)

        app.bind("<Key>", on_key)

        # Rechtsklick-Menü
        def create_menu(event, name=a["name"]):
            global current_menu

            # Altes Menü schließen
            if current_menu and current_menu.winfo_exists():
                current_menu.destroy()

            current_menu = ctk.CTkToplevel(app)
            current_menu.overrideredirect(True)
            current_menu.geometry(f"150x56+{event.x_root}+{event.y_root}")

            def hide_and_destroy():
                hide_app(name)
                current_menu.destroy()

            def favorite_and_destroy():
                if "favorites" not in config:
                    config["favorites"] = []
                if name not in config["favorites"]:
                    config["favorites"].append(name)
                else:
                    config["favorites"].remove(name)
                save_config()
                current_menu.destroy()
                populate_scrollframes()

            # Reihenfolge
            ctk.CTkButton(current_menu, text="Favorit", command=favorite_and_destroy).pack(fill="x")
            ctk.CTkButton(current_menu, text="Ausblenden", command=hide_and_destroy).pack(fill="x")

            # Klick außerhalb schließen
            def close_menu(event):
                global current_menu
                if current_menu and current_menu.winfo_exists():
                    current_menu.destroy()
                    current_menu = None

            app.bind("<Button-1>", close_menu)

        btn1.bind("<Button-3>", create_menu)
        btn2.bind("<Button-3>", create_menu)

def get_app_record(target):
    target = str(target)
    return next((x for x in apps_list if str(x.get("launch_target", x.get("exe"))) == target), None)


def launch_app_target(target):
    target = str(target)
    if target.lower().startswith("steam://"):
        os.startfile(target)
    elif os.path.isfile(target):
        subprocess.Popen([target], shell=False)
    else:
        raise FileNotFoundError(target)


# ----------------------------
# RULES
list_frame=ctk.CTkFrame(app)
list_frame.pack(fill="both",expand=True,padx=10,pady=10)

def refresh_list():
    for w in list_frame.winfo_children(): w.destroy()
    for i,rule in enumerate(config["rules"]):
        frame=ctk.CTkFrame(list_frame)
        frame.pack(fill="x",pady=5)
        target_record = get_app_record(rule["app2_path"])
        icon_path = target_record.get("exe") if target_record else rule["app2_path"]
        icon=get_icon(icon_path)
        ctk.CTkLabel(frame,image=icon,text="").pack(side="left",padx=5)
        ctk.CTkLabel(frame,text=f"{rule.get('app1_label', rule['app1_name'])} ➜ {rule['app2_name']}").pack(side="left")
        ctk.CTkButton(frame,text="Überschreiben",command=lambda i=i: edit_rule(i)).pack(side="right")
        ctk.CTkButton(frame,text="Löschen",fg_color="red",command=lambda i=i: delete_rule(i)).pack(side="right")

def add_rule():
    if selected_app1 and selected_app2:
        source = get_app_record(selected_app1) or {}
        target = get_app_record(selected_app2) or {}
        config["rules"].append({
            "app1_name": source.get("process_name", os.path.basename(selected_app1)),
            "app1_label": source.get("name", os.path.basename(selected_app1)),
            "app1_process_dir": source.get("install_dir", ""),
            "app1_is_steam": bool(source.get("is_steam", False)),
            "app1_steam_app_id": source.get("app_id", ""),
            "app2_name": target.get("name", os.path.basename(selected_app2)),
            "app2_path": selected_app2,
            "app2_is_steam": bool(target.get("is_steam", False)),
            "app2_steam_app_id": target.get("app_id", "")
        })
        save_config()
        refresh_list()

def edit_rule(i):
    if selected_app1 and selected_app2:
        source = get_app_record(selected_app1) or {}
        target = get_app_record(selected_app2) or {}
        config["rules"][i] = {
            "app1_name": source.get("process_name", os.path.basename(selected_app1)),
            "app1_label": source.get("name", os.path.basename(selected_app1)),
            "app1_process_dir": source.get("install_dir", ""),
            "app1_is_steam": bool(source.get("is_steam", False)),
            "app1_steam_app_id": source.get("app_id", ""),
            "app2_name": target.get("name", os.path.basename(selected_app2)),
            "app2_path": selected_app2,
            "app2_is_steam": bool(target.get("is_steam", False)),
            "app2_steam_app_id": target.get("app_id", "")
        }
        save_config()
        refresh_list()

def delete_rule(i):
    config["rules"].pop(i)
    save_config()
    refresh_list()

ctk.CTkButton(app,text="Regel Hinzufügen",command=add_rule).pack(pady=5)

# ---------------------------
# Hidden Apps

def get_hidden_apps():
    return [a for a in apps_list if a["name"] in config.get("hidden_apps", [])]

def show_hidden_apps():
    for w in hidden_frame.winfo_children():
        w.destroy()

    hidden_apps = get_hidden_apps()

    for a in hidden_apps:
        icon = get_icon(a["exe"])

        btn = ctk.CTkButton(
            hidden_frame,
            text=a["name"],
            image=icon,
            compound="left",
            anchor="w"
        )
        btn.pack(fill="x", pady=2)

        # Rechtsklick Menü
        def create_menu(event, name=a["name"]):
            global current_menu

            if current_menu and current_menu.winfo_exists():
                current_menu.destroy()

            current_menu = ctk.CTkToplevel(app)
            current_menu.overrideredirect(True)
            current_menu.geometry(f"160x28+{event.x_root}+{event.y_root}")

            def restore_app():
                if name in config["hidden_apps"]:
                    config["hidden_apps"].remove(name)
                    save_config()
                current_menu.destroy()
                show_hidden_apps()
                populate_scrollframes()

            ctk.CTkButton(current_menu, text="Wiederherstellen", command=restore_app).pack(fill="x")

        btn.bind("<Button-3>", create_menu)

def toggle_hidden_apps():
    if hidden_frame.winfo_ismapped():
        hidden_frame.pack_forget()
    else:
        show_hidden_apps()
        hidden_frame.pack(pady=10)

# ----------------------------
# ICON RESETTER

def load_all_icons(folder_path = r"icons"):
    if not os.path.exists(folder_path):
        print(f"Fehler: Der Ordner '{folder_path}' existiert nicht.")
        return
    if not os.path.isdir(folder_path):
        print(f"Fehler: '{folder_path}' ist kein Ordner.")
        return
    for item in os.listdir(folder_path):
        item_path = os.path.join(folder_path, item)
        try:
            if os.path.isfile(item_path) or os.path.islink(item_path):
                os.remove(item_path)  # Datei oder Symlink löschen
            elif os.path.isdir(item_path):
                shutil.rmtree(item_path)  # Ordner rekursiv löschen
        except Exception as e:
            print(f"Fehler beim Löschen von '{item_path}': {e}")
    print(f"Alle Inhalte in '{folder_path}' wurden gelöscht.")
    threading.Thread(target=load_icons_with_progress,args=(on_icons_loaded,),daemon=True).start()

# ----------------------------
# MQTT CLIENT / EINSTELLUNGEN
mqtt_stop_event = threading.Event()
mqtt_client = None
mqtt_status_text = ctk.StringVar(value="MQTT ist deaktiviert")
mqtt_status_kind = "disabled"  # disabled, connected, error
mqtt_status_message = "MQTT ist deaktiviert"
mqtt_error_message = ""

def update_mqtt_indicator():
    colors = {"disabled": "#e0ad35", "connecting": "#e0ad35", "connected": "#2eaf59", "error": "#d94343"}
    mqtt_status_dot.configure(text_color=colors.get(mqtt_status_kind, "#e0ad35"))

def set_mqtt_status(message):
    """Aktualisiert den Punkt; im Klickdialog erscheinen ausschließlich Fehler."""
    global mqtt_status_kind, mqtt_status_message, mqtt_error_message
    mqtt_status_message = str(message)
    lower = mqtt_status_message.lower()

    if "deaktiviert" in lower:
        kind = "disabled"
        mqtt_error_message = ""
    elif lower.startswith("verbunden"):
        kind = "connected"
        mqtt_error_message = ""
    elif lower.startswith("verbinde mit"):
        # Beim ersten Verbindungsaufbau gelb; einen bereits aufgetretenen
        # Fehler bis zur erfolgreichen Verbindung weiterhin rot anzeigen.
        if mqtt_status_kind != "error":
            kind = "connecting"
        else:
            kind = "error"
    elif lower.startswith("shutdown-befehl") or lower.startswith("geplantes herunterfahren"):
        kind = mqtt_status_kind
    else:
        kind = "error"
        mqtt_error_message = mqtt_status_message

    mqtt_status_kind = kind
    try:
        app.after(0, update_mqtt_indicator)
    except Exception:
        pass

def show_mqtt_status():
    # Nur tatsächliche Fehler anzeigen. Verbinden/Verbunden/Deaktiviert
    # lösen beim Klick bewusst keinen Dialog aus.
    if mqtt_status_kind == "error" and mqtt_error_message:
        messagebox.showerror("MQTT-Fehler", mqtt_error_message, parent=app)

def local_ip_address():
    """Ermittelt die lokale LAN-IP, ohne Daten an ein Ziel zu senden."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    except Exception:
        return "nicht ermittelbar"
    finally:
        sock.close()


# ----------------------------
# SOFTWARE-UPDATES (WinGet)
update_lock = threading.Lock()
available_updates = []
update_status = "Noch nicht gesucht"
update_status_topic = None

def winget_available():
    return shutil.which("winget") is not None

def list_winget_upgrades():
    """Liest die WinGet-Upgrade-Tabelle aus und extrahiert Paket-IDs."""
    if not winget_available():
        raise RuntimeError("WinGet wurde nicht gefunden. Bitte App Installer / WinGet installieren.")

    result = subprocess.run(
        ["winget", "upgrade", "--accept-source-agreements", "--disable-interactivity"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, **hidden_subprocess_kwargs()
    )

    output = (result.stdout or "") + "\n" + (result.stderr or "")
    lines = [line.split("\r")[-1].strip() for line in output.splitlines() if line.strip()]

    found = []
    seen_ids = set()
    in_table = False

    for line in lines:
        # Erkennt sowohl deutsche ("ID" / "Verfügbar") als auch englische ("Id" / "Available") Tabellenköpfe
        if ("ID" in line or "Id" in line) and "Version" in line and ("Verfügbar" in line or "Available" in line):
            in_table = True
            continue

        # Trennlinien überspringen
        if set(line) <= {"-", " "}:
            continue

        # Fußzeilen unterhalb der Tabelle beenden das Einlesen der aktuellen Tabelle
        if "Aktualisierungen verfügbar" in line or "upgrades available" in line or "explizite Zielgruppenadressierung" in line:
            in_table = False
            continue

        if in_table:
            # Spalten durch mindestens 2 Leerzeichen trennen
            parts = re.split(r'\s{2,}', line)
            if len(parts) >= 3:
                name = parts[0].strip()
                package_id = parts[1].strip()
                current_version = parts[2].strip()

                if not name or not package_id or " " in package_id:
                    continue
                if package_id.lower() in ("id", "winget") or package_id in seen_ids:
                    continue

                seen_ids.add(package_id)
                found.append({
                    "name": name,
                    "id": package_id,
                    "version": current_version
                })

    if result.returncode not in (0, 1) and not found:
        raise RuntimeError(output.strip() or f"winget upgrade endete mit Code {result.returncode}")

    return found, output.strip()


def publish_update_state():
    global update_status
    if mqtt_client is not None and update_status_topic:
        try:
            mqtt_client.publish(update_status_topic, json.dumps({
                "status": update_status,
                "available": len(available_updates),
                "auto_updates": bool(config.get("auto_updates", False))
            }), qos=1, retain=True)
        except Exception:
            pass

def set_update_status(message):
    global update_status
    update_status = str(message)
    try:
        app.after(0, lambda: update_status_label.configure(text=update_status))
    except Exception:
        pass
    publish_update_state()

def scan_updates_worker():
    global available_updates
    if not update_lock.acquire(blocking=False):
        set_update_status("Update-Vorgang läuft bereits")
        return
    try:
        set_update_status("Suche nach Updates ...")
        found, raw_output = list_winget_upgrades()
        available_updates = found
        excluded = {str(x).casefold() for x in config.get("update_exclusions", [])}
        remaining = [x for x in found if x["id"].casefold() not in excluded]
        set_update_status(
            f"{len(found)} Updates gefunden · {len(remaining)} davon ausgewählt"
        )
        try:
            app.after(0, refresh_update_view)
        except Exception:
            pass
    except Exception as exc:
        set_update_status(f"Update-Suche fehlgeschlagen: {exc}")
    finally:
        update_lock.release()

def scan_updates():
    threading.Thread(target=scan_updates_worker, daemon=True).start()

def is_admin_required_error(returncode, output):
    """Erkennt typische Hinweise darauf, dass der Installer erhöhte Rechte benötigt."""
    text = str(output or "").casefold()
    code = str(returncode).casefold()
    markers = (
        "0x80070005", "0x8a15000", "access is denied", "zugriff verweigert",
        "administrator privileges", "administratorrechte", "requires elevation",
        "elevation required", "erhöhte rechte", "run as administrator",
        "als administrator"
    )
    return any(marker in text or marker in code for marker in markers)


def run_winget_elevated(args):
    """Startet WinGet nach UAC-Bestätigung erhöht und wartet auf den Exit-Code."""
    winget_path = shutil.which("winget")
    if not winget_path:
        raise RuntimeError("WinGet wurde nicht gefunden.")

    # Start-Process erhält die Argumente als einen korrekt gequoteten Windows-Befehl.
    argument_line = subprocess.list2cmdline(args)
    ps_quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    command = (
        "$p = Start-Process -FilePath " + ps_quote(winget_path) +
        " -ArgumentList " + ps_quote(argument_line) +
        " -Verb RunAs -WindowStyle Hidden -Wait -PassThru; "
        "exit $p.ExitCode"
    )
    # PowerShell über den vollständigen Windows-Pfad starten.
    # In gestarteten/gebündelten Apps ist powershell.exe nicht immer über PATH auffindbar.
    windows_dir = os.environ.get("WINDIR", r"C:\Windows")
    powershell_path = os.path.join(
        windows_dir, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if not os.path.isfile(powershell_path):
        raise FileNotFoundError(
            f"Windows PowerShell wurde nicht gefunden: {powershell_path}"
        )

    result = subprocess.run(
        [powershell_path, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=1800, **hidden_subprocess_kwargs()
    )
    output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()
    return result.returncode == 0, output or f"winget (Administrator) exit code: {result.returncode}"


def install_package(package_id, allow_admin=True):
    """Installiert ein Paket. Remote-Aufrufe dürfen niemals UAC auslösen."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", str(package_id)):
        raise ValueError("Ungültige WinGet-Paket-ID")

    args = [
        "upgrade", "--id", str(package_id), "--exact", "--silent",
        "--accept-package-agreements", "--accept-source-agreements",
        "--disable-interactivity"
    ]
    result = subprocess.run(
        ["winget"] + args,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=1800, **hidden_subprocess_kwargs()
    )
    output = ((result.stdout or "") + "\n" + (result.stderr or "")).strip()

    if result.returncode == 0:
        return True, output or "Update erfolgreich"

    if is_admin_required_error(result.returncode, output):
        if not allow_admin:
            return False, "ADMIN_REQUIRED_SKIPPED: benötigt Administratorrechte; über Home Assistant übersprungen."
        try:
            ok, elevated_output = run_winget_elevated(args)
            return ok, elevated_output or ("Update mit Administratorrechten erfolgreich" if ok else "Update mit Administratorrechten fehlgeschlagen")
        except Exception as exc:
            return False, f"Administrator-Update abgebrochen/fehlgeschlagen: {exc}"

    return False, output or f"winget exit code: {result.returncode}"

def install_selected_update():
    selection = update_package_menu.get()
    package_id = update_menu_to_id.get(selection)
    if not package_id:
        messagebox.showwarning("Updates", "Bitte zuerst nach Updates suchen und ein Programm auswählen.", parent=app)
        return
    if not messagebox.askyesno("Update installieren", f"Soll {selection} aktualisiert werden?", parent=app):
        return
    threading.Thread(target=install_updates_worker, args=([package_id],), daemon=True).start()

def install_all_updates():
    excluded = {str(x).casefold() for x in config.get("update_exclusions", [])}
    selected = [x for x in available_updates if x["id"].casefold() not in excluded]
    if not selected:
        messagebox.showinfo("Updates", "Keine Updates vorhanden.", parent=app)
        return
    preview = "\n".join(f"• {x['name']} ({x['id']})" for x in selected[:12])
    if len(selected) > 12:
        preview += f"\n… und {len(selected) - 12} weitere"
    if not messagebox.askyesno(
        "Alle ausgewählten Updates installieren",
        f"{len(selected)} Programm(e) werden aktualisiert.\n\n{preview}",
        parent=app
    ):
        return
    ids = [x["id"] for x in selected]
    threading.Thread(target=install_updates_worker, args=(ids,), daemon=True).start()

def install_updates_worker(package_ids, allow_admin=True):
    if not update_lock.acquire(blocking=False):
        set_update_status("Update-Vorgang läuft bereits")
        return
    try:
        total = len(package_ids)
        succeeded = 0
        failed = []
        for index, package_id in enumerate(package_ids, 1):
            set_update_status(f"Aktualisiere {index}/{total}: {package_id}")
            try:
                ok, output = install_package(package_id, allow_admin=allow_admin)
                if ok:
                    succeeded += 1
                else:
                    failed.append(f"{package_id}: {output[-500:]}")
            except Exception as exc:
                failed.append(f"{package_id}: {exc}")
        set_update_status(
            f"Fertig: {succeeded}/{total} erfolgreich, {len(failed)} fehlgeschlagen"
        )
        if failed:
            detail = "\n\n".join(failed[:8])
            try:
                app.after(0, lambda d=detail: messagebox.showwarning(
                    "Update-Ergebnis", "Einige Updates konnten nicht installiert werden:\n\n" + d, parent=app
                ))
            except Exception:
                pass
        try:
            app.after(500, scan_updates)
        except Exception:
            pass
    finally:
        update_lock.release()

def add_update_exclusion():
    package_id = update_exclusion_entry.get().strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,200}", package_id):
        messagebox.showwarning("Ausnahmen", "Bitte eine gültige WinGet-Paket-ID eingeben.", parent=app)
        return
    exclusions = config.setdefault("update_exclusions", [])
    if package_id.casefold() not in {x.casefold() for x in exclusions}:
        exclusions.append(package_id)
        save_config()
    update_exclusion_entry.delete(0, "end")
    refresh_update_view()
    publish_update_state()

def remove_update_exclusion():
    package_id = update_exclusion_menu.get()
    config["update_exclusions"] = [
        x for x in config.get("update_exclusions", [])
        if x.casefold() != package_id.casefold()
    ]
    save_config()
    refresh_update_view()
    publish_update_state()

def refresh_update_view():
    exclusions = config.get("update_exclusions", [])
    update_exclusion_menu.configure(values=exclusions or ["Keine Ausnahmen"])
    update_exclusion_menu.set(exclusions[0] if exclusions else "Keine Ausnahmen")
    excluded = {str(x).casefold() for x in exclusions}
    choices = [
        f"{item['name']} ({item['id']})"
        for item in available_updates
        if item["id"].casefold() not in excluded
    ]
    update_menu_to_id.clear()
    for item, label in zip(
        [x for x in available_updates if x["id"].casefold() not in excluded], choices
    ):
        update_menu_to_id[label] = item["id"]
    update_package_menu.configure(values=choices or ["Keine Updates gefunden"])
    update_package_menu.set(choices[0] if choices else "Keine Updates gefunden")
    update_exclusion_text.configure(
        text="Ausnahmen: " + (", ".join(exclusions) if exclusions else "keine")
    )
    auto_update_switch.select() if config.get("auto_updates", False) else auto_update_switch.deselect()

def toggle_auto_updates():
    config["auto_updates"] = bool(auto_update_switch.get())
    # Bei Aktivierung beginnt das Intervall ab jetzt; es wird nicht sofort
    # ungefragt ein größeres Update gestartet.
    config["last_auto_update"] = time.time()
    save_config()
    set_update_status("Automatische Updates aktiviert" if config["auto_updates"] else "Automatische Updates deaktiviert")

def automatic_update_worker():
    while True:
        try:
            if config.get("auto_updates", False):
                interval = max(1, int(config.get("auto_update_interval_hours", 24))) * 3600
                last_run = float(config.get("last_auto_update", 0) or 0)
                if time.time() - last_run >= interval:
                    config["last_auto_update"] = time.time()
                    save_config()
                    # Automatik verwendet dieselbe Ausschlussliste.
                    def run_auto():
                        global available_updates
                        if not update_lock.acquire(blocking=False):
                            return
                        try:
                            set_update_status("Automatische Update-Suche ...")
                            found, _ = list_winget_upgrades()
                            available_updates = found
                            excluded = {str(x).casefold() for x in config.get("update_exclusions", [])}
                            ids = [x["id"] for x in found if x["id"].casefold() not in excluded]
                            total = len(ids)
                            succeeded = 0
                            for index, package_id in enumerate(ids, 1):
                                set_update_status(f"Automatische Updates: {index}/{total} · {package_id}")
                                ok, _ = install_package(package_id)
                                succeeded += int(ok)
                            set_update_status(f"Automatische Updates abgeschlossen: {succeeded}/{total}")
                            try:
                                app.after(0, refresh_update_view)
                            except Exception:
                                pass
                        except Exception as exc:
                            set_update_status(f"Automatische Updates fehlgeschlagen: {exc}")
                        finally:
                            update_lock.release()
                            try:
                                app.after(500, scan_updates)
                            except Exception:
                                pass
                    threading.Thread(target=run_auto, daemon=True).start()
        except Exception as exc:
            set_update_status(f"Update-Zeitplanfehler: {exc}")
        time.sleep(60)

def handle_service_update_command(payload):
    # MQTT läuft im Windows-Dienst; Updateaktionen bleiben im Benutzerprozess.
    class ServiceResponse:
        def publish(self, topic, payload, *args, **kwargs):
            safe_topic = str(topic).replace("|", "_")
            safe_payload = str(payload).replace("|", "_")
            service_command(f"PUB|{safe_topic}|{safe_payload}")
    handle_remote_update_command(payload, ServiceResponse())

def handle_remote_update_command(payload, client):
    command = payload.strip()
    if command == "UPDATE_CHECK":
        scan_updates()
        client.publish(response_topic, "UPDATE_CHECK_STARTED", qos=1)
    elif command == "UPDATE_ALL":
        # Der bewusste MQTT-Befehl aus Home Assistant gilt als Bestätigung.
        threading.Thread(target=remote_install_all_worker, daemon=True).start()
    elif command.startswith("UPDATE_ONE|"):
        package_id = command.split("|", 1)[1].strip()
        threading.Thread(
            target=install_updates_worker,
            args=([package_id],),
            kwargs={"allow_admin": False},
            daemon=True
        ).start()
    elif command == "AUTO_UPDATES_ON":
        config["auto_updates"] = True
        config["last_auto_update"] = time.time()
        save_config()
        try:
            app.after(0, refresh_update_view)
        except Exception:
            pass
        client.publish(auto_updates_topic, "ON", qos=1, retain=True)
        client.publish(response_topic, "AUTO_UPDATES_ON", qos=1)
    elif command == "AUTO_UPDATES_OFF":
        config["auto_updates"] = False
        save_config()
        try:
            app.after(0, refresh_update_view)
        except Exception:
            pass
        client.publish(auto_updates_topic, "OFF", qos=1, retain=True)
        client.publish(response_topic, "AUTO_UPDATES_OFF", qos=1)

def remote_install_all_worker():
    global available_updates
    if not update_lock.acquire(blocking=False):
        if mqtt_client is not None:
            mqtt_client.publish(response_topic, "UPDATE_BUSY", qos=1)
        return
    try:
        found, _ = list_winget_upgrades()
        available_updates = found
        excluded = {str(x).casefold() for x in config.get("update_exclusions", [])}
        ids = [x["id"] for x in found if x["id"].casefold() not in excluded]
        total = len(ids)
        succeeded = 0
        skipped_admin = 0
        failed = 0
        for index, package_id in enumerate(ids, 1):
            set_update_status(f"Home Assistant: Update {index}/{total} · {package_id}")
            ok, output = install_package(package_id, allow_admin=False)
            if ok:
                succeeded += 1
            elif output.startswith("ADMIN_REQUIRED_SKIPPED:"):
                skipped_admin += 1
            else:
                failed += 1
        set_update_status(
            f"Home Assistant: {succeeded}/{total} erfolgreich · "
            f"{skipped_admin} wegen Adminrechten übersprungen · {failed} fehlgeschlagen"
        )
        if mqtt_client is not None:
            mqtt_client.publish(
                response_topic,
                f"UPDATE_FINISHED|{succeeded}|{total}|SKIPPED_ADMIN|{skipped_admin}|FAILED|{failed}",
                qos=1
            )
    except Exception as exc:
        set_update_status(f"Home Assistant Update-Fehler: {exc}")
        if mqtt_client is not None:
            mqtt_client.publish(response_topic, f"UPDATE_ERROR|{str(exc)[:300]}", qos=1)
    finally:
        update_lock.release()
        try:
            app.after(0, refresh_update_view)
            app.after(500, scan_updates)
        except Exception:
            pass

def publish_ha_discovery(client, topic_prefix, device_name, command_topic, status_topic):
    """Registriert Sensoren, Schalter und Aktions-Buttons in Home Assistant."""
    slug = re.sub(r"[^a-z0-9_]+", "_", device_name.lower()).strip("_") or "windows_pc"
    discovery_root = "homeassistant"
    device = {
        "identifiers": [f"autostarter_{slug}"],
        "name": device_name,
        "manufacturer": "Autostarter",
        "model": "Windows PC"
    }
    availability = {
        "availability_topic": status_topic,
        "payload_available": "ONLINE",
        "payload_not_available": "OFFLINE"
    }
    entities = [
        ("sensor", "cpu", "CPU", "{{ value_json.cpu }}", "%"),
        ("sensor", "ram", "RAM", "{{ value_json.ram }}", "%"),
        ("sensor", "disk", "Datenträger 1", "{{ value_json.disk }}", "%"),
        ("sensor", "updates", "Verfügbare Updates", "{{ value_json.updates }}", ""),
        ("sensor", "update_status", "Update-Status", "{{ value_json.update_status }}", ""),
        ("binary_sensor", "online", "Online", None, None),
        ("switch", "auto_updates", "Automatische Updates", None, None),
        ("button", "update_check", "Updates suchen", None, None),
        ("button", "update_all", "Alle Updates installieren", None, None),
        ("button", "shutdown", "PC herunterfahren", None, None),
        ("button", "restart", "PC neu starten", None, None)
    ]
    for domain, key, label, template, unit in entities:
        config_topic = f"{discovery_root}/{domain}/autostarter_{slug}/{key}/config"
        payload = {
            "name": f"{device_name} {label}",
            "unique_id": f"autostarter_{slug}_{key}",
            "default_entity_id": f"{domain}.{slug}_{key}",
            "device": device,
            **availability
        }
        if domain == "binary_sensor":
            payload.update({
                "state_topic": status_topic,
                "payload_on": "ONLINE",
                "payload_off": "OFFLINE",
                "device_class": "connectivity"
            })
            # Der Online-Sensor soll OFFLINE als Zustand zeigen und deshalb
            # nicht selbst durch das Availability-Flag auf unavailable wechseln.
            payload.pop("availability_topic", None)
            payload.pop("payload_available", None)
            payload.pop("payload_not_available", None)
        elif domain == "sensor":
            payload.update({
                "state_topic": f"{topic_prefix}/{device_name}/metrics",
                "value_template": template
            })
            if unit:
                payload["unit_of_measurement"] = unit
                payload["state_class"] = "measurement"
        elif key == "auto_updates":
            payload.update({
                "command_topic": command_topic,
                "state_topic": f"{topic_prefix}/{device_name}/auto_updates",
                "payload_on": "AUTO_UPDATES_ON",
                "payload_off": "AUTO_UPDATES_OFF",
                "state_on": "ON",
                "state_off": "OFF"
            })
        else:
            payload.update({
                "command_topic": command_topic,
                "payload_press": {
                    "update_check": "UPDATE_CHECK",
                    "update_all": "UPDATE_ALL",
                    "shutdown": "SHUTDOWN",
                    "restart": "RESTART"
                }[key]
            })
        client.publish(config_topic, json.dumps(payload), qos=1, retain=True)

def publish_pc_metrics(client, topic_prefix, device_name):
    try:
        memory = psutil.virtual_memory().percent
        disk = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\").percent
        data = {
            "cpu": round(psutil.cpu_percent(interval=None), 1),
            "ram": round(memory, 1),
            "disk": round(disk, 1),
            "updates": len(available_updates),
            "update_status": update_status
        }
        client.publish(f"{topic_prefix}/{device_name}/metrics", json.dumps(data), qos=0, retain=True)
        client.publish(
            f"{topic_prefix}/{device_name}/auto_updates",
            "ON" if config.get("auto_updates", False) else "OFF",
            qos=1, retain=True
        )
    except Exception:
        pass


def mqtt_worker():
    global mqtt_client, update_status_topic, response_topic, auto_updates_topic
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        set_mqtt_status("Fehler: paho-mqtt fehlt (pip install paho-mqtt)")
        return

    host = config.get("mqtt_host", "").strip()
    topic_prefix = config.get("mqtt_topic", "autostarter").strip().strip("/")
    device_name = config.get("mqtt_device_name", socket.gethostname()).strip()
    device_name = device_name.replace("/", "-").replace("+", "-").replace("#", "-").replace(" ", "-")
    command_topic = f"{topic_prefix}/{device_name}/command"
    status_topic = f"{topic_prefix}/{device_name}/status"
    response_topic = f"{topic_prefix}/{device_name}/response"
    update_status_topic = f"{topic_prefix}/{device_name}/update_state"
    auto_updates_topic = f"{topic_prefix}/{device_name}/auto_updates"
    try:
        port = int(config.get("mqtt_port", 1883))
        if not host or not topic_prefix or not device_name or not (1 <= port <= 65535):
            raise ValueError("Broker-Adresse, Port, Topic-Präfix oder Gerätename ungültig")
    except Exception as exc:
        set_mqtt_status(f"Konfigurationsfehler: {exc}")
        return

    def on_connect(client, userdata, flags, reason_code, properties=None):
        # Paho MQTT 2 liefert ein ReasonCode-Objekt statt eines einfachen
        # Integer-Werts. Dessen Wahrheitswert ist nicht zuverlässig als
        # Erfolgsprüfung geeignet: ReasonCode(0) wird als "Success" dargestellt.
        is_failure = getattr(reason_code, "is_failure", None)
        if is_failure is not None:
            connected = not is_failure
        else:
            code_value = getattr(reason_code, "value", reason_code)
            connected = (code_value == 0)

        if connected:
            client.subscribe(command_topic)
            client.publish(status_topic, payload="ONLINE", qos=1, retain=True)
            publish_ha_discovery(client, topic_prefix, device_name, command_topic, status_topic)
            client.publish(auto_updates_topic, "ON" if config.get("auto_updates", False) else "OFF", qos=1, retain=True)
            set_mqtt_status(f"Verbunden · {host}:{port}")
        else:
            set_mqtt_status(f"MQTT-Verbindung fehlgeschlagen: {reason_code}")

    def on_disconnect(client, userdata, disconnect_flags=None, reason_code=None, properties=None):
        if not mqtt_stop_event.is_set():
            set_mqtt_status("Verbindung getrennt – erneuter Versuch ...")

    def on_message(client, userdata, message):
        payload = message.payload.decode("utf-8", errors="replace").strip().upper()
        if message.topic == command_topic and payload == "SHUTDOWN":
            client.publish(response_topic, "SHUTDOWN_ACCEPTED")
            set_mqtt_status("Shutdown-Befehl empfangen – Windows fährt in 30 Sekunden herunter")
            # Ausschließlich ein fest definierter Befehl wird akzeptiert, niemals Shell-Text aus MQTT.
            subprocess.Popen(["shutdown", "/s", "/t", "30"], shell=False)
            client.publish(status_topic, payload="OFFLINE", qos=1, retain=True)
            messagebox.showinfo("SHUTDOWN", "Shutdown-Befehl empfangen – Windows fährt in 30 Sekunden herunter")
        elif message.topic == command_topic and payload == "CANCEL_SHUTDOWN":
            client.publish(response_topic, "SHUTDOWN_CANCEL_REQUESTED")
            subprocess.Popen(["shutdown", "/a"], shell=False)
            set_mqtt_status("Geplantes Herunterfahren abgebrochen")
            client.publish(status_topic, payload="ONLINE", qos=1, retain=True)
            messagebox.showinfo("SHUTDOWN", "Geplantes Herunterfahren abgebrochen")
        elif message.topic == command_topic and payload.startswith(("UPDATE_", "AUTO_UPDATES_")):
            handle_remote_update_command(payload, client)
        elif message.topic == command_topic and payload == "RESTART":
            client.publish(response_topic, "RESTART_ACCEPTED")
            set_mqtt_status("Startet neu")
            subprocess.Popen(["shutdown", "/r", "/t", "30"], shell=False)
            client.publish(status_topic, payload="OFFLINE", qos=1, retain=True)
            messagebox.showinfo("RESTART", "Neustart-Befehl empfangen - Windows startet in 30 Sekunden neu")

    try:
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        except (AttributeError, TypeError):
            client = mqtt.Client()
        mqtt_client = client
        username = config.get("mqtt_username", "").strip()
        password = config.get("mqtt_password", "")
        if username:
            client.username_pw_set(username, password)
        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        client.will_set(status_topic, payload="OFFLINE", qos=1, retain=True)
        while not mqtt_stop_event.is_set():
            try:
                set_mqtt_status(f"Verbinde mit {host}:{port} ...")
                client.connect(host, port, keepalive=60)
                break
            except Exception as exc:
                set_mqtt_status(f"Broker nicht erreichbar: {exc} · neuer Versuch in 5 s")
                if mqtt_stop_event.wait(5):
                    return
        if not mqtt_stop_event.is_set():
            client.loop_start()
            last_metrics = 0
            while not mqtt_stop_event.wait(1):
                if time.time() - last_metrics >= 30:
                    publish_pc_metrics(client, topic_prefix, device_name)
                    last_metrics = time.time()
            client.loop_stop()
            client.disconnect()
    except Exception as exc:
        set_mqtt_status(f"MQTT-Fehler: {exc}")
    finally:
        mqtt_client = None

def start_mqtt():
    if not config.get("mqtt", False):
        return
    ensure_service_started()
    app.after(1500, lambda: set_mqtt_status("MQTT wird vom Autostarter-Hintergrunddienst verwaltet"))

def stop_mqtt(show_disabled=True):
    # Beim Ausschalten der MQTT-Funktion bleibt der Dienst für spätere
    # Einstellungen aktiv; er liest mqtt=false und trennt seine Verbindung.
    service_command("RELOAD")
    if show_disabled:
        set_mqtt_status("MQTT ist deaktiviert")

def save_mqtt_settings():
    # Alle Eingaben zuerst speichern – auch dann, wenn die Verbindung
    # anschließend wegen einer ungültigen oder fehlenden Angabe scheitert.
    config["mqtt_host"] = mqtt_host_entry.get().strip()
    config["mqtt_port"] = mqtt_port_entry.get().strip()
    config["mqtt_topic"] = mqtt_topic_entry.get().strip()
    config["mqtt_device_name"] = mqtt_device_name_entry.get().strip()
    config["mqtt_username"] = mqtt_username_entry.get().strip()
    config["mqtt_password"] = mqtt_password_entry.get()
    global response_topic, auto_updates_topic
    _slug_now = re.sub(r"[^a-z0-9_]+", "_", config["mqtt_device_name"].lower()).strip("_") or "windows_pc"
    _prefix_now = config["mqtt_topic"].strip().strip("/")
    response_topic = f"{_prefix_now}/{_slug_now}/response"
    auto_updates_topic = f"{_prefix_now}/{_slug_now}/auto_updates"
    save_config()

    if config.get("mqtt", False):
        ensure_service_started()
        service_command("RELOAD")
        set_mqtt_status("MQTT-Einstellungen gespeichert; Dienst verbindet neu")
    else:
        service_command("RELOAD")
        set_mqtt_status("MQTT ist deaktiviert")

def mqtt_settings():
    toggle_settings()
    toggle_mqtt_settings()


# ----------------------------
# WATCHER
already_started=set()

def is_running(name):
    wanted = str(name).casefold()
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info.get("name") or "").casefold() == wanted:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False

def steam_game_is_running(install_dir):
    if not install_dir or not os.path.isdir(install_dir):
        return False
    prefix = os.path.normcase(os.path.abspath(install_dir)) + os.sep
    for p in psutil.process_iter(["exe"]):
        try:
            exe = p.info.get("exe")
            if exe and os.path.normcase(os.path.abspath(exe)).startswith(prefix):
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return False

def watcher():
    while True:
        try:
            for i, rule in enumerate(list(config.get("rules", []))):
                # Regeln anhand ihrer tatsächlichen Quelle/Ziel-Kombination verfolgen.
                # Steam-Quellen werden über den Installationsordner erkannt, da der
                # Prozessname je nach Spiel und Launcher unterschiedlich sein kann.
                key = f"{rule.get('app1_name')}:{rule.get('app2_path')}"
                source_dir = rule.get("app1_process_dir", "")
                is_steam_source = bool(rule.get("app1_is_steam")) or str(rule.get("app1_name", "")).startswith("steam:")
                active = steam_game_is_running(source_dir) if is_steam_source and source_dir else is_running(rule.get("app1_name", ""))
                if active and key not in already_started:
                    target = rule.get("app2_path", "")
                    target_record = get_app_record(target)
                    if target_record and target_record.get("is_steam"):
                        launch_app_target(target)
                    elif not is_running(os.path.basename(target)):
                        launch_app_target(target)
                    already_started.add(key)
                elif not active:
                    already_started.discard(key)
        except Exception as exc:
            print(f"Autostart-Regel Fehler: {exc}")
        time.sleep(2)

threading.Thread(target=watcher,daemon=True).start()
threading.Thread(target=automatic_update_worker, daemon=True).start()

# MQTT wird weiter unten genau einmal gestartet, nachdem die GUI-Elemente
# vollständig erstellt wurden.

# ----------------------------
# TRAY
def create_tray_icon(): return Image.open("logo_dark.png")
def on_show(icon, item):
    app.after(0, restore_from_tray)
def on_quit(icon, item):
    global tray_icon

    config["is_open"] = False
    save_config()
    # Der Dienst wird beim nächsten Windows-Start automatisch wieder gestartet.
    service_command("STOP")

    if tray_icon:
        tray_icon.stop()
        tray_icon = None

    app.quit()

def restore_from_tray():
    app.deiconify()
    app.lift()
    app.attributes('-topmost', True)
    app.after(50, lambda: app.attributes('-topmost', False))
    app.focus_force()

def minimize_to_tray():
    global tray_icon

    app.withdraw()

    if tray_icon is None:
        tray_icon = pystray.Icon(
            "Autostarter",
            create_tray_icon(),
            menu=pystray.Menu(
                pystray.MenuItem("Öffnen", on_show),
                pystray.MenuItem("Beenden", on_quit)
            )
        )

        tray_icon.run_detached()

app.protocol("WM_DELETE_WINDOW",minimize_to_tray)

# ----------------------------
# Buttons

settings_btn = ctk.CTkButton(header, text="⚙", width=40, command=toggle_settings)
settings_btn.pack(side="right", padx=5)
mqtt_status_dot = ctk.CTkButton(
    header, text="●", width=24, height=28, fg_color="transparent",
    hover_color=("#dddddd", "#333333"), text_color="#e0ad35",
    font=("Segoe UI", 19, "bold"), command=show_mqtt_status
)
mqtt_status_dot.pack(side="right", padx=(0, 2))
mqtt_status_label = ctk.CTkLabel(header, text="MQTT:", font=("Segoe UI", 13, "bold"))
mqtt_status_label.pack(side="right", padx=(8, 5))

# Theme Auswahl
ctk.CTkLabel(settings_frame, text="Theme").pack()
theme_option = ctk.CTkOptionMenu(settings_frame,values=["Dark", "Light"],command=lambda choice: change_theme(choice))
theme_option.set(config.get("theme", "dark").capitalize())
theme_option.pack(pady=5)

# Autostart Toggle
def toggle_autostart():
    config["autostart"] = not config.get("autostart", True)
    add_to_startup()
    save_config()

def toggle_mqtt():
    config["mqtt"] = bool(mqtt_switch.get())
    save_config()
    ensure_service_started()
    service_command("RELOAD")
    if config["mqtt"]:
        set_mqtt_status("MQTT wird vom Hintergrunddienst gestartet")
    else:
        set_mqtt_status("MQTT ist deaktiviert")

autostart_switch = ctk.CTkSwitch(settings_frame,text="Autostart aktivieren",command=toggle_autostart)
autostart_switch.select() if config.get("autostart", True) else autostart_switch.deselect()
autostart_switch.pack(pady=5)

# Icon Reset
ctk.CTkButton(settings_frame,text="Icons neuladen",command=load_all_icons).pack(pady=10)

# Hidden
hidden_frame = ctk.CTkScrollableFrame(settings_frame, width=250, height=150)
hidden_frame.pack(pady=10)
hidden_frame.pack_forget()  # erstmal versteckt
ctk.CTkButton(settings_frame,text="Ausgeblendete Apps",command=toggle_hidden_apps).pack(pady=5)

# MQTT Buttons
ctk.CTkButton(settings_frame,text="MQTT Einstellungen",command=mqtt_settings).pack(pady=5)
ctk.CTkButton(settings_frame,text="Software-Updates",command=lambda: toggle_update_settings()).pack(pady=5)

mqtt_switch = ctk.CTkSwitch(mqtt_settings_frame, text="MQTT aktivieren", command=toggle_mqtt)
mqtt_switch.select() if config.get("mqtt", False) else mqtt_switch.deselect()
mqtt_switch.pack(pady=6)

def mqtt_field(label, key, show=None):
    ctk.CTkLabel(mqtt_settings_frame, text=label).pack(anchor="w", padx=18, pady=(5, 0))
    entry = ctk.CTkEntry(mqtt_settings_frame, width=390, show=show)
    entry.insert(0, str(config.get(key, "")))
    entry.pack(padx=18, pady=(0, 3))
    return entry

mqtt_host_entry = mqtt_field("Mosquitto Broker-Adresse / IP", "mqtt_host")
mqtt_port_entry = mqtt_field("Port", "mqtt_port")
mqtt_topic_entry = mqtt_field("MQTT-Topic-Präfix", "mqtt_topic")
mqtt_device_name_entry = mqtt_field("Gerätename (Windows-Computername)", "mqtt_device_name")
mqtt_username_entry = mqtt_field("Benutzername (optional)", "mqtt_username")
mqtt_password_entry = mqtt_field("Passwort (optional)", "mqtt_password", show="•")

ctk.CTkLabel(
    mqtt_settings_frame,
    text=f"Lokale PC-IP: {local_ip_address()}\nBefehl: {config.get('mqtt_topic', 'autostarter')}/{config.get('mqtt_device_name', socket.gethostname())}/command\nStatus und Rückmeldung: .../status und .../response",
    justify="left",
    wraplength=470,
    width=470
).pack(anchor="w", padx=18, pady=7)
ctk.CTkButton(mqtt_settings_frame, text="Einstellungen speichern", command=save_mqtt_settings).pack(pady=5)
ctk.CTkButton(mqtt_settings_frame, text="Schließen", command=toggle_mqtt_settings).pack(pady=(2, 12))

# ----------------------------
# SOFTWARE-UPDATE-OBERFLÄCHE
update_settings_frame = ctk.CTkScrollableFrame(app, width=520, height=530, border_width=0, bg_color="transparent", fg_color="transparent")
update_settings_frame.place_forget()
update_settings_visible = False
update_menu_to_id = {}

def toggle_update_settings():
    global update_settings_visible
    update_settings_visible = not update_settings_visible
    if update_settings_visible:
        settings_frame.lower()
        mqtt_settings_frame.place_forget()
        update_settings_frame.place(relx=0.5, rely=0.5, anchor="center")
        update_settings_frame.lift()
        refresh_update_view()
    else:
        update_settings_frame.place_forget()
        settings_frame.lift()

ctk.CTkLabel(
    update_settings_frame, text="Software-Updates (WinGet)",
    font=("Segoe UI", 20, "bold")
).pack(pady=(12, 8))
auto_update_switch = ctk.CTkSwitch(
    update_settings_frame, text="Automatische Updates (alle 24 Stunden)",
    command=toggle_auto_updates
)
auto_update_switch.pack(anchor="w", padx=18, pady=6)
ctk.CTkLabel(
    update_settings_frame,
    text="Es werden nur WinGet Programme aktualisiert. "
         "Bei lokalen Updates kann Windows Administratorrechte anfragen.",
    wraplength=500, justify="left"
).pack(anchor="w", padx=18, pady=5)
ctk.CTkButton(
    update_settings_frame, text="Jetzt nach Updates suchen",
    command=scan_updates
).pack(fill="x", padx=18, pady=5)
update_package_menu = ctk.CTkOptionMenu(
    update_settings_frame, values=["Noch nicht gesucht"], width=500
)
update_package_menu.pack(padx=18, pady=5)
ctk.CTkButton(
    update_settings_frame, text="Ausgewähltes Programm aktualisieren",
    command=install_selected_update
).pack(fill="x", padx=18, pady=4)
ctk.CTkButton(
    update_settings_frame, text="Alle (außer Ausnahmen) aktualisieren",
    command=install_all_updates
).pack(fill="x", padx=18, pady=4)
ctk.CTkLabel(
    update_settings_frame, text="Ausnahmen – WinGet-Paket-ID",
    font=("Segoe UI", 14, "bold")
).pack(anchor="w", padx=18, pady=(12, 2))
update_exclusion_entry = ctk.CTkEntry(
    update_settings_frame, placeholder_text="z. B. Discord.Discord", width=500
)
update_exclusion_entry.pack(padx=18, pady=3)
ctk.CTkButton(
    update_settings_frame, text="Zur Ausnahmeliste hinzufügen",
    command=add_update_exclusion
).pack(fill="x", padx=18, pady=3)
update_exclusion_menu = ctk.CTkOptionMenu(
    update_settings_frame, values=["Keine Ausnahmen"], width=500
)
update_exclusion_menu.pack(padx=18, pady=3)
ctk.CTkButton(
    update_settings_frame, text="Ausgewählte Ausnahme entfernen",
    command=remove_update_exclusion
).pack(fill="x", padx=18, pady=3)
update_exclusion_text = ctk.CTkLabel(
    update_settings_frame, text="Ausnahmen: keine",
    wraplength=540, justify="left"
)
update_exclusion_text.pack(anchor="w", padx=18, pady=4)
update_status_label = ctk.CTkLabel(
    update_settings_frame, text="Noch nicht gesucht",
    wraplength=540, justify="left"
)
update_status_label.pack(anchor="w", padx=18, pady=6)
ctk.CTkButton(
    update_settings_frame, text="Schließen",
    command=toggle_update_settings
).pack(pady=(4, 12))


# Schließen Button
ctk.CTkButton(settings_frame,text="Schließen",command=toggle_settings).pack(pady=10)

# ----------------------------
# START
add_to_startup()

ensure_service_started()
if config.get("mqtt", False):
    set_mqtt_status("MQTT wird vom Autostarter-Hintergrunddienst verwaltet")
else:
    set_mqtt_status("MQTT ist deaktiviert")

threading.Thread(target=load_icons_with_progress,args=(on_icons_loaded,),daemon=True).start()

# Beim Programmstart automatisch nach verfügbaren Updates suchen.
# Die Suche installiert nichts; Installationen folgen weiterhin den Update-Einstellungen.
app.after(1800, scan_updates)

app.mainloop()

# ----------------------------
# FLAG ZURÜCKSETZEN BEIM BEENDEN
save_config()
