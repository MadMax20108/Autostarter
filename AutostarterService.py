# Autostarter Windows background service. Requires pywin32, psutil and paho-mqtt.
import json, os, socket, subprocess, threading, time, re, sys, logging, traceback
import psutil
import win32serviceutil, win32service, win32event, servicemanager

APP_DIR = os.path.join(os.environ.get('PROGRAMDATA', r'C:\ProgramData'), 'Autostarter')
CONFIG_FILE = os.path.join(APP_DIR, 'config.json')
LOG_DIR = os.path.join(APP_DIR, 'logs')
LOG_FILE = os.path.join(LOG_DIR, 'service.log')
IPC_HOST, IPC_PORT = '127.0.0.1', 65433

def setup_logging():
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        logging.basicConfig(
            filename=LOG_FILE, level=logging.INFO,
            format='%(asctime)s [%(levelname)s] %(message)s',
            encoding='utf-8', force=True
        )
    except Exception:
        # Logging must never prevent the Windows service from starting.
        pass

def log_exception(context):
    details = traceback.format_exc()
    try:
        logging.error('%s\n%s', context, details)
    except Exception:
        pass
    try:
        servicemanager.LogErrorMsg('%s: %s' % (context, details[-3000:]))
    except Exception:
        pass

def read_config():
    try:
        with open(CONFIG_FILE, encoding='utf-8') as f: return json.load(f)
    except Exception: return {}

def slug(value):
    return re.sub(r'[^a-z0-9_]+', '_', value.lower()).strip('_') or 'windows_pc'

