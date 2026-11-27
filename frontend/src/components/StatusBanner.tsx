import Icon from './Icon'

interface Props {
  message: string
  actionLabel: string
  onAction: () => void
  busy: boolean
}

/** Aviso visible cuando los datos en pantalla no están al día. */
export default function StatusBanner({ message, actionLabel, onAction, busy }: Props) {
  return (
    <div
      role="alert"
      className="mb-4 flex flex-wrap items-center gap-3 rounded-lg border border-strain/40 bg-strain/10 px-4 py-3 text-[14px] text-ink"
    >
      <Icon name="bolt" size={18} className="shrink-0 text-strain" />
      <span className="min-w-0 flex-1">{message}</span>
      <button
        onClick={onAction}
        disabled={busy}
        className="panel-hover rounded-lg border border-line bg-elevated px-3 py-1.5 text-[13px] disabled:opacity-60"
      >
        {actionLabel}
      </button>
    </div>
  )
}
