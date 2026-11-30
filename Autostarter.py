import socket
from functools import partial
import customtkinter as ctk
from tkinter import filedialog, Menu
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
from pyrr.rectangle import left

# ----------------------------
CONFIG_FILE = "config.json"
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
        return cfg
    return {"theme":"dark","rules":[],"hidden_apps":[],"is_open":False}

def save_config():
    with open(CONFIG_FILE,"w") as f:
        json.dump(config,f,indent=4)

config = load_config()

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

if needs_admin() and not is_admin():
    restart_as_admin()
    sys.exit()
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
        settings_frame.lift()
    else:
        settings_frame.lower()
ctk.CTkLabel(settings_frame, text="Einstellungen", font=("Segoe UI", 20, "bold")).pack(pady=10)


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
        btn1.configure(command=lambda path=a["exe"], b=btn1: select_app(path, 1, b))
        btn1.pack(fill="x", pady=2)

        # RIGHT BUTTON
        btn2 = ctk.CTkButton(scroll_frame2, text=a["name"], image=icon,
                             compound="left", anchor="w", fg_color=btn_color)
        btn2.configure(command=lambda path=a["exe"], b=btn2: select_app(path, 2, b))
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

# ----------------------------
# RULES
list_frame=ctk.CTkFrame(app)
list_frame.pack(fill="both",expand=True,padx=10,pady=10)

def refresh_list():
    for w in list_frame.winfo_children(): w.destroy()
    for i,rule in enumerate(config["rules"]):
        frame=ctk.CTkFrame(list_frame)
        frame.pack(fill="x",pady=5)
        icon=get_icon(rule["app2_path"])
        ctk.CTkLabel(frame,image=icon,text="").pack(side="left",padx=5)
        ctk.CTkLabel(frame,text=f"{rule['app1_name']} ➜ {rule['app2_name']}").pack(side="left")
        ctk.CTkButton(frame,text="Überschreiben",command=lambda i=i: edit_rule(i)).pack(side="right")
        ctk.CTkButton(frame,text="Löschen",fg_color="red",command=lambda i=i: delete_rule(i)).pack(side="right")

def add_rule():
    if selected_app1 and selected_app2:
        config["rules"].append({
            "app1_name":os.path.basename(selected_app1),
            "app2_name":os.path.basename(selected_app2),
            "app2_path":selected_app2
        })
        save_config()
        refresh_list()

def edit_rule(i):
    if selected_app1 and selected_app2:
        config["rules"][i]={
            "app1_name":os.path.basename(selected_app1),
            "app2_name":os.path.basename(selected_app2),
            "app2_path":selected_app2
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
# WATCHER
already_started=set()
def is_running(name):
    for p in psutil.process_iter(["name"]):
        if p.info["name"]==name:
            return True
    return False

def watcher():
    while True:
        for rule in config["rules"]:
            key=rule["app1_name"]
            if is_running(rule["app1_name"]):
                if key not in already_started:
                    if not is_running(rule["app2_name"]):
                        subprocess.Popen(f'"{rule["app2_path"]}"',shell=True)
                    already_started.add(key)
            else:
                if key in already_started:
                    already_started.remove(key)
        time.sleep(2)

threading.Thread(target=watcher,daemon=True).start()

# ----------------------------
# TRAY
def create_tray_icon(): return Image.open("logo_dark.png")
def on_show(icon, item):
    app.after(0, restore_from_tray)
def on_quit(icon, item):
    global tray_icon

    config["is_open"] = False
    save_config()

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

# Schließen Button
ctk.CTkButton(settings_frame,text="Schließen",command=toggle_settings).pack(pady=10)

# ----------------------------
# START
if needs_admin() and not is_admin():
    restart_as_admin()
    sys.exit()

threading.Thread(target=load_icons_with_progress,args=(on_icons_loaded,),daemon=True).start()
app.mainloop()

# ----------------------------
# FLAG ZURÜCKSETZEN BEIM BEENDEN
save_config()