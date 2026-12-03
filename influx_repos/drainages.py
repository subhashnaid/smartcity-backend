# influx_repos/drainages.py

from influxdb_client.client.exceptions import InfluxDBError
from typing import List, Dict

from db.session import influx_query
from core.config import settings

class DrainageInfluxRepo:
    """
    Repository for all InfluxDB read-only interactions for smart drainage sensors.
    """
    
    @staticmethod
    async def get_latest_readings_bulk(device_ids: List[str]) -> Dict[str, dict]:
        if not device_ids: return {}
        flux_ids = '["' + '", "'.join(device_ids) + '"]'
        # last() on this mixed float/string-tag measurement silently drops
        # groups it can't type-cast — same bug already fixed in
        # DustbinInfluxRepo (see comments there). sort+limit doesn't hit
        # that path, matching water_tanks/dustbins.
        query = f'''
            from(bucket: "{settings.INFLUX_BUCKET}")
                |> range(start: -30d)
                |> filter(fn: (r) => r._measurement == "drainages" and contains(value: r.device_id, set: {flux_ids}))
                |> map(fn: (r) => ({{ r with _value: float(v: r._value) }}))
                |> group(columns: ["device_id", "_field"])
                |> sort(columns: ["_time"], desc: true)
                |> limit(n: 1)
                |> group(columns: ["device_id"])
        '''
        try:
            result = await influx_query(query)
            bulk_data = {}
            if not result: return bulk_data
            for table in result:
                device_id, latest_data = None, {}
                for record in table.records:
                    if not device_id:
                        device_id = record.values.get("device_id")
                        latest_data['timestamp'] = record.get_time()
                        latest_data['device_status'] = record.values.get('device_status', "unknown")
                        latest_data['tilt_tamper'] = record.values.get('tilt_tamper', "unknown")
                        latest_data['node_type'] = record.values.get('node_type', "unknown")
                    latest_data[record.get_field()] = record.get_value()
                if device_id:
                    bulk_data[device_id] = latest_data
            return bulk_data
        except InfluxDBError as e:
            print(f"InfluxDB bulk query failed for drainage latest readings: {e}")
            return {}
        except Exception as e:
            print(f"InfluxDB bulk query failed for drainage latest readings (network/timeout): {e}")
            return {}

    @staticmethod
    async def get_water_level_history_bulk(device_ids: List[str], duration_hours: int) -> Dict[str, list]:
        if not device_ids: return {}
        flux_ids = '["' + '", "'.join(device_ids) + '"]'
        query = f'''
            from(bucket: "{settings.INFLUX_BUCKET}")
                |> range(start: -{duration_hours}h)
                |> filter(fn: (r) => r._measurement == "drainages" and contains(value: r.device_id, set: {flux_ids}) and r._field == "distance_cm")
                |> group(columns: ["device_id"])
                |> sort(columns: ["_time"])
        '''
        try:
            result = await influx_query(query)
            history_map = {dev_id: [] for dev_id in device_ids}
            if not result: return history_map
            for table in result:
                for record in table.records:
                    if dev_id := record.values.get("device_id"):
                        history_map[dev_id].append((record.get_time(), record.get_value()))
            return history_map
        except InfluxDBError as e:
            print(f"InfluxDB bulk query failed for drainage level history: {e}")
            return {dev_id: [] for dev_id in device_ids}
        except Exception as e:
            print(f"InfluxDB bulk query failed for drainage level history (network/timeout): {e}")
            return {dev_id: [] for dev_id in device_ids}

    @staticmethod
    async def get_battery_history_bulk(device_ids: List[str], duration_days: int) -> Dict[str, list]:
        """
        Retrieves the battery history for a list of drainage sensors in a single query.
        """
        if not device_ids:
            return {}
        flux_ids = '["' + '", "'.join(device_ids) + '"]'
        query = f'''
            from(bucket: "{settings.INFLUX_BUCKET}")
                |> range(start: -{duration_days}d)
                |> filter(fn: (r) => r._measurement == "drainages" and contains(value: r.device_id, set: {flux_ids}) and r._field == "battery_percent")
                |> group(columns: ["device_id"])
                |> sort(columns: ["_time"])
        '''
        try:
            result = await influx_query(query)
            history_map = {dev_id: [] for dev_id in device_ids}
            if not result:
                return history_map
            for table in result:
                for record in table.records:
                    if dev_id := record.values.get("device_id"):
                        history_map[dev_id].append((record.get_time(), record.get_value()))
            return history_map
        except InfluxDBError as e:
            print(f"InfluxDB bulk query failed for drainage battery history: {e}")
            return {dev_id: [] for dev_id in device_ids}
        except Exception as e:
            print(f"InfluxDB bulk query failed for drainage battery history (network/timeout): {e}")
            return {dev_id: [] for dev_id in device_ids}
