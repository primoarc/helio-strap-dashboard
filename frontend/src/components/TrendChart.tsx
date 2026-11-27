import { useId, useState } from 'react'
import type { DayData } from '../types'
import { weekday, scoreTone } from '../lib/format'
import { TEXT, type Lang } from '../lib/i18n'

interface Props {
  /** historial disponible, ascendente, hoy al final (hasta 30 días) */
  data: DayData[]
  /** null = sin dato ese día (se dibuja un hueco) */
  metric: (d: DayData) => number | null
  lang: Lang
  /** gradiente de la línea/área */
  colorFrom: string
  colorTo: string
  /** true para métricas donde BAJO es bueno (p. ej. estrés) */
  invert?: boolean
  /**
   * 'fixed100': score 0-100, escala absoluta y color por zona.
   * 'auto': p. ej. HRV en ms; escala al rango visible y sin zonas.
   */
  scale?: 'fixed100' | 'auto'
  /** sufijo del valor actual del pie, p. ej. 'ms' */
  unit?: string
  /** rótulo del último valor del pie, si no es el de hoy */
  latestLabel?: string
}

type Range = 7 | 30

/** Tendencia de una métrica como línea + área + puntos, con toggle 7D/30D. */
export default function TrendChart({
  data,
  metric,
  lang,
  colorFrom,
  colorTo,
  invert = false,
  scale = 'fixed100',
  unit = '',
  latestLabel,
}: Props) {
  const copy = TEXT[lang]
  // id sin caracteres especiales: va dentro de url(#...)
  const id = useId().replace(/:/g, '')
  const [range, setRange] = useState<Range>(7)

  // Con menos de 30 días de historial, 30D usa lo que haya.
  const days = data.slice(-range)
  const dense = days.length > 10

  const vals = days.map(metric)
  const present = vals.filter((v): v is number => v != null)
  const width = 320
  const height = 150
  const padX = 18
  const padTop = 14
  const padBottom = 28
  const plotH = height - padTop - padBottom
  const baseY = height - padBottom
  const step = days.length > 1 ? (width - padX * 2) / (days.length - 1) : 0

  // Rango vertical: absoluto 0-100 para scores, dinámico para el resto.
  let lo = 0
  let hi = 100
  if (scale === 'auto' && present.length) {
    const min = Math.min(...present)
    const max = Math.max(...present)
    const pad = Math.max(2, (max - min) * 0.2)
    lo = Math.max(0, Math.floor(min - pad))
    hi = Math.ceil(max + pad)
    if (hi - lo < 4) hi = lo + 4 // evita aplastar la línea si hay poca variación
  }
  const norm = (v: number) => Math.max(0, Math.min(1, (v - lo) / (hi - lo)))
  const dotColor = (v: number) => (scale === 'auto' ? colorTo : scoreTone(v, invert))

  const points = vals.map((value, i) => ({
    date: days[i].date,
    value,
    x: padX + i * step,
    y: value == null ? baseY : padTop + (1 - norm(value)) * plotH,
  }))

  // Tramos de días consecutivos con dato.
  const runs: (typeof points)[] = []
  points.forEach((p, i) => {
    if (p.value == null) return
    if (i === 0 || points[i - 1].value == null) runs.push([])
    runs[runs.length - 1].push(p)
  })
  const path = (run: typeof points) =>
    run.map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join(' ')
  const line = runs.map(path).join(' ')
  const area = runs
    .map(
      (run) =>
        `${path(run)} L ${run[run.length - 1].x.toFixed(1)} ${baseY} L ${run[0].x.toFixed(1)} ${baseY} Z`,
    )
    .join(' ')
  const latest = points[points.length - 1]

  // En 30 días solo se etiqueta cada ~5º punto + el más reciente.
  const labelStep = dense ? Math.ceil(points.length / 6) : 1
  const showLabel = (i: number) => i === points.length - 1 || i % labelStep === 0

  const gridLines =
    scale === 'fixed100' ? [25, 50, 75] : [lo + (hi - lo) * 0.25, lo + (hi - lo) * 0.75]

  return (
    <div>
      <div className="mb-2 flex justify-end gap-1">
        {([7, 30] as const).map((r) => (
          <button
            key={r}
            onClick={() => setRange(r)}
            aria-pressed={range === r}
            className={`rounded-md px-2 py-0.5 font-mono text-[10px] uppercase tracking-wider transition-colors ${
              range === r
                ? 'bg-elevated text-solar-bright'
                : 'text-faint hover:text-muted'
            }`}
          >
            {r}D
          </button>
        ))}
      </div>
      <div className="h-44">
        <svg
          viewBox={`0 0 ${width} ${height}`}
          className="h-full w-full overflow-visible"
          role="img"
          aria-label={lang === 'en' ? 'Metric trend over time' : 'Tendencia de la métrica en el tiempo'}
        >
          <defs>
            <linearGradient id={`area-${id}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={colorFrom} stopOpacity="0.28" />
              <stop offset="100%" stopColor={colorFrom} stopOpacity="0.02" />
            </linearGradient>
            {/* userSpaceOnUse: una línea plana también se pinta */}
            <linearGradient
              id={`line-${id}`}
              gradientUnits="userSpaceOnUse"
              x1={padX}
              y1="0"
              x2={width - padX}
              y2="0"
            >
              <stop offset="0%" stopColor={colorFrom} />
              <stop offset="100%" stopColor={colorTo} />
            </linearGradient>
          </defs>

          {gridLines.map((v) => {
            const y = padTop + (1 - norm(v)) * plotH
            return (
              <g key={v}>
                <line
                  x1={padX}
                  x2={width - padX}
                  y1={y}
                  y2={y}
                  stroke="var(--color-line)"
                  strokeDasharray="4 7"
                />
                <text
                  x={width - 6}
                  y={y + 3}
                  textAnchor="end"
                  className="fill-faint font-mono text-[9px]"
                >
                  {Math.round(v)}
                </text>
              </g>
            )
          })}

          <path d={area} fill={`url(#area-${id})`} />
          <path
            d={line}
            fill="none"
            stroke={`url(#line-${id})`}
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeWidth={dense ? 2.5 : 4}
          />

          {points.map((p, i) => {
            const active = i === points.length - 1
            const label = showLabel(i)
            const tone = p.value == null ? null : dotColor(p.value)
            return (
              <g key={p.date}>
                {tone && label && (
                  <line
                    x1={p.x}
                    x2={p.x}
                    y1={p.y + 9}
                    y2={baseY}
                    stroke={tone}
                    strokeOpacity={active ? 0.5 : 0.22}
                    strokeWidth="2"
                  />
                )}
                {tone && (
                  <circle
                    cx={p.x}
                    cy={p.y}
                    r={active ? (dense ? 5 : 7) : dense ? 2.5 : 5}
                    fill={tone}
                    stroke="var(--color-bg)"
                    strokeWidth={dense ? 1.5 : 3}
                    style={{
                      filter: active ? `drop-shadow(0 0 10px ${colorTo})` : 'none',
                    }}
                  />
                )}
                {p.value != null && label && (
                  <text
                    x={p.x}
                    y={Math.max(11, p.y - 12)}
                    textAnchor="middle"
                    className={`fill-current font-mono text-[11px] tnum ${
                      active ? 'text-solar-bright' : 'text-muted'
                    }`}
                  >
                    {Math.round(p.value)}
                  </text>
                )}
                {label && (
                  <text
                    x={p.x}
                    y={height - 7}
                    textAnchor="middle"
                    className={`fill-current font-mono text-[10px] uppercase ${
                      active ? 'text-solar-bright' : 'text-faint'
                    }`}
                  >
                    {weekday(p.date, lang)}
                  </text>
                )}
              </g>
            )
          })}
        </svg>
      </div>
      {latest && (
        <div className="-mt-2 flex items-center justify-between font-mono text-[10px] uppercase tracking-wider text-faint">
          <span>{range === 7 ? copy.sevenDays : copy.thirtyDays}</span>
          <span className="text-solar-bright">
            {latestLabel ?? copy.current}{' '}
            {latest.value == null ? '—' : `${Math.round(latest.value)}${unit}`}
          </span>
        </div>
      )}
    </div>
  )
}
