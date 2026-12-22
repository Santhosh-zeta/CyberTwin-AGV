import os
import json
import time
import hmac
import threading
import asyncio
from contextlib import asynccontextmanager
from typing import List, Literal, Optional

from fastapi import FastAPI, HTTPException, Depends, Header, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session
from pydantic import BaseModel, Field
import paho.mqtt.client as mqtt
import paho.mqtt.publish as publish

# Try to import from database (if running from raspberry-pi dir)
# or from app.database (if running in Docker)
try:
    from database.models import Base, Telemetry, MissionLog
except ModuleNotFoundError:
    from app.database.models import Base, Telemetry, MissionLog

# Use an environment variable for the DB path, default to local SQLite file
DB_PATH = os.getenv("DB_PATH", "sqlite:///./twinware.db")
MQTT_BROKER = os.getenv("MQTT_BROKER", "localhost")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
# Set MQTT_ENABLED=false to run the API without a broker (tests, dashboard work).
MQTT_ENABLED = os.getenv("MQTT_ENABLED", "true").lower() not in ("0", "false", "no")

# Speed limits for commands, in m/s and rad/s. A command above them is refused.
MAX_LINEAR = float(os.getenv("MAX_LINEAR_VELOCITY", "1.0"))
MAX_ANGULAR = float(os.getenv("MAX_ANGULAR_VELOCITY", "3.0"))

# Optional shared token for /command. When set, callers send it in X-API-Token.
API_TOKEN = os.getenv("CYBERTWIN_API_TOKEN", "")

# Browsers on these origins may call the API. The dashboard is served from the
# API itself, so it needs none; the defaults cover the Vite dev server only.
# Any other web page the operator has open can then not drive the robot.
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",") if o.strip()]

