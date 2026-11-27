import { orDash } from '../lib/format'
import Ring from './Ring'

interface Props {
  value: number | null
  label: string
  from?: string
  to?: string
}

/** Anillo pequeño para métricas secundarias (batería corporal, estrés, SpO₂). */
export default function MiniRingStat({ value, label, from, to }: Props) {
  return (
    <div className="flex flex-col items-center gap-2">
      <Ring value={value ?? 0} size={92} stroke={8} sweep={300} from={from} to={to}>
        <span className="font-display text-lg font-semibold tnum text-ink">
          {orDash(value)}
        </span>
      </Ring>
      <span className="font-mono text-[10px] uppercase tracking-wider text-muted">
        {label}
      </span>
    </div>
  )
}
