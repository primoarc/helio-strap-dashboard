"""
Normaliza la respuesta cruda de la nube de Zepp/Huami al modelo que consume
la UI (idéntico a frontend/src/types.ts → HealthSnapshot).

Regla: lo que Zepp no entrega sale como None ("sin dato"), nunca inventado.
La única estimación es el score de sueño cuando hay etapas pero falta `ss`.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Modos de etapa de sueño tal como los reporta el firmware Huami.
_SLEEP_MODE = {
    4: "light",
    5: "deep",
    7: "awake",
    8: "rem",
}
# Totales agregados por etapa que entrega el summary.
_STAGE_TOTALS = (("dp", "deep"), ("lt", "light"), ("dt", "rem"), ("wk", "awake"))

# Códigos de tipo de deporte de Huami → etiqueta que la UI ya conoce
# (ver TYPE_ICON / workoutLabel en frontend Workouts.tsx). Lo no mapeado
# cae en "Entreno" (genérico, traducido a "Workout" en la UI).
_SPORT_TYPE = {
    1: "Correr",  # carrera al aire libre
    8: "Correr",  # cinta / indoor run
    6: "Caminata",  # caminata
    9: "Ciclismo",  # ciclismo exterior
    10: "Ciclismo",  # ciclismo indoor
    16: "Fuerza",  # actividad libre / fuerza
    17: "Fuerza",  # sesión de gym (sin distancia)
    52: "Fuerza",  # entrenamiento de fuerza
    60: "Yoga",
    223: "Fuerza",  # gym / fuerza (tipo más frecuente del Helio Strap)
}


def to_number(value: Any) -> Optional[float]:
    """Número finito o None: Zepp a veces manda null, texto o valores absurdos."""
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and abs(n) < 1e15 else None


def to_int(value: Any, default: int = 0) -> int:
    n = to_number(value)
    return default if n is None else int(n)


def _as_dict(x: Any) -> dict:
    return x if isinstance(x, dict) else {}


def _clamp(v: float, lo: float, hi: float) -> int:
    return int(max(lo, min(hi, v)))


def _sleep_segments(slp: dict[str, Any]) -> list[dict[str, Any]]:
    # Zepp ya entrega totales agregados por etapa; son los que usa la app.
    totals = [
        {"stage": stage, "minutes": to_int(slp.get(key))}
        for key, stage in _STAGE_TOTALS
    ]
    totals = [t for t in totals if t["minutes"] > 0]
    if totals:
        return totals

    segments: list[dict[str, Any]] = []
    for st in slp.get("stage") or []:
        if not isinstance(st, dict):
            continue
        # start/stop vienen en minutos; la duración es la diferencia
        minutes = to_int(st.get("stop")) - to_int(st.get("start"))
        if minutes > 0:
            stage = _SLEEP_MODE.get(to_int(st.get("mode")), "light")
            segments.append({"stage": stage, "minutes": minutes})
    return segments


def _ts_iso(unix: Any) -> Optional[str]:
    """Epoch (seg) → ISO; None si es basura (fuera de 2000–2100)."""
    ts = to_number(unix)
    if ts is None or not 946684800 <= ts <= 4102444800:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()


def _hr_series(hr: list[int]) -> list[dict[str, int]]:
    """De [bpm/min] a Point[] en ventanas de 5 min usando el MÁXIMO del bucket.

    Tomar el máximo (en vez del valor del minuto i) evita perder los picos
    cuando caen en minutos no múltiplos de 5 — así el pico del gráfico coincide
    con `heart.max`. Omite ventanas sin lectura.
    """
    if not hr:
        return []
    out = []
    for i in range(0, len(hr), 5):
        bucket = [v for v in hr[i : i + 5] if v > 0]
        if bucket:
            out.append({"t": i, "v": int(max(bucket))})
    return out


def _as_obj(x: Any) -> Any:
    """Si es un JSON-string lo parsea; si no, lo devuelve tal cual."""
    if isinstance(x, str):
        try:
            return json.loads(x)
        except (ValueError, json.JSONDecodeError):
            return x
    return x


def _mean(nums: list[float]) -> Optional[float]:
    nums = [n for n in nums if isinstance(n, (int, float))]
    return sum(nums) / len(nums) if nums else None


# Extractores por métrica — confirmados contra respuestas reales del Helio Strap.
def extract_metric(item: dict[str, Any], kind: str) -> Optional[float]:
    if not isinstance(item, dict):
        return None
    if kind == "readiness":
        # value.rdnsScore = readiness global; 255 = sin dato.
        # phyScore/mentScore son subscores y no la sustituyen.
        v = _as_obj(item.get("value")) or {}
        x = v.get("rdnsScore") if isinstance(v, dict) else None
        return float(x) if isinstance(x, (int, float)) and 0 < x < 255 else None
    if kind == "hrv":
        # media de value.samples[].sdnn
        v = _as_obj(item.get("value")) or {}
        samples = v.get("samples") if isinstance(v, dict) else None
        if isinstance(samples, list):
            return _mean([s.get("sdnn") for s in samples if isinstance(s, dict)])
        return None
    if kind in ("hybridCharge", "exertion"):
        # resumen diario de Charge: máximo del día y energía consumida (acumulada)
        field = "maxCharge" if kind == "hybridCharge" else "cumulativeConsumptionEnergy"
        v = _as_obj(item.get("value")) or {}
        samples = v.get("samples") if isinstance(v, dict) else None
        if isinstance(samples, list):
            vals = [to_number(_as_dict(s).get(field)) for s in samples]
            vals = [x for x in vals if x is not None and 0 <= x <= 100]
            return max(vals) if vals else None
        return None
    if kind == "stress":
        # La app Zepp muestra el estado actual; usamos el último punto del día.
        data = _as_obj(item.get("data"))
        if isinstance(data, list) and data:
            vals = [
                d.get("value")
                for d in data
                if isinstance(d, dict) and isinstance(d.get("value"), (int, float))
            ]
            if vals:
                return float(vals[-1])
        lo, hi = item.get("minStress"), item.get("maxStress")
        nums = [float(x) for x in (lo, hi) if str(x).replace(".", "", 1).isdigit()]
        return _mean(nums)
    if kind == "stressAvg":
        avg = to_number(item.get("avgStress"))
        return avg if avg is not None and 0 < avg <= 100 else None
    if kind == "spo2":
        # La app muestra la lectura puntual; cada evento trae `extra.spo2`.
        extra = _as_obj(item.get("extra")) or {}
        value = extra.get("spo2") if isinstance(extra, dict) else None
        if isinstance(value, (int, float)) and value:
            return float(value)
        hist = extra.get("spo2History") if isinstance(extra, dict) else None
        if isinstance(hist, list):
            nz = [x for x in hist if isinstance(x, (int, float)) and x]
            return float(nz[-1]) if nz else None
        return None
    return None


def _normalize_workout(item: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Un item de /v1/sport/run/history.json → modelo Workout de la UI."""
    if not isinstance(item, dict):
        return None
    trackid = str(item.get("trackid") or "")
    end = to_int(item.get("end_time"))
    dur = to_int(item.get("run_time"))  # segundos
    if not trackid or not end:
        return None

    workout: dict[str, Any] = {
        "id": trackid,
        "type": _SPORT_TYPE.get(to_int(item.get("type")), "Entreno"),
        "start": _ts_iso(end - dur) or "",
        "durationMin": max(1, round(dur / 60)),
        "calories": to_int(item.get("calorie")),
        "avgHr": to_int(item.get("avg_heart_rate")),
    }
    dist_m = to_number(item.get("dis")) or 0
    if dist_m > 0:
        workout["distanceKm"] = round(dist_m / 1000, 2)
    return workout