class AutostarterService(win32serviceutil.ServiceFramework):
    _svc_name_ = 'AutostarterService'
    _svc_display_name_ = 'Autostarter Hintergrunddienst'
    _svc_description_ = 'MQTT, Home-Assistant-Status und PC-Befehle für Autostarter.'

    def __init__(self, args):
        super().__init__(args)
        self.stop_event = win32event.CreateEvent(None, 0, 0, None)
        self.stopping = threading.Event()
        self.client = None
        self.reload_event = threading.Event()
        self.ipc_thread = None

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        self.stopping.set()
        win32event.SetEvent(self.stop_event)
        if self.client:
            try: self.client.disconnect()
            except Exception: pass

    def SvcDoRun(self):
        setup_logging()
        logging.info('Autostarter-Dienst wird initialisiert.')
        try:
            servicemanager.LogInfoMsg('Autostarter-Dienst wird gestartet.')
            self.ipc_thread = threading.Thread(target=self.ipc_server, name='Autostarter-IPC', daemon=True)
            self.ipc_thread.start()
            # ReportServiceStatus is normally managed by ServiceFramework; this
            # loop must remain alive even when MQTT is disabled or unavailable.
            while not self.stopping.is_set():
                try:
                    cfg = read_config()
                    if cfg.get('mqtt') and cfg.get('mqtt_host'):
                        self.run_mqtt(cfg)
                    else:
                        self.stopping.wait(5)
                except Exception:
                    log_exception('Fehler in der Dienst-Hauptschleife')
                    self.stopping.wait(5)
            logging.info('Autostarter-Dienst wurde regulär beendet.')
        except Exception:
            log_exception('Schwerer Fehler in SvcDoRun')
            raise

    def ipc_server(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((IPC_HOST, IPC_PORT)); server.listen(5); server.settimeout(1)
            while not self.stopping.is_set():
                try: conn, _ = server.accept()
                except socket.timeout: continue
                with conn:
                    cmd = conn.recv(2048).decode('utf-8', 'replace').strip()
                    if cmd == 'STOP':
                        self.SvcStop(); break
                    elif cmd == 'RELOAD':
                        self.reload_event.set()
                        if self.client:
                            try: self.client.disconnect()
                            except Exception: pass
                    elif cmd.startswith('PUB|'):
                        parts = cmd.split('|', 2)
                        if len(parts) == 3 and self.client:
                            self.client.publish(parts[1], parts[2], qos=1)
                    elif cmd.startswith('GUI|'):
                        self.forward_to_gui(cmd[4:])
        except OSError as e:
            logging.exception('Autostarter IPC: %s', e)
            servicemanager.LogErrorMsg('Autostarter IPC: ' + str(e))
        finally:
            server.close()

    def forward_to_gui(self, payload):
        try:
            with socket.create_connection(('127.0.0.1', 65432), timeout=2) as s:
                s.sendall(('SERVICE|' + payload).encode('utf-8'))
        except OSError:
            if self.client:
                cfg = read_config(); prefix = cfg.get('mqtt_topic','autostarter').strip('/')
                device = slug(cfg.get('mqtt_device_name', socket.gethostname()).replace(' ','-'))
                self.client.publish(f'{prefix}/{device}/response', 'GUI_NOT_RUNNING', qos=1)

    def run_mqtt(self, cfg):
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            servicemanager.LogErrorMsg('paho-mqtt fehlt im Autostarter-Dienst.')
            self.stopping.wait(30); return
        host = str(cfg.get('mqtt_host','')).strip()
        prefix = str(cfg.get('mqtt_topic','autostarter')).strip().strip('/')
        device = str(cfg.get('mqtt_device_name', socket.gethostname())).replace('/','-').replace('+','-').replace('#','-').replace(' ','-')
        if not host or not prefix or not device:
            self.stopping.wait(10); return
        try: port = int(cfg.get('mqtt_port',1883))
        except Exception: port = 1883
        command = f'{prefix}/{device}/command'; status = f'{prefix}/{device}/status'
        response = f'{prefix}/{device}/response'; metrics_topic = f'{prefix}/{device}/metrics'
        auto_topic = f'{prefix}/{device}/auto_updates'
        try:
            try: c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
            except (AttributeError, TypeError): c = mqtt.Client()
            self.client = c
            username = str(cfg.get('mqtt_username','')).strip()
            if username: c.username_pw_set(username, cfg.get('mqtt_password',''))
            c.will_set(status, 'OFFLINE', qos=1, retain=True)
            def on_connect(client, userdata, flags, reason_code, properties=None):
                failure = getattr(reason_code, 'is_failure', None)
                connected = not failure if failure is not None else getattr(reason_code,'value',reason_code) == 0
                if connected:
                    client.subscribe(command)
                    client.publish(status, 'ONLINE', qos=1, retain=True)
                    client.publish(auto_topic, 'ON' if cfg.get('auto_updates') else 'OFF', qos=1, retain=True)
                    self.discovery(client, prefix, device, command, status, metrics_topic)
            def on_message(client, userdata, msg):
                payload = msg.payload.decode('utf-8','replace').strip()
                if msg.topic != command: return
                safe = payload.upper()
                if safe == 'SHUTDOWN':
                    client.publish(response,'SHUTDOWN_ACCEPTED',qos=1)
                    subprocess.Popen(['shutdown','/s','/t','30'], shell=False)
                    client.publish(status,'OFFLINE',qos=1,retain=True)
                elif safe == 'CANCEL_SHUTDOWN':
                    subprocess.Popen(['shutdown','/a'], shell=False)
                    client.publish(response,'SHUTDOWN_CANCEL_REQUESTED',qos=1)
                    client.publish(status,'ONLINE',qos=1,retain=True)
                elif safe == 'RESTART':
                    client.publish(response,'RESTART_ACCEPTED',qos=1)
                    subprocess.Popen(['shutdown','/r','/t','30'], shell=False)
                    client.publish(status,'OFFLINE',qos=1,retain=True)
                elif safe.startswith(('UPDATE_', 'AUTO_UPDATES_')):
                    self.forward_to_gui(payload)
                else:
                    client.publish(response,'COMMAND_REJECTED',qos=1)
            c.on_connect = on_connect; c.on_message = on_message
            c.connect(host, port, 60); c.loop_start()
            last = 0
            while not self.stopping.wait(1):
                # Re-read config so changes made in the tray take effect.
                latest = read_config()
                if self.reload_event.is_set() or not latest.get('mqtt') or any(latest.get(k) != cfg.get(k) for k in ('mqtt_host','mqtt_port','mqtt_topic','mqtt_device_name','mqtt_username','mqtt_password')):
                    self.reload_event.clear()
                    break
                if time.time()-last >= 30:
                    self.publish_metrics(c, metrics_topic, auto_topic, latest); last=time.time()
            c.loop_stop(); c.disconnect()
        except Exception as e:
            logging.exception('Autostarter MQTT: %s', e)
            servicemanager.LogErrorMsg('Autostarter MQTT: ' + str(e))
            self.stopping.wait(5)
        finally:
            self.client = None

    def discovery(self, c, prefix, device, command, status, metrics):
        ident = 'autostarter_' + slug(device)
        dev = {'identifiers':[ident], 'name':device, 'manufacturer':'Autostarter', 'model':'Windows PC'}
        availability = {'availability_topic':status,'payload_available':'ONLINE','payload_not_available':'OFFLINE'}
        entities = [('sensor','cpu','CPU','{{ value_json.cpu }}','%'),('sensor','ram','RAM','{{ value_json.ram }}','%'),('sensor','updates','Verfügbare Updates','{{ value_json.updates }}',''),('sensor','update_status','Update-Status','{{ value_json.update_status }}',''),('binary_sensor','online','Online',None,None),('switch','auto_updates','Automatische Updates',None,None),('button','update_check','Updates suchen',None,None),('button','update_all','Alle Updates installieren',None,None),('button','shutdown','PC herunterfahren',None,None),('button','restart','PC neu starten',None,None)]
        # Zusätzliche Sensoren werden dynamisch je erkanntem Laufwerk angelegt.
        try:
            for part in psutil.disk_partitions(all=False):
                if 'cdrom' in part.opts.lower(): continue
                drive_id = re.sub(r'[^a-z0-9_]+', '_', part.mountpoint.lower()).strip('_') or 'volume'
                entities.append(('sensor', 'disk_' + drive_id, 'Datenträger ' + part.mountpoint, None, '%'))
        except Exception:
            pass
        for domain,key,label,template,unit in entities:
            topic=f'homeassistant/{domain}/{ident}/{key}/config'
            data={'name':f'{device} {label}','unique_id':f'{ident}_{key}','default_entity_id':f'{domain}.{slug(device)}_{key}','device':dev,**availability}
            if domain=='sensor':
                if key.startswith('disk_'):
                    drive_label = label.replace('Datenträger ', '')
                    data.update({'state_topic':f'{prefix}/{device}/disk/{key[5:]}','value_template':'{{ value }}'})
                else:
                    data.update({'state_topic':metrics,'value_template':template})
                if unit: data.update({'unit_of_measurement':unit,'state_class':'measurement'})
            elif domain=='binary_sensor':
                data.update({'state_topic':status,'payload_on':'ONLINE','payload_off':'OFFLINE','device_class':'connectivity'})
                data.pop('availability_topic',None); data.pop('payload_available',None); data.pop('payload_not_available',None)
            elif key=='auto_updates':
                data.update({'command_topic':command,'state_topic':f'{prefix}/{device}/auto_updates','payload_on':'AUTO_UPDATES_ON','payload_off':'AUTO_UPDATES_OFF','state_on':'ON','state_off':'OFF'})
            else:
                data.update({'command_topic':command,'payload_press':{'update_check':'UPDATE_CHECK','update_all':'UPDATE_ALL','shutdown':'SHUTDOWN','restart':'RESTART'}[key]})
            c.publish(topic,json.dumps(data),qos=1,retain=True)

    def publish_metrics(self,c,topic,auto_topic,cfg):
        try:
            disks={}
            for part in psutil.disk_partitions(all=False):
                if 'cdrom' in part.opts.lower(): continue
                try: disks[part.mountpoint]=round(psutil.disk_usage(part.mountpoint).percent,1)
                except (PermissionError, OSError): pass
            data={'cpu':round(psutil.cpu_percent(interval=None),1),'ram':round(psutil.virtual_memory().percent,1),'disk':disks.get(os.environ.get('SystemDrive','C:')+'\\',0),'disks':disks,'updates':0,'update_status':'Update-Verwaltung läuft in der Benutzeroberfläche'}
            c.publish(topic,json.dumps(data),qos=0,retain=True)
            prefix, device = topic.rsplit('/', 1)[0].rsplit('/', 1)[0], topic.rsplit('/', 1)[0].rsplit('/', 1)[-1]
            for mountpoint, usage in disks.items():
                drive_id = re.sub(r'[^a-z0-9_]+', '_', mountpoint.lower()).strip('_') or 'volume'
                c.publish(f'{prefix}/{device}/disk/{drive_id}', str(usage), qos=0, retain=True)
            c.publish(auto_topic,'ON' if cfg.get('auto_updates') else 'OFF',qos=1,retain=True)
        except Exception as e:
            logging.exception('Metriken: %s', e)
            servicemanager.LogErrorMsg('Metriken: ' + str(e))

if __name__ == '__main__':
    setup_logging()
    # A frozen PyInstaller service must explicitly hand control to the SCM.
    # HandleCommandLine remains responsible for install/update/remove/debug.
    if getattr(sys, 'frozen', False) and len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(AutostarterService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(AutostarterService)
