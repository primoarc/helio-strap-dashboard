"""Resumen de salud para el asistente Optimus (GET /api/optimus/summary).

Lo que no existe en los datos se omite: nunca se envía null ni un estimado.
Sueño y recuperación cuentan las noches que terminan hasta hoy; pasos, minutos
activos, estrés y entrenamientos cuentan solo días completos (hasta ayer).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/Guatemala")
PERIODS = {"last_7_days": 7, "last_night": 1}
BASELINE_DAYS = 30
MIN_BASELINE_VALUES = 7
SHORT_SLEEP_HOURS = 6
HIGH_RHR_BPM = 5
LOW_HRV_RATIO = 0.80
LOW_RECOVERY = 55  # el dashboard entra en modo "Proteger" por debajo de este valor
STALE_SYNC = timedelta(hours=24)

Reader = Callable[[dict], Optional[float]]


def _hours(day: dict) -> Optional[float]:
    minutes = day["sleep"]["totalMinutes"]
    return minutes / 60 if minutes else None


def _stage_pct(stage: str) -> Reader:
    def read(day: dict) -> Optional[float]:
        total = day["sleep"]["totalMinutes"]
        if not total:
            return None
        minutes = sum(
            s["minutes"] for s in day["sleep"]["segments"] if s["stage"] == stage
        )
        return minutes / total * 100

    return read


def _resting(day: dict) -> Optional[float]:
    # Sin sueño registrado, el pulso mínimo no es una FC en reposo.
    return day["heart"]["resting"] if day["sleep"]["totalMinutes"] else None


def _hrv(day: dict) -> Optional[float]:
    return None if day["heart"].get("hrvCarried") else day["heart"]["hrv"]


def _worn(read: Reader) -> Reader:
    """Un día sin pasos es un día sin banda, no un día en cero."""
    return lambda day: read(day) if day["activity"]["steps"] else None


# nombre → (lector, decimales)
_NIGHT_METRICS: dict[str, tuple[Reader, int]] = {
    "sueno_duracion_horas": (_hours, 2),
    "sueno_score": (lambda d: d["sleep"]["score"], 1),
    "sueno_profundo_pct": (_stage_pct("deep"), 1),
    "sueno_rem_pct": (_stage_pct("rem"), 1),
    "fc_reposo_bpm": (_resting, 1),
    "hrv_ms": (_hrv, 1),
    "recuperacion_score": (lambda d: d["readiness"], 1),
    "spo2_pct": (lambda d: d["spo2"], 1),
}
_DAY_METRICS: dict[str, tuple[Reader, int]] = {
    "pasos_promedio": (_worn(lambda d: d["activity"]["steps"]), 0),
    "minutos_activos": (_worn(lambda d: d["activity"]["activeMinutes"]), 0),
    "estres_promedio": (lambda d: d["stressAvg"], 1),
}


def _round(value: float, digits: int) -> float:
    rounded = round(value, digits)
    return int(rounded) if rounded == int(rounded) else rounded


def _window(by_date: dict, last: date, length: int) -> list[dict]:
    """Días con datos entre `last - length + 1` y `last`."""
    keys = ((last - timedelta(days=n)).isoformat() for n in range(length))
    return [by_date[k] for k in keys if k in by_date]


def _average(days: list[dict], read: Reader) -> Optional[float]:
    values = [v for v in map(read, days) if v is not None]
    return sum(values) / len(values) if values else None


def _entry(current: Optional[float], previous: Optional[float], digits: int):
    if current is None:
        return None
    entry = {"value": _round(current, digits)}
    if previous is not None:
        entry["previous_value"] = _round(previous, digits)
    return entry


def _workout_count(days: list[dict]) -> Optional[int]:
    return sum(len(d["workouts"]) for d in days) if days else None


def _metrics(by_date: dict, today: date, length: int) -> dict:
    out: dict[str, dict] = {}
    # (métricas, último día del período actual)
    groups = ((_NIGHT_METRICS, today), (_DAY_METRICS, today - timedelta(days=1)))
    for metrics, end in groups:
        current = _window(by_date, end, length)
        previous = _window(by_date, end - timedelta(days=length), length)
        for name, (read, digits) in metrics.items():
            entry = _entry(_average(current, read), _average(previous, read), digits)
            if entry:
                out[name] = entry

    end = today - timedelta(days=1)
    current = _window(by_date, end, length)
    previous = _window(by_date, end - timedelta(days=length), length)
    entry = _entry(_workout_count(current), _workout_count(previous), 0)
    if entry:
        out["entrenamientos"] = entry  # total del período, no promedio
    return out


def _local_iso(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    return datetime.fromisoformat(value).astimezone(ZONE).isoformat()


def _last_night(day: Optional[dict]) -> dict:
    if not day or not day["sleep"]["totalMinutes"]:
        return {}
    sleep = day["sleep"]
    fields = {
        "duracion_horas": _round(_hours(day), 2),
        "score": sleep["score"],
        "profundo_pct": _round(_stage_pct("deep")(day), 1),
        "rem_pct": _round(_stage_pct("rem")(day), 1),
        "ligero_pct": _round(_stage_pct("light")(day), 1),
        "despertares": sleep.get("awakenings"),
        "hora_dormir": _local_iso(sleep["bedtime"]),
        "hora_despertar": _local_iso(sleep["wakeTime"]),
    }
    return {k: v for k, v in fields.items() if v is not None}


def _alerts(by_date: dict, today: date, last_sync: Optional[str], now: datetime) -> list:
    alerts: list[dict] = []

    def add(kind: str, detail: str) -> None:
        alerts.append({"type": kind, "detail": detail})

    night = by_date.get(today.isoformat())
    history = _window(by_date, today - timedelta(days=1), BASELINE_DAYS)

    def baseline(read: Reader) -> Optional[float]:
        values = [v for v in map(read, history) if v is not None]
        return sum(values) / len(values) if len(values) >= MIN_BASELINE_VALUES else None

    if night:
        hours = _hours(night)
        if hours is not None and hours < SHORT_SLEEP_HOURS:
            add("sueno_corto", f"Dormiste {hours:.1f} h (menos de {SHORT_SLEEP_HOURS} h).")

        rhr, usual = _resting(night), baseline(_resting)
        if rhr is not None and usual is not None and rhr - usual >= HIGH_RHR_BPM:
            add(
                "fc_reposo_elevada",
                f"FC en reposo {rhr} bpm, {rhr - usual:.1f} sobre tu promedio de "
                f"{BASELINE_DAYS} días ({usual:.1f}).",
            )

        hrv, usual = _hrv(night), baseline(_hrv)
        if hrv is not None and usual is not None and hrv <= usual * LOW_HRV_RATIO:
            add(
                "hrv_baja",
                f"HRV {hrv} ms, {(1 - hrv / usual) * 100:.0f}% por debajo de tu "
                f"promedio de {BASELINE_DAYS} días ({usual:.1f} ms).",
            )

        readiness = night["readiness"]
        if readiness is not None and readiness < LOW_RECOVERY:
            add(
                "recuperacion_baja",
                f"Recuperación {readiness}, por debajo de {LOW_RECOVERY}.",
            )

    if not last_sync:
        add("sin_datos", "No hay registro de sincronización de la banda.")
    else:
        age = now - datetime.fromisoformat(last_sync)
        if age > STALE_SYNC:
            hours = age.total_seconds() / 3600
            add("sin_datos", f"La banda no sincroniza desde hace {hours:.0f} h.")
    return alerts


def build_summary(snapshot: dict, period: str, now: datetime) -> dict:
    by_date = {d["date"]: d for d in snapshot["week"]}
    # "Hoy" en Guatemala, o el último día con datos si la banda va por delante.
    today = max(now.astimezone(ZONE).date(), date.fromisoformat(max(by_date)))
    last_sync = snapshot["device"].get("bandSync")

    summary = {
        "generated_at": now.astimezone(ZONE).isoformat(timespec="seconds"),
        "timezone": ZONE.key,
        "last_sync": _local_iso(last_sync),
        "metrics": _metrics(by_date, today, PERIODS[period]),
        "last_night": _last_night(by_date.get(today.isoformat())),
        "alerts": _alerts(by_date, today, last_sync, now),
    }
    if summary["last_sync"] is None:
        del summary["last_sync"]
    return summary
