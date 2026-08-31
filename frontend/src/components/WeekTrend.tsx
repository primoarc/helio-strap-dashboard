import { useState } from 'react'
import type { DayData } from '../types'
import { weekday, scoreTone } from '../lib/format'
import { TEXT, type Lang } from '../lib/i18n'

interface Props {
  /** Historial disponible, ordenado ascendente (hasta 30 días). */
  week: DayData[]
  metric: (d: DayData) => number
  unit?: string
  lang: Lang
}

type Range = 7 | 30

/** Tendencia de readiness como línea, área y puntos por día, con toggle 7D/30D. */
export default function WeekTrend({ week, metric, lang }: Props) {
  const copy = TEXT[lang]
  const [range, setRange] = useState<Range>(7)

  // Si aún no hay 30 días de historial (cuenta nueva), el toggle 30D usa lo
  // que haya disponible en vez de reventar o mostrar huecos.
  const days = week.slice(-range)
  const dense = days.length > 10

  const vals = days.map(metric)
  const width = 320
  const height = 150
  const padX = 18
  const padTop = 14
  const padBottom = 28
  const plotH = height - padTop - padBottom
  const step = days.length > 1 ? (width - padX * 2) / (days.length - 1) : 0

  const points = vals.map((v, i) => ({
    date: days[i].date,
    value: v,
    x: padX + i * step,
    y: padTop + (1 - Math.max(0, Math.min(100, v)) / 100) * plotH,
  }))
  const line = points
    .map((p, i) => `${i === 0 ? 'M' : 'L'} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`)
    .join(' ')
  const area = `${line} L ${points[points.length - 1]?.x ?? padX} ${height - padBottom} L ${padX} ${
    height - padBottom
  } Z`
  const latest = points[points.length - 1]

  // En vista de 30 días no caben todas las etiquetas: mostramos cada ~5º
  // punto + el más reciente, para no amontonar texto.
  const labelStep = dense ? Math.ceil(points.length / 6) : 1
  const showLabel = (i: number) =>
    i === points.length - 1 || i % labelStep === 0

  return (
    <div>
      <div className="mb-2 flex justify-end gap-1">
        {([7, 30] as const).map((r) => (
          <button
            key={r}
            onClick={() => setRange(r)}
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
          aria-label={
            lang === 'en' ? 'Readiness trend over time' : 'Tendencia de readiness en el tiempo'
          }
        >
          <defs>
            <linearGradient id="readiness-area" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="var(--color-solar)" stopOpacity="0.28" />
              <stop offset="100%" stopColor="var(--color-solar)" stopOpacity="0.02" />
            </linearGradient>
            <linearGradient id="readiness-line" x1="0" y1="0" x2="1" y2="0">
              <stop offset="0%" stopColor="var(--color-recovery)" />
              <stop offset="100%" stopColor="var(--color-solar-bright)" />
            </linearGradient>
          </defs>

          {[25, 50, 75].map((v) => {
            const y = padTop + (1 - v / 100) * plotH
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
                  {v}
                </text>
              </g>
            )
          })}

          <path d={area} fill="url(#readiness-area)" />
          <path
            d={line}
            fill="none"
            stroke="url(#readiness-line)"
            strokeLinecap="round"
            strokeLinejoin="round"
            strokeWidth={dense ? 2.5 : 4}
          />

          {points.map((p, i) => {
            const active = i === points.length - 1
            const label = showLabel(i)
            return (
              <g key={p.date}>
                {label && (
                  <line
                    x1={p.x}
                    x2={p.x}
                    y1={p.y + 9}
                    y2={height - padBottom}
                    stroke={scoreTone(p.value)}
                    strokeOpacity={active ? 0.5 : 0.22}
                    strokeWidth="2"
                  />
                )}
                <circle
                  cx={p.x}
                  cy={p.y}
                  r={active ? (dense ? 5 : 7) : dense ? 2.5 : 5}
                  fill={scoreTone(p.value)}
                  stroke="var(--color-bg)"
                  strokeWidth={dense ? 1.5 : 3}
                  style={{
                    filter: active ? 'drop-shadow(0 0 10px var(--color-solar))' : 'none',
                  }}
                />
                {label && (
                  <>
                    <text
                      x={p.x}
                      y={Math.max(11, p.y - 12)}
                      textAnchor="middle"
                      className={`fill-current font-mono text-[11px] tnum ${
                        active ? 'text-solar-bright' : 'text-muted'
                      }`}
                    >
                      {p.value}
                    </text>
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
                  </>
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
            {copy.current} {latest.value}
          </span>
        </div>
      )}
    </div>
  )
}
