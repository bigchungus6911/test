from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from datetime import datetime
import socket
import time
import threading
from typing import Optional

app = FastAPI(title="ESP32 Motion Detection API", version="1.0.0")

# Add CORS middleware for web interface access
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- In-memory state ---
motion_logs = []
light_status = "OFF"

# Discovery & ESP32 connection state
ESP32_PORT = 2390                # UDP port for commands on the ESP32
ESP32_DISCOVERY_PORT = 50000     # ESP32 sends broadcasts to this port
ESP32_REPLY_PORT = 4210          # ESP32 may listen to replies here (ESP32 side)
ESP32_IP: Optional[str] = None
_esp32_lock = threading.Lock()

# Discovery socket settings (listener uses its own socket in thread)
DISCOVERY_SOCKET_TIMEOUT = 1.0  # seconds

# UDP command timeout
UDP_COMMAND_TIMEOUT = 2.0  # seconds

def get_local_ip() -> str:
    """Get the local IP address of this machine (best-effort)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # connect to public DNS just to determine local interface
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
        return local_ip
    except Exception:
        return "127.0.0.1"

# Pydantic model for the data received from the ESP32
class MotionEvent(BaseModel):
    status: str  # "motion_detected" or "no_motion"

# --- Logging utility ---
def log_event(event: str):
    timestamp = datetime.now().isoformat()
    log_entry = {"timestamp": timestamp, "event": event}
    motion_logs.append(log_entry)
    try:
        with open("motion_logs.txt", "a") as file:
            file.write(f"{timestamp} - {event}\n")
    except Exception:
        # ignore file write errors; keep in-memory logs
        pass

# --- Broadcast discovery listener ---
def start_discovery_listener():
    """
    Listen for UDP broadcast discovery messages from ESP32 devices.
    Expected discovery message prefix: "DISCOVER_SMARTLIGHT" (flexible)
    When discovered, store ESP32 IP and reply with the server IP:
      "SERVER_IP:{server_ip}"
    """
    global ESP32_IP
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    # Allow reuse (helps when restarting server quickly)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # On some platforms, enable broadcast option
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except Exception:
        pass

    try:
        sock.bind(("0.0.0.0", ESP32_DISCOVERY_PORT))
    except Exception as e:
        print(f"✗ Failed to bind discovery socket on port {ESP32_DISCOVERY_PORT}: {e}")
        sock.close()
        return

    sock.settimeout(DISCOVERY_SOCKET_TIMEOUT)
    print(f"📡 Listening for ESP32 broadcasts on UDP port {ESP32_DISCOVERY_PORT}...")

    while True:
        try:
            data, addr = sock.recvfrom(1024)
            message = data.decode(errors="ignore")
            sender_ip = addr[0]
            # Basic detection: allow flexible discovery prefix
            if message.startswith("DISCOVER_SMARTLIGHT") or "ESP32_RELAY" in message.upper():
                with _esp32_lock:
                    ESP32_IP = sender_ip
                print(f"🔍 Found ESP32 at {sender_ip} (message: {message})")
                log_event(f"ESP32 discovered at {sender_ip}")

                # Reply with server IP so ESP32 can learn it. Use server's local IP.
                server_ip = get_local_ip()
                reply = f"SERVER_IP:{server_ip}"
                try:
                    # reply directly to the sender on the port they included in discovery
                    # if sender provided a port in message, you could parse it; otherwise reply to ESP32_REPLY_PORT
                    sock.sendto(reply.encode(), (sender_ip, ESP32_REPLY_PORT))
                    print(f"↩ Sent server IP to ESP32 {sender_ip}:{ESP32_REPLY_PORT}")
                except Exception as e:
                    # If sending to ESP32_REPLY_PORT fails, try reply back to sender port
                    try:
                        sock.sendto(reply.encode(), addr)
                        print(f"↩ Sent server IP to ESP32 via sender port {addr}")
                    except Exception as ex:
                        print(f"✗ Failed to send reply to ESP32: {ex}")

        except socket.timeout:
            # periodic timeout to allow thread to remain responsive
            continue
        except Exception as e:
            print(f"✗ Discovery listener error: {e}")
            time.sleep(1)

# --- UDP command sender (fresh socket per request) ---
def send_udp_command(command: str) -> bool:
    """
    Send a UDP command to the discovered ESP32 and wait for a short response.
    Returns True on success (response received), False otherwise.
    """
    global ESP32_IP
    with _esp32_lock:
        target_ip = ESP32_IP

    if target_ip is None:
        print("⚠ No ESP32 IP known; cannot send UDP command")
        return False

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(UDP_COMMAND_TIMEOUT)
            # send command
            s.sendto(command.encode(), (target_ip, ESP32_PORT))
            print(f"Sent '{command}' to {target_ip}:{ESP32_PORT}")
            try:
                data, addr = s.recvfrom(1024)
                response = data.decode(errors="ignore")
                print(f"Received response from {addr}: {response}")
                return True
            except socket.timeout:
                print("No response received from ESP32 (command timed out)")
                return False
            except Exception as e:
                print(f"Error receiving UDP response: {e}")
                return False
    except Exception as e:
        print(f"Error sending UDP command: {e}")
        # clear stored IP so we can rediscover next time
        with _esp32_lock:
            ESP32_IP = None
        return False

# --- FastAPI events & endpoints ---
@app.on_event("startup")
async def startup_event():
    print("\n" + "="*60)
    print("🚀 STARTING ESP32 SMART LIGHT SERVER (Broadcast Discovery)")
    print("="*60)

    local_ip = get_local_ip()
    print(f"\n📍 Server Information:")
    print(f"   IP Address: {local_ip}")
    print(f"   Port: 8000")
    print(f"   API URL: http://{local_ip}:8000")
    print(f"\n📝 For ESP32 Configuration:")
    print("   The server now uses UDP broadcast discovery — no hardcoded IP needed.")
    print(f"   ESP32 should broadcast to UDP port {ESP32_DISCOVERY_PORT} with a message like:")
    print('     "DISCOVER_SMARTLIGHT|<device-id-or-mac>"')
    print("\n" + "="*60 + "\n")

    # Start discovery listener thread
    t = threading.Thread(target=start_discovery_listener, daemon=True)
    t.start()

@app.get("/")
async def root():
    local_ip = get_local_ip()
    with _esp32_lock:
        esp_ip = ESP32_IP
    return {
        "message": "Welcome to the Motion Detection API",
        "server_ip": local_ip,
        "esp32_status": "connected" if esp_ip else "disconnected",
        "esp32_ip": esp_ip
    }

@app.post("/motion")
async def receive_motion(event: MotionEvent):
    global light_status

    log_event(f"Motion detected: {event.status}")
    if event.status == "motion_detected":
        success = send_udp_command("ON")
        if success:
            light_status = "ON"
        else:
            raise HTTPException(status_code=503, detail="Failed to communicate with ESP32")
    elif event.status == "no_motion":
        success = send_udp_command("OFF")
        if success:
            light_status = "OFF"
        else:
            raise HTTPException(status_code=503, detail="Failed to communicate with ESP32")
    else:
        raise HTTPException(status_code=400, detail="Invalid status")

    return {"message": "Motion data received", "light_status": light_status}

@app.get("/light/on")
async def turn_light_on():
    global light_status
    success = send_udp_command("ON")
    if success:
        light_status = "ON"
        log_event("Light turned ON manually")
        return {"message": "Light is ON", "status": "success"}
    else:
        raise HTTPException(status_code=503, detail="Failed to communicate with ESP32")

@app.get("/light/off")
async def turn_light_off():
    global light_status
    success = send_udp_command("OFF")
    if success:
        light_status = "OFF"
        log_event("Light turned OFF manually")
        return {"message": "Light is OFF", "status": "success"}
    else:
        raise HTTPException(status_code=503, detail="Failed to communicate with ESP32")

@app.get("/status")
async def get_status():
    with _esp32_lock:
        connected = ESP32_IP is not None
        ip = ESP32_IP
    return {
        "light_status": light_status,
        "esp32_connected": connected,
        "esp32_ip": ip
    }

@app.get("/logs")
async def get_logs():
    return {"logs": motion_logs}

@app.delete("/logs")
async def clear_logs():
    motion_logs.clear()
    return {"message": "Logs cleared"}

@app.get("/reconnect")
async def reconnect_esp32():
    """Force reconnection: clear stored ESP32 IP and rely on broadcast discovery again"""
    global ESP32_IP
    with _esp32_lock:
        ESP32_IP = None
    return {"success": True, "esp32_ip": ESP32_IP, "message": "ESP32 IP cleared; waiting for broadcast discovery"}

@app.get("/test")
async def test_connection():
    """Test ESP32 connection by sending a STATUS command"""
    with _esp32_lock:
        target = ESP32_IP

    if target is None:
        raise HTTPException(status_code=503, detail="ESP32 not found; waiting for broadcast discovery")

    try:
        # Use a fresh socket to send STATUS and await response
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(UDP_COMMAND_TIMEOUT)
            s.sendto(b"STATUS", (target, ESP32_PORT))
            try:
                data, addr = s.recvfrom(1024)
                return {"success": True, "message": "ESP32 is responding", "response": data.decode(errors="ignore"), "esp32_ip": target}
            except socket.timeout:
                return {"success": False, "message": "ESP32 not responding", "esp32_ip": target}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Test failed: {str(e)}")
