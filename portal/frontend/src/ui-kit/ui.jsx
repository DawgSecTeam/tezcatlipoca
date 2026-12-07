import { useEffect, useId, useState } from 'react'

export function Button({ variant = 'default', className = '', ...props }) {
  const v = { default: '', primary: 'btn-primary', danger: 'btn-danger', ghost: 'btn-ghost' }[variant]
  return <button className={`btn ${v} ${className}`} {...props} />
}

export function SearchInput({ value, onChange, placeholder = 'Search…', autoFocus, className = '', inputRef, hotkey }) {
  return (
    <div className={`relative ${className}`}>
      <svg className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-faint" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
        <circle cx="8.5" cy="8.5" r="5.5" />
        <path d="M13 13l4 4" strokeLinecap="round" />
      </svg>
      <input ref={inputRef} autoFocus={autoFocus} value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder}
        onKeyDown={(e) => { if (e.key === 'Escape' && value) { e.preventDefault(); onChange('') } }}
        className="field pl-9 pr-9" />
      {value
        ? <button type="button" onClick={() => onChange('')} className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded-md px-1 text-faint hover:text-fg" aria-label="Clear">✕</button>
        : hotkey && <kbd className="pointer-events-none absolute right-2.5 top-1/2 -translate-y-1/2">{hotkey}</kbd>}
    </div>
  )
}

export function Field({ label, children, hint }) {
  return (
    <label className="block">
      <span className="label">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-xs leading-relaxed text-faint">{hint}</span>}
    </label>
  )
}

export const inputCls = 'field'

export function Card({ className = '', ...props }) {
  return <div className={`panel ${className}`} {...props} />
}

export function ErrorBanner({ error, onClose, onRetry }) {
  if (!error) return null
  return (
    <div role="alert" className="mb-4 flex items-start justify-between gap-3 rounded-field border border-danger/25 bg-danger-soft px-4 py-2.5 text-sm text-danger">
      <span className="whitespace-pre-wrap">{String(error.message || error)}</span>
      <span className="flex shrink-0 items-center gap-2">
        {onRetry && <button type="button" onClick={onRetry} className="chip bg-surface px-2.5 py-1 text-xs font-semibold text-danger transition hover:opacity-80">Retry</button>}
        {onClose && <button type="button" onClick={onClose} aria-label="Dismiss error" className="opacity-70 hover:opacity-100">✕</button>}
      </span>
    </div>
  )
}

export function Modal({ open, onClose, title, children, wide }) {
  const titleId = useId()
  useEffect(() => {
    if (!open) return
    const prev = document.activeElement
    const onKey = (e) => e.key === 'Escape' && !e.defaultPrevented && onClose()
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('keydown', onKey)
      prev?.focus?.()
    }
  }, [open, onClose])
  if (!open) return null
  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto overscroll-contain bg-fg/25 p-4 pt-[8vh] backdrop-blur-[2px] dark:bg-black/55"
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div
        className={`panel rise w-full shadow-lg ${wide ? 'max-w-3xl' : 'max-w-md'}`}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}>
        <div className="flex items-center justify-between border-b border-line px-5 py-3.5">
          <h2 id={titleId} className="display text-xl">{title}</h2>
          <button type="button" onClick={onClose} title="Close" aria-label="Close" className="btn btn-ghost h-8 w-8 !p-0 text-faint">✕</button>
        </div>
        <div className="p-5">{children}</div>
      </div>
    </div>
  )
}

export function PlatformBadge({ platform }) {
  const c = platform === 'windows' ? 'var(--win)' : platform === 'linux' ? 'var(--lin)'
    : platform === 'firewall' ? 'var(--fw)' : 'var(--muted)'
  return (
    <span className="chip gap-1.5 border border-line bg-sunken text-muted">
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: c }} />{platform}
    </span>
  )
}

export function Spinner() {
  return <div className="h-4 w-4 animate-spin rounded-full border-2 border-line border-t-accent" />
}

export function SegmentedControl({ options, value, onChange, className = '', 'aria-label': ariaLabel }) {
  return (
    <div className={`inline-flex items-center gap-0.5 rounded-full border border-line bg-sunken/60 p-0.5 ${className}`} role="group" aria-label={ariaLabel}>
      {options.map(([v, label]) => (
        <button
          key={v}
          type="button"
          onClick={() => onChange(v)}
          aria-pressed={value === v}
          className={`rounded-full px-3 py-1 text-xs font-semibold transition ${
            value === v ? 'bg-surface text-fg shadow-sm' : 'text-muted hover:text-fg'
          }`}>
          {label}
        </button>
      ))}
    </div>
  )
}

