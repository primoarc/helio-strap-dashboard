import type { DayData } from '../types'
import { orDash, scoreLabel } from '../lib/format'
import { TEXT, type Lang } from '../lib/i18n'

interface Props {
  today: DayData
  week: DayData[]
  lang: Lang
}

interface Driver {
  label: string
  value: string
  detail: string
  impact: number
  polarity: 'up' | 'down' | 'flat'
}

/** promedio de los días con dato; null si no hay ninguno */
function avg(values: (number | null)[]): number | null {
  const clean = values.filter((v): v is number => v != null && v > 0)
  return clean.length ? clean.reduce((sum, v) => sum + v, 0) / clean.length : null
}

/** a - b, o null si falta alguno */
function diff(a: number | null, b: number | null): number | null {
  return a == null || b == null ? null : a - b
}

function signed(n: number, unit = ''): string {
  const rounded = Math.round(n)
  return `${rounded > 0 ? '+' : ''}${rounded}${unit}`
}

function clamp(n: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, n))
}

function tone(driver: Driver): string {
  if (driver.polarity === 'up') return 'var(--color-recovery)'
  if (driver.polarity === 'down') return 'var(--color-strain)'
  return 'var(--color-solar)'
}

export default function RecoveryCoach({ today, week, lang }: Props) {
  const copy = TEXT[lang]
  const baselineDays = week.slice(0, -1)
  const sleepAvg = avg(baselineDays.map((d) => d.sleep.score))
  const hrvAvg = avg(baselineDays.map((d) => d.heart.hrv))
  const rhrAvg = avg(baselineDays.map((d) => d.heart.resting))
  // El estrés compara días completos: ayer contra los anteriores.
  const stressYesterday = baselineDays.at(-1)?.stressAvg ?? null
  const stressBase = avg(baselineDays.slice(0, -1).map((d) => d.stressAvg))
  const hybridAvg = avg(baselineDays.map((d) => d.bodyBattery))
  const heartUnit = lang === 'en' ? 'bpm' : 'ppm'

  /** delta positivo = mejor que tu base */
  function driver(
    label: string,
    value: string,
    delta: number | null,
    weight: number,
    threshold: number,
    unit = '',
  ): Driver {
    if (delta == null) {
      return { label, value, detail: copy.noData, impact: 0, polarity: 'flat' }
    }
    return {
      label,
      value,
      detail: `${signed(delta, unit)} ${copy.vsBase}`,
      impact: clamp(Math.abs(delta) * weight, 8, 100),
      polarity: delta >= threshold ? 'up' : delta <= -threshold ? 'down' : 'flat',
    }
  }

  const hrvDelta = diff(today.heart.hrv, hrvAvg)
  const drivers: Driver[] = [
    driver(copy.sleep, orDash(today.sleep.score), diff(today.sleep.score, sleepAvg), 4, 2),
    driver(
      'HRV',
      orDash(today.heart.hrv, 'ms'),
      hrvDelta != null && hrvAvg ? (hrvDelta / hrvAvg) * 100 : null,
      3,
      5,
      '%',
    ),
    driver(
      'RHR',
      orDash(today.heart.resting),
      diff(rhrAvg, today.heart.resting),
      12,
      2,
      ` ${heartUnit}`,
    ),
    driver(
      copy.stressYesterday,
      orDash(stressYesterday),
      diff(stressBase, stressYesterday),
      5,
      5,
    ),
    driver(
      copy.hybridPeak,
      orDash(today.bodyBattery),
      diff(today.bodyBattery, hybridAvg),
      3,
      5,
    ),
  ]

  const positive = drivers.filter((d) => d.polarity === 'up').length
  const negative = drivers.filter((d) => d.polarity === 'down').length
  const { readiness, exertion } = today
  const mode =
    readiness == null
      ? copy.noData
      : readiness >= 75
      ? copy.push
      : readiness >= 55
      ? negative > positive
        ? copy.easyBuild
        : copy.build
      : copy.protect
  const coaching =
    readiness == null
      ? copy.noReadinessCoach
      : mode === copy.push
      ? copy.highLoadOk
      : mode === copy.protect
      ? copy.protectCoach
      : exertion != null && exertion <= 10
      ? copy.zone2Coach
      : copy.moderateCoach

  return (
    <div className="grid gap-5 lg:grid-cols-[0.9fr_1.4fr]">
      <div className="flex flex-col justify-between rounded-xl border border-line bg-surface-2/60 p-4">
        <div>
          <div className="flex items-center justify-between gap-3">
            <span className="font-mono text-[10px] uppercase tracking-[0.18em] text-faint">
              {copy.recoveryMode}
            </span>
            <span className="rounded-full border border-line-strong px-2.5 py-1 font-mono text-[10px] uppercase text-solar-bright">
              {mode}
            </span>
          </div>
          <div className="mt-5 flex items-end gap-3">
            <span className="font-display text-6xl font-bold leading-none tnum text-ink">
              {orDash(readiness)}
            </span>
            <div className="pb-2">
              <div className="font-mono text-xs uppercase text-solar-bright">
                {scoreLabel(readiness, lang)}
              </div>
              <div className="mt-1 h-1.5 w-28 overflow-hidden rounded-full bg-elevated">
                <div
                  className="h-full rounded-full"
                  style={{
                    width: `${readiness ?? 0}%`,
                    background:
                      'linear-gradient(90deg, var(--color-strain), var(--color-solar), var(--color-recovery))',
                  }}
                />
              </div>
            </div>
          </div>
        </div>
        <p className="mt-5 text-[13px] leading-relaxed text-muted">{coaching}</p>
      </div>

      <div className="grid gap-3">
        {drivers.map((d) => (
          <div
            key={d.label}
            className="grid grid-cols-[64px_1fr] items-center gap-3 border-b border-line pb-3 last:border-b-0 last:pb-0 sm:grid-cols-[72px_1fr_auto]"
          >
            <div>
              <div className="font-mono text-[10px] uppercase tracking-wider text-faint">
                {d.label}
              </div>
              <div className="mt-0.5 font-display text-lg font-semibold tnum text-ink">
                {d.value}
              </div>
            </div>
            <div className="h-2 overflow-hidden rounded-full bg-elevated">
              <div
                className="h-full rounded-full transition-all"
                style={{
                  width: `${d.impact}%`,
                  background: tone(d),
                }}
              />
            </div>
            <div
              className="col-span-2 text-right font-mono text-[11px] tnum sm:col-span-1 sm:w-24"
              style={{ color: tone(d) }}
            >
              {d.detail}
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}
