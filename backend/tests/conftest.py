import os
import sys
from pathlib import Path

# Ensure repo root takes precedence over backend/ when resolving shared packages like analytics
REPO_ROOT = str(Path(__file__).resolve().parents[2])
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# Ensure unit tests do not attempt to connect to external databases or MQTT brokers unless specifically configured
os.environ["DATABASE_URL"] = ""
os.environ["MQTT_ENABLED"] = "false"
os.environ["ENVIRONMENT"] = "test"
