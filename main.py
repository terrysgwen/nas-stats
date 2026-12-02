"""FastAPI backend application for NAS Stats 2.4.

All configuration and services are persisted in SQLite (database.py).
Monitors are dynamically discovered and instantiated from monitors package.
"""

__version__ = "2.7.2"

import asyncio
import base64
from collections import OrderedDict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import glob
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urljoin, urlparse
import xml.etree.ElementTree as ET
import html as html_lib
import ipaddress
import logging
import uuid
from fastapi import Depends, FastAPI, HTTPException, Header, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.middleware.gzip import GZipMiddleware
import httpx
from lucky import LuckyClient, match_services_with_lucky, parse_target_host_port
import sys_logger

# 初始化系统全量日志监听器，捕获整个程序的运行日志
sys_logger.setup_system_logging()

logger = logging.getLogger("main")


def validate_proxy_url(url: str, allow_private: bool = True) -> str:
    """Validate proxy destination URL against SSRF and illegal schemes."""
    if not url or not isinstance(url, str):
        raise HTTPException(status_code=400, detail="缺少有效的 URL")
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="只允许 HTTP 或 HTTPS 协议链接")

    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        raise HTTPException(status_code=400, detail="无法解析的目标主机")

    # Always block cloud metadata services
    if hostname in ("169.254.169.254", "metadata.google.internal"):
        raise HTTPException(status_code=403, detail="禁止请求云服务元数据端点")

    # Check IP restrictions if hostname is an IP
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_multicast or ip.is_reserved:
            raise HTTPException(status_code=403, detail="非法的目标 IP 地址")
        if not allow_private and (ip.is_private or ip.is_loopback or ip.is_link_local):
            raise HTTPException(status_code=403, detail="禁止向私有/回环网络发起外链代理请求")
    except ValueError:
        # Not a raw IP literal (e.g. domain name)
        pass

    return url

from auth_manager import auth_mgr


async def require_auth(request: Request):
    """Dependency that requires valid authentication."""
    if not auth_mgr.is_enabled():
        return {"username": "admin", "auth_disabled": True}

    auth_header = request.headers.get("authorization", "")
    token = ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif "x-auth-token" in request.headers:
        token = request.headers["x-auth-token"].strip()

    if not token:
        raise HTTPException(status_code=401, detail="未授权，请先登录管理面板")

    data = auth_mgr.validate_token(token)
    if not data:
        raise HTTPException(status_code=401, detail="登录凭证已失效或过期，请重新登录")

    return data


def _get_client_ip(request: Request) -> str:
    """Extract client IP from request, taking proxy headers into account."""
    x_forwarded_for = request.headers.get("x-forwarded-for")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


import database as db
from monitors import MONITOR_REGISTRY, BaseMonitor

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
CUSTOM_BG_PATH = DATA_DIR / "custom_bg.jpg"
CONFIG_LEGACY_PATH = DATA_DIR / "config.legacy.json"
SERVICES_LEGACY_PATH = DATA_DIR / "services.legacy.json"

# Initialize DB and run migration if needed
db.init_db()
db.migrate_from_legacy(CONFIG_LEGACY_PATH, SERVICES_LEGACY_PATH)
db.seed_default_monitors()

# Auto-seed default service cards if services table is empty (fresh deploy)
if db.count_services() == 0:
    try:
        from main_defaults import DEFAULT_SERVICES
        for s in DEFAULT_SERVICES:
            db.add_service({
                "id": f"svc_{s['port']}",
                "port": s["port"],
                "name": s["name"],
                "category": s.get("category", "自定义"),
                "protocol": s.get("protocol", "http"),
                "icon": s.get("icon", "🔧"),
                "description": s.get("description", ""),
                "url": s.get("url", ""),
                "visible": 1,
                "sort_order": s.get("sort_order", 0),
            })
    except Exception as e:
        logger.warning(f"Auto-seed default services failed: {e}")

client: httpx.AsyncClient | None = None
active_monitors: dict[str, BaseMonitor] = {}
stats_cache = {"data": None, "ts": 0}
CACHE_TTL = 3


def reload_monitors():
    """Instantiate or refresh monitors according to database state."""
    global active_monitors, client
    db_monitors = db.get_all_monitors()
    current_instances = {}

    for m_data in db_monitors:
        mid = m_data["id"]
        if mid not in MONITOR_REGISTRY:
            continue

        cls = MONITOR_REGISTRY[mid]
        # Preserve instance if already exists to keep connection/cookies
        if mid in active_monitors:
            inst = active_monitors[mid]
            inst.update_config(m_data["config"])
        else:
            inst = cls(mid, m_data["config"])
            if client:
                inst.set_client(client)
        current_instances[mid] = inst

    active_monitors = current_instances


from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app: FastAPI):
    global client
    client = httpx.AsyncClient(timeout=10, follow_redirects=True, verify=False)
    for m in active_monitors.values():
        m.set_client(client)
    reload_monitors()
    yield
    if client and not client.is_closed:
        await client.aclose()


def get_http_client(timeout: float = 10.0) -> httpx.AsyncClient:
    global client
    if client and not client.is_closed:
        return client
    return httpx.AsyncClient(timeout=timeout, verify=False, follow_redirects=True)


class SafeGZipMiddleware(GZipMiddleware):
    """Safely apply GZip compression without crashing on aborted streams."""
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            await super().__call__(scope, receive, send)
        except Exception as e:
            logger.warning(f"SafeGZipMiddleware error: {e}")
            await self.app(scope, receive, send)


app = FastAPI(title="NAS Stats 2.4.14 API", lifespan=lifespan)

# O1: 最外层中间件注册 SafeGZipMiddleware (对大于 1024 字节响应开启 gzip 压缩)
app.add_middleware(SafeGZipMiddleware, minimum_size=1024)

# Setup CORS from DB config (default to empty list to block unauthorized cross-origin requests)
cors_origins = db.get_config("cors_origins", [])
if cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )


# ── Pages (O5: 304 ETag 支持) ────────────────────────────────────────

def _html_response(request: Request, filename: str) -> Response:
    file_path = STATIC_DIR / filename
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    
    stat = file_path.stat()
    etag = f'"{hex(int(stat.st_mtime))[2:]}-{hex(stat.st_size)[2:]}"'
    
    inm = request.headers.get("if-none-match")
    if inm and inm.strip() == etag:
        return Response(
            status_code=304,
            headers={
                "ETag": etag,
                "Cache-Control": "no-cache",
            }
        )
    
    resp = FileResponse(file_path, media_type="text/html")
    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/index.html", methods=["GET", "HEAD"])
async def index(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200, headers={"Content-Type": "text/html; charset=utf-8"})
    return _html_response(request, "index.html")


@app.get("/nvr")
async def nvr_page(request: Request):
    return _html_response(request, "nvr.html")


# ── PWA 静态路由 ────────────────────────────────────────────────────

@app.get("/manifest.json")
async def manifest():
    f = STATIC_DIR / "manifest.json"
    if not f.is_file():
        raise HTTPException(status_code=404, detail="manifest not found")
    return FileResponse(f, media_type="application/manifest+json",
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/sw.js")
async def service_worker():
    f = STATIC_DIR / "sw.js"
    if not f.is_file():
        raise HTTPException(status_code=404, detail="sw not found")
    return FileResponse(f, media_type="application/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/icon-192.png")
async def icon192():
    f = STATIC_DIR / "icon-192.png"
    if not f.is_file():
        raise HTTPException(status_code=404, detail="icon not found")
    return FileResponse(f, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/icon-512.png")
async def icon512():
    f = STATIC_DIR / "icon-512.png"
    if not f.is_file():
        raise HTTPException(status_code=404, detail="icon not found")
    return FileResponse(f, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=604800"})


# ── Health & Stats ──────────────────────────────────────────────────

@app.get("/api/health")
async def health():
    return {"status": "ok", "version": __version__}


def _is_private_or_lan_ip(ip_str: str) -> bool:
    if not ip_str:
        return False
    clean = ip_str.split("%", 1)[0].strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    try:
        addr = ipaddress.ip_address(clean)
        if addr.is_private or addr.is_loopback or addr.is_link_local:
            return True
        if isinstance(addr, ipaddress.IPv4Address) and addr in ipaddress.ip_network("100.64.0.0/10"):
            return True
        return False
    except ValueError:
        return False


def _is_private_host(host_str: str) -> bool:
    if not host_str:
        return False
    h = host_str.split(":", 1)[0].lower().strip()
    if h in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return True
    if h.endswith((".local", ".lan", ".internal")):
        return True
    return _is_private_or_lan_ip(h)


@app.get("/api/ping")
async def network_ping(request: Request):
    """轻量网络环境感知与往返延迟测速探针。"""
    xff = request.headers.get("x-forwarded-for", "")
    x_real = request.headers.get("x-real-ip", "")
    client_ip = (
        xff.split(",")[0].strip()
        if xff
        else (x_real.strip() or (request.client.host if request.client else ""))
    )
    host_hdr = request.headers.get("host", "")

    host_is_lan = _is_private_host(host_hdr)
    ip_is_lan = _is_private_or_lan_ip(client_ip)
    # 存在外网反代头且访问域名为公网域名时判定为外网
    if host_hdr and not host_is_lan:
        is_lan = False
        reason = "访问域名"
    elif xff and not ip_is_lan:
        is_lan = False
        reason = "来访 IP"
    else:
        is_lan = ip_is_lan or host_is_lan
        reason = "来访 IP" if ip_is_lan else "本地访问"

    return {
        "ok": True,
        "client_ip": client_ip,
        "host": host_hdr.split(":", 1)[0],
        "is_lan": is_lan,
        "detected_mode": "lan" if is_lan else "wan",
        "reason": reason,
        "server_ts": int(time.time() * 1000),
    }


# ── Weather API (功能 4: 10 分钟缓存与独立请求 Client) ─────────────────

_weather_cache = {"ts": 0, "data": None}
WEATHER_TTL = 600

_WMO = {
    0: ("☀️", "晴"),          1: ("🌤️", "少云"),        2: ("⛅", "多云"),
    3: ("☁️", "阴"),          45: ("🌫️", "雾"),         48: ("🌫️", "雾凇"),
    51: ("🌦️", "小毛毛雨"),   53: ("🌦️", "毛毛雨"),     55: ("🌦️", "密毛毛雨"),
    56: ("🌧️", "冻毛毛雨"),   57: ("🌧️", "冻毛毛雨"),
    61: ("🌧️", "小雨"),       63: ("🌧️", "中雨"),       65: ("🌧️", "大雨"),
    66: ("🌧️", "冻雨"),       67: ("🌧️", "冻雨"),
    71: ("🌨️", "小雪"),       73: ("🌨️", "中雪"),       75: ("🌨️", "大雪"),
    77: ("🌨️", "雪粒"),
    80: ("🌦️", "阵雨"),       81: ("🌦️", "强阵雨"),     82: ("⛈️", "暴阵雨"),
    85: ("🌨️", "阵雪"),       86: ("🌨️", "强阵雪"),
    95: ("⛈️", "雷阵雨"),     96: ("⛈️", "雷阵雨伴冰雹"), 99: ("⛈️", "强雷阵雨伴冰雹"),
}

def _wmo(code):
    try:
        return _WMO.get(int(code), ("🌤️", "未知"))
    except Exception:
        return ("🌤️", "未知")

def _get_weather_cfg() -> dict:
    w_cfg = db.get_config("ui.weather", {}) or {}
    if not w_cfg:
        ui_cfg = db.get_config("ui", {}) or {}
        if isinstance(ui_cfg.get("weather"), dict):
            w_cfg = ui_cfg["weather"]
    try:
        lat = float(w_cfg.get("lat", 31.23))
    except (TypeError, ValueError):
        lat = 31.23
    try:
        lon = float(w_cfg.get("lon", 121.47))
    except (TypeError, ValueError):
        lon = 121.47
    city = (w_cfg.get("city") or "").strip() or ("上海" if abs(lat - 31.23) < 0.05 and abs(lon - 121.47) < 0.05 else "自定义定位")
    tz = (w_cfg.get("timezone") or "Asia/Shanghai").strip()
    return {"city": city, "lat": lat, "lon": lon, "timezone": tz}


_BUILTIN_CN_CITIES = [
    {"name": "北京", "admin1": "北京市", "country": "中国", "lat": 39.9042, "lon": 116.4074, "timezone": "Asia/Shanghai"},
    {"name": "上海", "admin1": "上海市", "country": "中国", "lat": 31.2304, "lon": 121.4737, "timezone": "Asia/Shanghai"},
    {"name": "杭州", "admin1": "浙江省", "country": "中国", "lat": 30.2741, "lon": 120.1551, "timezone": "Asia/Shanghai"},
    {"name": "广州", "admin1": "广东省", "country": "中国", "lat": 23.1291, "lon": 113.2644, "timezone": "Asia/Shanghai"},
    {"name": "深圳", "admin1": "广东省", "country": "中国", "lat": 22.5431, "lon": 114.0579, "timezone": "Asia/Shanghai"},
    {"name": "成都", "admin1": "四川省", "country": "中国", "lat": 30.5728, "lon": 104.0668, "timezone": "Asia/Shanghai"},
    {"name": "重庆", "admin1": "重庆市", "country": "中国", "lat": 29.5630, "lon": 106.5516, "timezone": "Asia/Shanghai"},
    {"name": "南京", "admin1": "江苏省", "country": "中国", "lat": 32.0603, "lon": 118.7969, "timezone": "Asia/Shanghai"},
    {"name": "苏州", "admin1": "江苏省", "country": "中国", "lat": 31.2989, "lon": 120.5853, "timezone": "Asia/Shanghai"},
    {"name": "武汉", "admin1": "湖北省", "country": "中国", "lat": 30.5928, "lon": 114.3055, "timezone": "Asia/Shanghai"},
    {"name": "西安", "admin1": "陕西省", "country": "中国", "lat": 34.3416, "lon": 108.9398, "timezone": "Asia/Shanghai"},
    {"name": "天津", "admin1": "天津市", "country": "中国", "lat": 39.0842, "lon": 117.2010, "timezone": "Asia/Shanghai"},
    {"name": "长沙", "admin1": "湖南省", "country": "中国", "lat": 28.2282, "lon": 112.9388, "timezone": "Asia/Shanghai"},
    {"name": "郑州", "admin1": "河南省", "country": "中国", "lat": 34.7466, "lon": 113.6253, "timezone": "Asia/Shanghai"},
    {"name": "青岛", "admin1": "山东省", "country": "中国", "lat": 36.0671, "lon": 120.3826, "timezone": "Asia/Shanghai"},
    {"name": "厦门", "admin1": "福建省", "country": "中国", "lat": 24.4798, "lon": 118.0894, "timezone": "Asia/Shanghai"},
    {"name": "宁波", "admin1": "浙江省", "country": "中国", "lat": 29.8683, "lon": 121.5440, "timezone": "Asia/Shanghai"},
    {"name": "合肥", "admin1": "安徽省", "country": "中国", "lat": 31.8206, "lon": 117.2272, "timezone": "Asia/Shanghai"},
    {"name": "福州", "admin1": "福建省", "country": "中国", "lat": 26.0745, "lon": 119.2965, "timezone": "Asia/Shanghai"},
    {"name": "沈阳", "admin1": "辽宁省", "country": "中国", "lat": 41.8057, "lon": 123.4315, "timezone": "Asia/Shanghai"},
    {"name": "哈尔滨", "admin1": "黑龙江省", "country": "中国", "lat": 45.8038, "lon": 126.5349, "timezone": "Asia/Shanghai"},
    {"name": "昆明", "admin1": "云南省", "country": "中国", "lat": 24.8801, "lon": 102.8329, "timezone": "Asia/Shanghai"},
    {"name": "香港", "admin1": "香港特别行政区", "country": "中国", "lat": 22.3193, "lon": 114.1694, "timezone": "Asia/Hong_Kong"},
    {"name": "台北", "admin1": "台湾", "country": "中国", "lat": 25.0330, "lon": 121.5654, "timezone": "Asia/Taipei"},
]


@app.get("/api/weather/geocode")
async def geocode_weather_city(q: str = Query(..., min_length=1)):
    """根据城市或详细地址搜索经纬度（Open-Meteo + Nominatim 街道级兜底 + 常用城市表）。"""
    kw = q.strip()
    results = []
    try:
        async with httpx.AsyncClient(timeout=8.0, verify=False, follow_redirects=True) as cli:
            r = await cli.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": kw, "count": 6, "language": "zh", "format": "json"},
            )
            j = r.json()
            for it in (j.get("results") or []):
                results.append({
                    "name": it.get("name", ""),
                    "admin1": it.get("admin1", ""),
                    "country": it.get("country", ""),
                    "lat": round(float(it.get("latitude", 0)), 4),
                    "lon": round(float(it.get("longitude", 0)), 4),
                    "timezone": it.get("timezone", "Asia/Shanghai"),
                })
    except Exception:
        pass

    # 若未命中城市级结果（如输入了具体区县/街道/小区地址），尝试 Nominatim 地址解析
    if not results:
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                verify=False,
                follow_redirects=True,
                headers={"User-Agent": "nas-stats/2.7.1"},
            ) as cli:
                r2 = await cli.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={"q": kw, "format": "jsonv2", "limit": 5, "accept-language": "zh-CN", "addressdetails": 1},
                )
                for it in (r2.json() or []):
                    addr = it.get("address") or {}
                    short_name = (
                        addr.get("city")
                        or addr.get("county")
                        or addr.get("town")
                        or addr.get("district")
                        or addr.get("state")
                        or kw
                    )
                    sub = it.get("display_name", "")
                    results.append({
                        "name": short_name,
                        "admin1": sub[:36] + ("..." if len(sub) > 36 else ""),
                        "country": addr.get("country", ""),
                        "lat": round(float(it.get("lat", 0)), 4),
                        "lon": round(float(it.get("lon", 0)), 4),
                        "timezone": "Asia/Shanghai",
                    })
        except Exception:
            pass

    if not results:
        kw_low = kw.lower()
        for c in _BUILTIN_CN_CITIES:
            if kw_low in c["name"].lower() or kw_low in c["admin1"].lower():
                results.append(dict(c))

    return {"ok": True, "items": results}