engine = create_engine(DB_PATH, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create tables
Base.metadata.create_all(bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# WebSocket Manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in list(self.active_connections):
            try:
                await connection.send_text(message)
            except Exception:
                self.disconnect(connection)

manager = ConnectionManager()
mqtt_client = None
main_loop = None

# Background MQTT Thread
def on_mqtt_connect(client, userdata, flags, rc, properties=None):
    # Depending on paho-mqtt version, arguments might differ, we catch both signatures
    if rc == 0:
        print("Backend connected to MQTT broker")
        client.subscribe("agv/telemetry")
    else:
        print(f"Backend MQTT connection failed with code {rc}")

def on_mqtt_connect_v1(client, userdata, flags, rc):
    on_mqtt_connect(client, userdata, flags, rc, None)

def telemetry_from_message(data: dict) -> Telemetry:
    """Turns one telemetry message from the AGV into a database row.

    The time is when the edge received it: the ESP32 has no clock and sends
    milliseconds since boot.
    """
    return Telemetry(
        agv_id=str(data.get("agv_id", "AGV01")),
        timestamp=time.time(),
        x=float(data.get("x", 0.0)),
        y=float(data.get("y", 0.0)),
        theta=float(data.get("theta", 0.0)),
        speed=float(data.get("speed", 0.0)),
        left_rpm=int(data.get("left_rpm", 0)),
        right_rpm=int(data.get("right_rpm", 0)),
        battery=float(data.get("battery", 0.0)),
        obstacle=bool(data.get("obstacle", False)),
    )


def on_mqtt_message(client, userdata, msg):
    try:
        payload = msg.payload.decode()
        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError("telemetry must be a JSON object")
    except Exception as e:
        print(f"Ignored a telemetry message that is not a JSON object: {e}")
        return

    # Save to DB. A failed save still lets the live view update below.
    try:
        db = SessionLocal()
        try:
            db.add(telemetry_from_message(data))
            db.commit()
        finally:
            db.close()
    except Exception as e:
        print(f"Failed to save telemetry to DB: {e}")

    # Broadcast to WebSockets safely from the sync thread to the async loop
    if main_loop:
        try:
            asyncio.run_coroutine_threadsafe(manager.broadcast(payload), main_loop)
        except Exception as e:
            print(f"Failed to broadcast websocket msg: {e}")

def mqtt_loop_in_thread(client):
    while True:
        try:
            client.connect(MQTT_BROKER, MQTT_PORT, 60)
            client.loop_forever()
        except Exception as e:
            print(f"MQTT Client Error: {e}. Reconnecting in 5s...")
            import time
            time.sleep(5)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global mqtt_client, main_loop
    main_loop = asyncio.get_running_loop()
    
    try:
        # paho-mqtt v2 initialization
        mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        mqtt_client.on_connect = on_mqtt_connect
    except AttributeError:
        # Fallback for paho-mqtt v1
        mqtt_client = mqtt.Client()
        mqtt_client.on_connect = on_mqtt_connect_v1
        
    mqtt_client.on_message = on_mqtt_message
    
    # Run the MQTT loop in a background thread to prevent blocking the event loop
    if MQTT_ENABLED:
        thread = threading.Thread(target=mqtt_loop_in_thread, args=(mqtt_client,), daemon=True)
        thread.start()
    
    yield
    
    if mqtt_client:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()

app = FastAPI(title="TwinWare Digital Twin Backend", lifespan=lifespan)

# Add CORS Middleware so frontend can access the API
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Token"],
)

# Request Models
class CommandRequest(BaseModel):
    """A drive command. The ESP32 reads the same JSON over UART."""

    command: Literal["FORWARD", "BACKWARD", "LEFT", "RIGHT", "STOP", "ESTOP"]
    linear_velocity: float = Field(0.0, ge=-MAX_LINEAR, le=MAX_LINEAR)
    angular_velocity: float = Field(0.0, ge=-MAX_ANGULAR, le=MAX_ANGULAR)


def check_token(x_api_token: Optional[str] = Header(default=None)):
    if API_TOKEN and not (x_api_token and hmac.compare_digest(x_api_token, API_TOKEN)):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Token")


def telemetry_dict(record: Telemetry) -> dict:
    return {
        "agv_id": record.agv_id,
        "timestamp": record.timestamp,
        "x": record.x,
        "y": record.y,
        "theta": record.theta,
        "speed": record.speed,
        "left_rpm": record.left_rpm,
        "right_rpm": record.right_rpm,
        "battery": record.battery,
        "obstacle": record.obstacle,
    }


@app.get("/health")
def health():
    return {"status": "ok", "mqtt": "enabled" if MQTT_ENABLED else "disabled", "time": time.time()}


@app.get("/telemetry/latest")
def get_latest_telemetry(db: Session = Depends(get_db)):
    record = db.query(Telemetry).order_by(Telemetry.timestamp.desc()).first()
    if not record:
        return {"status": "no data"}
    return telemetry_dict(record)


@app.get("/telemetry/history")
def get_telemetry_history(limit: int = Query(100, ge=1, le=1000), db: Session = Depends(get_db)):
    """The most recent telemetry, oldest first, for charts and CSV export."""
    records = db.query(Telemetry).order_by(Telemetry.timestamp.desc()).limit(limit).all()
    return [telemetry_dict(r) for r in reversed(records)]


@app.websocket("/ws/telemetry")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            # We don't expect the client to send us data here, but we wait just in case
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)


@app.post("/command", dependencies=[Depends(check_token)])
def send_command(cmd: CommandRequest):
    linear, angular = cmd.linear_velocity, cmd.angular_velocity
    if cmd.command in ("STOP", "ESTOP"):
        linear = angular = 0.0
    payload = json.dumps({
        "command": cmd.command,
        "linear_velocity": linear,
        "angular_velocity": angular,
    })

    try:
        publish.single("agv/commands", payload=payload, hostname=MQTT_BROKER, port=MQTT_PORT)
        return {"status": "success", "message": f"Command {cmd.command} dispatched"}
    except Exception:
        raise HTTPException(status_code=503, detail="The MQTT broker is not reachable, so the command was not sent")

dashboard_dist_app = "/app/dashboard/dist"
dashboard_dist_local = "../dashboard/dist"

if "DASHBOARD_DIR" in os.environ:
    DASHBOARD_DIR = os.environ["DASHBOARD_DIR"]
elif os.path.exists(dashboard_dist_app):
    DASHBOARD_DIR = dashboard_dist_app
elif os.path.exists(dashboard_dist_local):
    DASHBOARD_DIR = dashboard_dist_local
elif os.path.exists("/app/dashboard"):
    DASHBOARD_DIR = "/app/dashboard"
else:
    DASHBOARD_DIR = "../dashboard"

if os.path.exists(DASHBOARD_DIR):
    app.mount("/", StaticFiles(directory=DASHBOARD_DIR, html=True), name="dashboard")
else:
    @app.get("/")
    def read_root():
        return {"status": "online", "system": "TwinWare Digital Twin API", "warning": "Dashboard not found"}

