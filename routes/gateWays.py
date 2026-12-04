# routes/gateWays.py — Unified MQTT Broker Status, Profiles & Commands (/mqtt)

from typing import Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel

from auth.security import get_current_user
from core.config import settings
from models.users import User
from services.mqtt_service import MqttService

router = APIRouter()


class MqttDownlinkRequest(BaseModel):
    port: int = 2
    priority: int = 0
    confirmed: bool = False
    data: str = ""
    device_template_id: Optional[int] = None


@router.get("/status", summary="Get HiveMQ MQTT broker status, network info & active nodes")
async def get_mqtt_status(current_user: User = Depends(get_current_user)):
    summary = MqttService.get_broker_summary()
    return {
        **summary,
        "user": {
            "username": settings.MQTT_USERNAME or "smartcity",
            "broker": settings.MQTT_BROKER,
            "topic": settings.MQTT_TOPIC,
            "connected": summary["connected"],
        },
        "networks": [
            {
                "_id": "mqtt-primary",
                "hexId": "mqtt-primary",
                "name": f"HiveMQ Broker ({settings.MQTT_TOPIC or 'default'})",
                "broker": settings.MQTT_BROKER,
                "port": settings.MQTT_PORT,
                "topic": settings.MQTT_TOPIC,
                "connected": summary["connected"],
                "visibility": "private",
            }
        ],
        "gateways": [
            {
                "_id": settings.MQTT_BROKER or "mqtt-broker",
                "title": "HiveMQ Cloud TLS Broker",
                "status": "online" if summary["connected"] else "offline",
                "topic": settings.MQTT_TOPIC,
                "port": settings.MQTT_PORT,
                "messages_received": summary["messages_received"],
                "messages_written": summary["messages_written"],
            }
        ],
        "regions": ["MQTT-TLS-8883", "MQTT-TCP-1883"],
    }


@router.get("/profiles", summary="Get available MQTT telemetry profiles")
async def get_mqtt_profiles(current_user: User = Depends(get_current_user)):
    return MqttService.get_device_profiles()


@router.post("/{device_id}/{action}", summary="Send MQTT downlink or config update to a device")
async def mqtt_device_action(
    device_id: str,
    action: Literal["downlink", "channel-plan"],
    device_template_id: Optional[int] = Query(default=None),
    payload: Optional[MqttDownlinkRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
):
    if action == "channel-plan":
        tpl_id = device_template_id or (payload.device_template_id if payload else None)
        if tpl_id is None:
            raise HTTPException(status_code=422, detail="device_template_id is required.")
        await MqttService.update_channel_plan(device_id, tpl_id)
        return {"message": f"Channel plan updated via MQTT for {device_id}."}

    if payload is None:
        raise HTTPException(status_code=422, detail="Downlink payload is required.")
    await MqttService.send_downlink(
        dev_eui=device_id,
        port=payload.port,
        priority=payload.priority,
        confirmed=payload.confirmed,
        data=payload.data,
    )
    return {"message": f"Downlink published via MQTT for {device_id}."}
