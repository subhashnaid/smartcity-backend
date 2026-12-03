# influx_repos/dustbins.py
# FIXED VERSION — 3 bugs corrected, see comments inline

from influxdb_client.client.exceptions import InfluxDBError
from typing import List, Dict

from db.session import influx_query
from core.config import settings

class DustbinInfluxRepo:

    @staticmethod
    async def get_latest_readings_bulk(device_ids: List[str]) -> Dict[str, dict]:
        if not device_ids:
            return {}
        flux_device_ids = '["' + '", "'.join(device_ids) + '"]'

        # ─────────────────────────────────────────────────────────────────────
        # BUG 1 FIX: Replace last() with sort(desc:true) + limit(n:1)
        #
        # The original used:
        #   |> map(fn: (r) => ({ r with _value: float(v: r._value) }))
        #   |> group(columns: ["device_id", "_field"])
        #   |> last()
        #
        # PROBLEM: last() on a mixed-type measurement (where some fields are
        # floats and some are strings like device_status="online") causes Flux
        # to throw a type error silently → entire query returns {} empty dict
        # → service falls back to same defaults every poll → hash never changes
        # → WS logs "No change detected" forever → frontend frozen.
        #
        # Water tank works because it uses sort(desc:true)+limit(n:1) which
        # does NOT trigger the same type-casting path.
        #
        # FIX: Mirror the exact query pattern from water_tanks.py.
        # ─────────────────────────────────────────────────────────────────────
        query = f'''
            from(bucket: "{settings.INFLUX_BUCKET}")
                |> range(start: -30d)
                |> filter(fn: (r) => r._measurement == "dustbins" and contains(value: r.device_id, set: {flux_device_ids}))
                |> map(fn: (r) => ({{ r with _value: float(v: r._value) }}))
                |> group(columns: ["device_id", "_field"])
                |> sort(columns: ["_time"], desc: true)
                |> limit(n: 1)
                |> group(columns: ["device_id"])
        '''

        try:
            result = await influx_query(query)
            bulk_data = {}
            if not result:
                return bulk_data

            for table in result:
                device_id, latest_data = None, {}
                for record in table.records:
                    if not device_id:
                        device_id = record.values.get("device_id")
                        latest_data['timestamp']      = record.get_time()
                        latest_data['device_status']  = record.values.get('device_status', "unknown")
                        latest_data['node_type']      = record.values.get('node_type', "dustbin")

                        # ─────────────────────────────────────────────────────
                        # BUG 2 FIX: tilt_tamper tag value mapping
                        #
                        # MQTT subscriber writes: tilt_tamper = "normal" or "tilt"
                        # Original code checked:  tilt_str == "true" → "tampered"
                        #                         else              → "normal"
                        # This ALWAYS produced "normal" because MQTT never sends
                        # "true"/"false" — it sends "normal"/"tilt".
                        #
                        # FIX: Read the raw tag value directly, exactly like
                        # water_tanks.py does with its tilt_tamper tag.
                        # The frontend isAbnormal() checks: tiltTamperStatus !== 'NORMAL'
                        # so we must preserve the original casing from MQTT.
                        # ─────────────────────────────────────────────────────
                        latest_data['tilt_tamper'] = record.values.get('tilt_tamper', 'normal')

                    latest_data[record.get_field()] = record.get_value()

                if device_id:
                    bulk_data[device_id] = latest_data

            return bulk_data

        except InfluxDBError as e:
            print(f"[DustbinInfluxRepo] ❌ InfluxDB bulk query failed: {e}")
            if hasattr(e, 'response') and hasattr(e.response, 'data'):
                print(f"   Body: {e.response.data}")
            return {}
        except Exception as e:
            # Network-level failures (e.g. urllib3 ReadTimeoutError from
            # InfluxDB Cloud) aren't InfluxDBError subclasses — without this,
            # a transient timeout here bubbles up as an unhandled 500 on the
            # whole overview/dashboard endpoint instead of degrading gracefully.
            print(f"[DustbinInfluxRepo] ❌ Bulk query failed (network/timeout): {e}")
            return {}

    @staticmethod
    async def get_fill_level_history_bulk(device_ids: List[str], duration_days: int) -> Dict[str, list]:
        if not device_ids:
            return {}
        flux_ids = '["' + '", "'.join(device_ids) + '"]'
        query = f'''
            from(bucket: "{settings.INFLUX_BUCKET}")
                |> range(start: -{duration_days}d)
                |> filter(fn: (r) => r._measurement == "dustbins" and contains(value: r.device_id, set: {flux_ids}) and r._field == "distance_cm")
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
            print(f"[DustbinInfluxRepo] ❌ Fill history query failed: {e}")
            return {dev_id: [] for dev_id in device_ids}
        except Exception as e:
            print(f"[DustbinInfluxRepo] ❌ Fill history query failed (network/timeout): {e}")
            return {dev_id: [] for dev_id in device_ids}

    @staticmethod
    async def get_battery_history_bulk(device_ids: List[str], duration_days: int) -> Dict[str, list]:
        if not device_ids:
            return {}
        flux_ids = '["' + '", "'.join(device_ids) + '"]'
        query = f'''
            from(bucket: "{settings.INFLUX_BUCKET}")
                |> range(start: -{duration_days}d)
                |> filter(fn: (r) => r._measurement == "dustbins" and contains(value: r.device_id, set: {flux_ids}) and r._field == "battery_percent")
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
            print(f"[DustbinInfluxRepo] ❌ Battery history query failed: {e}")
            return {dev_id: [] for dev_id in device_ids}
        except Exception as e:
            print(f"[DustbinInfluxRepo] ❌ Battery history query failed (network/timeout): {e}")
            return {dev_id: [] for dev_id in device_ids}