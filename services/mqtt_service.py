# services/mqtt_service.py

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import paho.mqtt.client as mqtt
from fastapi import HTTPException, status
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS
from sqlalchemy import text

from core.config import settings
from db.session import get_engine

logger = logging.getLogger(__name__)

# Domain -> (Postgres device table, InfluxDB _measurement, default node_type)
DOMAIN_MEASUREMENT_MAP: Dict[str, tuple[str, str, str]] = {
    "water_tank": ("water_tanks", "water_tanks", "water_tank"),
    "water_tanks": ("water_tanks", "water_tanks", "water_tank"),
    "tank": ("water_tanks", "water_tanks", "water_tank"),
    "dustbin": ("dustbins", "dustbins", "dustbin"),
    "dustbins": ("dustbins", "dustbins", "dustbin"),
    "bin": ("dustbins", "dustbins", "dustbin"),
    "drainage": ("drainages", "drainages", "drainage"),
    "drainages": ("drainages", "drainages", "drainage"),
    "sewerage": ("sewer_manholes", "sewerages", "sewer_manhole"),
    "sewerages": ("sewer_manholes", "sewerages", "sewer_manhole"),
    "sewer_manhole": ("sewer_manholes", "sewerages", "sewer_manhole"),
    "parking": ("parking_slots", "parking_data", "parking_slot"),
    "parking_data": ("parking_slots", "parking_data", "parking_slot"),
    "parking_slots": ("parking_slots", "parking_data", "parking_slot"),
}

DEFAULT_MQTT_PROFILES: List[Dict[str, Any]] = [
    {"_id": 1, "name": "MQTT QoS 0 · Telemetry Stream", "channelPlan": "qos_0"},
    {"_id": 2, "name": "MQTT QoS 1 · Reliable Sensor Profile", "channelPlan": "qos_1"},
    {"_id": 3, "name": "MQTT QoS 1 · High-Frequency Ultrasonic", "channelPlan": "qos_1_hf"},
]


def _parse_ts(raw_ts: Any) -> datetime:
    if isinstance(raw_ts, datetime):
        return raw_ts.astimezone(timezone.utc) if raw_ts.tzinfo else raw_ts.replace(tzinfo=timezone.utc)
    if isinstance(raw_ts, (int, float)):
        # Detect milliseconds vs seconds
        sec = raw_ts / 1000.0 if raw_ts > 1e12 else float(raw_ts)
        return datetime.fromtimestamp(sec, tz=timezone.utc)
    if isinstance(raw_ts, str) and raw_ts.strip():
        try:
            iso = raw_ts.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_bool(val: Any) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        v = val.strip().lower()
        if v in ("true", "1", "yes", "occupied"):
            return True
        if v in ("false", "0", "no", "vacant", "available", "free"):
            return False
    return None


def _decode_tlv_hex(hex_str: str) -> Dict[str, Any]:
    """
    Decode Smart City TLV hex payloads such as '010103020200ff03010104011b05015e':
      01 len=1 val -> sensor_type_code
      02 len=2 val -> distance_cm (uint16 big-endian)
      03 len=1 val -> tilt_tamper / state byte
      04 len=1 val -> temperature_celsius (int8)
      05 len=1 val -> battery_percent (uint8)
    """
    cleaned = hex_str.strip().replace(" ", "")
    if len(cleaned) < 6 or len(cleaned) % 2 != 0:
        return {}
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError:
        return {}

    out: Dict[str, Any] = {}
    idx = 0
    while idx + 2 <= len(raw):
        tag = raw[idx]
        length = raw[idx + 1]
        idx += 2
        if length == 0 or idx + length > len(raw):
            return {}
        val_bytes = raw[idx:idx + length]
        idx += length

        if tag == 0x01 and length == 1:
            out["sensor_type_code"] = val_bytes[0]
        elif tag == 0x02 and length in (1, 2):
            out["distance_cm"] = float(int.from_bytes(val_bytes, "big", signed=False))
        elif tag == 0x03 and length == 1:
            out["tilt_tamper"] = "NORMAL" if val_bytes[0] == 0 else "TRIGGERED"
            out["occupied"] = bool(val_bytes[0])
        elif tag == 0x04 and length == 1:
            out["temperature_celsius"] = float(int.from_bytes(val_bytes, "big", signed=True))
        elif tag == 0x05 and length == 1:
            out["battery_percent"] = float(val_bytes[0])
    return out


