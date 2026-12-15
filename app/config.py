from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

import os
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env.example")
load_dotenv(BASE_DIR / ".env", override=True)


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    if value is None or value == "":
        return default
    return int(value)


@dataclass(frozen=True)
class Settings:
    app_name: str = "Rufus Backend"
    app_version: str = "0.1.0"
    environment: str = "development"
    debug: bool = True

    database_url: str = "postgresql+psycopg2://postgres:postgres@localhost:5432/rufus"
    create_db_tables_on_startup: bool = False

    firebase_project_id: Optional[str] = None
    firebase_credentials_path: Optional[str] = None

    mqtt_host: str = "localhost"
    mqtt_port: int = 1883
    mqtt_broker_host: str = "127.0.0.1"
    mqtt_broker_port: int = 1883
    mqtt_username: Optional[str] = None
    mqtt_password: Optional[str] = None

    ollama_model: str = "ollama/llama3.2:latest"
    ollama_api_base: str = "http://127.0.0.1:11434"
    ollama_timeout: int = 180

    whisper_model_size: str = "small"
    piper_voice_path: str = "piper_voices/en/en_US/amy/medium/en_US-amy-medium.onnx"
    laya_model_path: str = "models/laya"
    laya_device: str = "cpu"

    home_assistant_mcp_url: Optional[str] = None
    whatsapp_bridge_url: str = "http://127.0.0.1:8080"
    spotify_client_id: Optional[str] = None
    spotify_client_secret: Optional[str] = None
    spotify_redirect_uri: str = "http://127.0.0.1:8000/agent/spotify/callback"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(
        app_name=os.getenv("APP_NAME", "Rufus Backend"),
        app_version=os.getenv("APP_VERSION", "0.1.0"),
        environment=os.getenv("ENVIRONMENT", "development"),
        debug=_as_bool(os.getenv("DEBUG"), True),
        database_url=os.getenv(
            "DATABASE_URL",
            "postgresql+psycopg2://postgres:postgres@localhost:5432/rufus",
        ),
        create_db_tables_on_startup=_as_bool(os.getenv("CREATE_DB_TABLES_ON_STARTUP"), False),
        firebase_project_id=os.getenv("FIREBASE_PROJECT_ID"),
        firebase_credentials_path=os.getenv("FIREBASE_CREDENTIALS_PATH"),
        mqtt_host=os.getenv("MQTT_HOST", "localhost"),
        mqtt_port=_as_int(os.getenv("MQTT_PORT"), 1883),
        mqtt_broker_host=os.getenv("MQTT_BROKER_HOST", "127.0.0.1"),
        mqtt_broker_port=_as_int(os.getenv("MQTT_BROKER_PORT"), 1883),
        mqtt_username=os.getenv("MQTT_USERNAME"),
        mqtt_password=os.getenv("MQTT_PASSWORD"),
        ollama_model=os.getenv("OLLAMA_MODEL", "ollama/llama3.2:latest"),
        ollama_api_base=os.getenv("OLLAMA_API_BASE", "http://127.0.0.1:11434"),
        ollama_timeout=_as_int(os.getenv("OLLAMA_TIMEOUT"), 180),
        whisper_model_size=os.getenv("WHISPER_MODEL_SIZE", "small"),
        piper_voice_path=os.getenv(
            "PIPER_VOICE_PATH",
            "piper_voices/en/en_US/amy/medium/en_US-amy-medium.onnx",
        ),
        laya_model_path=os.getenv("LAYA_MODEL_PATH", "models/laya"),
        laya_device=os.getenv("LAYA_DEVICE", "cpu"),
        home_assistant_mcp_url=os.getenv("HOME_ASSISTANT_MCP_URL"),
        whatsapp_bridge_url=os.getenv("WHATSAPP_BRIDGE_URL", "http://127.0.0.1:8080"),
        spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID"),
        spotify_client_secret=os.getenv("SPOTIFY_CLIENT_SECRET"),
        spotify_redirect_uri=os.getenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8000/agent/spotify/callback"),
    )
