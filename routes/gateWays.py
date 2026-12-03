# routes/gateWays.py — MQTT Broker Network & Gateway Status Endpoints

from fastapi import APIRouter, Depends, status

from auth.security import get_current_user
from core.config import settings
from models.users import User
from services.mqtt_service import MqttService

router = APIRouter()


@router.get("/user", summary="Get the active MQTT broker client info")
async def get_current_user_info(current_user: User = Depends(get_current_user)):
    summary = MqttService.get_broker_summary()
    return {
        "username": settings.MQTT_USERNAME or "smartcity",
        "broker": settings.MQTT_BROKER,
        "topic": settings.MQTT_TOPIC,
        "connected": summary["connected"],
    }


@router.get("/networks", summary="Get configured MQTT network broker")
async def list_networks(per_page: int = 100, current_user: User = Depends(get_current_user)):
    summary = MqttService.get_broker_summary()
    return [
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
    ]


@router.get("/network/{network_id}", summary="Get MQTT broker network details")
async def get_network(network_id: str, current_user: User = Depends(get_current_user)):
    return MqttService.get_broker_summary()


@router.get("/network/{network_id}/gateways", summary="Get MQTT broker nodes")
async def list_network_gateways(network_id: str, current_user: User = Depends(get_current_user)):
    summary = MqttService.get_broker_summary()
    return [
        {
            "_id": settings.MQTT_BROKER or "mqtt-broker",
            "title": "HiveMQ Cloud TLS Broker",
            "status": "online" if summary["connected"] else "offline",
            "topic": settings.MQTT_TOPIC,
            "port": settings.MQTT_PORT,
            "messages_received": summary["messages_received"],
            "messages_written": summary["messages_written"],
        }
    ]


@router.get("/network/{network_id}/gateways-status", summary="Get MQTT broker connection status")
async def get_gateway_status(network_id: str, current_user: User = Depends(get_current_user)):
    return MqttService.get_broker_summary()


@router.get("/regions", summary="Get available MQTT transport profiles")
async def get_regions(current_user: User = Depends(get_current_user)):
    return ["MQTT-TLS-8883", "MQTT-TCP-1883"]


@router.get("/status", summary="Get the MQTT broker network status")
async def get_network_server_status(current_user: User = Depends(get_current_user)):
    return MqttService.get_broker_summary()
