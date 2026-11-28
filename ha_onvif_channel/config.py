"""YAML + environment variable configuration loader for ha-onvif-channel."""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import yaml

ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def load_dotenv(path: str = ".env") -> None:
    if not path or not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = val


def expand_env_vars(value: Any) -> Any:
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default_val = match.group(2) if match.group(2) is not None else ""
            env_val = os.environ.get(var_name)
            return env_val if env_val not in (None, "") else default_val

        return ENV_PATTERN.sub(_repl, value)
    if isinstance(value, list):
        return [expand_env_vars(item) for item in value]
    if isinstance(value, dict):
        return {k: expand_env_vars(v) for k, v in value.items()}
    return value


@dataclass
class EntityRowConfig:
    label: str
    entity_id: str
    attribute: str = ""
    unit: str = ""


@dataclass
class BaseModeConfig:
    type: str = "idle_slate"  # weather_radar | ha_telemetry | base_camera | idle_slate
    refresh_sec: float = 60.0
    title: str = ""
    # weather_radar options
    location_label: str = "HOME RADAR"
    station_id: str = "NEXRAD"
    latitude: float = 35.3331
    longitude: float = -97.2778
    radar_zoom: int = 9
    weather_entity: str = "weather.forecast_home"
    # ha_telemetry options
    left_panel_title: str = "ENVIRONMENT & DOORS"
    left_entities: List[EntityRowConfig] = field(default_factory=list)
    right_panel_title: str = "SYSTEMS & POWER"
    right_entities: List[EntityRowConfig] = field(default_factory=list)
    # base_camera options
    camera_kind: str = "rtsp"  # rtsp | v4l2 | snapshot
    stream_url: str = ""
    device: str = "/dev/video0"
    video_filter: str = ""
    overlay_entity: str = ""
    overlay_prefix: str = ""


@dataclass
class BurstTriggerConfig:
    key: str
    label: str
    source_type: str = "webrtc"  # webrtc | rtsp | snapshot
    camera_entity: str = ""
    stream_url: str = ""
    snapshot_url: str = ""
    ding_entity: str = ""
    trigger_entities: List[str] = field(default_factory=list)
    duration_sec: float = 25.0
    cooldown_sec: float = 180.0
    ding_cooldown_sec: float = 30.0
    fps: float = 2.0


@dataclass
class ChannelConfig:
    channel_id: int
    name: str
    idle_label: str
    onvif_port: int
    rtsp_path: str
    mac_address: str
    serial_number: str
    device_uuid: str
    manufacturer: str = "HA-ONVIF-Channel"
    default_source: str = "live"
    audio_udp_port: int = 0
    base_mode: BaseModeConfig = field(default_factory=BaseModeConfig)
    bursts: List[BurstTriggerConfig] = field(default_factory=list)


@dataclass
class AppConfig:
    advertise_host: str = ""
    rtsp_host: str = "127.0.0.1"
    rtsp_port: int = 8554
    onvif_user: str = "admin"
    onvif_password: str = "admin"
    runtime_dir: str = "./runtime"
    width: int = 1280
    height: int = 720
    fps: int = 10
    vaapi_device: str = "/dev/dri/renderD128"
    ha_url: str = "http://homeassistant.local:8123"
    ha_token: str = ""
    channels: List[ChannelConfig] = field(default_factory=list)


def _parse_entity_rows(raw_list: Any) -> List[EntityRowConfig]:
    rows: List[EntityRowConfig] = []
    if not isinstance(raw_list, list):
        return rows
    for item in raw_list:
        if isinstance(item, dict) and item.get("entity_id"):
            rows.append(
                EntityRowConfig(
                    label=str(item.get("label") or item["entity_id"]),
                    entity_id=str(item["entity_id"]),
                    attribute=str(item.get("attribute") or ""),
                    unit=str(item.get("unit") or ""),
                )
            )
    return rows