@app.get("/api/weather/locate-ip")
async def locate_weather_by_ip():
    """基于当前网络公网出口 IP 自动识别天气位置与经纬度。"""
    try:
        async with httpx.AsyncClient(timeout=6.0, verify=False, follow_redirects=True) as cli:
            r = await cli.get("http://ip-api.com/json/?lang=zh-CN")
            j = r.json()
            if j.get("status") == "success" and j.get("lat") is not None and j.get("lon") is not None:
                return {
                    "ok": True,
                    "city": j.get("city") or j.get("regionName") or "当前城市",
                    "region": j.get("regionName") or "",
                    "country": j.get("country") or "",
                    "lat": round(float(j["lat"]), 4),
                    "lon": round(float(j["lon"]), 4),
                    "timezone": j.get("timezone") or "Asia/Shanghai",
                }
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "无法从公网 IP 服务获取地理定位"}


@app.get("/api/weather")
async def get_weather(refresh: bool = False):
    now = time.time()
    cfg = _get_weather_cfg()
    lat = cfg["lat"]
    lon = cfg["lon"]
    city = cfg["city"]
    tz = cfg["timezone"]

    cached = _weather_cache["data"]
    if (
        not refresh
        and cached
        and now - _weather_cache["ts"] < WEATHER_TTL
        and cached.get("lat") == lat
        and cached.get("lon") == lon
        and cached.get("city") == city
    ):
        return cached

    try:
        async with httpx.AsyncClient(timeout=8.0, verify=False, follow_redirects=True) as cli:
            r = await cli.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
                    "hourly": "temperature_2m",
                    "daily": "temperature_2m_max,temperature_2m_min",
                    "timezone": tz or "auto",
                    "forecast_days": 2,
                },
            )
            j = r.json()
            cur = j.get("current", {})
            daily = j.get("daily", {})
            hourly = j.get("hourly", {})
            code = cur.get("weather_code", 0)
            wx_icon, wx_text = _wmo(code)

            # 提取未来 12 小时整点温度走势
            h_times = hourly.get("time") or []
            h_temps = hourly.get("temperature_2m") or []
            now_hour_prefix = time.strftime("%Y-%m-%dT%H:00")
            start_idx = 0
            for idx, ts in enumerate(h_times):
                if ts >= now_hour_prefix:
                    start_idx = idx
                    break
            hourly_points = []
            for ts, tv in zip(h_times[start_idx:start_idx + 12], h_temps[start_idx:start_idx + 12]):
                if tv is not None:
                    hourly_points.append({
                        "hour": ts.split("T")[-1][:5] if "T" in ts else ts[-5:],
                        "temp": round(float(tv), 1),
                    })

            data = {
                "ok": True,
                "city": city,
                "lat": lat,
                "lon": lon,
                "timezone": tz,
                "source": "Open-Meteo",
                "temp": round(cur.get("temperature_2m", 0), 1),
                "apparent": round(cur.get("apparent_temperature", cur.get("temperature_2m", 0)), 1),
                "humidity": cur.get("relative_humidity_2m"),
                "wind": cur.get("wind_speed_10m"),
                "code": code,
                "icon": wx_icon,
                "text": wx_text,
                "high": round((daily.get("temperature_2m_max") or [0])[0], 1),
                "low":  round((daily.get("temperature_2m_min") or [0])[0], 1),
                "hourly": hourly_points,
                "updated": int(now),
            }
            _weather_cache.update(ts=now, data=data)
            return data
    except Exception as e:
        if _weather_cache["data"]:
            return _weather_cache["data"]
        return {"ok": False, "city": city, "lat": lat, "lon": lon, "error": str(e)}


# ── Host Metrics API (已根据用户需求彻底移除本地负载功能) ─────────────

@app.get("/api/host")
async def get_host():
    """本地负载功能已依指示彻底删除与停用"""
    return {"ok": False, "disabled": True}


@app.get("/api/stats")
async def get_stats():
    now = time.time()
    if stats_cache["data"] and now - stats_cache["ts"] < CACHE_TTL:
        return stats_cache["data"]

    db_monitors = {m["id"]: m for m in db.get_all_monitors()}
    tasks = []
    keys = []

    for mid, inst in active_monitors.items():
        m_info = db_monitors.get(mid)
        if not m_info or not m_info["enabled"]:
            continue
        keys.append(mid)
        tasks.append(inst.fetch())

    results = {}
    if tasks:
        task_results = await asyncio.gather(*tasks, return_exceptions=True)
        for mid, res in zip(keys, task_results):
            if isinstance(res, Exception):
                results[mid] = {"enabled": True, "status": "error", "error": str(res)}
            else:
                results[mid] = res

    # Keep backward compatibility and attach show_in_banner metadata
    final_output = {}
    for mid, m_info in db_monitors.items():
        m_cfg = m_info.get("config") or {}
        linked_svc_id = str(m_cfg.get("linked_service_id") or "").strip()
        if m_info["enabled"] and mid in results:
            data = dict(results[mid])
            data["show_in_banner"] = m_info["show_in_banner"]
            data["display_name"] = m_info["display_name"]
            data["linked_service_id"] = linked_svc_id
            final_output[mid] = data
        else:
            final_output[mid] = {
                "enabled": False,
                "status": "disabled",
                "show_in_banner": m_info["show_in_banner"],
                "display_name": m_info["display_name"],
                "linked_service_id": linked_svc_id,
            }

    final_output["timestamp"] = int(now)
    stats_cache["data"] = final_output
    stats_cache["ts"] = now
    return final_output


# ── O2: EasyNVR Snapshot Endpoint (LRU 64, max-age=3) ───────────────

_easynvr_snap_cache = OrderedDict()
_EASYNVR_SNAP_CACHE_MAX = 64
_EASYNVR_SNAP_TTL = 3.0

@app.get("/api/monitors/easynvr/snapshot")
async def get_easynvr_snapshot(channel: str = Query(...)):
    channel = channel.strip()
    if not channel:
        raise HTTPException(status_code=400, detail="Channel ID required")
    
    now = time.time()
    if channel in _easynvr_snap_cache:
        cached_ts, cached_data = _easynvr_snap_cache[channel]
        if now - cached_ts < _EASYNVR_SNAP_TTL and cached_data:
            _easynvr_snap_cache.move_to_end(channel)
            return Response(
                content=cached_data,
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=3"}
            )

    inst = active_monitors.get("easynvr")
    if not inst or not hasattr(inst, "get_snapshot"):
        raise HTTPException(status_code=404, detail="EasyNVR monitor not active")
    
    img_bytes = await inst.get_snapshot(channel)
    if not img_bytes:
        raise HTTPException(status_code=404, detail="Snapshot not available")

    _easynvr_snap_cache[channel] = (now, img_bytes)
    _easynvr_snap_cache.move_to_end(channel)
    if len(_easynvr_snap_cache) > _EASYNVR_SNAP_CACHE_MAX:
        _easynvr_snap_cache.popitem(last=False)

    return Response(
        content=img_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3"}
    )


# ── Monitor Management (O7: 附带 stats 与 channels 补全) ──────────────

@app.get("/api/monitors")
async def list_monitors():
    monitors = db.get_all_monitors()
    safe_list = []
    cached_all_stats = stats_cache.get("data") or {}
    for m in monitors:
        cfg = dict(m["config"])
        for secret_key in ("password", "token_secret", "token", "api_key"):
            if secret_key in cfg and cfg[secret_key]:
                cfg[secret_key] = "********"
        m_item = {
            "id": m["id"],
            "display_name": m["display_name"],
            "enabled": m["enabled"],
            "show_in_banner": m["show_in_banner"],
            "sort_order": m["sort_order"],
            "config": cfg,
        }
        # O7: 附带当前组件最新 stats 数据并补齐 channels 的 id 别名
        m_stats = cached_all_stats.get(m["id"])
        if m_stats and isinstance(m_stats, dict):
            st_copy = dict(m_stats)
            if "channels" in st_copy and isinstance(st_copy["channels"], list):
                ch_list = []
                for ch in st_copy["channels"]:
                    ch_item = dict(ch)
                    ch_item.setdefault("id", ch_item.get("channel", ""))
                    ch_item.setdefault("channel", ch_item.get("id", ""))
                    ch_list.append(ch_item)
                st_copy["channels"] = ch_list
            m_item["stats"] = st_copy
        safe_list.append(m_item)
    return {"items": safe_list}