export function FilterPills({ options, value, onChange, 'aria-label': ariaLabel }) {
  return (
    <div className="flex flex-wrap items-center gap-1" role="group" aria-label={ariaLabel}>
      {options.map(({ value: v, label, count, tone }) => {
        const active = value === v
        return (
          <button
            key={v}
            type="button"
            onClick={() => onChange(v)}
            aria-pressed={active}
            aria-label={label}
            className={`inline-flex items-center gap-1.5 rounded-full px-3 py-1.5 text-xs font-semibold transition ${
              active ? 'bg-accent-soft text-accent' : 'text-muted hover:bg-sunken hover:text-fg'
            }`}>
            {label}
            {count != null && (
              <span className={`rounded-full px-1.5 py-0.5 text-[10px] tabular-nums ${
                tone === 'danger' && count
                  ? 'bg-danger-soft text-danger'
                  : active ? 'bg-surface/80 text-accent' : 'bg-sunken text-faint'
              }`}>{count}</span>
            )}
          </button>
        )
      })}
    </div>
  )
}

// ── theme (system / light / dark) ────────────────────────────────────────────────────────

const THEME_KEY = 'tez-theme'
const THEME_EVENT = 'tez-theme-change'
const THEME_ORDER = ['system', 'light', 'dark']
const THEME_LABELS = { system: 'System', light: 'Light', dark: 'Dark' }

function systemTheme() {
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
}

export function getThemePref() {
  try {
    const v = localStorage.getItem(THEME_KEY)
    if (v === 'light' || v === 'dark') return v
  } catch { /* storage blocked */ }
  return 'system'
}

export function applyTheme(pref) {
  const normalized = pref === 'light' || pref === 'dark' ? pref : 'system'
  const resolved = normalized === 'system' ? systemTheme() : normalized
  document.documentElement.dataset.theme = resolved
  document.documentElement.dataset.themePref = normalized
  try {
    if (normalized === 'system') localStorage.removeItem(THEME_KEY)
    else localStorage.setItem(THEME_KEY, normalized)
  } catch { /* storage blocked */ }
  window.dispatchEvent(new CustomEvent(THEME_EVENT, { detail: normalized }))
  return normalized
}

let themeBound = false
export function initTheme() {
  const pref = getThemePref()
  document.documentElement.dataset.theme = pref === 'system' ? systemTheme() : pref
  document.documentElement.dataset.themePref = pref
  if (!themeBound && typeof window !== 'undefined') {
    themeBound = true
    window.matchMedia?.('(prefers-color-scheme: dark)').addEventListener?.('change', () => {
      if (getThemePref() === 'system') {
        document.documentElement.dataset.theme = systemTheme()
        window.dispatchEvent(new CustomEvent(THEME_EVENT, { detail: 'system' }))
      }
    })
    window.addEventListener('storage', (e) => {
      if (e.key !== THEME_KEY && e.key !== null) return
      const next = getThemePref()
      document.documentElement.dataset.theme = next === 'system' ? systemTheme() : next
      document.documentElement.dataset.themePref = next
      window.dispatchEvent(new CustomEvent(THEME_EVENT, { detail: next }))
    })
  }
}

export function ThemeToggle({ className = '' }) {
  const [pref, setPref] = useState(() => getThemePref())
  useEffect(() => {
    const sync = () => setPref(getThemePref())
    window.addEventListener(THEME_EVENT, sync)
    return () => window.removeEventListener(THEME_EVENT, sync)
  }, [])
  const next = THEME_ORDER[(THEME_ORDER.indexOf(pref) + 1) % THEME_ORDER.length]
  const label = `Theme: ${THEME_LABELS[pref]} (switch to ${THEME_LABELS[next]})`
  return (
    <button
      type="button"
      onClick={() => setPref(applyTheme(next))}
      title={label}
      aria-label={label}
      data-theme-pref={pref}
      className={`btn btn-ghost h-9 w-9 !p-0 text-muted hover:text-fg ${className}`}>
      {pref === 'dark' ? (
        <svg aria-hidden="true" viewBox="0 0 20 20" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round">
          <path d="M16 12.5A6.5 6.5 0 017.5 4a6.5 6.5 0 108.5 8.5z" />
        </svg>
      ) : pref === 'light' ? (
        <svg aria-hidden="true" viewBox="0 0 20 20" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round">
          <circle cx="10" cy="10" r="3.5" />
          <path d="M10 2v2M10 16v2M2 10h2M16 10h2M4.3 4.3l1.4 1.4M14.3 14.3l1.4 1.4M4.3 15.7l1.4-1.4M14.3 5.7l1.4-1.4" />
        </svg>
      ) : (
        <svg aria-hidden="true" viewBox="0 0 20 20" className="h-4 w-4" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round">
          <rect x="3" y="4" width="14" height="9.5" rx="1.5" />
          <path d="M7.5 16.5h5M10 13.5v3" />
        </svg>
      )}
    </button>
  )
}
