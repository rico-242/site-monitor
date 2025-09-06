import json
import time
import threading
import subprocess
import platform
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import tempfile
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
import sys
import re
import sqlite3
from datetime import datetime, timedelta
import webbrowser
from urllib.parse import urlparse, parse_qs

# --- PyInstaller Helper ---
def resource_path(relative_path):
    try:
        base_path = Path(sys._MEIPASS)
    except Exception:
        base_path = Path(__file__).resolve().parent
    return base_path / relative_path

# --- Configuration ---
ROOT_DIR = resource_path(".")
CONFIG_PATH = ROOT_DIR / "config.json"
SERVERS_CONFIG_PATH = ROOT_DIR / "servers.json"
DB_PATH = ROOT_DIR / "uptime_history.db"
STATUS_PATH = ROOT_DIR / "status.json"
PING_INTERVAL = 60
SERVERS = []
CONFIG = {}

# Import notifications and system tray modules safely
try:
    import notifications
    from pystray import MenuItem as item, Icon
    from PIL import Image, ImageDraw
    TRAY_ENABLED = True
except ImportError:
    TRAY_ENABLED = False
    print("[warning] pystray or Pillow not installed. System tray icon is disabled.")

# --- System Tray Icon ---
def create_image(width, height, color1, color2):
    image = Image.new('RGB', (width, height), color1)
    dc = ImageDraw.Draw(image)
    dc.rectangle((width // 2, 0, width, height // 2), fill=color2)
    dc.rectangle((0, height // 2, width // 2, height), fill=color2)
    return image

def open_dashboard(icon, item):
    webbrowser.open("http://localhost:8080")

def exit_app(icon, item):
    icon.stop()
    os._exit(0)

def setup_tray_icon():
    if not TRAY_ENABLED:
        return None
    icon_image = create_image(64, 64, 'black', 'green')
    menu = (item('Open Dashboard', open_dashboard), item('Exit', exit_app))
    icon = Icon("PingDashboard", icon_image, "Ping Dashboard", menu)
    return icon

# --- Database & Uptime Logic ---
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS status_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, server_name TEXT, ip_type TEXT,
                status TEXT, latency INTEGER, timestamp DATETIME
            )
        ''')
        conn.commit()

def log_status_change(server_name, ip_type, new_status, new_latency, timestamp):
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT status FROM status_history WHERE server_name = ? AND ip_type = ? ORDER BY timestamp DESC LIMIT 1', (server_name, ip_type))
        last_status = cursor.fetchone()

        if not last_status or last_status[0] != new_status:
            cursor.execute('INSERT INTO status_history (server_name, ip_type, status, latency, timestamp) VALUES (?, ?, ?, ?, ?)',
                           (server_name, ip_type, new_status, new_latency, timestamp))
            conn.commit()
            print(f"[db] Logged status change for {server_name} ({ip_type}): {new_status}")

            if CONFIG.get('notifications', {}).get('enabled'):
                if new_status == 'offline':
                    notifications.send_alert(CONFIG, f"🔴 OFFLINE: {server_name} ({ip_type}) is down!")
                elif CONFIG.get('notifications', {}).get('notify_on_online', False):
                    notifications.send_alert(CONFIG, f"✅ ONLINE: {server_name} ({ip_type}) is back online.")

def get_uptime_stats(server_name, ip_type, hours=24):
    now = datetime.utcnow()
    start_time = now - timedelta(hours=hours)
    
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT status, timestamp FROM status_history
            WHERE server_name = ? AND ip_type = ? AND timestamp >= ?
            ORDER BY timestamp ASC
        ''', (server_name, ip_type, start_time.isoformat()))
        history = cursor.fetchall()

    if not history:
        cursor.execute('''
            SELECT status FROM status_history
            WHERE server_name = ? AND ip_type = ? AND timestamp < ?
            ORDER BY timestamp DESC LIMIT 1
        ''', (server_name, ip_type, start_time.isoformat()))
        last_status = cursor.fetchone()
        return 100.0 if last_status and last_status[0] == 'online' else 0.0

    total_online_duration = timedelta()
    
    cursor.execute('''
        SELECT status, timestamp FROM status_history
        WHERE server_name = ? AND ip_type = ? AND timestamp < ?
        ORDER BY timestamp DESC LIMIT 1
    ''', (server_name, ip_type, start_time.isoformat()))
    
    initial_status = cursor.fetchone()
    if initial_status:
        history.insert(0, (initial_status[0], start_time.isoformat()))
    
    for i in range(len(history)):
        status, ts_str = history[i]
        current_ts = datetime.fromisoformat(ts_str)

        if status == 'online':
            end_ts_str = history[i + 1][1] if (i + 1) < len(history) else now.isoformat()
            end_ts = datetime.fromisoformat(end_ts_str)
            total_online_duration += (end_ts - current_ts)
            
    total_duration_seconds = timedelta(hours=hours).total_seconds()
    online_seconds = total_online_duration.total_seconds()
    
    return (online_seconds / total_duration_seconds) * 100

def get_server_history(server_name, hours=168):
    start_time = datetime.utcnow() - timedelta(hours=hours)
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT ip_type, status, latency, timestamp FROM status_history
            WHERE server_name = ? AND timestamp >= ? ORDER BY timestamp ASC
        ''', (server_name, start_time))
        return cursor.fetchall()

# --- Core Logic ---
def load_config():
    global CONFIG, SERVERS
    try:
        with open(CONFIG_PATH, 'r') as f: CONFIG = json.load(f)
        with open(SERVERS_CONFIG_PATH, 'r') as f:
            all_servers = []
            for region in json.load(f):
                for server in region.get('servers', []):
                    server['region'] = region.get('region', 'Uncategorized')
                    all_servers.append(server)
            SERVERS = all_servers
    except Exception as e:
        print(f"[error] Could not load config/servers JSON files: {e}")

def ping(ip: str):
    try:
        param = '-n' if platform.system().lower() == 'windows' else '-c'
        timeout_param = '-w' if platform.system().lower() == 'windows' else '-W'
        command = ['ping', param, '1', timeout_param, '1', ip]
        
        startupinfo = None
        if platform.system().lower() == 'windows':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE

        result = subprocess.run(command, capture_output=True, text=True, timeout=2, startupinfo=startupinfo)
        
        if result.returncode == 0:
            match = re.search(r"time[=<]([\d.]+)\s*ms", result.stdout)
            if match:
                return "online", int(float(match.group(1)))
        return "offline", -1
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return "offline", -1

def ping_server(server):
    now_iso = datetime.utcnow().isoformat()
    lan_ip, wan_ip = server.get("LAN", ""), server.get("WAN", "")
    
    lan_status, lan_latency = ping(lan_ip)
    wan_status, wan_latency = ping(wan_ip)
    
    log_status_change(server["Name"], "LAN", lan_status, lan_latency, now_iso)
    log_status_change(server["Name"], "WAN", wan_status, wan_latency, now_iso)
    
    return { "Name": server["Name"], "region": server["region"],
             "lanStatus": lan_status, "lanLatency": lan_latency,
             "wanStatus": wan_status, "wanLatency": wan_latency,
             "lanUptime": get_uptime_stats(server["Name"], "LAN"),
             "wanUptime": get_uptime_stats(server["Name"], "WAN"),
             "coords": server.get("coords") }

def update_status_once():
    print("[update] Pinging all servers...")
    results = {}
    with ThreadPoolExecutor(max_workers=20) as executor:
        future_to_server = {executor.submit(ping_server, server): server for server in SERVERS}
        for future in as_completed(future_to_server):
            server = future_to_server[future]
            try:
                data = future.result()
                region = data.get('region', 'Uncategorized')
                if region not in results:
                    results[region] = []
                results[region].append(data)
            except Exception as exc:
                print(f'[error] {server["Name"]} generated an exception: {exc}')

    for region in results:
        results[region].sort(key=lambda x: x['Name'])

    status_data = {
        "last_updated": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC"),
        "regions": results
    }

    try:
        with open(STATUS_PATH, 'w') as f:
            json.dump(status_data, f, indent=4)
        print(f"[update] Successfully wrote status for {len(SERVERS)} servers to {STATUS_PATH}")
    except Exception as e:
        print(f"[error] Could not write to status file: {e}")

def scheduler_loop():
    while True:
        update_status_once()
        time.sleep(PING_INTERVAL)

class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/api/server_history"):
            query_components = parse_qs(urlparse(self.path).query)
            server_name = query_components.get("name", [None])[0]
            if server_name:
                history = get_server_history(server_name)
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(history).encode())
            else:
                self.send_error(400, "Missing 'name' parameter")
            return

        path = self.path.split('?')[0]
        if path in ("/", "/index.html"): self.path = "/index.html"
        elif path == "/map.html": self.path = "/map.html"
        elif path == "/details.html": self.path = "/details.html"
        elif path == "/status.json": self.path = "/status.json"
        
        return super().do_GET()

def run_web_server():
    server = ThreadingHTTPServer(("0.0.0.0", 8080), Handler)
    print(f"[serve] Hosting dashboard at http://localhost:8080")
    server.serve_forever()

if __name__ == "__main__":
    os.chdir(ROOT_DIR)
    init_db()
    load_config()
    update_status_once()

    scheduler = threading.Thread(target=scheduler_loop, daemon=True)
    scheduler.start()

    web_server_thread = threading.Thread(target=run_web_server, daemon=True)
    web_server_thread.start()

    icon = setup_tray_icon()
    if icon:
        print("[info] System tray icon is running.")
        icon.run()
    else:
        try:
            while True: time.sleep(100)
        except KeyboardInterrupt:
            print("\n[serve] Shutting down…")