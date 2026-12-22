import os
import sys
from pathlib import Path

# Run against a throwaway database and without an MQTT broker.
os.environ["DB_PATH"] = f"sqlite:///{Path(__file__).parent / 'test.db'}"
os.environ["MQTT_ENABLED"] = "false"
os.environ.setdefault("CYBERTWIN_API_TOKEN", "")

# The backend imports database.models from the raspberry-pi folder.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
