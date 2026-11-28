"""Broadcast Standby HUD Renderers: NOAA Doppler Radar & Custom Home Assistant Telemetry."""

from __future__ import annotations

import datetime
import io
import json
import math
import os
import time
import urllib.request
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter

from .config import AppConfig, ChannelConfig, EntityRowConfig
from .multiplexer import load_font

RADAR_W = 748
RADAR_H = 392
_RADAR_CACHE: Dict[str, Tuple[float, Image.Image, str]] = {}
_FORECAST_CACHE: Dict[str, Tuple[float, List[Dict]]] = {}


def ha_get_json(ha_url: str, token: str, path: str, timeout: float = 3.5) -> Optional[Dict]:
    if not token or not ha_url:
        return None
    req = urllib.request.Request(
        ha_url.rstrip("/") + path,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _compass_dir(deg_val) -> str:
    try:
        deg = float(deg_val) % 360.0
        dirs = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
        return dirs[int((deg + 22.5) // 45.0) % 8]
    except Exception:
        return ""


def _fmt_ago(delta_s: float) -> str:
    mins = max(0, int(delta_s // 60))
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins}m ago"
    hrs, rem_m = divmod(mins, 60)
    if hrs < 24:
        return f"{hrs}h {rem_m}m ago"
    days, rem_h = divmod(hrs, 24)
    return f"{days}d {rem_h}h ago"


def _fetch_slippy_crop(url_tmpl: str, z: int, x0: int, y0: int, w: int, h: int, timeout: float = 4.0) -> Optional[Image.Image]:
    tx_min, tx_max = x0 // 256, (x0 + w - 1) // 256
    ty_min, ty_max = y0 // 256, (y0 + h - 1) // 256
    canvas = Image.new("RGBA", ((tx_max - tx_min + 1) * 256, (ty_max - ty_min + 1) * 256), (0, 0, 0, 0))
    ok_tiles = 0
    for tx in range(tx_min, tx_max + 1):
        for ty in range(ty_min, ty_max + 1):
            u = url_tmpl.format(z=z, x=tx, y=ty)
            req = urllib.request.Request(u, headers={"User-Agent": "ha-onvif-channel/0.1"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    tile = Image.open(io.BytesIO(resp.read())).convert("RGBA")
                canvas.paste(tile, ((tx - tx_min) * 256, (ty - ty_min) * 256))
                ok_tiles += 1
            except Exception:
                pass
    if ok_tiles == 0:
        return None
    ox, oy = x0 - tx_min * 256, y0 - ty_min * 256
    return canvas.crop((ox, oy, ox + w, oy + h))


def _get_doppler_radar_panel(
    lat: float,
    lon: float,
    zoom: int,
    station_id: str,
    location_label: str,
    runtime_dir: str,
    allow_network: bool = True,
) -> Tuple[Image.Image, str]:
    cache_key = f"{lat:.4f}:{lon:.4f}:{zoom}:{station_id}"
    now_m = time.monotonic()
    if cache_key in _RADAR_CACHE and (now_m - _RADAR_CACHE[cache_key][0]) < 300.0:
        return _RADAR_CACHE[cache_key][1], _RADAR_CACHE[cache_key][2]

    n = 2.0 ** zoom
    xf = (lon + 180.0) / 360.0 * n * 256.0
    lat_rad = math.radians(lat)
    yf = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n * 256.0
    x0 = int(round(xf - RADAR_W / 2.0))
    y0 = int(round(yf - RADAR_H / 2.0))

    os.makedirs(runtime_dir, exist_ok=True)
    slug = f"{lat:.3f}_{lon:.3f}_z{zoom}".replace("-", "m").replace(".", "_")
    base_cache = os.path.join(runtime_dir, f"radar_base_{slug}.png")
    lbl_cache = os.path.join(runtime_dir, f"radar_lbl_{slug}.png")

    base_img: Optional[Image.Image] = None
    if os.path.isfile(base_cache):
        try:
            base_img = Image.open(base_cache).convert("RGBA")
        except Exception:
            base_img = None
    if base_img is None and allow_network:
        raw_base = _fetch_slippy_crop(
            "https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}",
            zoom,
            x0,
            y0,
            RADAR_W,
            RADAR_H,
        )
        if raw_base is not None:
            r_ch, g_ch, b_ch, _ = raw_base.split()
            r_lut = [10 if i < 43 else max(0, min(255, int((i - 50) * 2.1))) for i in range(256)]
            g_lut = [18 if i < 43 else max(0, min(255, int((i - 50) * 2.2))) for i in range(256)]
            b_lut = [30 if i < 43 else max(0, min(255, int((i - 49) * 2.5))) for i in range(256)]
            base_img = Image.merge(
                "RGBA",
                (r_ch.point(r_lut), g_ch.point(g_lut), b_ch.point(b_lut), Image.new("L", (RADAR_W, RADAR_H), 255)),
            )
            try:
                base_img.save(base_cache, format="PNG")
            except Exception:
                pass
    if base_img is None:
        base_img = Image.new("RGBA", (RADAR_W, RADAR_H), (6, 10, 16, 255))

    lbl_img: Optional[Image.Image] = None
    if os.path.isfile(lbl_cache):
        try:
            lbl_img = Image.open(lbl_cache).convert("RGBA")
        except Exception:
            lbl_img = None
    if lbl_img is None and allow_network:
        lbl_img = _fetch_slippy_crop(
            "https://services.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}",
            zoom,
            x0,
            y0,
            RADAR_W,
            RADAR_H,
        )
        if lbl_img is not None:
            try:
                lbl_img.save(lbl_cache, format="PNG")
            except Exception:
                pass

    scan_dt = datetime.datetime.now()
    radar_img: Optional[Image.Image] = None
    source_tag = f"{station_id} NEXRAD".strip()
    if allow_network:
        radar_img = _fetch_slippy_crop(
            "https://mesonet.agron.iastate.edu/cache/tile.py/1.0.0/nexrad-n0q-900913/{z}/{x}/{y}.png",
            zoom,
            x0,
            y0,
            RADAR_W,
            RADAR_H,
        )
        if radar_img is None:
            try:
                with urllib.request.urlopen("https://api.rainviewer.com/public/weather-maps.json", timeout=3.0) as rvr:
                    rv = json.loads(rvr.read().decode("utf-8", errors="ignore"))
                    past = (rv.get("radar") or {}).get("past") or []
                    if past:
                        latest = past[-1]
                        if latest.get("time"):
                            scan_dt = datetime.datetime.fromtimestamp(int(latest["time"]))
                        if latest.get("path"):
                            host = rv.get("host", "https://tilecache.rainviewer.com")
                            radar_img = _fetch_slippy_crop(
                                f"{host}{latest['path']}/256/{{z}}/{{x}}/{{y}}/2/1_1.png",
                                zoom,
                                x0,
                                y0,
                                RADAR_W,
                                RADAR_H,
                            )
                            source_tag = "DOPPLER"
            except Exception:
                pass

    comp = base_img.copy()
    if radar_img is not None:
        rr, rg, rb, ra = radar_img.split()
        ra_scaled = ra.point([int(i * 0.62) for i in range(256)])
        comp = Image.alpha_composite(comp, Image.merge("RGBA", (rr, rg, rb, ra_scaled)))

    if lbl_img is not None:
        _, _, _, la_ch = lbl_img.split()
        halo_a = la_ch.filter(ImageFilter.MaxFilter(3)).point([min(220, int(i * 0.85)) for i in range(256)])
        comp = Image.alpha_composite(
            comp,
            Image.merge(
                "RGBA",
                (Image.new("L", (RADAR_W, RADAR_H), 4), Image.new("L", (RADAR_W, RADAR_H), 8), Image.new("L", (RADAR_W, RADAR_H), 14), halo_a),
            ),
        )
        fg_a = la_ch.point([min(255, int(i * 1.35)) for i in range(256)])
        comp = Image.alpha_composite(
            comp,
            Image.merge(
                "RGBA",
                (Image.new("L", (RADAR_W, RADAR_H), 232), Image.new("L", (RADAR_W, RADAR_H), 240), Image.new("L", (RADAR_W, RADAR_H), 250), fg_a),
            ),
        )

    ov = Image.new("RGBA", (RADAR_W, RADAR_H), (0, 0, 0, 0))
    od = ImageDraw.Draw(ov)
    cx, cy = RADAR_W // 2, RADAR_H // 2
    meters_per_px = max(1.0, 156543.03392 * math.cos(math.radians(lat)) / (2.0 ** zoom))
    for miles in (15, 30):
        rad_px = int(round((miles * 1609.344) / meters_per_px))
        od.ellipse((cx - rad_px, cy - rad_px, cx + rad_px, cy + rad_px), outline=(148, 163, 184, 88), width=1)
        lbl_y = cy - rad_px + 4
        if 6 <= lbl_y <= RADAR_H - 22:
            od.text((cx + 6, lbl_y), f"{miles} mi", fill=(148, 163, 184, 165), font=load_font(12, True))

    od.ellipse((cx - 9, cy - 9, cx + 9, cy + 9), fill=(8, 15, 26, 180), outline=(56, 189, 248, 245), width=2)
    od.line((cx - 15, cy, cx - 5, cy), fill=(56, 189, 248, 245), width=2)
    od.line((cx + 5, cy, cx + 15, cy), fill=(56, 189, 248, 245), width=2)
    od.line((cx, cy - 15, cx, cy - 5), fill=(56, 189, 248, 245), width=2)
    od.line((cx, cy + 5, cx, cy + 15), fill=(56, 189, 248, 245), width=2)
    od.ellipse((cx - 2, cy - 2, cx + 2, cy + 2), fill=(255, 255, 255, 255))
    reticle_txt = (location_label or "HOME").upper()[:14]
    box_w = max(68, len(reticle_txt) * 8 + 18)
    od.rounded_rectangle((cx + 13, cy - 11, cx + 13 + box_w, cy + 11), radius=4, fill=(6, 10, 16, 215), outline=(56, 189, 248, 180), width=1)
    od.text((cx + 19, cy - 8), reticle_txt, fill=(224, 242, 254, 255), font=load_font(12, True))

    final_rgb = Image.alpha_composite(comp, ov).convert("RGB")
    scan_label = f"{source_tag}  •  Scan {scan_dt.strftime('%I:%M %p').lstrip('0')}"
    if radar_img is not None:
        _RADAR_CACHE[cache_key] = (now_m, final_rgb, scan_label)
    return final_rgb, scan_label


def _get_hourly_forecast(ha_url: str, ha_tok: str, weather_entity: str) -> List[Dict]:
    if not ha_tok or not weather_entity:
        return []
    now_m = time.monotonic()
    if weather_entity in _FORECAST_CACHE and (now_m - _FORECAST_CACHE[weather_entity][0]) < 900.0:
        return _FORECAST_CACHE[weather_entity][1]
    req = urllib.request.Request(
        ha_url.rstrip("/") + "/api/services/weather/get_forecasts?return_response",
        data=json.dumps({"entity_id": weather_entity, "type": "hourly"}).encode("utf-8"),
        headers={"Authorization": f"Bearer {ha_tok}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="ignore"))
        fc = ((res.get("service_response") or {}).get(weather_entity) or {}).get("forecast") or []
        picked = [fc[idx] for idx in (1, 4, 7, 10, 13, 16) if idx < len(fc)]
        if picked:
            _FORECAST_CACHE[weather_entity] = (now_m, picked)
            return picked
    except Exception:
        pass
    return _FORECAST_CACHE.get(weather_entity, (0.0, []))[1]


def render_weather_radar_hud(
    app_cfg: AppConfig,
    channel: ChannelConfig,
    last_motion_ts: Optional[float] = None,
    last_motion_source: str = "",
    allow_network: bool = True,
) -> bytes:
    """Renders a 1280x720 pure-black NOAA Doppler Weather Radar + Home Assistant Forecast HUD."""
    bm = channel.base_mode
    now_epoch = time.time()
    now_dt = datetime.datetime.now()

    if last_motion_ts and last_motion_ts > 0:
        lt_dt = datetime.datetime.fromtimestamp(last_motion_ts)
        day_p = "" if lt_dt.date() == now_dt.date() else f"{lt_dt.strftime('%b %d')} "
        src_p = f" ({last_motion_source})" if last_motion_source else ""
        last_str = f"{day_p}{lt_dt.strftime('%I:%M %p').lstrip('0')}  ({_fmt_ago(now_epoch - last_motion_ts)}){src_p}"
    else:
        last_str = "Awaiting next motion trigger"

    wx_headline = "--°F"
    wx_subline = bm.location_label
    wx = ha_get_json(app_cfg.ha_url, app_cfg.ha_token, f"/api/states/{bm.weather_entity}") if allow_network else None
    if wx:
        cond = str(wx.get("state") or "--").replace("_", " ").upper()
        if cond == "PARTLYCLOUDY":
            cond = "PARTLY CLOUDY"
        attrs = wx.get("attributes") or {}
        temp = attrs.get("temperature", "--")
        t_unit = attrs.get("temperature_unit", "°F")
        hum = attrs.get("humidity", "--")
        wind_raw = attrs.get("wind_speed", "--")
        w_dir = _compass_dir(attrs.get("wind_bearing"))
        pres = attrs.get("pressure", "--")
        p_unit = attrs.get("pressure_unit", "inHg")
        w_unit = attrs.get("wind_speed_unit", "mph")
        wx_headline = f"{temp}{t_unit}  •  {cond}"
        dir_prefix = f"{w_dir} " if w_dir else ""
        wx_subline = f"Wind {dir_prefix}{wind_raw} {w_unit}  •  RH {hum}%  •  {pres} {p_unit}"

    img = Image.new("RGB", (1280, 720), (0, 0, 0))
    d = ImageDraw.Draw(img)

    d.rounded_rectangle((36, 22, 1244, 198), radius=10, fill=(6, 9, 14), outline=(32, 45, 64), width=1)
    d.line((792, 40, 792, 180), fill=(26, 37, 54), width=1)
    d.text((62, 42), (bm.title or channel.name)[:52], fill=(96, 165, 250), font=load_font(19, True))
    d.text((62, 84), "NO ACTIVE MOTION", fill=(236, 242, 249), font=load_font(34, True))
    d.text((62, 144), f"Last Motion Burst:   {last_str}"[:68], fill=(148, 163, 184), font=load_font(20, False))

    d.text(
        (818, 42),
        f"{bm.location_label.upper()[:18]}  •  {now_dt.strftime('%b %d, %I:%M %p').replace(' 0', ' ')}",
        fill=(120, 136, 158),
        font=load_font(17, True),
    )
    d.text((818, 82), wx_headline[:26], fill=(56, 189, 248), font=load_font(30, True))
    d.text((818, 145), wx_subline[:44], fill=(203, 213, 225), font=load_font(17, False))

    d.rounded_rectangle((36, 214, 804, 696), radius=10, fill=(5, 8, 12), outline=(28, 39, 54), width=1)
    d.text((54, 228), "LIVE DOPPLER RADAR", fill=(56, 189, 248), font=load_font(18, True))
    radar_rgb, scan_lbl = _get_doppler_radar_panel(
        bm.latitude,
        bm.longitude,
        bm.radar_zoom,
        bm.station_id,
        bm.location_label,
        app_cfg.runtime_dir,
        allow_network=allow_network,
    )
    d.text((464, 230), scan_lbl[:42], fill=(148, 163, 184), font=load_font(15, False))
    img.paste(radar_rgb, (46, 260))
    d.rectangle((46, 260, 46 + RADAR_W, 260 + RADAR_H), outline=(36, 50, 70), width=1)

    lx = 54
    d.text((lx, 664), "dBZ:", fill=(100, 116, 139), font=load_font(14, True))
    lx += 46
    for col, name in (
        ((34, 197, 94), "Light"),
        ((234, 179, 8), "Mod"),
        ((249, 115, 22), "Heavy"),
        ((239, 68, 68), "Storm"),
        ((217, 70, 239), "Severe"),
    ):
        d.rounded_rectangle((lx, 666, lx + 14, 680), radius=3, fill=col)
        d.text((lx + 20, 664), name, fill=(180, 194, 212), font=load_font(14, False))
        lx += 78

    d.rounded_rectangle((820, 214, 1244, 696), radius=10, fill=(5, 8, 12), outline=(28, 39, 54), width=1)
    d.text((842, 228), "18-HOUR WEATHER OUTLOOK", fill=(56, 189, 248), font=load_font(18, True))
    d.text((842, 254), "Time       Sky             Temp     Precip / Wind", fill=(100, 116, 139), font=load_font(14, True))
    d.line((842, 278, 1222, 278), fill=(24, 34, 48), width=1)

    fc_rows = _get_hourly_forecast(app_cfg.ha_url, app_cfg.ha_token, bm.weather_entity) if allow_network else []
    fy = 294
    if fc_rows:
        for slot in fc_rows[:6]:
            try:
                fdt = datetime.datetime.fromisoformat(str(slot.get("datetime"))).astimezone()
                t_lbl = fdt.strftime("%I %p").lstrip("0")
            except Exception:
                t_lbl = "--"
            f_cond = str(slot.get("condition") or "--").replace("partlycloudy", "PtCloudy").replace("_", " ").title()
            f_temp = f"{slot.get('temperature', '--')}°"
            p_in = float(slot.get("precipitation") or 0.0)
            w_sp = slot.get("wind_speed")
            w_d = _compass_dir(slot.get("wind_bearing"))
            if p_in > 0.0:
                tail_str, tail_col = f"{p_in:.2f}\"", (96, 165, 250)
            elif w_sp is not None:
                tail_str, tail_col = f"{w_d + ' ' if w_d else ''}{float(w_sp):.0f} mph", (148, 163, 184)
            else:
                tail_str, tail_col = "", (148, 163, 184)
            d.text((842, fy), t_lbl, fill=(148, 163, 184), font=load_font(18, True))
            d.text((930, fy), f_cond[:11], fill=(203, 213, 225), font=load_font(18, False))
            d.text((1060, fy), f_temp, fill=(241, 245, 249), font=load_font(18, True))
            d.text((1130, fy), tail_str, fill=tail_col, font=load_font(16, True))
            fy += 65
    else:
        d.text((842, 340), "Connect Home Assistant weather entity", fill=(100, 116, 139), font=load_font(16, False))

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=88)
    if app_cfg.width != 1280 or app_cfg.height != 720:
        resized = Image.open(io.BytesIO(out.getvalue())).resize((app_cfg.width, app_cfg.height), Image.Resampling.BILINEAR)
        out2 = io.BytesIO()
        resized.save(out2, format="JPEG", quality=88)
        return out2.getvalue()
    return out.getvalue()


def _resolve_entity_display(ha_url: str, ha_tok: str, row: EntityRowConfig, allow_network: bool = True) -> str:
    if not allow_network or not ha_tok:
        return "--"
    st = ha_get_json(ha_url, ha_tok, f"/api/states/{row.entity_id}")
    if not st:
        return "Unavailable"
    attrs = st.get("attributes") or {}
    if row.attribute:
        val = attrs.get(row.attribute, "--")
    else:
        val = st.get("state", "--")
    unit = row.unit or str(attrs.get("unit_of_measurement") or "")
    if val in ("unknown", "unavailable", None):
        return str(val).title()
    return f"{val}{unit}".strip()


def render_ha_telemetry_hud(
    app_cfg: AppConfig,
    channel: ChannelConfig,
    last_motion_ts: Optional[float] = None,
    last_motion_source: str = "",
    allow_network: bool = True,
) -> bytes:
    """Renders a 1280x720 pure-black Home Assistant Sensor/Info Flight-Recorder HUD."""
    bm = channel.base_mode
    now_epoch = time.time()
    now_dt = datetime.datetime.now()

    if last_motion_ts and last_motion_ts > 0:
        lt_dt = datetime.datetime.fromtimestamp(last_motion_ts)
        day_p = "" if lt_dt.date() == now_dt.date() else f"{lt_dt.strftime('%b %d')} "
        src_p = f" ({last_motion_source})" if last_motion_source else ""
        last_str = f"{day_p}{lt_dt.strftime('%I:%M %p').lstrip('0')}  ({_fmt_ago(now_epoch - last_motion_ts)}){src_p}"
    else:
        last_str = "No recent motion burst"

    img = Image.new("RGB", (1280, 720), (0, 0, 0))
    d = ImageDraw.Draw(img)

    d.rounded_rectangle((44, 34, 1236, 224), radius=10, fill=(6, 9, 14), outline=(32, 45, 64), width=1)
    d.text((74, 56), (bm.title or channel.name)[:58], fill=(52, 211, 153), font=load_font(21, True))
    d.text((955, 58), now_dt.strftime("%b %d  •  %I:%M %p").replace(" 0", " "), fill=(120, 136, 158), font=load_font(20, False))
    d.text((74, 104), "STANDBY  •  FLIGHT RECORDER ACTIVE", fill=(226, 232, 240), font=load_font(32, True))
    d.text((74, 164), f"Last Motion Takeover:   {last_str}"[:68], fill=(148, 163, 184), font=load_font(22, False))

    # Left Entity Panel
    d.rounded_rectangle((44, 254, 624, 676), radius=10, fill=(5, 8, 12), outline=(28, 39, 54), width=1)
    d.text((74, 280), bm.left_panel_title[:36], fill=(56, 189, 248), font=load_font(20, True))
    y = 338
    for row in bm.left_entities[:5]:
        val_s = _resolve_entity_display(app_cfg.ha_url, app_cfg.ha_token, row, allow_network=allow_network)
        d.text((74, y), row.label[:18], fill=(100, 116, 139), font=load_font(18, False))
        d.text((250, y), val_s[:30], fill=(203, 213, 225), font=load_font(18, True))
        y += 64

    # Right Entity Panel
    d.rounded_rectangle((656, 254, 1236, 676), radius=10, fill=(5, 8, 12), outline=(28, 39, 54), width=1)
    d.text((686, 280), bm.right_panel_title[:36], fill=(52, 211, 153), font=load_font(20, True))
    y = 338
    for row in bm.right_entities[:5]:
        val_s = _resolve_entity_display(app_cfg.ha_url, app_cfg.ha_token, row, allow_network=allow_network)
        d.text((686, y), row.label[:18], fill=(100, 116, 139), font=load_font(18, False))
        d.text((862, y), val_s[:30], fill=(203, 213, 225), font=load_font(18, True))
        y += 64

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=88)
    if app_cfg.width != 1280 or app_cfg.height != 720:
        resized = Image.open(io.BytesIO(out.getvalue())).resize((app_cfg.width, app_cfg.height), Image.Resampling.BILINEAR)
        out2 = io.BytesIO()
        resized.save(out2, format="JPEG", quality=88)
        return out2.getvalue()
    return out.getvalue()