@app.post("/api/monitors/{monitor_id}")
async def update_monitor_endpoint(monitor_id: str, request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    existing = db.get_monitor(monitor_id)
    if not existing:
        return JSONResponse({"error": "Monitor not found"}, status_code=404)

    updates = {}
    if "enabled" in body:
        updates["enabled"] = bool(body["enabled"])
    if "show_in_banner" in body:
        updates["show_in_banner"] = bool(body["show_in_banner"])
    if "display_name" in body:
        updates["display_name"] = str(body["display_name"])
    if "sort_order" in body:
        updates["sort_order"] = int(body["sort_order"])

    if "config" in body and isinstance(body["config"], dict):
        current_cfg = existing["config"]
        new_cfg = dict(body["config"])
        # Retain old passwords if masked
        for secret_key in ("password", "token_secret", "token", "api_key"):
            if new_cfg.get(secret_key) in ("********", "", None) and current_cfg.get(secret_key):
                new_cfg[secret_key] = current_cfg[secret_key]
        updates["config"] = new_cfg

        # 联动更新服务快捷方式的 stat_source 字段
        if "linked_service_id" in new_cfg:
            new_target_id = str(new_cfg.get("linked_service_id") or "").strip()
            all_services = db.get_all_services()
            # 将旧的关联该 monitor 的服务解绑
            for s in all_services:
                if s.get("stat_source") == monitor_id and s.get("id") != new_target_id:
                    db.update_service(s["id"], stat_source="")
            # 如果指定了新的快捷方式卡片，则将其 stat_source 绑定为当前 monitor_id
            if new_target_id:
                db.update_service(new_target_id, stat_source=monitor_id)

    db.update_monitor(monitor_id, **updates)
    reload_monitors()
    stats_cache["data"] = None  # invalidate cache
    return {"ok": True}


@app.post("/api/monitors/{monitor_id}/test")
async def test_monitor(monitor_id: str, _auth: dict = Depends(require_auth)):
    if monitor_id not in active_monitors:
        return JSONResponse({"error": "未启用的监控组件"}, status_code=404)
    inst = active_monitors[monitor_id]
    result = await inst.test_connection()
    return result


# ── Config API ──────────────────────────────────────────────────────

@app.get("/api/config")
async def get_config_endpoint():
    ui = db.get_config("ui", {"show_search": True, "theme": "dark", "card_style": "default"})
    if isinstance(ui, dict):
        ui["weather"] = _get_weather_cfg()
    port = db.get_config("port", 8980)
    nas_ip = db.get_config("nas_ip", "127.0.0.1")
    return {
        "ui": ui,
        "port": port,
        "nas_ip": nas_ip,
    }


@app.post("/api/config")
async def update_config_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    if "ui" in body and isinstance(body["ui"], dict):
        ui = db.get_config("ui", {})
        new_ui = dict(body["ui"])
        if isinstance(new_ui.get("weather"), dict):
            w = new_ui["weather"]
            w_clean = {
                "city": str(w.get("city") or "").strip(),
                "lat": float(w.get("lat", 31.23)),
                "lon": float(w.get("lon", 121.47)),
                "timezone": str(w.get("timezone") or "Asia/Shanghai").strip(),
            }
            db.set_config("ui.weather", w_clean)
            new_ui["weather"] = w_clean
            _weather_cache["ts"] = 0
            _weather_cache["data"] = None
        ui.update(new_ui)
        db.set_config("ui", ui)
    if "weather" in body and isinstance(body["weather"], dict):
        w = body["weather"]
        w_clean = {
            "city": str(w.get("city") or "").strip(),
            "lat": float(w.get("lat", 31.23)),
            "lon": float(w.get("lon", 121.47)),
            "timezone": str(w.get("timezone") or "Asia/Shanghai").strip(),
        }
        db.set_config("ui.weather", w_clean)
        _weather_cache["ts"] = 0
        _weather_cache["data"] = None
    if "nas_ip" in body:
        db.set_config("nas_ip", str(body["nas_ip"]))
    if "port" in body:
        db.set_config("port", int(body["port"]))
    return {"ok": True}


# ── Web Authentication API ──────────────────────────────────────────


@app.get("/api/auth/status")
async def auth_status_endpoint():
    """Get web authentication configuration and status."""
    return {"ok": True, **auth_mgr.get_status()}


@app.post("/api/auth/login")
async def auth_login_endpoint(request: Request):
    """Authenticate user credentials and generate persistent token with rate limiting."""
    client_ip = _get_client_ip(request)

    # Check IP lock
    locked, remain_sec = auth_mgr.is_ip_locked(client_ip)
    if locked:
        logger.warning("登录被拦截: IP %s 已被临时封禁，剩余 %d 秒", client_ip, remain_sec)
        return JSONResponse(
            {"ok": False, "error": f"登录失败次数过多，该 IP 已被临时锁定，请在 {remain_sec} 秒后再试"},
            status_code=429
        )

    try:
        body = await request.json()
    except Exception:
        body = {}
    username = body.get("username", "").strip()
    password = body.get("password", "").strip()
    remember = bool(body.get("remember", True))

    if not auth_mgr.verify_credentials(username, password):
        count, lock_time = auth_mgr.record_login_failure(client_ip)
        logger.warning("登录失败: 用户名 '%s' 来自 IP %s (失败次数: %d)", username, client_ip, count)
        if lock_time > 0:
            return JSONResponse(
                {"ok": False, "error": f"连续 5 次输入错误，该 IP 已被临时锁定 15 分钟"},
                status_code=429
            )
        remain_tries = max(0, 5 - count)
        return JSONResponse(
            {"ok": False, "error": f"用户名或密码错误（还剩 {remain_tries} 次机会）"},
            status_code=401
        )

    # Login successful
    auth_mgr.record_login_success(client_ip)
    token = auth_mgr.create_token(username or "admin", remember=remember)
    logger.info("用户 '%s' 从 IP %s 登录成功", username or "admin", client_ip)
    return {"ok": True, "token": token, "username": username or "admin", "remember": remember}


@app.get("/api/auth/verify")
async def auth_verify_endpoint(request: Request):
    """Verify session token."""
    auth_header = request.headers.get("authorization", "")
    token = ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif "x-auth-token" in request.headers:
        token = request.headers["x-auth-token"].strip()

    data = auth_mgr.validate_token(token)
    if data:
        return {"ok": True, "authenticated": True, "username": data.get("username")}
    return JSONResponse({"ok": False, "authenticated": False}, status_code=401)


@app.post("/api/auth/logout")
async def auth_logout_endpoint(request: Request):
    """Revoke current session token."""
    auth_header = request.headers.get("authorization", "")
    token = ""
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    elif "x-auth-token" in request.headers:
        token = request.headers["x-auth-token"].strip()

    if token:
        auth_mgr.revoke_token(token)
    return {"ok": True}


@app.post("/api/auth/password")
async def auth_change_password_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    """Change web dashboard password (requires active login session)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    old_pwd = body.get("old_password", "").strip()
    new_pwd = body.get("new_password", "").strip()
    ok, msg = auth_mgr.change_password(old_pwd, new_pwd)
    if ok:
        logger.info("管理员密码已成功修改")
        return {"ok": True, "message": msg}
    return JSONResponse({"ok": False, "error": msg}, status_code=400)


import music_db
import music_logger
from fnmusic_client import fnmusic_client

music_db.init_music_db()


def load_fnmusic_config():
    """Load host, port, username, password from music_db or defaults and apply to client."""
    nas_ip = db.get_config("nas_ip", "127.0.0.1")
    host = music_db.get_music_config("fnmusic_host", nas_ip)
    port = int(music_db.get_music_config("fnmusic_port", 5888))
    username = music_db.get_music_config("fnmusic_username", "")
    password = music_db.get_music_config("fnmusic_password", "")
    fnmusic_client.update_config(host=host, port=port, username=username, password=password)


load_fnmusic_config()

# ── Music Player API ────────────────────────────────────────────────

@app.get("/api/music/config")
async def get_music_config_endpoint():
    """Get fnOS Music connection settings (password masked)."""
    nas_ip = db.get_config("nas_ip", "127.0.0.1")
    host = music_db.get_music_config("fnmusic_host", nas_ip)
    port = int(music_db.get_music_config("fnmusic_port", 5888))
    username = music_db.get_music_config("fnmusic_username", "")
    password = music_db.get_music_config("fnmusic_password", "")
    return {
        "ok": True,
        "host": host,
        "port": port,
        "username": username,
        "password": "●●●●●●●●" if password else "",
    }


@app.post("/api/music/config")
async def update_music_config_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    """Update fnOS Music connection credentials (stored in data/music.db)."""
    body = await request.json()
    if "host" in body and body["host"]:
        music_db.set_music_config("fnmusic_host", str(body["host"]).strip())
    if "port" in body and body["port"]:
        music_db.set_music_config("fnmusic_port", int(body["port"]))
    if "username" in body and body["username"]:
        music_db.set_music_config("fnmusic_username", str(body["username"]).strip())
    if "password" in body and body["password"]:
        pwd = str(body["password"]).strip()
        if pwd and pwd != "●●●●●●●●":
            music_db.set_music_config("fnmusic_password", pwd)

    music_logger.log_info(f"⚙️ 收到飞牛音乐配置更新请求: host={body.get('host')}, port={body.get('port')}, user={body.get('username')}")
    load_fnmusic_config()
    # Test authentication immediately with new credentials
    login_ok = await fnmusic_client.login()
    fail_msg = fnmusic_client.last_error or "飞牛音乐配置已保存，但登录验证失败，请检查账号密码或 5888 端口。"
    if login_ok:
        music_logger.log_info("✅ 飞牛音乐配置保存并测试登录成功！")
    else:
        music_logger.log_error(f"❌ 飞牛音乐配置已保存但测试登录失败: {fail_msg}")

    return {
        "ok": True,
        "login_success": login_ok,
        "message": "飞牛音乐账户配置已更新并验证成功！" if login_ok else fail_msg
    }


@app.get("/api/music/songs")
async def get_music_songs(request: Request):
    """Discover and return playable music tracks from music_db and fnOS."""
    host = music_db.get_music_config("fnmusic_host", db.get_config("nas_ip", "127.0.0.1"))
    port = music_db.get_music_config("fnmusic_port", 5888)
    songs = music_db.get_playlist()

    req_host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    req_domain = req_host.split(":")[0] if req_host else ""
    target_host = host
    if req_domain and req_domain not in ("127.0.0.1", "localhost", "0.0.0.0"):
        target_host = req_domain

    # If local playlist is empty, auto-sync from fnOS Music
    if not songs:
        try:
            fn_tracks = await fnmusic_client.get_tracks(page=1, page_size=50)
            if fn_tracks:
                music_db.sync_fnos_tracks(fn_tracks, replace=False)
                songs = music_db.get_playlist()
        except Exception as e:
            logger.error("Auto sync fnos tracks error: %s", e)

    for s in songs:
        u = s.get("url", "")
        s["src"] = u

    return {
        "ok": True,
        "songs": songs,
        "fnos_music_url": f"http://{target_host}:{port}/music/"
    }


@app.get("/api/music/playlists")
async def get_music_playlists():
    """Retrieve existing playlists directly from fnOS Music."""
    try:
        raw_playlists = await fnmusic_client.get_playlists()
        result = []
        for p in raw_playlists:
            guid = p.get("guid") or ""
            name = p.get("name") or p.get("title") or "未命名歌单"
            cover_url = p.get("coverUrl") or ""
            cover_id = p.get("coverId") or ""
            
            cover = ""
            if cover_url and cover_url.startswith("http"):
                cover = cover_url
            elif cover_id:
                cover = f"/api/music/fnos/cover?coverId={cover_id}"
            
            track_count = p.get("trackCount") or p.get("track_count") or 0
            result.append({
                "id": guid,
                "name": name,
                "cover": cover,
                "track_count": track_count,
                "is_daily": bool(p.get("isDaily")),
                "updated_at": p.get("updatedAt", 0)
            })
        
        # 优先把用户自建歌单排在最前，并在首位增加“全部本地音乐”
        all_local_card = {
            "id": "local:all",
            "name": "🎵 全部本地音乐 (本地曲库)",
            "cover": "",
            "track_count": "本地",
            "is_daily": True,
            "updated_at": 0
        }
        custom_pls = [p for p in result if not p["id"].startswith("online:")]
        online_pls = [p for p in result if p["id"].startswith("online:")]
        final_list = [all_local_card] + custom_pls + online_pls

        return {"ok": True, "playlists": final_list}
    except Exception as e:
        logger.error("Error fetching playlists: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/music/playlists/{playlist_id}/tracks")
async def get_playlist_tracks(playlist_id: str):
    """Retrieve tracks for a specific playlist from fnOS Music."""
    try:
        if playlist_id == "local:all":
            raw_tracks = await fnmusic_client.get_all_tracks(max_tracks=3000)
        else:
            raw_tracks = await fnmusic_client.get_all_playlist_tracks(playlist_id, max_tracks=3000)
        formatted = []
        for t in raw_tracks:
            guid = t.get("guid") or t.get("id") or ""
            if not guid:
                continue
            title = t.get("title") or t.get("name") or "未知曲目"
            artists_list = t.get("artists") or []
            if t.get("artist"):
                artist = t.get("artist")
            elif artists_list and isinstance(artists_list, list):
                artist = ", ".join([a.get("name", "") for a in artists_list if a.get("name")]) or "未知歌手"
            else:
                artist = "未知歌手"

            album = t.get("album", {}).get("name", "") if isinstance(t.get("album"), dict) else (t.get("album") or "")
            cover_id = t.get("coverId") or ""
            dur_raw = t.get("duration") or 0
            duration = dur_raw // 1000 if dur_raw > 1000 else dur_raw

            formatted.append({
                "id": f"fn_{guid}",
                "guid": guid,
                "title": title,
                "artist": artist,
                "album": album or "飞牛音乐",
                "cover": f"/api/music/fnos/cover?coverId={cover_id}" if cover_id else "",
                "url": f"/api/music/fnos/stream?guid={guid}",
                "duration": duration
            })
        return {"ok": True, "tracks": formatted}
    except Exception as e:
        logger.error("Error fetching playlist tracks: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/music/playlists/{playlist_id}/play")
async def play_playlist(playlist_id: str):
    """Load all tracks of a playlist into the active playlist in music.db and return them."""
    try:
        if playlist_id == "local:all":
            raw_tracks = await fnmusic_client.get_all_tracks(max_tracks=3000)
        else:
            raw_tracks = await fnmusic_client.get_all_playlist_tracks(playlist_id, max_tracks=3000)
        if not raw_tracks:
            return JSONResponse({"ok": False, "error": "歌单内没有找到歌曲或获取失败"}, status_code=404)
        
        music_db.sync_fnos_tracks(raw_tracks, replace=True)
        songs = music_db.get_playlist()
        return {"ok": True, "count": len(songs), "songs": songs}
    except Exception as e:
        logger.error("Error playing playlist: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/music/sync")
async def sync_music_from_fnos():
    """Manually trigger fetching latest tracks from fnOS Music service."""
    try:
        fn_tracks = await fnmusic_client.get_all_tracks(max_tracks=3000)
        if fn_tracks:
            music_db.sync_fnos_tracks(fn_tracks, replace=True)
            songs = music_db.get_playlist()
            return {"ok": True, "count": len(songs), "songs": songs}
        else:
            return JSONResponse({"ok": False, "error": "未能从飞牛音乐拉取到歌曲，请检查 5888 端口与账号"}, status_code=502)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/music/search")
async def search_music_from_fnos(q: str = ""):
    """Search tracks directly in fnOS Music library."""
    if not q:
        return {"ok": True, "tracks": []}
    try:
        results = await fnmusic_client.search_tracks(q, page=1, page_size=30)
        formatted = []
        for t in results:
            guid = t.get("guid", "")
            artists = ", ".join([a.get("name", "") for a in t.get("artists", []) if a.get("name")])
            album = t.get("album", {}).get("name", "") if isinstance(t.get("album"), dict) else ""
            cover_id = t.get("coverId", "")
            formatted.append({
                "guid": guid,
                "title": t.get("title", ""),
                "artist": artists or "未知艺术家",
                "album": album or "飞牛音乐",
                "cover": f"/api/music/fnos/cover?coverId={cover_id}" if cover_id else "",
                "stream_url": f"/api/music/fnos/stream?guid={guid}",
                "duration": t.get("duration", 0),
            })
        return {"ok": True, "tracks": formatted}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/music/songs")
async def add_music_song(request: Request, _auth: dict = Depends(require_auth)):
    """Add a new song to music.db (independent from nas-stats.db)."""
    body = await request.json()
    title = body.get("title", "").strip()
    url = body.get("url", "").strip()
    if not title or not url:
        return JSONResponse({"error": "歌曲标题和音频链接不能为空"}, status_code=400)
    artist = body.get("artist", "").strip()
    album = body.get("album", "").strip()
    cover = body.get("cover", "").strip()
    guid = body.get("guid", "").strip()
    source = "fnos" if guid else "custom"
    song_id = music_db.add_song(title, artist, album, url, cover, source=source, guid=guid)
    return {"ok": True, "id": song_id}


@app.delete("/api/music/songs/{song_id}")
async def delete_music_song(song_id: str, _auth: dict = Depends(require_auth)):
    """Delete a song from music.db."""
    music_db.delete_song(song_id)
    return {"ok": True}


@app.post("/api/music/reset")
async def reset_music_songs(_auth: dict = Depends(require_auth)):
    """Reset music playlist to default tracks."""
    music_db.reset_playlist()
    return {"ok": True}


@app.api_route("/api/music/fnos/stream", methods=["GET", "HEAD", "OPTIONS"])
async def fnos_music_stream(guid: str, request: Request):
    """Stream audio directly from fnOS Music backend with Range, HEAD, and CORS support."""
    cors_headers = {
        "access-control-allow-origin": "*",
        "access-control-allow-methods": "GET, HEAD, OPTIONS",
        "access-control-allow-headers": "Range, Content-Type, Accept, Authorization",
        "access-control-expose-headers": "Content-Length, Content-Range, Accept-Ranges",
        "x-accel-buffering": "no",
        "cache-control": "no-cache, no-transform",
    }

    if request.method == "OPTIONS":
        return Response(status_code=204, headers=cors_headers)

    if not guid:
        return JSONResponse({"error": "missing guid"}, status_code=400, headers=cors_headers)

    await fnmusic_client.ensure_token()

    target_path = "/music/api/v1/track/stream"
    params = {"guid": guid}
    url = f"{fnmusic_client.base_url}{target_path}"

    rng = request.headers.get("range", "none")
    music_logger.log_info(f"🎧 收到音频流请求 ({request.method}): guid={guid[:12]}..., Range={rng}")

    stream_timeout = httpx.Timeout(connect=15.0, read=None, write=30.0, pool=None)

    # Perform request with auto-retry if upstream returns 100001 unknown error / session invalid
    for attempt in range(2):
        token = fnmusic_client.token
        authx = fnmusic_client._sign_authx("GET", target_path, params=params)
        req_headers = {
            "authx": authx,
            "Cookie": f"music-token={token}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }
        if "range" in request.headers:
            req_headers["range"] = request.headers["range"]

        try:
            client = httpx.AsyncClient(timeout=stream_timeout, trust_env=False, follow_redirects=True)
            upstream_req = client.build_request("GET", url, params=params, headers=req_headers)
            resp = await client.send(upstream_req, stream=True)

            ct = resp.headers.get("content-type", "")

            # If upstream returned JSON or error status (e.g. 100001 unknown error, 100004 forbidden, 401 unauthorized)
            if "application/json" in ct or resp.status_code >= 400:
                content = await resp.aread()
                await resp.aclose()
                await client.aclose()

                # Check if this error is recoverable by re-authenticating (e.g. code 100001, 100004, 401, 403)
                is_recoverable = False
                err_code = None
                try:
                    err_json = json.loads(content)
                    err_code = err_json.get("code")
                    if err_code in (100001, 100002, 100004) or resp.status_code in (401, 403):
                        is_recoverable = True
                except Exception:
                    if resp.status_code in (401, 403):
                        is_recoverable = True

                if is_recoverable and attempt == 0:
                    music_logger.log_warn(
                        f"⚠️ 音频流触发上游错误 (code={err_code or resp.status_code})，检测到会话失效，正在自动重新鉴权恢复..."
                    )
                    login_ok = await fnmusic_client.force_relogin()
                    if login_ok:
                        music_logger.log_info(f"🔄 飞牛音乐鉴权恢复成功，正在重试拉取音频流: guid={guid[:12]}...")
                        continue

                music_logger.log_warn(
                    f"⚠️ 音频流请求异常: guid={guid[:12]}..., HTTP {resp.status_code}, 内容: {content.decode('utf-8', errors='ignore')[:100]}"
                )
                return Response(
                    content=content,
                    status_code=403 if resp.status_code == 200 else resp.status_code,
                    media_type="application/json",
                    headers=cors_headers
                )

            resp_headers = dict(cors_headers)
            resp_headers["accept-ranges"] = "bytes"
            for h in ("content-length", "content-range", "content-disposition"):
                if h in resp.headers:
                    resp_headers[h] = resp.headers[h]

            media_type = ct if (ct and "octet-stream" not in ct) else "audio/mpeg"

            # Handle HEAD request probe from iOS Safari / mobile browsers
            if request.method == "HEAD":
                await resp.aclose()
                await client.aclose()
                return Response(
                    content=b"",
                    status_code=resp.status_code,
                    headers=resp_headers,
                    media_type=media_type
                )

            cl = resp.headers.get("content-length", "未知")
            music_logger.log_info(f"▶️ 开始传输音频流: guid={guid[:12]}..., HTTP {resp.status_code}, 格式: {media_type}, 大小: {cl}")

            async def stream_generator():
                try:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        yield chunk
                except (asyncio.CancelledError, GeneratorExit):
                    pass
                except Exception as e:
                    logger.debug("fnos stream proxy client disconnected: %s", e)
                finally:
                    await resp.aclose()
                    await client.aclose()

            return StreamingResponse(
                stream_generator(),
                status_code=resp.status_code,
                headers=resp_headers,
                media_type=media_type
            )
        except Exception as e:
            if attempt == 0:
                music_logger.log_warn(f"⚠️ 音频流连接波动: {e}，尝试重新连通...")
                await fnmusic_client.force_relogin()
                continue
            music_logger.log_error(f"❌ 音频流传输异常: guid={guid[:12]}..., 错误: {e}")
            logger.error("fnos stream proxy error: %s", e)
            return JSONResponse({"error": str(e)}, status_code=502, headers=cors_headers)


@app.api_route("/api/music/fnos/cover", methods=["GET", "HEAD", "OPTIONS"])
async def fnos_music_cover(coverId: str, request: Request):
    """Proxy cover images from fnOS Music with auto-relogin retry and CORS."""
    cors_headers = {
        "access-control-allow-origin": "*",
        "access-control-allow-methods": "GET, HEAD, OPTIONS",
        "cache-control": "public, max-age=86400",
    }
    if request.method == "OPTIONS":
        return Response(status_code=204, headers=cors_headers)
    if not coverId:
        return JSONResponse({"error": "missing coverId"}, status_code=400, headers=cors_headers)

    await fnmusic_client.ensure_token()

    target_path = "/music/api/v1/static/cover"
    params = {"coverId": coverId}
    url = f"{fnmusic_client.base_url}{target_path}"

    for attempt in range(2):
        token = fnmusic_client.token
        authx = fnmusic_client._sign_authx("GET", target_path, params=params)
        req_headers = {
            "authx": authx,
            "Cookie": f"music-token={token}",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }

        try:
            async with httpx.AsyncClient(timeout=10.0, trust_env=False) as cov_client:
                resp = await cov_client.get(url, params=params, headers=req_headers, follow_redirects=True)
                ct = resp.headers.get("content-type", "")
                if resp.status_code == 200 and not ct.startswith("application/json"):
                    content = b"" if request.method == "HEAD" else resp.content
                    return Response(content=content, media_type=ct or "image/webp", headers=cors_headers)
                if (resp.status_code in (401, 403) or "application/json" in ct) and attempt == 0:
                    if await fnmusic_client.force_relogin():
                        continue
                return JSONResponse({"error": "cover not found"}, status_code=resp.status_code if resp.status_code >= 400 else 404, headers=cors_headers)
        except Exception as e:
            if attempt == 0:
                continue
            return JSONResponse({"error": str(e)}, status_code=502, headers=cors_headers)


@app.api_route("/api/music/fnos/lyric", methods=["GET", "OPTIONS"])
async def fnos_music_lyric(guid: str = "", request: Request = None):
    """Retrieve lyric content for a track from fnOS Music."""
    cors_headers = {
        "access-control-allow-origin": "*",
        "access-control-allow-methods": "GET, OPTIONS",
    }
    if request and request.method == "OPTIONS":
        return Response(status_code=204, headers=cors_headers)
    if not guid:
        return JSONResponse({"ok": False, "error": "missing guid"}, status_code=400, headers=cors_headers)
    try:
        data = await fnmusic_client.get_lyrics(guid)
        if data:
            return JSONResponse({"ok": True, "guid": guid, "data": data}, headers=cors_headers)
        return JSONResponse({"ok": False, "error": "lyric not found"}, status_code=404, headers=cors_headers)
    except Exception as e:
        logger.error("fnos lyric proxy error: %s", e)
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502, headers=cors_headers)


@app.post("/api/music/fnos/reconnect")
async def fnos_music_reconnect(_auth: dict = Depends(require_auth)):
    """Force re-authenticate with fnOS Music service and perform diagnostic health check."""
    music_logger.log_info("🔄 收到飞牛音乐手动重新连接与诊断请求...")
    fnmusic_client.invalidate_token()
    load_fnmusic_config()
    login_ok = await fnmusic_client.login()
    if not login_ok:
        err = fnmusic_client.last_error or "连接失败，无法通过 5888 端口验证飞牛账号"
        music_logger.log_error(f"❌ 飞牛音乐手动重新连接失败: {err}")
        return JSONResponse({"ok": False, "message": err}, status_code=500)

    # Perform lightweight probe to verify 5888 API is responsive
    tracks = await fnmusic_client.get_tracks(page=1, page_size=5)
    music_logger.log_info(f"✅ 飞牛音乐诊断正常，成功连通服务并读取到 {len(tracks)} 首歌曲")
    return {
        "ok": True,
        "message": f"飞牛音乐服务连接正常！已成功刷新 Token 并连通曲库（发现 {len(tracks)} 首歌曲）。",
        "sample_count": len(tracks)
    }


# ── Music Logs API ──────────────────────────────────────────────────

@app.get("/api/music/logs")
async def get_music_logs(limit: int = 150, level: str = "ALL", keyword: str = "", _auth: dict = Depends(require_auth)):
    """Retrieve filtered logs from data/music.log buffer (requires auth)."""
    logs = music_logger.get_logs(limit=limit, level=level, keyword=keyword)
    return {
        "ok": True,
        "total": len(logs),
        "logs": logs
    }


@app.post("/api/music/logs/clear")
async def clear_music_logs(_auth: dict = Depends(require_auth)):
    """Clear music logs (requires auth)."""
    ok = music_logger.clear_logs()
    return {"ok": ok, "message": "音乐运行日志已清空" if ok else "清空失败"}


@app.get("/api/music/logs/download")
async def download_music_logs(_auth: dict = Depends(require_auth)):
    """Download data/music.log directly (requires auth)."""
    if not music_logger.MUSIC_LOG_FILE.exists():
        with open(music_logger.MUSIC_LOG_FILE, "w", encoding="utf-8") as f:
            f.write("")
    return FileResponse(
        path=music_logger.MUSIC_LOG_FILE,
        filename="music.log",
        media_type="text/plain; charset=utf-8"
    )


# ── System Full Logs API ───────────────────────────────────────────

@app.get("/api/system/logs")
async def get_system_logs(limit: int = 250, level: str = "ALL", keyword: str = "", _auth: dict = Depends(require_auth)):
    """Retrieve filtered full application logs from memory buffer (requires auth)."""
    logs = sys_logger.get_logs(limit=limit, level=level, keyword=keyword)
    return {
        "ok": True,
        "total": len(logs),
        "logs": logs,
    }


@app.post("/api/system/logs/clear")
async def clear_system_logs(_auth: dict = Depends(require_auth)):
    """Clear full application logs (requires auth)."""
    ok = sys_logger.clear_logs()
    return {"ok": ok, "message": "系统全量运行日志已清空" if ok else "清空失败"}


@app.get("/api/system/logs/download")
async def download_system_logs(_auth: dict = Depends(require_auth)):
    """Download data/app.log directly (requires auth)."""
    if not sys_logger.APP_LOG_FILE.exists():
        with open(sys_logger.APP_LOG_FILE, "w", encoding="utf-8") as f:
            f.write("")
    return FileResponse(
        path=sys_logger.APP_LOG_FILE,
        filename="app.log",
        media_type="text/plain; charset=utf-8",
    )


@app.get("/api/music/stream-proxy")
async def music_stream_proxy(request: Request, url: str = "", _auth: dict = Depends(require_auth)):
    url = validate_proxy_url(url, allow_private=True)
    try:
        req_headers = {}
        if "range" in request.headers:
            req_headers["range"] = request.headers["range"]
        resp = await client.get(url, headers=req_headers, follow_redirects=True, timeout=15)
        resp_headers = {}
        for h in ("content-type", "content-length", "content-range", "accept-ranges"):
            if h in resp.headers:
                resp_headers[h] = resp.headers[h]
        return Response(content=resp.content, status_code=resp.status_code, headers=resp_headers, media_type=resp.headers.get("content-type", "audio/mpeg"))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)




# ── Wallpaper / Bing ────────────────────────────────────────────────

bing_cache = {"data": None, "ts": 0}
BING_CACHE_TTL = 4 * 3600


async def _fetch_bing_images():
    http_cli = get_http_client(timeout=8.0)
    for host in ["https://cn.bing.com", "https://www.bing.com"]:
        try:
            resp = await http_cli.get(
                f"{host}/HPImageArchive.aspx",
                params={"format": "js", "idx": "0", "n": "8", "mkt": "zh-CN"},
                follow_redirects=True, timeout=8,
            )
            if resp.status_code == 200:
                data = resp.json()
                images = []
                for img in data.get("images", []):
                    url_path = img.get("url", "")
                    if not url_path:
                        continue
                    full_url = host + url_path
                    images.append({
                        "url": "/api/bg-proxy?url=" + full_url,
                        "title": img.get("copyright", ""),
                        "date": img.get("startdate", ""),
                    })
                if images:
                    return images
        except Exception:
            continue
    raise ValueError("All Bing endpoints failed")


async def _fetch_picsum_images():
    images = []
    for i in range(8):
        images.append({
            "url": f"https://picsum.photos/1920/1080?random={i}&t={int(time.time())}",
            "title": "随机壁纸",
            "date": "",
        })
    return images


@app.get("/api/bing-bg")
async def bing_bg():
    now = time.time()
    if bing_cache["data"] and now - bing_cache["ts"] < BING_CACHE_TTL:
        return bing_cache["data"]

    for source_name, fetcher in [("bing", _fetch_bing_images), ("picsum", _fetch_picsum_images)]:
        try:
            images = await fetcher()
            result = {"ok": True, "images": images, "source": source_name}
            bing_cache["data"] = result
            bing_cache["ts"] = now
            return result
        except Exception:
            pass

    return {"ok": False, "error": "all sources failed", "images": []}


@app.get("/api/bg-proxy")
async def bg_proxy(url: str = ""):
    url = validate_proxy_url(url, allow_private=False)
    http_cli = get_http_client(timeout=12.0)
    try:
        resp = await http_cli.get(url, follow_redirects=True, timeout=12)
        ct = resp.headers.get("content-type", "image/jpeg")
        if not ct.startswith("image/"):
            return JSONResponse({"error": "Only image content allowed"}, status_code=400)
        # Limit background proxy size to 15MB
        if len(resp.content) > 15 * 1024 * 1024:
            return JSONResponse({"error": "Image too large"}, status_code=413)
        return Response(
            content=resp.content,
            media_type=ct,
            headers={"Cache-Control": "public, max-age=86400"}
        )
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


# ── Background Wallpaper Management ─────────────────────────────────

@app.post("/api/background/upload")
async def upload_background(request: Request, _auth: dict = Depends(require_auth)):
    """上传本地背景图片并持久化保存至 data/ 目录 (兼容原始二进制流与 multipart 表单，无强制第三方库硬依赖)"""
    ct = request.headers.get("content-type", "").lower()
    max_size = 30 * 1024 * 1024
    content = bytearray()

    # 1. 若客户端通过 multipart 表单上传且安装了 multipart 解析库
    if "multipart/form-data" in ct:
        try:
            form = await request.form()
            file_obj = form.get("file")
            if file_obj:
                raw = await file_obj.read()
                content = bytearray(raw)
        except Exception:
            pass

    # 2. 若未从表单中获取，直接作为原始二进制数据流读取
    if not content:
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > max_size:
                raise HTTPException(status_code=413, detail="图片体积过大，请上传 30MB 以内的壁纸图片")

    if not content:
        raise HTTPException(status_code=400, detail="未接收到有效的图片数据")

    if len(content) > max_size:
        raise HTTPException(status_code=413, detail="图片体积过大，请上传 30MB 以内的壁纸图片")

    # 校验常见图片文件头魔数 (JPEG, PNG, WebP, GIF, BMP) 或 Content-Type
    is_jpeg = content.startswith(b"\xff\xd8\xff")
    is_png = content.startswith(b"\x89PNG\r\n\x1a\n")
    is_webp = content[:4] == b"RIFF" and b"WEBP" in content[:16]
    is_gif = content.startswith(b"GIF87a") or content.startswith(b"GIF89a")
    is_bmp = content.startswith(b"BM")
    is_image_ct = ct.startswith("image/")

    if not (is_jpeg or is_png or is_webp or is_gif or is_bmp or is_image_ct):
        raise HTTPException(status_code=400, detail="只允许上传常见的图片格式文件 (JPG, PNG, WebP 等)")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(CUSTOM_BG_PATH, "wb") as f:
        f.write(content)

    timestamp = int(time.time())
    custom_url = f"/api/background/custom?t={timestamp}"

    # 自动保存到 ui 配置
    ui = db.get_config("ui", {})
    ui["bg_type"] = "upload"
    ui["bg_upload_url"] = custom_url
    db.set_config("ui", ui)

    return {"ok": True, "url": custom_url}


@app.get("/api/background/custom")
async def get_custom_background():
    """获取用户上传的本地自定义背景图片"""
    if not CUSTOM_BG_PATH.exists():
        raise HTTPException(status_code=404, detail="未找到自定义背景图片")
    return FileResponse(
        CUSTOM_BG_PATH,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"}
    )


# ── Lucky Integration (Web Services & Reverse Proxy) ────────────────

@app.get("/api/lucky/config")
async def get_lucky_config_endpoint(_auth: dict = Depends(require_auth)):
    """获取 Lucky 连接与联动配置"""
    cfg = db.get_config("lucky", {})
    default_cfg = {
        "enabled": False,
        "url": "http://192.168.1.1:16601",
        "auth_type": "login",
        "account": "666",
        "password": "666",
        "open_token": "",
        "auto_wan": True,
        "last_sync": 0,
    }
    merged = {**default_cfg, **cfg}
    return {"ok": True, "config": merged}


@app.post("/api/lucky/config")
async def save_lucky_config_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    """保存 Lucky 连接与联动配置"""
    body = await request.json()
    cfg = db.get_config("lucky", {})
    cfg.update(body)
    if "url" in cfg and isinstance(cfg["url"], str):
        cfg["url"] = re.sub(r"/api/?$", "", cfg["url"].strip().rstrip("/"), flags=re.IGNORECASE).rstrip("/")
    db.set_config("lucky", cfg)
    return {"ok": True, "config": cfg}


@app.post("/api/lucky/test")
async def test_lucky_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    """测试 Lucky 连通性并拉取规则数量"""
    body = await request.json()
    cfg = db.get_config("lucky", {})
    cfg.update(body)
    if "url" in cfg and isinstance(cfg["url"], str):
        cfg["url"] = re.sub(r"/api/?$", "", cfg["url"].strip().rstrip("/"), flags=re.IGNORECASE).rstrip("/")

    client = LuckyClient(
        url=cfg.get("url", ""),
        auth_type=cfg.get("auth_type", "login"),
        account=cfg.get("account", "666"),
        password=cfg.get("password", "666"),
        open_token=cfg.get("open_token", ""),
    )
    try:
        rules = await client.fetch_rules()
        cfg["last_sync"] = int(time.time())
        db.set_config("lucky", cfg)
        return {
            "ok": True,
            "msg": f"连接成功！成功获取到 {len(rules)} 条 Lucky Web 服务规则",
            "count": len(rules),
            "rules": rules[:50],
        }
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.get("/api/lucky/rules")
async def get_lucky_rules_endpoint(_auth: dict = Depends(require_auth)):
    """从 Lucky 获取规则并与卡片进行对比匹配"""
    cfg = db.get_config("lucky", {})
    if not cfg.get("url"):
        return {"ok": False, "error": "尚未配置 Lucky 服务地址", "rules": [], "matched": []}

    client = LuckyClient(
        url=cfg.get("url", ""),
        auth_type=cfg.get("auth_type", "login"),
        account=cfg.get("account", "666"),
        password=cfg.get("password", "666"),
        open_token=cfg.get("open_token", ""),
    )

    try:
        rules = await client.fetch_rules()
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"连接 Lucky 失败: {e}", "rules": [], "matched": []}, status_code=502)

    services = db.get_all_services()
    nas_ip = db.get_config("nas_ip", "")
    matched = match_services_with_lucky(services, rules, nas_ip=nas_ip)
    matched_count = sum(1 for m in matched if m.get("matched"))

    return {
        "ok": True,
        "rules": rules,
        "matched": matched,
        "summary": {
            "total_services": len(services),
            "total_rules": len(rules),
            "matched_count": matched_count,
            "unmatched_count": len(services) - matched_count,
        },
    }


@app.get("/api/lucky/main-rules")
async def get_lucky_main_rules_endpoint(_auth: dict = Depends(require_auth)):
    """获取 Lucky 中已存在的所有主规则列表"""
    cfg = db.get_config("lucky", {})
    if not cfg.get("url"):
        return {"ok": False, "error": "尚未配置 Lucky 服务地址", "rules": []}

    client = LuckyClient(
        url=cfg.get("url", ""),
        auth_type=cfg.get("auth_type", "login"),
        account=cfg.get("account", "666"),
        password=cfg.get("password", "666"),
        open_token=cfg.get("open_token", ""),
    )
    try:
        main_rules = await client.get_main_rules_summary()
        return {"ok": True, "rules": main_rules}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e), "rules": []}, status_code=502)


@app.post("/api/lucky/subrule/add")
async def add_lucky_subrule_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    """为无对应规则的服务卡片在 Lucky 指定主规则下创建子规则 (继承同级规则配置)"""
    body = await request.json()
    service_id = body.get("service_id")
    external_url = (body.get("external_url") or "").strip()
    main_rule_key = body.get("main_rule_key")

    if not service_id:
        return JSONResponse({"ok": False, "error": "缺少 service_id 参数"}, status_code=400)
    if not external_url:
        return JSONResponse({"ok": False, "error": "外部地址或域名不能为空"}, status_code=400)

    service = db.get_service(service_id)
    if not service:
        all_s = db.get_all_services()
        service = next((s for s in all_s if str(s.get("id")) == str(service_id)), None)
    if not service:
        return JSONResponse({"ok": False, "error": f"服务卡片不存在 (ID: {service_id})"}, status_code=404)

    cfg = db.get_config("lucky", {})
    if not cfg.get("url"):
        return JSONResponse({"ok": False, "error": "尚未配置 Lucky 服务地址"}, status_code=400)

    # 计算内网后端目标地址
    nas_ip = db.get_config("nas_ip", "") or "127.0.0.1"
    target_url = service.get("url", "").strip()
    if not target_url:
        port = service.get("port")
        if port:
            target_url = f"http://{nas_ip}:{port}"
        else:
            target_url = f"http://{nas_ip}"

    client = LuckyClient(
        url=cfg.get("url", ""),
        auth_type=cfg.get("auth_type", "login"),
        account=cfg.get("account", "666"),
        password=cfg.get("password", "666"),
        open_token=cfg.get("open_token", ""),
    )

    try:
        res = await client.add_subrule_to_main_rule(
            service_name=service.get("name", "未命名服务"),
            domain_or_url=external_url,
            target_url=target_url,
            main_rule_key=main_rule_key,
        )
        # 自动更新服务卡片的外网访问地址 (wan_url)
        new_wan_url = res.get("external_url") or external_url
        db.update_service(service_id, wan_url=new_wan_url)

        return {
            "ok": True,
            "msg": f"已成功为「{service.get('name')}」在 Lucky 主规则「{res.get('main_rule_name')}」下添加子规则！",
            "external_url": new_wan_url,
            "main_rule_key": res.get("main_rule_key"),
        }
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)


@app.post("/api/lucky/subrule/update")
async def update_lucky_subrule_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    """在 Lucky 主规则下修改已有子规则 (支持修改外部域名/地址并即时回读校验)"""
    body = await request.json()
    service_id = body.get("service_id")
    new_external_url = (body.get("new_external_url") or body.get("external_url") or "").strip()
    old_external_url = (body.get("old_external_url") or "").strip()
    main_rule_key = body.get("main_rule_key")
    sub_rule_key = body.get("sub_rule_key")

    if not service_id:
        return JSONResponse({"ok": False, "error": "缺少 service_id 参数"}, status_code=400)
    if not new_external_url:
        return JSONResponse({"ok": False, "error": "新外部地址或域名不能为空"}, status_code=400)

    service = db.get_service(service_id)
    if not service:
        all_s = db.get_all_services()
        service = next((s for s in all_s if str(s.get("id")) == str(service_id)), None)
    if not service:
        return JSONResponse({"ok": False, "error": f"服务卡片不存在 (ID: {service_id})"}, status_code=404)

    cfg = db.get_config("lucky", {})
    if not cfg.get("url"):
        return JSONResponse({"ok": False, "error": "尚未配置 Lucky 服务地址"}, status_code=400)

    nas_ip = db.get_config("nas_ip", "") or "127.0.0.1"
    target_url = service.get("url", "").strip()
    if not target_url:
        port = service.get("port")
        if port:
            target_url = f"http://{nas_ip}:{port}"
        else:
            target_url = f"http://{nas_ip}"

    client = LuckyClient(
        url=cfg.get("url", ""),
        auth_type=cfg.get("auth_type", "login"),
        account=cfg.get("account", "666"),
        password=cfg.get("password", "666"),
        open_token=cfg.get("open_token", ""),
    )

    try:
        res = await client.update_subrule_in_main_rule(
            service_name=service.get("name", "未命名服务"),
            new_domain_or_url=new_external_url,
            target_url=target_url,
            old_domain=old_external_url or service.get("wan_url"),
            sub_rule_key=sub_rule_key,
            main_rule_key=main_rule_key,
        )
        new_wan_url = res.get("external_url") or new_external_url
        db.update_service(service_id, wan_url=new_wan_url)

        return {
            "ok": True,
            "msg": f"已成功为「{service.get('name')}」更新 Lucky 子规则，外部地址更新为: {new_wan_url}",
            "external_url": new_wan_url,
            "main_rule_key": res.get("main_rule_key"),
            "sub_rule_key": res.get("sub_rule_key"),
        }
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)


@app.post("/api/lucky/apply")
async def apply_lucky_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    """将 Lucky 外部地址应用到服务卡片中 (更新 wan_url)"""
    body = await request.json()
    apply_all = body.get("apply_all", False)
    single_id = body.get("service_id")
    single_url = body.get("wan_url")

    services = db.get_all_services()

    if single_id:
        db.update_service(single_id, wan_url=single_url or "")
        return {"ok": True, "msg": "已更新该卡片外网访问地址"}

    if apply_all:
        cfg = db.get_config("lucky", {})
        client = LuckyClient(
            url=cfg.get("url", ""),
            auth_type=cfg.get("auth_type", "login"),
            account=cfg.get("account", "666"),
            password=cfg.get("password", "666"),
            open_token=cfg.get("open_token", ""),
        )
        try:
            rules = await client.fetch_rules()
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"拉取 Lucky 规则失败: {e}"}, status_code=502)

        nas_ip = db.get_config("nas_ip", "")
        matched = match_services_with_lucky(services, rules, nas_ip=nas_ip)
        applied_count = 0
        for m in matched:
            if m.get("matched") and m.get("lucky_url"):
                db.update_service(m["id"], wan_url=m["lucky_url"])
                applied_count += 1

        return {"ok": True, "applied_count": applied_count, "msg": f"已将 {applied_count} 个服务卡片的外网地址更新为 Lucky 外部地址"}

    return {"ok": False, "error": "无效的请求参数"}


@app.get("/api/lucky/mappings")
async def get_lucky_mappings_endpoint():
    """轻量级提供服务卡片与 Lucky 外网映射字典 (供前端外网跳转自适应使用)"""
    cfg = db.get_config("lucky", {})
    if not cfg.get("enabled", False) or not cfg.get("url"):
        return {"ok": True, "mappings": {}}

    try:
        client = LuckyClient(
            url=cfg.get("url", ""),
            auth_type=cfg.get("auth_type", "login"),
            account=cfg.get("account", "666"),
            password=cfg.get("password", "666"),
            open_token=cfg.get("open_token", ""),
            timeout=3.0,
        )
        rules = await client.fetch_rules()
        services = db.get_all_services()
        nas_ip = db.get_config("nas_ip", "")
        matched = match_services_with_lucky(services, rules, nas_ip=nas_ip)
        mappings = {m["id"]: m["lucky_url"] for m in matched if m.get("matched") and m.get("lucky_url")}
        return {"ok": True, "mappings": mappings}
    except Exception:
        return {"ok": True, "mappings": {}}


# ── Services Management (CRUD) ──────────────────────────────────────

# 功能 3: 服务点击上报 (1秒防刷保护)
_hit_guard = {}

@app.post("/api/services/{sid}/hit")
async def service_hit_endpoint(sid: str, request: Request):
    ip = request.client.host if request.client else ""
    k = f"{ip}|{sid}"
    now = time.time()
    if now - _hit_guard.get(k, 0) < 1.0:
        return {"ok": True, "skipped": True}
    _hit_guard[k] = now
    db.record_service_hit(sid)
    svc = db.get_service(sid)
    return {"ok": True, "click_count": (svc.get("click_count") or 0) if svc else 0}


# O3: Favicon Binary Endpoint (7-day strong cache + immutable)
@app.get("/api/services/{sid}/favicon")
async def get_service_favicon(sid: str):
    svc = db.get_service(sid)
    if not svc or not svc.get("favicon"):
        raise HTTPException(status_code=404, detail="Favicon not found")
    fav = svc["favicon"]
    if fav.startswith("data:"):
        try:
            header, b64_data = fav.split(",", 1)
            ct = "image/x-icon"
            if ";" in header and ":" in header:
                ct = header.split(":", 1)[1].split(";", 1)[0]
            content = base64.b64decode(b64_data)
            return Response(
                content=content,
                media_type=ct,
                headers={"Cache-Control": "public, max-age=604800, immutable"}
            )
        except Exception:
            raise HTTPException(status_code=500, detail="Invalid favicon data")
    elif fav.startswith(("http://", "https://")):
        return RedirectResponse(fav)
    raise HTTPException(status_code=404, detail="Favicon not found")


FAVICON_INLINE_LIMIT = 4096


@app.api_route("/api/services", methods=["GET", "POST"])
async def handle_services(request: Request, action: str = Query(...)):
    if action == "list":
        # O4: 图标大于 4KB 转为 URL 按需拉取，减小列表体积 99%
        services = db.get_all_services()
        items = []
        for s in services:
            item = dict(s)
            fav = item.get("favicon") or ""
            if fav.startswith("data:"):
                if len(fav) > FAVICON_INLINE_LIMIT:
                    item["favicon"] = f"/api/services/{item['id']}/favicon"
            items.append(item)
        return {"items": items}

    # All mutating actions require active admin auth
    await require_auth(request)

    body = await request.json() if request.method == "POST" else {}

    if action == "toggle":
        db.update_service(body.get("id"), visible=int(body.get("visible", True)))
        return {"ok": True}

    if action == "update":
        sid = body.get("id")
        url_val = (body.get("url") or "").strip()
        port_val = body.get("port")
        proto_val = body.get("protocol") or "http"
        if url_val:
            _, p = parse_target_host_port(url_val)
            if p:
                port_val = p
            if url_val.startswith("https://"):
                proto_val = "https"
            elif url_val.startswith("http://"):
                proto_val = "http"

        # O4b: 图标防静默清空保护机制
        clear_favicon = bool(body.get("clear_favicon"))
        fav_input = body.get("favicon")
        if clear_favicon:
            favicon_val = ""
        elif fav_input:
            if fav_input.startswith(f"/api/services/{sid}/favicon"):
                favicon_val = None
            else:
                favicon_val = fav_input
        else:
            favicon_val = None

        open_mode_val = body.get("open_mode")
        if open_mode_val not in (None, "new_tab", "modal", "same_tab"):
            open_mode_val = "new_tab"

        updates = {
            "name": body.get("name"),
            "icon": body.get("icon", ""),
            "description": body.get("desc", body.get("description", "")),
            "url": url_val,
            "wan_url": body.get("wan_url", ""),
            "port": port_val,
            "protocol": proto_val,
            "stat_source": body.get("stat_source", ""),
            "category": body.get("category"),
            "open_mode": open_mode_val,
        }
        if favicon_val is not None:
            updates["favicon"] = favicon_val
        updates = {k: v for k, v in updates.items() if v is not None}
        db.update_service(sid, **updates)
        return {"ok": True}

    if action == "delete":
        db.delete_service(body.get("id"))
        return {"ok": True}

    if action == "batch_delete":
        ids = body.get("ids", [])
        db.delete_services_batch(ids)
        return {"ok": True, "count": len(ids)}

    if action == "batch_category":
        ids = body.get("ids", [])
        new_cat = (body.get("category") or "自定义").strip()
        count = db.update_services_category(ids, new_cat)
        return {"ok": True, "count": count, "category": new_cat}

    if action == "rename_category":
        old_cat = (body.get("old_category") or "").strip()
        new_cat = (body.get("new_category") or "自定义").strip()
        count = db.rename_category(old_cat, new_cat)
        return {"ok": True, "count": count, "new_category": new_cat}

    if action == "auto_categorize":
        ids = body.get("ids")
        only_uncategorized = bool(body.get("only_uncategorized", False))
        services = db.get_all_services()

        def infer_category(s):
            text = f"{s.get('name', '')} {s.get('description', '')} {s.get('url', '')}".lower()
            if any(k in text for k in ["音乐", "music", "fnos", "飞牛", "plex", "emby", "jellyfin", "navidrome", "audiobook", "moviepilot", "bilibili", "youtube", "影视", "视频", "电影", "电视剧", "动漫", "iptv", "live", "tv", "stream"]):
                return "影视媒体"
            if any(k in text for k in ["qbittorrent", "transmission", "aria2", "qb", "tr", "thunder", "迅雷", "115", "baidunetdisk", "alist", "pikpak", "fileball", "下载", "bt", "pt", "种子", "tracker", "download", "网盘"]):
                return "下载传输"
            if any(k in text for k in ["pve", "proxmox", "ikuai", "openwrt", "router", "路由", "lucky", "portainer", "docker", "npm", "nginx", "easynvr", "nvr", "1panel", "ssh", "shell", "git", "gitea", "frp", "wireguard", "tailscale", "zerotier", "v2ray", "clash", "青龙", "监控", "运维", "管理", "仪表盘"]):
                return "开发运维"
            if any(k in text for k in ["homeassistant", "home assistant", "hass", "vaultwarden", "bitwarden", "sun-panel", "homepage", "dashy", "notion", "affine", "memos", "wiki", "calendar", "密码", "便签", "笔记", "工具", "办公"]):
                return "工具应用"
            if any(k in text for k in ["calibre", "kavita", "komga", "reader", "book", "小说", "漫画", "电子书", "阅读", "书"]):
                return "教育阅读"
            return None

        updated_count = 0
        changes = []
        for s in services:
            sid = s["id"]
            if ids and sid not in ids:
                continue
            cur_cat = (s.get("category") or "").strip()
            if only_uncategorized and cur_cat and cur_cat != "自定义":
                continue
            inferred = infer_category(s)
            if inferred and inferred != cur_cat:
                db.update_service(sid, category=inferred)
                updated_count += 1
                changes.append({"id": sid, "name": s.get("name"), "from": cur_cat, "to": inferred})

        return {"ok": True, "count": updated_count, "changes": changes}

    if action == "batch_fetch_icons":
        services = db.get_all_services()
        updated_count = 0
        target_ids = body.get("ids")  # if provided, only for those ids, else for all with URLs

        async def _fetch_one(s):
            nonlocal updated_count
            sid = s["id"]
            url = s.get("url", "").strip()
            if not url or not url.startswith(("http://", "https://")):
                return
            if target_ids and sid not in target_ids:
                return
            try:
                # Reuse meta probing logic
                parsed = urlparse(url)
                resp = await client.get(url, follow_redirects=True, timeout=5)
                html = resp.text[:40000]
                favicon_url = ""
                for pat in [
                    r'<link[^>]+rel=["\'](?:shortcut )?icon["\'][^>]+href=["\']([^"\']+)["\']',
                    r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\'](?:shortcut )?icon["\']',
                    r'<link[^>]+rel=["\']apple-touch-icon["\'][^>]+href=["\']([^"\']+)["\']',
                ]:
                    m = re.search(pat, html, re.IGNORECASE)
                    if m:
                        favicon_url = m.group(1)
                        break
                if not favicon_url:
                    favicon_url = "/favicon.ico"

                icon_data = ""
                if favicon_url.startswith("data:"):
                    icon_data = favicon_url
                else:
                    abs_icon = urljoin(url, favicon_url)
                    ir = await client.get(abs_icon, follow_redirects=True, timeout=3)
                    if ir.status_code == 200:
                        ct = ir.headers.get("content-type", "image/x-icon")
                        b64 = base64.b64encode(ir.content).decode()
                        icon_data = f"data:{ct};base64,{b64}"

                if icon_data:
                    db.update_service(sid, favicon=icon_data)
                    updated_count += 1
            except Exception:
                pass

        tasks = [_fetch_one(s) for s in services]
        await asyncio.gather(*tasks, return_exceptions=True)
        return {"ok": True, "updated": updated_count}

    if action == "add":
        count = db.count_services()
        url_val = (body.get("url") or "").strip()
        port_val = body.get("port") or 0
        proto_val = body.get("protocol") or "http"
        if url_val:
            _, p = parse_target_host_port(url_val)
            if p:
                port_val = p
            if url_val.startswith("https://"):
                proto_val = "https"
            elif url_val.startswith("http://"):
                proto_val = "http"

        open_mode_val = body.get("open_mode") or "new_tab"
        if open_mode_val not in ("new_tab", "modal", "same_tab"):
            open_mode_val = "new_tab"

        new_item = {
            "id": str(uuid.uuid4()),
            "port": port_val,
            "name": body.get("name", ""),
            "category": body.get("category", "自定义"),
            "protocol": proto_val,
            "icon": body.get("icon", "🔧"),
            "description": body.get("desc", body.get("description", "")),
            "url": url_val,
            "wan_url": body.get("wan_url", ""),
            "favicon": body.get("favicon", ""),
            "stat_source": body.get("stat_source", ""),
            "open_mode": open_mode_val,
            "visible": 1,
            "sort_order": count,
        }
        db.add_service(new_item)
        return {"ok": True, "id": new_item["id"]}

    if action == "reorder":
        order_map = {o["id"]: o["sort_order"] for o in body.get("order", [])}
        db.reorder_services(order_map)
        return {"ok": True}

    if action == "import":
        existing_ports = db.get_service_ports()
        count = db.count_services()
        added, skipped = 0, 0
        for item in body.get("services", []):
            if item.get("port") in existing_ports:
                skipped += 1
                continue
            db.add_service({
                "id": str(uuid.uuid4()),
                "port": item["port"],
                "name": item.get("name", ""),
                "category": item.get("category", "自定义"),
                "protocol": item.get("protocol", "http"),
                "icon": item.get("icon", "🔧"),
                "description": item.get("desc", item.get("description", "")),
                "url": item.get("url", ""),
                "wan_url": item.get("wan_url", ""),
                "favicon": item.get("favicon", ""),
                "visible": 1,
                "sort_order": count + added,
            })
            existing_ports.add(item["port"])
            added += 1
        return {"ok": True, "added": added, "skipped": skipped}

    if action == "seed":
        from main_defaults import DEFAULT_SERVICES
        existing_ports = db.get_service_ports()
        count = db.count_services()
        added = 0
        for s in DEFAULT_SERVICES:
            if s["port"] in existing_ports:
                continue
            db.add_service({
                "id": str(uuid.uuid4()),
                "port": s["port"],
                "name": s["name"],
                "category": s["category"],
                "protocol": s["protocol"],
                "icon": s["icon"],
                "description": s["description"],
                "url": s["url"],
                "favicon": "",
                "visible": 1,
                "sort_order": count + added,
            })
            existing_ports.add(s["port"])
            added += 1
        return {"ok": True, "count": added}

    return JSONResponse({"error": "unknown action"}, status_code=400)


# ── Notes / Todo API (功能 8: 便签待办) ────────────────────────────────

@app.get("/api/notes")
async def list_notes_endpoint():
    return {"items": db.get_all_notes()}


@app.post("/api/notes")
async def create_note_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    nid = str(uuid.uuid4())
    content = str(body.get("content", "")).strip()
    color = str(body.get("color", "")).strip()
    db.add_note(nid, content, color)
    return {"ok": True, "id": nid}


@app.post("/api/notes/{nid}")
async def update_note_endpoint(nid: str, request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    db.update_note(
        nid,
        **{k: v for k, v in body.items() if k in ("content", "done", "pinned", "color", "sort_order")}
    )
    return {"ok": True}


@app.delete("/api/notes/{nid}")
async def delete_note_endpoint(nid: str, request: Request, _auth: dict = Depends(require_auth)):
    db.delete_note(nid)
    return {"ok": True}


# ── RSS Feeds Subscription API (RSS 订阅阅读) ─────────────────────────

_rss_cache: dict[str, dict] = {}
RSS_CACHE_TTL = 300


def _local_tag(tag: str) -> str:
    if not tag:
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1].lower()
    return tag.lower()


def _strip_html(raw: str, max_len: int = 160) -> str:
    if not raw:
        return ""
    text = html_lib.unescape(raw)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[:max_len].rstrip() + "..."
    return text


def _parse_rss_time(raw: str) -> tuple[int, str]:
    s = (raw or "").strip()
    if not s:
        return 0, ""
    dt = None
    try:
        dt = parsedate_to_datetime(s)
    except Exception:
        pass
    if dt is None:
        try:
            iso = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso)
        except Exception:
            pass
    if dt is None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d"):
            try:
                dt = datetime.strptime(s[:19], fmt)
                break
            except Exception:
                continue
    if dt is None:
        return 0, s[:16]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = int(dt.timestamp())
    local_dt = dt.astimezone()
    return ts, local_dt.strftime("%m-%d %H:%M")


def _child_text(elem: ET.Element, names: tuple[str, ...]) -> str:
    for child in elem:
        lt = _local_tag(child.tag)
        if lt in names:
            txt = "".join(child.itertext()).strip()
            if txt:
                return txt
    return ""


def _parse_feed_bytes(raw_bytes: bytes, feed_url: str, custom_title: str = "") -> tuple[str, list[dict]]:
    text_data = raw_bytes.decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n")
    channel_title = custom_title.strip()
    items: list[dict] = []

    # 1. 尝试 JSON Feed 兼容
    if text_data.startswith("{"):
        j = json.loads(text_data)
        if not channel_title:
            channel_title = str(j.get("title") or "").strip()
        for it in (j.get("items") or [])[:40]:
            pub_raw = str(it.get("date_published") or it.get("date_modified") or "")
            ts, pub_fmt = _parse_rss_time(pub_raw)
            link = str(it.get("url") or it.get("external_url") or "").strip()
            if link and not link.startswith(("http://", "https://")):
                link = urljoin(feed_url, link)
            summary = _strip_html(str(it.get("summary") or it.get("content_text") or it.get("content_html") or ""))
            items.append({
                "title": _strip_html(str(it.get("title") or "无标题"), 200),
                "link": link,
                "summary": summary,
                "published_ts": ts,
                "published_at": pub_fmt,
            })
        return channel_title or urlparse(feed_url).netloc, items

    # 2. XML (RSS 2.0 / RSS 1.0 RDF / Atom)
    safe_xml = re.sub(r"<!DOCTYPE[^>]*>|<!ENTITY[^>]*>", "", text_data, flags=re.I)
    root = ET.fromstring(safe_xml)
    root_tag = _local_tag(root.tag)

    if root_tag == "feed":
        # Atom 格式
        if not channel_title:
            channel_title = _strip_html(_child_text(root, ("title",)), 80)
        for entry in root:
            if _local_tag(entry.tag) != "entry":
                continue
            title = _strip_html(_child_text(entry, ("title",)), 200) or "无标题"
            link = ""
            for child in entry:
                if _local_tag(child.tag) == "link":
                    href = (child.attrib.get("href") or "").strip()
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    if href and (rel == "alternate" or not link):
                        link = href
                        if rel == "alternate":
                            break
            if link and not link.startswith(("http://", "https://")):
                link = urljoin(feed_url, link)
            pub_raw = _child_text(entry, ("published", "updated", "date"))
            ts, pub_fmt = _parse_rss_time(pub_raw)
            summary = _strip_html(_child_text(entry, ("summary", "content", "description")))
            items.append({
                "title": title,
                "link": link,
                "summary": summary,
                "published_ts": ts,
                "published_at": pub_fmt,
            })
    else:
        # RSS 2.0 (<rss><channel>) 或 RDF (<rdf:RDF>)
        channel = None
        for child in root:
            if _local_tag(child.tag) == "channel":
                channel = child
                break
        if channel is not None and not channel_title:
            channel_title = _strip_html(_child_text(channel, ("title",)), 80)

        item_nodes = []
        if channel is not None:
            item_nodes.extend([c for c in channel if _local_tag(c.tag) == "item"])
        if not item_nodes:
            item_nodes.extend([c for c in root if _local_tag(c.tag) == "item"])

        for node in item_nodes[:50]:
            title = _strip_html(_child_text(node, ("title",)), 200) or "无标题"
            link = _child_text(node, ("link", "guid")).strip()
            if link and not link.startswith(("http://", "https://")):
                link = urljoin(feed_url, link)
            pub_raw = _child_text(node, ("pubdate", "date", "published", "updated"))
            ts, pub_fmt = _parse_rss_time(pub_raw)
            summary = _strip_html(_child_text(node, ("description", "encoded", "summary", "content")))
            items.append({
                "title": title,
                "link": link,
                "summary": summary,
                "published_ts": ts,
                "published_at": pub_fmt,
            })

    return channel_title or urlparse(feed_url).netloc, items[:40]


async def _fetch_single_rss_feed(feed: dict, force_refresh: bool = False) -> dict:
    fid = feed["id"]
    url = (feed.get("url") or "").strip()
    custom_title = (feed.get("title") or "").strip()
    now = time.time()

    cached = _rss_cache.get(fid)
    if (
        not force_refresh
        and cached
        and cached.get("url") == url
        and now - cached.get("ts", 0) < RSS_CACHE_TTL
    ):
        # 使用用户最新标题覆盖显示
        eff_title = custom_title or cached.get("channel_title") or urlparse(url).netloc
        items = [dict(it, feed_id=fid, feed_title=eff_title) for it in cached.get("items", [])]
        return {
            "feed_id": fid,
            "channel_title": eff_title,
            "items": items,
            "error": cached.get("error"),
        }

    try:
        safe_url = validate_proxy_url(url, allow_private=True)
        async with httpx.AsyncClient(
            timeout=10.0,
            verify=False,
            follow_redirects=True,
            headers={
                "User-Agent": f"nas-stats/{__version__} RSS-Reader",
                "Accept": "application/rss+xml, application/atom+xml, application/xml, application/json, text/xml;q=0.9, */*;q=0.8",
            },
        ) as cli:
            resp = await cli.get(safe_url)
            resp.raise_for_status()
            detected_title, parsed_items = _parse_feed_bytes(resp.content, safe_url, "")
            if not custom_title and detected_title:
                db.update_rss_feed(fid, title=detected_title)
            eff_title = custom_title or detected_title or urlparse(safe_url).netloc
            _rss_cache[fid] = {
                "ts": now,
                "url": url,
                "channel_title": detected_title,
                "items": parsed_items,
                "error": None,
            }
            return {
                "feed_id": fid,
                "channel_title": eff_title,
                "items": [dict(it, feed_id=fid, feed_title=eff_title) for it in parsed_items],
                "error": None,
            }
    except Exception as exc:
        err_msg = str(exc) or "拉取失败"
        if cached and cached.get("items"):
            eff_title = custom_title or cached.get("channel_title") or urlparse(url).netloc
            return {
                "feed_id": fid,
                "channel_title": eff_title,
                "items": [dict(it, feed_id=fid, feed_title=eff_title) for it in cached["items"]],
                "error": err_msg,
            }
        return {
            "feed_id": fid,
            "channel_title": custom_title or urlparse(url).netloc,
            "items": [],
            "error": err_msg,
        }


@app.get("/api/rss/feeds")
async def list_rss_feeds_endpoint():
    return {"items": db.get_all_rss_feeds()}


@app.post("/api/rss/feeds")
async def create_rss_feed_endpoint(request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    raw_url = str(body.get("url") or "").strip()
    safe_url = validate_proxy_url(raw_url, allow_private=True)
    title = str(body.get("title") or "").strip()
    fid = str(uuid.uuid4())
    feeds = db.get_all_rss_feeds()
    db.add_rss_feed(fid, title, safe_url, sort_order=len(feeds))
    _rss_cache.pop(fid, None)

    feed_obj = db.get_rss_feed(fid)
    res = await _fetch_single_rss_feed(feed_obj, force_refresh=True)
    updated_feed = db.get_rss_feed(fid)
    return {
        "ok": True,
        "id": fid,
        "feed": updated_feed,
        "fetched_count": len(res.get("items", [])),
        "error": res.get("error"),
    }


@app.post("/api/rss/feeds/{fid}")
async def update_rss_feed_endpoint(fid: str, request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    updates = {}
    if "title" in body:
        updates["title"] = str(body["title"] or "").strip()
    if "url" in body:
        updates["url"] = validate_proxy_url(str(body["url"] or "").strip(), allow_private=True)
    if "enabled" in body:
        updates["enabled"] = int(bool(body["enabled"]))
    if "sort_order" in body:
        updates["sort_order"] = int(body["sort_order"])
    if updates:
        db.update_rss_feed(fid, **updates)
        _rss_cache.pop(fid, None)
    return {"ok": True}


@app.delete("/api/rss/feeds/{fid}")
async def delete_rss_feed_endpoint(fid: str, request: Request, _auth: dict = Depends(require_auth)):
    db.delete_rss_feed(fid)
    _rss_cache.pop(fid, None)
    return {"ok": True}


@app.get("/api/rss/items")
async def list_rss_items_endpoint(feed_id: str = "all", refresh: bool = False):
    feeds = db.get_all_rss_feeds()
    if feed_id and feed_id != "all":
        target_feeds = [f for f in feeds if f["id"] == feed_id]
    else:
        target_feeds = [f for f in feeds if f.get("enabled", 1)]

    if not target_feeds:
        return {"ok": True, "feeds": feeds, "items": [], "errors": {}}

    results = await asyncio.gather(*[_fetch_single_rss_feed(f, force_refresh=refresh) for f in target_feeds])
    all_items: list[dict] = []
    errors: dict[str, str] = {}
    for r in results:
        all_items.extend(r.get("items") or [])
        if r.get("error"):
            errors[r["feed_id"]] = r["error"]

    all_items.sort(key=lambda x: x.get("published_ts", 0), reverse=True)
    return {
        "ok": True,
        "feeds": db.get_all_rss_feeds(),
        "items": all_items[:120],
        "errors": errors,
    }


# ── Discovery & Scans ───────────────────────────────────────────────

KNOWN_SERVICES = {
    # 基础协议与远程管理
    21: ("FTP 文件服务", "📁", "tcp"),
    22: ("SSH 终端服务", "🔒", "tcp"),
    23: ("Telnet", "🖥️", "tcp"),
    25: ("SMTP 邮件服务", "📧", "tcp"),
    53: ("DNS 域名解析", "🌐", "tcp"),
    80: ("HTTP 网站服务", "🌐", "http"),
    81: ("Nginx 代理", "🌐", "http"),
    88: ("Heimdall 导航", "🏠", "http"),
    110: ("POP3 邮件接收", "📧", "tcp"),
    135: ("RPC 远程调用", "🖥️", "tcp"),
    139: ("NetBIOS 文件共享", "📂", "tcp"),
    143: ("IMAP 邮件服务", "📧", "tcp"),
    443: ("HTTPS 安全网站", "🔒", "https"),
    444: ("Heimdall (HTTPS)", "🏠", "https"),
    445: ("SMB 文件共享", "📂", "tcp"),
    548: ("AFP 苹果文件共享", "📂", "tcp"),
    631: ("CUPS 打印服务", "🖨️", "http"),
    873: ("rsync 数据同步", "🔄", "tcp"),
    993: ("IMAPS 加密邮件", "📧", "tcp"),
    995: ("POP3S 加密邮件", "📧", "tcp"),
    1080: ("Socks 代理服务", "🛡️", "tcp"),
    1433: ("MSSQL 数据库", "🗄️", "tcp"),
    1521: ("Oracle 数据库", "🗄️", "tcp"),
    1880: ("Node-RED 自动化", "🔧", "http"),
    1883: ("MQTT 物联网消息", "📡", "tcp"),
    2049: ("NFS 网络文件共享", "📂", "tcp"),
    2375: ("Docker 引擎 API", "🐳", "http"),
    2376: ("Docker TLS API", "🐳", "tcp"),
    2829: ("Nginx 欢迎页", "🌐", "http"),
    3000: ("MoviePilot / 前端", "🎥", "http"),
    3001: ("Uptime Kuma / API", "📊", "http"),
    3003: ("天翼云盘转存", "☁️", "http"),
    3004: ("Vertex PT 管理", "🔄", "http"),
    3006: ("PanSou 盘搜", "🔍", "http"),
    3009: ("在线电视直播", "📡", "http"),
    3011: ("Uptime Kuma 监控", "📊", "http"),
    3012: ("AI 智能错题本", "❌", "http"),
    3018: ("字幕助手", "💬", "http"),
    3019: ("Ting Reader 有声书", "🔊", "http"),
    3020: ("在线音乐播放器", "🐟", "http"),
    3024: ("IPTV 控制中心", "📺", "http"),
    3027: ("字幕助手 (备)", "💬", "http"),
    3028: ("Vigil 镜像监控", "👁️", "http"),
    3029: ("MoonTV 影视", "🌙", "http"),
    3031: ("WorkBuddy 用量看板", "📈", "http"),
    3128: ("Squid 代理", "🌐", "tcp"),
    3242: ("Web 应用", "🌐", "http"),
    3306: ("MySQL 数据库", "🗄️", "tcp"),
    3307: ("MySQL 备用", "🗄️", "tcp"),
    3389: ("Windows 远程桌面 RDP", "🖥️", "tcp"),
    4000: ("Halo / Hexo 博客", "📝", "http"),
    4040: ("Subsonic 音频流", "🎵", "http"),
    4443: ("HTTPS 应用", "🔒", "https"),
    4533: ("Navidrome 音乐服务器", "🎵", "http"),
    45849: ("Go2RTC 视频流转发", "📹", "http"),
    5000: ("群晖 DSM / Web 应用", "🌐", "http"),
    5001: ("群晖 DSM (HTTPS)", "🔒", "https"),
    5005: ("WebDAV / Python App", "🐍", "http"),
    5006: ("WebDAV (HTTPS)", "🔒", "https"),
    5055: ("Overseerr 影视订阅", "🎬", "http"),
    5080: ("Web 视频/流媒体", "🌐", "http"),
    5212: ("Cloudreve 自建云盘", "☁️", "http"),
    5230: ("Memos 自托管备忘录", "🗒️", "http"),
    5244: ("Alist 网盘聚合列表", "📁", "http"),
    5245: ("Alist 备用端口", "📁", "http"),
    5432: ("PostgreSQL 数据库", "🗄️", "tcp"),
    5601: ("Kibana 可视化平台", "📊", "http"),
    5678: ("n8n 自动化工作流", "⚡", "http"),
    5700: ("青龙自动化面板", "🐉", "http"),
    5800: ("JDownloader / VNC Web", "📥", "http"),
    5888: ("飞牛 fnOS 系统面板", "🐂", "http"),
    5889: ("飞牛 fnOS (HTTPS)", "🐂", "https"),
    5900: ("VNC 远程桌面", "🖥️", "tcp"),
    5901: ("VNC 远程桌面", "🖥️", "tcp"),
    6379: ("Redis 内存数据库", "⚡", "tcp"),
    6598: ("Web 应用", "🌐", "http"),
    6690: ("Synology Drive 同步", "📂", "tcp"),
    6767: ("BaiduPCS-Go 百度网盘", "📁", "http"),
    6800: ("Aria2 下载 RPC", "📥", "http"),
    6881: ("BitTorrent 传入", "📥", "tcp"),
    7000: ("Lucky / frp 反向代理", "🍀", "https"),
    7500: ("frp 管理面板", "📡", "http"),
    7860: ("Stable Diffusion / Gradio", "🎨", "http"),
    7878: ("Radarr 电影管理", "🎬", "http"),
    7890: ("Clash 代理服务", "🛡️", "http"),
    8000: ("Web 应用服务", "🌐", "http"),
    8005: ("飞牛影视原生应用", "🎞️", "http"),
    8006: ("Proxmox VE 虚拟化", "🖥️", "https"),
    8008: ("Web 媒体应用", "🌐", "http"),
    8010: ("Web 应用", "🌐", "http"),
    8020: ("Web 应用", "🌐", "http"),
    8024: ("Python Web 应用", "🐍", "http"),
    8080: ("通用 Web 代理 / 容器", "🌐", "http"),
    8081: ("Web 应用", "🌐", "http"),
    8082: ("轻阅读 / Web 应用", "📖", "http"),
    8083: ("轻课堂 / HTTPS 应用", "🎓", "https"),
    8085: ("qBittorrent 下载器", "⬇️", "http"),
    8086: ("InfluxDB 时序数据库", "📈", "http"),
    8087: ("Web 应用", "🌐", "http"),
    8088: ("Web 应用", "🌐", "http"),
    8089: ("Web 应用", "🌐", "http"),
    8090: ("talebook 电子图书馆", "📚", "http"),
    8091: ("Web 应用", "🌐", "http"),
    8095: ("Web 应用", "🌐", "http"),
    8096: ("Jellyfin / Emby 媒体库", "📺", "http"),
    8099: ("SQMusic 音乐播放器", "🎵", "http"),
    8112: ("Deluge BT 下载器", "📥", "http"),
    8123: ("Home Assistant 智能家居", "🏠", "http"),
    8181: ("Web 应用", "🌐", "http"),
    8191: ("Flaresolverr 验证码绕过", "🛡️", "http"),
    8200: ("Vault 密钥管理", "🔒", "http"),
    8222: ("Web 应用", "🌐", "http"),
    8282: ("1Panel 运维面板备用", "🛠️", "http"),
    8334: ("Web 应用", "🌐", "http"),
    8384: ("Syncthing 文件同步", "🔄", "http"),
    8443: ("Lucky / HTTPS 反向代理", "🍀", "https"),
    8448: ("Matrix 通信服务", "💬", "https"),
    8501: ("Streamlit 仪表盘", "📊", "http"),
    8554: ("RTSP 监控视频流", "📹", "tcp"),
    8686: ("Lidarr 音乐管理", "🎵", "http"),
    8689: ("Leelaa Playlist 播放列表", "📋", "http"),
    8787: ("GalaxyJAV / Readarr", "🌌", "http"),
    8848: ("Nacos 配置中心", "⚙️", "http"),
    8880: ("Web 代理端口", "🌐", "http"),
    8888: ("1Panel / 宝塔 / Jupyter", "🛠️", "http"),
    8901: ("个人网址收藏夹", "🔖", "http"),
    8920: ("Jellyfin / Emby (HTTPS)", "📺", "https"),
    8923: ("QD 自动签到框架", "✅", "http"),
    8980: ("NAS Stats 仪表盘", "🖥️", "http"),
    8989: ("Sonarr 剧集自动化", "📺", "http"),
    9000: ("Portainer 容器 / MinIO", "🐳", "http"),
    9001: ("MinIO 控制台", "🗄️", "http"),
    9002: ("Web 应用", "🌐", "http"),
    9090: ("hlink / Prometheus", "🔗", "http"),
    9091: ("Transmission 下载管理", "📥", "http"),
    9100: ("Node Exporter 监控探针", "📊", "http"),
    9117: ("Prowlarr / Jackett 索引器", "🔍", "http"),
    9200: ("Elasticsearch 搜索引擎", "🔍", "http"),
    9280: ("WizNote 为知笔记", "📝", "http"),
    9443: ("Portainer (HTTPS)", "🔒", "https"),
    9696: ("Prowlarr 聚合索引器", "🔍", "http"),
    9980: ("TVHeadend 电视直播", "📺", "http"),
    9990: ("飞牛桌面管理工具", "🖥️", "http"),
    9999: ("Web 应用 / Remux", "🌐", "http"),
    10000: ("EasyNVR 监控 / Webmin", "📹", "http"),
    10050: ("Zabbix 监控客户端", "📊", "tcp"),
    10086: ("1Panel 现代化服务器面板", "🛠️", "http"),
    10101: ("Web 应用", "🌐", "http"),
    10789: ("BestNav 飞牛导航页", "🧭", "http"),
    10808: ("代理客户端 SOCKS/HTTP", "🛡️", "tcp"),
    10809: ("代理客户端 HTTP", "🛡️", "tcp"),
    11434: ("Ollama 本地 AI 大模型", "🦙", "http"),
    13378: ("Audiobookshelf 有声书", "🎧", "http"),
    14000: ("Web 应用", "🌐", "http"),
    18080: ("Web 代理端口", "🌐", "http"),
    18090: ("phpMyAdmin 数据库管理", "🗄️", "http"),
    18230: ("FnMessageBot 飞牛机器人", "🤖", "http"),
    18787: ("IYUUPlus 辅种利器", "📨", "http"),
    19999: ("Netdata 系统实时监控", "📊", "http"),
    27017: ("MongoDB 数据库", "🍃", "tcp"),
    28017: ("MongoDB Web 监控", "🍃", "http"),
    32400: ("Plex 媒体中心", "▶️", "http"),
    45849: ("Go2RTC 视频转发", "📹", "http"),
    49152: ("UPnP 局域网服务", "🔗", "tcp"),
    49153: ("UPnP 服务", "🔗", "tcp"),
    49154: ("UPnP 服务", "🔗", "tcp"),
    51413: ("Transmission BT 传入", "⬇️", "tcp"),
    51414: ("BT 传入端口", "⬇️", "tcp"),
    51415: ("BT 传入端口", "⬇️", "tcp"),
    61208: ("Glances 系统监控", "📊", "http"),
}

CORE_SCAN_PORTS = sorted(list(set(
    list(KNOWN_SERVICES.keys()) +
    [
        80, 81, 82, 83, 84, 85, 86, 87, 88, 89,
        443, 444, 445, 446, 447, 448,
        *list(range(3000, 3051)),
        *list(range(5000, 5021)),
        *list(range(5880, 5896)),
        *list(range(8000, 8026)),
        *list(range(8080, 8111)),
        *list(range(8880, 8896)),
        *list(range(8980, 8996)),
        *list(range(9000, 9021)),
        *list(range(9090, 9106)),
        *list(range(10000, 10021)),
        *list(range(18080, 18101)),
    ]
)))


def parse_port_specs(spec: str) -> list[int]:
    """Parse ports spec like '80,443,5000-5010,8080-8090' into sorted unique list."""
    ports = set()
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            try:
                start, end = part.split("-", 1)
                s_int, e_int = int(start.strip()), int(end.strip())
                if s_int > e_int:
                    s_int, e_int = e_int, s_int
                s_int = max(1, s_int)
                e_int = min(65535, e_int)
                for p in range(s_int, e_int + 1):
                    ports.add(p)
                    if len(ports) >= 10000:
                        break
            except Exception:
                pass
        else:
            try:
                p_int = int(part)
                if 1 <= p_int <= 65535:
                    ports.add(p_int)
            except Exception:
                pass
        if len(ports) >= 10000:
            break
    return sorted(ports)


async def _probe_port(ip: str, port: int, sem: asyncio.Semaphore) -> int | None:
    async with sem:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout=0.6)
            w.close()
            await w.wait_closed()
            return port
        except Exception:
            return None


async def _probe_web_service(ip: str, port: int, client: httpx.AsyncClient | None) -> dict:
    http_client = client if (client and not client.is_closed) else httpx.AsyncClient(timeout=4, verify=False, follow_redirects=True)
    is_likely_ssl = port in (443, 444, 5001, 5889, 7000, 8006, 8083, 8443, 8920, 9443)
    proto_order = ["https", "http"] if is_likely_ssl else ["http", "https"]

    for proto in proto_order:
        url = f"{proto}://{ip}:{port}"
        try:
            resp = await http_client.get(url, follow_redirects=True, timeout=3.5)
            if proto == "http" and resp.status_code == 400 and ("HTTPS" in resp.text or "SSL" in resp.text):
                continue

            html = resp.text[:40000]
            title = ""
            m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
            if m:
                title = html_lib.unescape(m.group(1).strip())

            favicon_url = ""
            for pat in [
                r'<link[^>]+rel=["\'](?:shortcut )?icon["\'][^>]+href=["\']([^"\']+)["\']',
                r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\'](?:shortcut )?icon["\']',
                r'<link[^>]+rel=["\']apple-touch-icon["\'][^>]+href=["\']([^"\']+)["\']',
                r'<link[^>]+rel=["\']icon["\'][^>]+href=["\']([^"\']+)["\']',
            ]:
                fm = re.search(pat, html, re.IGNORECASE)
                if fm:
                    favicon_url = fm.group(1)
                    break
            if not favicon_url:
                favicon_url = "/favicon.ico"

            favicon = ""
            if favicon_url.startswith("data:"):
                favicon = favicon_url
            else:
                abs_icon = urljoin(url, favicon_url)
                try:
                    ir = await http_client.get(abs_icon, follow_redirects=True, timeout=2.5)
                    if ir.status_code == 200:
                        ct = ir.headers.get("content-type", "image/x-icon")
                        b64 = base64.b64encode(ir.content).decode()
                        favicon = f"data:{ct};base64,{b64}"
                except Exception:
                    pass

            return {
                "is_web": True,
                "protocol": proto,
                "title": title,
                "favicon": favicon,
                "url": url
            }
        except Exception:
            continue

    return {
        "is_web": False,
        "protocol": "tcp",
        "title": "",
        "favicon": "",
        "url": ""
    }


@app.get("/api/scan-nas")
async def scan_nas(
    request: Request,
    ip: str = Query("", description="Target IP to scan"),
    mode: str = Query("core", description="Scan mode: core, range, custom"),
    ports: str = Query("", description="Custom port list or range, e.g. 1-10000"),
    _auth: dict = Depends(require_auth)
):
    target_ip = (ip or "").strip()
    if not target_ip:
        target_ip = db.get_config("nas_ip", "")
    if not target_ip:
        client_host = request.headers.get("host", "").split(":")[0]
        target_ip = client_host if client_host and client_host not in ("localhost", "0.0.0.0") else "127.0.0.1"

    if target_ip and target_ip != "127.0.0.1":
        db.set_config("nas_ip", target_ip)

    if mode in ("range", "range10k") or ports:
        port_spec = ports or ("1-10000" if mode == "range10k" else "1-10000")
        ports_to_scan = parse_port_specs(port_spec)
        if not ports_to_scan:
            ports_to_scan = CORE_SCAN_PORTS
    else:
        ports_to_scan = CORE_SCAN_PORTS

    sem = asyncio.Semaphore(150)
    tasks = [_probe_port(target_ip, p, sem) for p in ports_to_scan]
    results = await asyncio.gather(*tasks)
    open_ports = [p for p in results if p is not None]

    existing_ports = db.get_service_ports()
    all_services = {s["port"]: s for s in db.get_all_services() if s.get("port")}

    web_tasks = [_probe_web_service(target_ip, p, client) for p in open_ports]
    web_results = await asyncio.gather(*web_tasks)

    discovered = []
    existing = []

    for port, web_info in zip(open_ports, web_results):
        known_info = KNOWN_SERVICES.get(port, (f"端口 {port} 服务", "🔧", "tcp"))
        known_name, known_icon, known_proto = known_info

        is_web = web_info["is_web"]
        proto = web_info["protocol"] if is_web else known_proto
        title = web_info["title"] or known_name
        favicon = web_info["favicon"]
        url = web_info["url"] if is_web else (f"{proto}://{target_ip}:{port}" if proto in ("http", "https") else "")
        icon = known_icon if not favicon else ""

        item = {
            "port": port,
            "name": title,
            "icon": icon or ("🌐" if is_web else "🔧"),
            "protocol": proto,
            "favicon": favicon,
            "url": url,
            "is_web": is_web,
            "already_exists": port in existing_ports
        }

        if port in existing_ports:
            existing_svc = all_services.get(port, {})
            item["existing_name"] = existing_svc.get("name", title)
            existing.append(item)
        else:
            discovered.append(item)

    return {
        "ok": True,
        "nas_ip": target_ip,
        "scanned_count": len(ports_to_scan),
        "open_ports": open_ports,
        "new_services": discovered,
        "existing_services": existing,
    }


@app.post("/api/fetch-meta")
async def fetch_meta(request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    url = body.get("url", "").strip()
    if not url:
        return JSONResponse({"error": "缺少 URL 地址"}, status_code=400)
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    url = validate_proxy_url(url, allow_private=True)

    http_client = client if (client and not client.is_closed) else httpx.AsyncClient(timeout=8, verify=False, follow_redirects=True)

    try:
        parsed = urlparse(url)
        port = parsed.port
        if not port:
            port = 443 if parsed.scheme == "https" else 80
        protocol = parsed.scheme

        resp = await http_client.get(url, follow_redirects=True, timeout=8)
        html = resp.text[:50000]

        title = ""
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        if m:
            title = html_lib.unescape(m.group(1).strip())
        if not title:
            title = parsed.hostname or ""

        favicon_url = ""
        for pat in [
            r'<link[^>]+rel=["\'](?:shortcut )?icon["\'][^>]+href=["\']([^"\']+)["\']',
            r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\'](?:shortcut )?icon["\']',
            r'<link[^>]+rel=["\']apple-touch-icon["\'][^>]+href=["\']([^"\']+)["\']',
            r'<link[^>]+rel=["\']icon["\'][^>]+href=["\']([^"\']+)["\']',
        ]:
            fm = re.search(pat, html, re.IGNORECASE)
            if fm:
                favicon_url = fm.group(1)
                break

        if not favicon_url:
            favicon_url = "/favicon.ico"

        icon_data = ""
        if favicon_url.startswith("data:"):
            icon_data = favicon_url
        else:
            abs_icon = urljoin(url, favicon_url)
            try:
                ir = await http_client.get(abs_icon, follow_redirects=True, timeout=5)
                if ir.status_code == 200:
                    ct = ir.headers.get("content-type", "image/x-icon")
                    b64 = base64.b64encode(ir.content).decode()
                    icon_data = f"data:{ct};base64,{b64}"
            except Exception:
                pass

        return {"ok": True, "title": title, "icon": icon_data, "port": port, "protocol": protocol}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/load-icon-url")
async def load_icon_url(request: Request, _auth: dict = Depends(require_auth)):
    body = await request.json()
    url = body.get("url", "").strip()
    if not url:
        return JSONResponse({"error": "请输入图标 URL"}, status_code=400)
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    url = validate_proxy_url(url, allow_private=False)

    http_client = client if (client and not client.is_closed) else httpx.AsyncClient(timeout=8, verify=False, follow_redirects=True)

    try:
        resp = await http_client.get(url, follow_redirects=True, timeout=8)
        if resp.status_code != 200:
            return JSONResponse({"error": f"获取失败 (HTTP {resp.status_code})"}, status_code=502)
        ct = resp.headers.get("content-type", "image/png")
        if not ct.startswith("image/"):
            return JSONResponse({"error": "只能加载图片资源"}, status_code=400)
        # Limit icon size to 5MB
        if len(resp.content) > 5 * 1024 * 1024:
            return JSONResponse({"error": "图片尺寸过大"}, status_code=413)
        b64 = base64.b64encode(resp.content).decode()
        return {"ok": True, "icon": f"data:{ct};base64,{b64}"}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


if __name__ == "__main__":
    import uvicorn
    p = db.get_config("port", 8980)
    uvicorn.run(app, host="0.0.0.0", port=p)
