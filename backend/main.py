"""
API del backend de Helio Strap.

Expone el snapshot de salud ya normalizado para el frontend:
    GET /api/snapshot     → HealthSnapshot (mismo shape que frontend/src/types.ts)
    GET /api/daily-brief  → brief del día (OpenAI o resumen local)
    GET /api/optimus/summary → resumen para el asistente (Bearer OPTIMUS_API_KEY)
    GET /api/health       → estado del servicio y de la conexión con Zepp

Fuente de datos según configuración (.env):
  - Si hay ZEPP_APP_TOKEN+ZEPP_USER_ID  → datos reales de la nube de Zepp.
  - Si hay ZEPP_EMAIL+ZEPP_PASSWORD     → login y datos reales.
  - Si no hay nada                       → snapshot demo (para cablear la UI).

`status` del snapshot: 'ok'; 'stale' (Zepp falló, se sirve el último bueno);
'offline' (Zepp falló sin dato previo, se sirven datos de ejemplo).
El caché vive en memoria: en serverless cada instancia tiene el suyo.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

from backend.optimus import PERIODS, build_summary
from backend.zepp.client import HuamiClient
from backend.zepp.demo import build_demo_snapshot
from backend.zepp.normalize import (
    build_snapshot,
    current_charge,
    extract_daily,
    recent_days,
    to_int,
    tz_offsets,
    workouts_by_date,
)

# Carga backend/.env sin importar desde dónde se ejecute. En Vercel no existe
# .env y las variables vienen del dashboard (load_dotenv no falla si no hay).
load_dotenv(Path(__file__).resolve().parent / ".env")

CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "900"))  # 15 min por defecto
FAILURE_TTL = 60  # tras un fallo, reintentar pronto
REFRESH_MIN_SECONDS = 30  # separación mínima entre refrescos forzados
AUTH_MAX_FAILURES = 10
AUTH_WINDOW_SECONDS = 300
ZEPP_WORKERS = 5  # peticiones simultáneas a Zepp
DAYS = 31  # historial en `week`: 30 días de referencia + hoy
logger = logging.getLogger(__name__)

app = FastAPI(title="Helio Strap API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:5174"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

_snapshot_lock = threading.Lock()
_cache: dict = {
    "data": None,
    "last_good": None,
    "expires_at": 0.0,
    "built_at": float("-inf"),
}
_brief_lock = threading.Lock()
_brief_cache: dict[str, dict] = {}  # idioma → {key, brief, at}
_auth_lock = threading.Lock()
_auth_failures: dict[str, list[float]] = {}  # IP → instantes de fallo


def _client() -> HuamiClient | None:
    token = os.getenv("ZEPP_APP_TOKEN")
    user_id = os.getenv("ZEPP_USER_ID")
    email = os.getenv("ZEPP_EMAIL")
    password = os.getenv("ZEPP_PASSWORD")
    api_host = os.getenv("ZEPP_API_HOST")
    if token and user_id:
        return HuamiClient(app_token=token, user_id=user_id, api_host=api_host)
    if email and password:
        return HuamiClient(email=email, password=password)
    return None


# Métricas propietarias → (clave, endpoint, eventType, subType, extractor)
# 'v2'   = /v2/users/me/events   ·   'user' = /users/{id}/events
# Códigos + parsing confirmados contra respuestas reales del Helio Strap.
_METRIC_EVENTS = [
    ("readiness", "v2", "readiness", "watch_score", "readiness"),
    ("bodyBattery", "v2", "Charge", "summary", "hybridCharge"),
    ("exertion", "v2", "Charge", "summary", "exertion"),
    ("hrv", "v2", "hrv_sdnn", "real_data", "hrv"),
    ("stress", "user", "all_day_stress", None, "stress"),
    ("stressAvg", "user", "all_day_stress", None, "stressAvg"),
    ("spo2", "user", "blood_oxygen", "click", "spo2"),
]


def _fetch_events(
    client: HuamiClient,
    endpoint: str,
    event_type: str,
    sub_type: Optional[str],
    from_ms: int,
    to_ms: int,
) -> list[dict]:
    if endpoint == "v2":
        return client.events_v2(event_type, sub_type, from_ms, to_ms)
    return client.events_user(event_type, from_ms, to_ms, sub_type=sub_type)


def _apply_hourly_steps(days: list[dict], step_by_date: dict[str, list[int]]) -> None:
    """Reconstruye los pasos por hora desde el detalle minuto-a-minuto.

    Los totales del resumen se respetan y solo se rellenan si vienen en cero.
    """
    for day in days:
        date = day.get("date") or day.get("date_time")
        steps = step_by_date.get(date) or []
        total = sum(steps)
        if not date or not total:
            continue

        parsed = day.get("parsed")
        if not isinstance(parsed, dict):
            parsed = day["parsed"] = {}
        stp = parsed.get("stp")
        if not isinstance(stp, dict):
            stp = parsed["stp"] = {}

        stp["hourly"] = [sum(steps[h * 60 : (h + 1) * 60]) for h in range(24)]

        if not to_int(stp.get("ttl")):
            stp["ttl"] = total
        if not to_int(stp.get("dis")):
            stp["dis"] = int(total * 0.72)
        if not to_int(stp.get("cal")):
            stp["cal"] = int(total * 0.04)


def _real_snapshot(client: HuamiClient) -> dict:
    now = datetime.now(timezone.utc)
    end = now + timedelta(hours=14)  # cubre cualquier zona horaria
    start = now - timedelta(days=DAYS)
    from_ms = int(start.timestamp() * 1000)
    to_ms = int(end.timestamp() * 1000)

    # band_data va primero: trae la zona del usuario y define cuál es "hoy".
    raw_days = client.band_data(start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    days = recent_days(raw_days, now, DAYS)
    if not days:
        raise ValueError("La nube de Zepp no devolvió datos para el rango pedido.")
    offsets = tz_offsets(days)
    # HR y pasos intradía solo para el último día y el anterior.
    last = datetime.strptime(days[-1]["date_time"], "%Y-%m-%d")
    detail_dates = [(last - timedelta(days=n)).strftime("%Y-%m-%d") for n in (0, 1)]

    # El nivel actual de Hybrid sale de la serie por minuto; bastan 3 días.
    recent_ms = int((now - timedelta(days=3)).timestamp() * 1000)

    with ThreadPoolExecutor(max_workers=ZEPP_WORKERS) as pool:
        detail_jobs = {d: pool.submit(client.day_detail, d) for d in detail_dates}
        # Varias métricas comparten stream: se pide cada uno una sola vez.
        streams = {(ep, et, st) for _, ep, et, st, _ in _METRIC_EVENTS}
        event_jobs = {
            s: pool.submit(_fetch_events, client, *s, from_ms, to_ms) for s in streams
        }
        charge_job = pool.submit(
            client.events_v2, "Charge", "real_data", recent_ms, to_ms
        )
        sports_job = pool.submit(client.sport_history)

        details = {d: job.result() for d, job in detail_jobs.items()}
        metrics_by_date: dict[str, dict] = {}
        for key, ep, et, st, kind in _METRIC_EVENTS:
            events = event_jobs[(ep, et, st)].result()
            for day, value in extract_daily(events, kind, offsets).items():
                metrics_by_date.setdefault(day, {})[key] = value
        charge = current_charge(charge_job.result(), offsets)
        workouts = workouts_by_date(sports_job.result(), offsets)

    latest_day = days[-1]["date_time"]
    if charge and charge[1] >= latest_day:
        metrics_by_date.setdefault(latest_day, {})["bodyBatteryNow"] = charge[0]

    _apply_hourly_steps(days, {d: steps for d, (_, steps) in details.items()})

    # La nube de Zepp no expone la batería: se fija a mano con DEVICE_BATTERY.
    batt_env = os.getenv("DEVICE_BATTERY", "").strip()
    device = {
        "name": "Helio Strap",
        "model": "Amazfit Helio",
        "battery": int(batt_env) if batt_env.isdigit() else None,
    }
    return build_snapshot(
        days,
        {d: hr for d, (hr, _) in details.items()},
        device,
        user_name=os.getenv("USER_NAME", "Atleta"),
        metrics_by_date=metrics_by_date,
        workouts_by_date=workouts,
    )


def _build_snapshot(last_good: Optional[dict]) -> dict:
    client = _client()
    if client is None:
        return build_demo_snapshot()
    try:
        return _real_snapshot(client)
    except Exception as e:  # noqa: BLE001 — degradar, no caer
        logger.warning("Zepp falló: %s: %s", type(e).__name__, e)
        if last_good is not None:
            return {**last_good, "status": "stale"}
        snap = build_demo_snapshot()
        snap["status"] = "offline"
        snap["device"]["model"] = f"Amazfit Helio (demo · {type(e).__name__})"
        return snap


def _snapshot_cached(refresh: bool = False) -> dict:
    # El lock evita que varias peticiones reconstruyan a la vez.
    with _snapshot_lock:
        now = time.monotonic()
        forced = refresh and now - _cache["built_at"] >= REFRESH_MIN_SECONDS
        if _cache["data"] is not None and not forced and now < _cache["expires_at"]:
            return _cache["data"]
        data = _build_snapshot(_cache["last_good"])
        if data["status"] == "ok":
            _cache["last_good"] = data
            ttl = CACHE_TTL
        else:
            ttl = min(FAILURE_TTL, CACHE_TTL)
        done = time.monotonic()
        _cache.update(data=data, built_at=done, expires_at=done + ttl)
        return data


def _compact_snapshot(snap: dict) -> dict:
    today = snap["today"]
    yesterday = snap["week"][-2] if len(snap["week"]) > 1 else {}
    return {
        "date": today["date"],
        "source": snap.get("source"),
        "readiness": today["readiness"],
        "hybrid_charge": today["bodyBatteryNow"],
        "hybrid_charge_peak": today["bodyBattery"],
        "exertion": today["exertion"],
        "stress_prev_day_avg": yesterday.get("stressAvg"),
        "spo2": today["spo2"],
        "sleep": {
            "score": today["sleep"]["score"],
            "minutes": today["sleep"]["totalMinutes"],
            "efficiency": today["sleep"]["efficiency"],
        },
        "heart": {
            "current": today["heart"]["current"],
            "resting": today["heart"]["resting"],
            "min": today["heart"]["min"],
            "max": today["heart"]["max"],
            "hrv": today["heart"]["hrv"],
        },
        "activity": {
            "steps": today["activity"]["steps"],
            "goal": today["activity"]["stepsGoal"],
            "distance_km": today["activity"]["distanceKm"],
            "calories": today["activity"]["calories"],
            "active_minutes": today["activity"]["activeMinutes"],
        },
        "week": [
            {
                "date": d["date"],
                "readiness": d["readiness"],
                "sleep": d["sleep"]["score"],
                "hrv": d["heart"]["hrv"],
                "rhr": d["heart"]["resting"],
                "stress_avg": d["stressAvg"],
                "hybrid_charge_peak": d["bodyBattery"],
                "exertion": d["exertion"],
            }
            for d in snap["week"][-7:]
        ],
    }


def _brief_language(lang: str) -> str:
    return "en" if lang == "en" else "es"


def _local_daily_brief(compact: dict, lang: str = "es") -> dict:
    en = _brief_language(lang) == "en"

    def show(value: object) -> str:
        return "—" if value is None else str(value)

    readiness = compact["readiness"]
    sleep = compact["sleep"]["score"]
    minutes = compact["sleep"]["minutes"]
    hrv = show(compact["heart"]["hrv"])
    rhr = show(compact["heart"]["resting"])
    stress = compact["stress_prev_day_avg"]
    exertion = compact["exertion"]
    spo2 = compact["spo2"]
    hybrid = show(compact["hybrid_charge"])
    steps = f"{compact['activity']['steps']:,}"

    if readiness is None:
        mode = "No data" if en else "Sin datos"
        focus = "sync" if en else "sincronizar"
        recommendation = (
            "Sync your strap to get today's recommendation."
            if en
            else "Sincroniza tu strap para tener la recomendación de hoy."
        )
    else:
        level = 2 if readiness >= 75 else 1 if readiness >= 55 else 0
        modes = ("Protect", "Build", "Push") if en else ("Proteger", "Construir", "Empujar")
        mode = modes[level]
        if level == 0:
            focus = "recovery" if en else "recuperación"
        elif exertion is not None and exertion <= 10:
            focus = "aerobic base" if en else "base aeróbica"
        else:
            focus = "moderate load" if en else "carga moderada"
        recommendation = (
            (
                "Prioritize recovery, mobility, and sleep.",
                "Good day for zone 2, technique, or controlled strength.",
                "You can push if the plan calls for it.",
            )
            if en
            else (
                "Prioriza recuperación, movilidad y sueño.",
                "Buen día para zona 2, técnica o fuerza controlada.",
                "Puedes empujar si el plan lo pide.",
            )
        )[level]

    warnings = []
    if spo2 is not None and spo2 < 90:
        warnings.append(
            "Low SpO2: repeat the reading and check strap fit."
            if en
            else "SpO2 baja: repite medición y revisa ajuste del strap."
        )
    if stress is not None and stress >= 60:
        warnings.append(
            "High stress yesterday: lower intensity if you feel fatigued."
            if en
            else "Estrés alto ayer: baja intensidad si notas fatiga."
        )

    slept = f"{minutes // 60}h {minutes % 60:02d}m" if minutes else "—"
    if en:
        summary = (
            f"Sleep {show(sleep)}, HRV {hrv} ms, Hybrid {hybrid}, and yesterday's average stress {show(stress)}. "
            f"You have {steps} steps and exertion {show(exertion)}."
        )
        bullets = [
            f"Readiness {show(readiness)}: {mode.lower()}.",
            f"Sleep {show(sleep)} with {slept}.",
            f"HRV {hrv} ms and RHR {rhr} bpm.",
            f"Exertion {show(exertion)} with {steps} steps.",
        ]
    else:
        summary = (
            f"Sueño {show(sleep)}, HRV {hrv} ms, Hybrid {hybrid} y estrés promedio de ayer {show(stress)}. "
            f"Llevas {steps} pasos y exertion {show(exertion)}."
        )
        bullets = [
            f"Readiness {show(readiness)}: {mode.lower()}.",
            f"Sueño {show(sleep)} con {slept}.",
            f"HRV {hrv} ms y RHR {rhr} ppm.",
            f"Exertion {show(exertion)} con {steps} pasos.",
        ]

    return {
        "date": compact["date"],
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "source": "local",
        "title": f"{mode}: readiness {show(readiness)}",
        "summary": summary,
        "recommendation": recommendation,
        "focus": focus,
        "bullets": bullets,
        "warnings": warnings,
    }


def _parse_openai_text(payload: dict) -> str:
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"]
    chunks: list[str] = []
    for item in payload.get("output", []) or []:
        for content in item.get("content", []) or []:
            text = content.get("text")
            if isinstance(text, str):
                chunks.append(text)
    return "\n".join(chunks).strip()


def _daily_brief_schema() -> dict:
    string_array = {
        "type": "array",
        "items": {"type": "string"},
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "title": {"type": "string"},
            "summary": {"type": "string"},
            "recommendation": {"type": "string"},
            "focus": {"type": "string"},
            "bullets": string_array,
            "warnings": string_array,
        },
        "required": [
            "title",
            "summary",
            "recommendation",
            "focus",
            "bullets",
            "warnings",
        ],
    }


def _coerce_openai_brief(parsed: dict, compact: dict) -> dict:
    if not isinstance(parsed, dict):
        raise ValueError("OpenAI brief payload is not an object")

    bullets = parsed.get("bullets")
    warnings = parsed.get("warnings")
    if not isinstance(bullets, list) or not isinstance(warnings, list):
        raise ValueError("OpenAI brief bullets/warnings are not arrays")

    return {
        "date": compact["date"],
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "source": "openai",
        "title": str(parsed["title"]),
        "summary": str(parsed["summary"]),
        "recommendation": str(parsed["recommendation"]),
        "focus": str(parsed["focus"]),
        "bullets": [str(x) for x in bullets][:5],
        "warnings": [str(x) for x in warnings][:3],
    }


def _openai_daily_brief(compact: dict, lang: str = "es") -> dict:
    lang = _brief_language(lang)
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        return _local_daily_brief(compact, lang)

    model = os.getenv("OPENAI_MODEL", "gpt-5.4-mini")
    timeout = int(os.getenv("OPENAI_TIMEOUT_SECONDS", "20"))
    language = "English" if lang == "en" else "Spanish"
    prompt = {
        "role": "user",
        "content": (
            f"Generate a morning wellness brief in {language} for a recreational athlete. "
            "Use only the supplied metrics; null means no data, so do not guess it. "
            "Do not diagnose disease and do not provide medical advice. "
            "Be concrete, conservative, and similar in tone to WHOOP. Keep summary plus recommendation under 90 words.\n\n"
            f"DATOS:\n{json.dumps(compact, ensure_ascii=False)}"
        ),
    }
    body = {
        "model": model,
        "input": [
            {
                "role": "system",
                "content": (
                    "You are a recovery coach. Be direct, practical, and conservative. "
                    f"Respond in {language}."
                ),
            },
            prompt,
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "daily_wellness_brief",
                "strict": True,
                "schema": _daily_brief_schema(),
            }
        },
    }
    try:
        r = requests.post(
            "https://api.openai.com/v1/responses",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=timeout,
        )
        r.raise_for_status()
        text = _parse_openai_text(r.json())
        parsed = json.loads(text)
        return _coerce_openai_brief(parsed, compact)
    except requests.exceptions.RequestException as e:
        logger.warning("OpenAI daily brief request failed: %s", e)
    except json.JSONDecodeError as e:
        logger.warning("OpenAI daily brief returned invalid JSON: %s", e)
    except (KeyError, TypeError, ValueError) as e:
        logger.warning("OpenAI daily brief returned invalid schema data: %s", e)

    brief = _local_daily_brief(compact, lang)
    brief["source"] = "local-fallback"
    return brief


def _check_optimus_key(authorization: Optional[str]) -> None:
    """Exige `Authorization: Bearer <OPTIMUS_API_KEY>`; sin clave, todo es 401."""
    key = os.getenv("OPTIMUS_API_KEY", "").strip()
    scheme, _, token = (authorization or "").partition(" ")
    if (
        not key
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(token.strip().encode(), key.encode())
    ):
        raise HTTPException(
            status_code=401,
            detail="Token inválido",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _client_ip(request: Request) -> str:
    # x-forwarded-for solo es fiable detrás del proxy de Vercel.
    if os.getenv("VERCEL"):
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


def _check_auth(request: Request, password: Optional[str]) -> None:
    """Exige SITE_PASSWORD (cabecera X-Site-Password) y frena la fuerza bruta.

    Sin SITE_PASSWORD los endpoints quedan abiertos (local/demo).
    """
    required = os.getenv("SITE_PASSWORD", "").strip()
    if not required:
        return
    ip = _client_ip(request)
    with _auth_lock:
        now = time.monotonic()
        recent = [
            t for t in _auth_failures.pop(ip, []) if now - t < AUTH_WINDOW_SECONDS
        ]
        if len(recent) >= AUTH_MAX_FAILURES:
            _auth_failures[ip] = recent
            raise HTTPException(
                status_code=429,
                detail="Demasiados intentos",
                headers={"Retry-After": str(AUTH_WINDOW_SECONDS)},
            )
        if password and hmac.compare_digest(password.encode(), required.encode()):
            return
        if password:  # la carga inicial sin cabecera no cuenta como intento
            recent.append(now)
        if recent:
            _auth_failures[ip] = recent
    raise HTTPException(status_code=401, detail="Contraseña requerida")


@app.get("/api/snapshot")
def snapshot(
    request: Request,
    refresh: bool = False,
    x_site_password: Optional[str] = Header(default=None),
) -> dict:
    _check_auth(request, x_site_password)
    return _snapshot_cached(refresh)


def _brief_key(compact: dict) -> str:
    """Solo lo estable de la mañana: pasos o pulso no regeneran el brief."""
    stable = [
        compact["date"],
        compact["source"],
        compact["readiness"],
        compact["sleep"],
        compact["heart"]["hrv"],
        compact["heart"]["resting"],
        compact["stress_prev_day_avg"],
    ]
    return json.dumps(stable, sort_keys=True)


@app.get("/api/daily-brief")
def daily_brief(
    request: Request,
    refresh: bool = False,
    lang: str = "es",
    x_site_password: Optional[str] = Header(default=None),
) -> dict:
    _check_auth(request, x_site_password)
    lang = _brief_language(lang)
    snap = _snapshot_cached(refresh)
    if snap["status"] == "offline":
        raise HTTPException(status_code=503, detail="Sin conexión con Zepp")
    compact = _compact_snapshot(snap)
    key = _brief_key(compact)

    with _brief_lock:
        entry = _brief_cache.get(lang)
        if entry and entry["key"] == key:
            if not refresh or time.monotonic() - entry["at"] < REFRESH_MIN_SECONDS:
                return entry["brief"]
        brief = _openai_daily_brief(compact, lang)
        if brief["source"] != "local-fallback":
            _brief_cache[lang] = {"key": key, "brief": brief, "at": time.monotonic()}
        return brief


@app.get("/api/optimus/summary")
def optimus_summary(
    period: str = "last_7_days",
    authorization: Optional[str] = Header(default=None),
) -> dict:
    _check_optimus_key(authorization)
    if period not in PERIODS:
        raise HTTPException(
            status_code=400, detail=f"period debe ser {' o '.join(PERIODS)}"
        )
    snap = _snapshot_cached()
    # Nunca datos de ejemplo: el asistente los tomaría como reales.
    if snap["source"] != "zepp":
        raise HTTPException(status_code=503, detail="Sin datos de Zepp")
    return build_summary(snap, period, datetime.now(timezone.utc))


@app.get("/api/health")
def health() -> dict:
    configured = _client() is not None
    return {
        "status": "ok",
        "zepp_configured": configured,
        "mode": "zepp" if configured else "demo",
        "cache_ttl": CACHE_TTL,
        "ai_brief_configured": bool(os.getenv("OPENAI_API_KEY")),
        "optimus_configured": bool(os.getenv("OPTIMUS_API_KEY", "").strip()),
    }