def load_config(config_path: Optional[str] = None, dotenv_path: str = ".env") -> AppConfig:
    load_dotenv(dotenv_path)
    raw: Dict[str, Any] = {}
    if config_path and os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}
            if isinstance(loaded, dict):
                raw = expand_env_vars(loaded)

    srv = raw.get("server") or {}
    ha = raw.get("home_assistant") or {}

    app_cfg = AppConfig(
        advertise_host=str(srv.get("advertise_host") or os.environ.get("ADVERTISE_HOST", "")).strip(),
        rtsp_host=str(srv.get("rtsp_host") or os.environ.get("RTSP_HOST", "127.0.0.1")).strip(),
        rtsp_port=int(srv.get("rtsp_port") or os.environ.get("RTSP_PORT", "8554")),
        onvif_user=str(srv.get("onvif_user") or os.environ.get("ONVIF_USER", "admin")).strip(),
        onvif_password=str(srv.get("onvif_password") or os.environ.get("ONVIF_PASSWORD", "admin")).strip(),
        runtime_dir=str(srv.get("runtime_dir") or "./runtime").strip(),
        width=int(srv.get("width") or 1280),
        height=int(srv.get("height") or 720),
        fps=int(srv.get("fps") or 10),
        vaapi_device=str(srv.get("vaapi_device") or "/dev/dri/renderD128").strip(),
        ha_url=str(ha.get("url") or os.environ.get("HA_URL", "http://homeassistant.local:8123")).strip(),
        ha_token=str(
            ha.get("token")
            or os.environ.get("HA_TOKEN")
            or os.environ.get("HASS_TOKEN")
            or os.environ.get("HOMEASSISTANT_TOKEN")
            or ""
        ).strip(),
    )

    raw_channels = raw.get("channels") or []
    for idx, ch_raw in enumerate(raw_channels, start=1):
        if not isinstance(ch_raw, dict):
            continue
        cid = int(ch_raw.get("id") or idx)
        cname = str(ch_raw.get("name") or f"CH{cid} - Broadcast").strip()
        bm_raw = ch_raw.get("base_mode") or {}
        bm = BaseModeConfig(
            type=str(bm_raw.get("type") or "idle_slate").strip(),
            refresh_sec=float(bm_raw.get("refresh_sec") or 60.0),
            title=str(bm_raw.get("title") or cname).strip(),
            location_label=str(bm_raw.get("location_label") or "LOCAL RADAR").strip(),
            station_id=str(bm_raw.get("station_id") or "NEXRAD").strip(),
            latitude=float(bm_raw.get("latitude") if bm_raw.get("latitude") is not None else 35.3331),
            longitude=float(bm_raw.get("longitude") if bm_raw.get("longitude") is not None else -97.2778),
            radar_zoom=int(bm_raw.get("radar_zoom") or 9),
            weather_entity=str(bm_raw.get("weather_entity") or "weather.forecast_home").strip(),
            left_panel_title=str(bm_raw.get("left_panel_title") or "ENVIRONMENT & DOORS").strip(),
            left_entities=_parse_entity_rows(bm_raw.get("left_entities")),
            right_panel_title=str(bm_raw.get("right_panel_title") or "SYSTEMS & POWER").strip(),
            right_entities=_parse_entity_rows(bm_raw.get("right_entities")),
            camera_kind=str(bm_raw.get("camera_kind") or "rtsp").strip(),
            stream_url=str(bm_raw.get("stream_url") or "").strip(),
            device=str(bm_raw.get("device") or "/dev/video0").strip(),
            video_filter=str(bm_raw.get("video_filter") or "").strip(),
            overlay_entity=str(bm_raw.get("overlay_entity") or "").strip(),
            overlay_prefix=str(bm_raw.get("overlay_prefix") or "").strip(),
        )

        bursts: List[BurstTriggerConfig] = []
        for b_idx, b_raw in enumerate(ch_raw.get("bursts") or [], start=1):
            if not isinstance(b_raw, dict):
                continue
            b_key = str(b_raw.get("key") or f"ch{cid}_burst_{b_idx}").strip()
            bursts.append(
                BurstTriggerConfig(
                    key=b_key,
                    label=str(b_raw.get("label") or b_key.upper()).strip(),
                    source_type=str(b_raw.get("source_type") or "webrtc").strip().lower(),
                    camera_entity=str(b_raw.get("camera_entity") or "").strip(),
                    stream_url=str(b_raw.get("stream_url") or "").strip(),
                    snapshot_url=str(b_raw.get("snapshot_url") or "").strip(),
                    ding_entity=str(b_raw.get("ding_entity") or "").strip(),
                    trigger_entities=[str(e).strip() for e in (b_raw.get("trigger_entities") or []) if str(e).strip()],
                    duration_sec=float(b_raw.get("duration_sec") or 25.0),
                    cooldown_sec=float(b_raw.get("cooldown_sec") or 180.0),
                    ding_cooldown_sec=float(b_raw.get("ding_cooldown_sec") or 30.0),
                    fps=float(b_raw.get("fps") or 2.0),
                )
            )

        serial = str(ch_raw.get("serial_number") or f"HAONVIF-CH{cid:02d}").strip()
        det_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, f"ha-onvif-channel.{serial}.{cid}")
        app_cfg.channels.append(
            ChannelConfig(
                channel_id=cid,
                name=cname,
                idle_label=str(ch_raw.get("idle_label") or f"{cname} (Standby)").strip(),
                onvif_port=int(ch_raw.get("onvif_port") or (8084 + cid)),
                rtsp_path=str(ch_raw.get("rtsp_path") or f"ch{cid}").strip("/"),
                mac_address=str(ch_raw.get("mac_address") or f"02:42:ac:10:85:{cid:02x}").strip(),
                serial_number=serial,
                device_uuid=str(ch_raw.get("device_uuid") or f"urn:uuid:{det_uuid}").strip(),
                manufacturer=str(ch_raw.get("manufacturer") or "HA-ONVIF-Channel").strip(),
                default_source=str(ch_raw.get("default_source") or "live").strip(),
                audio_udp_port=int(ch_raw.get("audio_udp_port") or 0),
                base_mode=bm,
                bursts=bursts,
            )
        )

    if not app_cfg.channels:
        det_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, "ha-onvif-channel.default.1")
        app_cfg.channels.append(
            ChannelConfig(
                channel_id=1,
                name="CH1 - Home Broadcast",
                idle_label="CH1 - Home Broadcast (Standby)",
                onvif_port=8085,
                rtsp_path="ch1",
                mac_address="02:42:ac:10:85:01",
                serial_number="HAONVIF-CH01",
                device_uuid=f"urn:uuid:{det_uuid}",
                base_mode=BaseModeConfig(type="weather_radar"),
            )
        )

    return app_cfg