class MqttService:
    """
    Replaces LORIOT LoRaWAN REST calls with a live HiveMQ Cloud (TLS) MQTT client:
    - Subscribes to MQTT_TOPIC and MQTT_TOPIC/# for incoming sensor telemetry.
    - Routes decoded JSON payloads into InfluxDB measurements queried by all domain APIs.
    - Publishes device downlinks, provisioning events, and channel/config updates over MQTT.
    """

    _lock = threading.RLock()
    _client: Optional[mqtt.Client] = None
    _influx_client: Optional[InfluxDBClient] = None
    _write_api: Any = None
    _connected: bool = False
    _last_error: Optional[str] = None
    _started_at: Optional[datetime] = None
    _last_message_at: Optional[datetime] = None
    _messages_received: int = 0
    _messages_written: int = 0
    _seen_devices: Dict[str, datetime] = {}
    _device_domain_cache: Dict[str, tuple[str, str]] = {}
    _cache_refreshed_at: float = 0.0

    @classmethod
    def is_configured(cls) -> bool:
        return bool(settings.MQTT_BROKER and settings.MQTT_TOPIC)

    @classmethod
    def _ensure_influx_writer(cls) -> Any:
        if cls._write_api is None and settings.INFLUX_URL and settings.INFLUX_TOKEN:
            cls._influx_client = InfluxDBClient(
                url=settings.INFLUX_URL,
                token=settings.INFLUX_TOKEN,
                org=settings.INFLUX_ORG,
                timeout=5000,
            )
            cls._write_api = cls._influx_client.write_api(write_options=SYNCHRONOUS)
        return cls._write_api

    @classmethod
    def _lookup_device_domain(cls, device_id: str) -> Optional[tuple[str, str]]:
        """Look up (measurement, node_type) for device_id in PostgreSQL with a 60s cache."""
        now = time.monotonic()
        with cls._lock:
            if now - cls._cache_refreshed_at < 60.0 and device_id in cls._device_domain_cache:
                return cls._device_domain_cache[device_id]

        table_specs = (
            ("water_tanks", "water_tanks", "water_tank"),
            ("dustbins", "dustbins", "dustbin"),
            ("drainages", "drainages", "drainage"),
            ("sewer_manholes", "sewerages", "sewer_manhole"),
            ("parking_slots", "parking_data", "parking_slot"),
        )
        try:
            engine = get_engine()
            new_cache: Dict[str, tuple[str, str]] = {}
            with engine.connect() as conn:
                for tbl, measurement, node_type in table_specs:
                    rows = conn.execute(text(f"SELECT device_id FROM {tbl}")).fetchall()
                    for (dev_id,) in rows:
                        new_cache[str(dev_id)] = (measurement, node_type)
            with cls._lock:
                cls._device_domain_cache = new_cache
                cls._cache_refreshed_at = time.monotonic()
                return cls._device_domain_cache.get(device_id)
        except Exception as exc:
            logger.debug("MQTT device domain lookup skipped: %s", exc)
            return None

    @classmethod
    def _on_connect(
        cls,
        client: mqtt.Client,
        _userdata: Any,
        _flags: Any,
        reason_code: Any,
        _properties: Any = None,
    ) -> None:
        if getattr(reason_code, "is_failure", False) or str(reason_code) != "Success":
            err = f"MQTT connect failed: {reason_code}"
            logger.warning(err)
            with cls._lock:
                cls._connected = False
                cls._last_error = err
            return

        topic = settings.MQTT_TOPIC.strip().rstrip("/")
        subs = [(topic, 1), (f"{topic}/#", 1)] if topic else [("#", 1)]
        client.subscribe(subs)
        with cls._lock:
            cls._connected = True
            cls._last_error = None
        logger.info(
            "Connected to HiveMQ MQTT broker %s:%s (subscribed: %s)",
            settings.MQTT_BROKER,
            settings.MQTT_PORT,
            [s[0] for s in subs],
        )

    @classmethod
    def _on_disconnect(
        cls,
        _client: mqtt.Client,
        _userdata: Any,
        _disconnect_flags: Any = None,
        reason_code: Any = None,
        _properties: Any = None,
    ) -> None:
        with cls._lock:
            cls._connected = False
            if reason_code and str(reason_code) != "Normal disconnection":
                cls._last_error = f"Disconnected: {reason_code}"

    @classmethod
    def _on_message(cls, _client: mqtt.Client, _userdata: Any, msg: mqtt.MQTTMessage) -> None:
        topic = msg.topic or ""
        # Ignore our own outbound downlink/provisioning/config control subtopics
        base = settings.MQTT_TOPIC.strip().rstrip("/")
        rel = topic[len(base):].lstrip("/") if base and topic.startswith(base) else topic
        if rel.startswith(("downlink/", "provisioning/", "config/")):
            return

        with cls._lock:
            cls._messages_received += 1
            cls._last_message_at = datetime.now(timezone.utc)

        try:
            raw = msg.payload.decode("utf-8", errors="replace").strip()
            if not raw:
                return
            decoded = json.loads(raw)
        except Exception as exc:
            logger.warning("Ignoring non-JSON MQTT message on %s: %s", topic, exc)
            return

        items = decoded if isinstance(decoded, list) else [decoded]
        for item in items:
            if isinstance(item, dict):
                cls.ingest_telemetry_payload(item, topic=topic)

    @classmethod
    def ingest_telemetry_payload(cls, payload: Dict[str, Any], *, topic: str = "") -> bool:
        """
        Normalize a sensor JSON payload and write it to InfluxDB under the target
        domain measurement so WebSockets, analytics, and KPI jobs reflect it immediately.
        """
        # Support both flat JSON and wrapped LoRa/bridge payloads
        body: Dict[str, Any] = dict(payload)
        nested = body.get("uplink_message", {}).get("decoded_payload") if isinstance(body.get("uplink_message"), dict) else None
        if isinstance(nested, dict):
            body = {**body, **nested}
        elif isinstance(body.get("decoded_payload"), dict):
            body = {**body, **body["decoded_payload"]}

        if isinstance(body.get("data"), str) and "distance_cm" not in body and "temperature_celsius" not in body:
            tlv = _decode_tlv_hex(body["data"])
            if tlv:
                body = {**tlv, **body}

        device_id = (
            body.get("device_id")
            or body.get("devEUI")
            or body.get("dev_eui")
            or body.get("EUI")
            or (body.get("end_device_ids", {}) or {}).get("device_id")
            or (body.get("end_device_ids", {}) or {}).get("dev_eui")
        )
        if not device_id and topic:
            parts = [p for p in topic.split("/") if p]
            if len(parts) >= 2 and parts[-1] not in ("telemetry", "uplink", "data"):
                device_id = parts[-1]
        if not device_id:
            logger.debug("MQTT payload missing device_id on topic %s", topic)
            return False
        device_id = str(device_id).strip()

        raw_domain = (
            body.get("measurement")
            or body.get("domain")
            or body.get("device_type")
            or body.get("node_type")
            or ""
        )
        domain_key = str(raw_domain).strip().lower()
        resolved = DOMAIN_MEASUREMENT_MAP.get(domain_key)
        if resolved is not None:
            _, measurement, node_type = resolved
        else:
            db_hit = cls._lookup_device_domain(device_id)
            if db_hit is None:
                logger.warning("Unknown device_id '%s' on MQTT topic '%s' (no measurement/domain match)", device_id, topic)
                return False
            measurement, node_type = db_hit

        ts = _parse_ts(body.get("timestamp") or body.get("ts") or body.get("time"))
        dev_status = str(body.get("device_status") or body.get("status") or "online")
        tilt_tamper = str(body.get("tilt_tamper") or body.get("tamper") or "NORMAL")

        point = (
            Point(measurement)
            .tag("device_id", device_id)
            .tag("device_status", dev_status)
            .tag("node_type", str(body.get("node_type") or node_type))
            .time(ts, WritePrecision.NS)
        )
        if measurement != "parking_data":
            point.tag("tilt_tamper", tilt_tamper)

        wrote_field = False
        if measurement == "parking_data":
            occ = _to_bool(body.get("occupied") if "occupied" in body else body.get("occupied_bool"))
            if occ is not None:
                point.field("occupied_bool", 1.0 if occ else 0.0)
                wrote_field = True

        for numeric_key in (
            "distance_cm",
            "temperature_celsius",
            "battery_percent",
            "fill_level_percent",
            "water_level_percent",
            "sewage_level_percent",
            "humidity",
        ):
            val = _to_float(body.get(numeric_key))
            if val is not None:
                point.field(numeric_key, val)
                wrote_field = True

        if not wrote_field:
            logger.debug("MQTT payload for %s contained no recognized numeric/occupancy fields", device_id)
            return False

        try:
            write_api = cls._ensure_influx_writer()
            if write_api is not None:
                write_api.write(bucket=settings.INFLUX_BUCKET, org=settings.INFLUX_ORG, record=point)
            with cls._lock:
                cls._messages_written += 1
                cls._seen_devices[device_id] = datetime.now(timezone.utc)
            return True
        except Exception as exc:
            logger.error("Failed writing MQTT point for %s to InfluxDB: %s", device_id, exc)
            with cls._lock:
                cls._last_error = f"InfluxDB write error: {exc}"
            return False

    @classmethod
    def start(cls) -> None:
        if not cls.is_configured():
            logger.info("MQTT broker not configured (MQTT_BROKER / MQTT_TOPIC empty); skipping MQTT client startup.")
            return
        with cls._lock:
            if cls._client is not None:
                return
            client_id = f"smartcity-backend-{int(time.time())}"
            client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=client_id,
                protocol=mqtt.MQTTv311,
            )
            if settings.MQTT_USERNAME:
                client.username_pw_set(settings.MQTT_USERNAME, settings.MQTT_PASSWORD or None)
            if settings.MQTT_USE_TLS or int(settings.MQTT_PORT) == 8883:
                client.tls_set(tls_version=ssl.PROTOCOL_TLS_CLIENT)
            client.reconnect_delay_set(min_delay=2, max_delay=30)
            client.on_connect = cls._on_connect
            client.on_disconnect = cls._on_disconnect
            client.on_message = cls._on_message
            cls._client = client
            cls._started_at = datetime.now(timezone.utc)

        try:
            client.connect_async(settings.MQTT_BROKER, int(settings.MQTT_PORT), keepalive=60)
            client.loop_start()
        except Exception as exc:
            logger.error("Failed starting HiveMQ MQTT loop: %s", exc)
            with cls._lock:
                cls._last_error = str(exc)

    @classmethod
    def stop(cls) -> None:
        with cls._lock:
            client = cls._client
            cls._client = None
            cls._connected = False
            influx_client = cls._influx_client
            cls._influx_client = None
            cls._write_api = None
        if client is not None:
            try:
                client.loop_stop()
                client.disconnect()
            except Exception:
                pass
        if influx_client is not None:
            try:
                influx_client.close()
            except Exception:
                pass

    @classmethod
    async def publish_json(cls, subtopic: str, payload: Dict[str, Any], qos: int = 1) -> Dict[str, Any]:
        if not cls.is_configured():
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="MQTT broker is not configured.",
            )
        base = settings.MQTT_TOPIC.strip().rstrip("/")
        full_topic = f"{base}/{subtopic.lstrip('/')}" if subtopic else base
        raw_payload = json.dumps(payload)

        with cls._lock:
            client = cls._client
            connected = cls._connected

        if client is not None and connected:
            info = client.publish(full_topic, raw_payload, qos=qos)
            info.wait_for_publish(timeout=5.0)
            return {"status": "published", "topic": full_topic, "mid": info.mid}

        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker client is not currently connected.",
        )

    @classmethod
    async def send_downlink(
        cls,
        dev_eui: str,
        port: int,
        priority: int,
        confirmed: bool,
        data: str,
    ) -> Dict[str, Any]:
        payload = {
            "device_id": dev_eui,
            "port": port,
            "priority": priority,
            "confirmed": confirmed,
            "data": data,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        return await cls.publish_json(f"downlink/{dev_eui}", payload, qos=1)

    @classmethod
    async def register_device_with_channel(cls, device_in: Any) -> bool:
        if not cls.is_configured():
            return False
        device_id = getattr(device_in, "device_id", None)
        if not device_id:
            return False
        payload = {
            "event": "device_registered",
            "device_id": device_id,
            "title": getattr(device_in, "title", None),
            "city": getattr(device_in, "city", None),
            "area": getattr(device_in, "area", None),
            "channel_id": getattr(device_in, "channel_id", None) or getattr(device_in, "deviceTemplateId", None),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        try:
            await cls.publish_json(f"provisioning/{device_id}", payload, qos=1)
            return True
        except Exception as exc:
            logger.warning("MQTT provisioning notification skipped for %s: %s", device_id, exc)
            return False

    @classmethod
    async def delete_device(cls, device_id: str) -> bool:
        if not cls.is_configured():
            return False
        try:
            await cls.publish_json(
                f"provisioning/{device_id}",
                {"event": "device_deleted", "device_id": device_id, "timestamp": datetime.now(timezone.utc).isoformat()},
                qos=1,
            )
            return True
        except Exception as exc:
            logger.warning("MQTT deprovision notification skipped for %s: %s", device_id, exc)
            return False

    @classmethod
    async def update_channel_plan(cls, device_id: str, device_template_id: int) -> Dict[str, Any]:
        return await cls.publish_json(
            f"config/{device_id}",
            {
                "event": "channel_plan_updated",
                "device_id": device_id,
                "device_template_id": device_template_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            qos=1,
        )

    @classmethod
    def get_device_profiles(cls) -> List[Dict[str, Any]]:
        return DEFAULT_MQTT_PROFILES

    @classmethod
    def get_device_status(cls, dev_eui: str) -> Dict[str, Any]:
        with cls._lock:
            last_seen = cls._seen_devices.get(dev_eui)
            connected = cls._connected
        return {
            "device_id": dev_eui,
            "joined": last_seen is not None or connected,
            "status": "online" if last_seen is not None else ("standby" if connected else "offline"),
            "last_seen": last_seen.isoformat() if last_seen else None,
            "transport": "mqtt",
            "broker": settings.MQTT_BROKER,
            "topic": settings.MQTT_TOPIC,
        }

    @classmethod
    def get_broker_summary(cls) -> Dict[str, Any]:
        configured = cls.is_configured()
        with cls._lock:
            connected = cls._connected
            msgs_rx = cls._messages_received
            msgs_written = cls._messages_written
            seen_count = len(cls._seen_devices)
            last_msg = cls._last_message_at.isoformat() if cls._last_message_at else None
            last_err = cls._last_error
            started = cls._started_at.isoformat() if cls._started_at else None

        return {
            "total_networks": 1 if configured else 0,
            "total_gateways": 1 if configured else 0,
            "online": 1 if connected else 0,
            "offline": 1 if (configured and not connected) else 0,
            "never_seen": 0 if configured else 1,
            "transport": "mqtt",
            "broker": settings.MQTT_BROKER,
            "port": settings.MQTT_PORT,
            "topic": settings.MQTT_TOPIC,
            "connected": connected,
            "messages_received": msgs_rx,
            "messages_written": msgs_written,
            "active_devices_seen": seen_count,
            "started_at": started,
            "last_message_at": last_msg,
            "last_error": last_err,
        }