def workouts_by_date(
    items: list[dict[str, Any]], offsets: Optional[dict[str, int]] = None
) -> dict[str, list[dict[str, Any]]]:
    """Agrupa los entrenos por día local (a partir de end_time) y los ordena."""
    out: dict[str, list[dict[str, Any]]] = {}
    for it in items or []:
        workout = _normalize_workout(it)
        if not workout or not workout["start"]:
            continue
        day = _local_date(it.get("end_time"), offsets or {})
        if not day:
            continue
        out.setdefault(day, []).append(workout)
    for day in out:
        out[day].sort(key=lambda w: w["start"])
    return out


def build_day(
    raw: dict[str, Any],
    hr: Optional[list[int]] = None,
    metrics: Optional[dict[str, Any]] = None,
    workouts: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    parsed = _as_dict(raw.get("parsed"))
    stp = _as_dict(parsed.get("stp"))
    slp = _as_dict(parsed.get("slp"))
    hr = hr or []
    metrics = metrics or {}

    segments = _sleep_segments(slp)
    awake = sum(s["minutes"] for s in segments if s["stage"] == "awake")
    total_min = sum(s["minutes"] for s in segments if s["stage"] != "awake")
    efficiency = (
        _clamp(total_min / (total_min + awake) * 100, 0, 100) if total_min else None
    )

    sleep_score: Optional[int] = None
    if to_int(slp.get("ss")) > 0:
        sleep_score = _clamp(to_int(slp.get("ss")), 0, 100)
    elif efficiency is not None:
        sleep_score = _clamp(efficiency * 0.7 + (total_min / 480) * 30, 0, 100)

    hr_clean = [v for v in hr if v]
    resting = to_int(slp.get("rhr")) or (min(hr_clean) if hr_clean else 0)

    def metric(key: str, minimum: int = 1) -> Optional[int]:
        v = to_number(metrics.get(key))
        return None if v is None or v < minimum else _clamp(v, 0, 100)

    hrv = to_int(metrics.get("hrv"))

    return {
        "date": _day_date(raw),
        "readiness": metric("readiness"),
        "bodyBattery": metric("bodyBattery"),  # máximo del día
        "bodyBatteryNow": metric("bodyBatteryNow", minimum=0),
        "stress": metric("stress"),  # última lectura del día
        "stressAvg": metric("stressAvg"),  # promedio del día
        "exertion": metric("exertion", minimum=0),
        "spo2": metric("spo2"),
        "sleep": {
            "totalMinutes": total_min,
            "score": sleep_score,
            "bedtime": _ts_iso(slp.get("st")) if total_min else None,
            "wakeTime": _ts_iso(slp.get("ed")) if total_min else None,
            "segments": segments,
            "efficiency": efficiency,
            "awakenings": to_int(slp.get("wc")) if total_min else None,
        },
        "heart": {
            "resting": resting or None,
            "current": hr_clean[-1] if hr_clean else None,
            "min": min(hr_clean) if hr_clean else None,
            "max": max(hr_clean) if hr_clean else None,
            "hrv": hrv if hrv > 0 else None,
            "series": _hr_series(hr),
        },
        "activity": {
            "steps": to_int(stp.get("ttl")),
            "stepsGoal": to_int(parsed.get("goal")) or 8000,
            "distanceKm": round(to_int(stp.get("dis")) / 1000, 1),
            "calories": to_int(stp.get("cal")),
            "activeMinutes": _active_minutes(stp),
            "hourly": stp.get("hourly") or _hourly_from_stages(stp),
        },
        "workouts": workouts or [],  # de /v1/sport/run/history.json
    }


def _hourly_from_stages(stp: dict[str, Any]) -> list[int]:
    """Reparte los pasos por hora usando 'stage' si existe; si no, ceros."""
    hourly = [0] * 24
    for s in stp.get("stage") or []:
        if not isinstance(s, dict):
            continue
        hour = min(23, max(0, to_int(s.get("start")) // 60))
        hourly[hour] += to_int(s.get("step"))
    return hourly


def _active_minutes(stp: dict[str, Any]) -> int:
    """Minutos dentro de los tramos de actividad que registra Zepp."""
    total = 0
    for s in stp.get("stage") or []:
        s = _as_dict(s)
        start, stop = to_number(s.get("start")), to_number(s.get("stop"))
        if start is not None and stop is not None and stop >= start:
            total += int(stop - start) + 1  # ambos extremos incluidos
    return min(total, 1440)


def _day_date(d: dict[str, Any]) -> str:
    return str(d.get("date") or d.get("date_time") or "")


def _is_date(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def tz_offsets(days: list[dict[str, Any]]) -> dict[str, int]:
    """{fecha: desfase UTC en segundos} según el propio band_data."""
    out: dict[str, int] = {}
    for d in days:
        d = _as_dict(d)
        tz = to_number(_as_dict(d.get("parsed")).get("tz"))
        if tz is not None and abs(tz) <= 14 * 3600:
            out[_day_date(d)] = int(tz)
    return out


def _utc_date(ts: Any, shift: int = 0) -> Optional[str]:
    """Epoch ms/s → fecha UTC de (ts + shift segundos)."""
    n = to_number(ts)
    if n is None:
        return None
    secs = (n / 1000 if n > 1e12 else n) + shift
    if not 946684800 <= secs <= 4102444800:
        return None
    return datetime.fromtimestamp(secs, timezone.utc).strftime("%Y-%m-%d")


def _local_date(ts: Any, offsets: dict[str, int]) -> Optional[str]:
    """Día local de un instante, con la zona que Zepp registró ese día."""
    day = _utc_date(ts)
    if day is None:
        return None
    latest = offsets[max(offsets)] if offsets else 0
    return _utc_date(ts, offsets.get(day, latest))


def recent_days(
    days: list[dict[str, Any]], now: datetime, limit: int
) -> list[dict[str, Any]]:
    """Los últimos `limit` días con fecha válida, sin pasar del hoy del usuario."""
    offsets = tz_offsets(days)
    offset = offsets[max(offsets)] if offsets else 0
    today = (now + timedelta(seconds=offset)).strftime("%Y-%m-%d")
    valid = [
        d
        for d in days
        if isinstance(d, dict) and _is_date(_day_date(d)) and _day_date(d) <= today
    ]
    return sorted(valid, key=_day_date)[-limit:]


def _event_date(ev: dict[str, Any], kind: str, offsets: dict[str, int]) -> Optional[str]:
    """Día local de un evento (reglas contrastadas con las fechas de sueño)."""
    ts = ev.get("timestamp") or ev.get("time")
    noon = 12 * 3600  # medianoche local + 12 h cae en su fecha UTC
    if kind in ("stress", "stressAvg"):  # medianoche local
        return _utc_date(ts, noon)
    if kind == "spo2":  # instante de la medición
        return _local_date(ts, offsets)
    # medianoche local (readiness, batería, esfuerzo) o inicio del sueño (HRV)
    value = _as_dict(_as_obj(ev.get("value")))
    anchor = value.get("timestamp" if kind == "readiness" else "startTime")
    return _utc_date(anchor, noon) if to_number(anchor) else _utc_date(ts)


def extract_daily(
    events: list[dict[str, Any]],
    kind: str,
    offsets: Optional[dict[str, int]] = None,
) -> dict[str, float]:
    """{YYYY-MM-DD: valor} para una métrica, a partir de sus eventos."""
    out: dict[str, float] = {}
    valid = [e for e in events or [] if isinstance(e, dict)]
    for ev in sorted(
        valid, key=lambda e: to_number(e.get("timestamp") or e.get("time")) or 0
    ):
        try:
            day = _event_date(ev, kind, offsets or {})
            val = extract_metric(ev, kind) if day else None
            if val is not None:
                out[day] = round(val, 1)  # 1 evento/día (o el último gana)
        except Exception:  # un evento ilegible no debe tumbar la métrica
            logger.warning("Evento %s de Zepp ignorado", kind, exc_info=True)
    return out


def current_charge(
    events: list[dict[str, Any]], offsets: Optional[dict[str, int]] = None
) -> Optional[tuple[int, str]]:
    """(Hybrid Charge actual, su fecha): media de carga física y mental más reciente."""
    latest: Optional[tuple[float, int]] = None
    for ev in events or []:
        value = _as_dict(_as_obj(_as_dict(ev).get("value")))
        start = to_number(value.get("startTime"))
        samples = value.get("samples")
        if start is None or not isinstance(samples, list):
            continue
        for sample in samples:
            sample = _as_dict(sample)
            physical = to_number(sample.get("physical"))
            mental = to_number(sample.get("mental"))
            if physical is None or mental is None:
                continue
            if not (0 <= physical <= 100 and 0 <= mental <= 100):  # 255 = sin dato
                continue
            at = start + (to_number(sample.get("s")) or 0)
            if latest is None or at > latest[0]:
                latest = (at, round((physical + mental) / 2))
    if latest is None:
        return None
    day = _local_date(latest[0], offsets or {})
    return (latest[1], day) if day else None


def build_snapshot(
    days: list[dict[str, Any]],
    hr_by_date: dict[str, list[int]],
    device: dict[str, Any],
    user_name: str = "Atleta",
    metrics_by_date: Optional[dict[str, dict[str, Any]]] = None,
    workouts_by_date: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> dict[str, Any]:
    metrics_by_date = metrics_by_date or {}
    workouts_by_date = workouts_by_date or {}
    valid = [d for d in days if isinstance(d, dict) and _is_date(_day_date(d))]
    week = []
    for raw in sorted(valid, key=_day_date):
        date = _day_date(raw)
        try:
            week.append(
                build_day(
                    raw,
                    hr_by_date.get(date),
                    metrics_by_date.get(date),
                    workouts_by_date.get(date),
                )
            )
        except Exception:  # un día ilegible se omite, no tumba el historial
            logger.warning("Día %s de Zepp ignorado", date, exc_info=True)
    if not week:
        raise ValueError("La nube de Zepp no devolvió datos para el rango pedido.")

    # El HRV de hoy a veces sincroniza tarde: solo hoy hereda el último conocido.
    today = week[-1]
    if today["heart"]["hrv"] is None:
        carried = next(
            (d["heart"]["hrv"] for d in reversed(week[:-1]) if d["heart"]["hrv"]),
            None,
        )
        if carried:
            today["heart"].update(hrv=carried, hrvCarried=True)

    # A medio día el promedio es casi solo sueño y sale bajo: se espera al día completo.
    today["stressAvg"] = None

    synced = [to_number(_as_dict(d.get("parsed")).get("sync")) for d in valid]
    last_sync = max((s for s in synced if s), default=None)

    return {
        # bandSync: última vez que la banda subió datos a Zepp
        "device": {**device, "bandSync": _ts_iso(last_sync)},
        "user": {"name": user_name},
        "today": today,
        "week": week,
        "source": "zepp",
        "status": "ok",
    }
