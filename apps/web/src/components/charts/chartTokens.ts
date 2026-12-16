/**
 * Colour helpers for the compact infographic charts.
 *
 * Charts read the same CSS custom properties as the rest of the UI, so they
 * follow the light/dark theme without a rebuild. Fallbacks exist only because
 * canvas needs a concrete colour at render time.
 */

export interface Segment {
  label: string
  value: number
  /** Optional CSS colour; defaults to the shared palette. */
  color?: string
  /** Optional short suffix for the legend, e.g. «сч.». */
  note?: string
}

/** Palette in semantic order: accent, positive, warning, negative, research, muted. */
export const SEGMENT_TOKENS = [
  '--primary',
  '--positive',
  '--warning',
  '--negative',
  '--research',
  '--muted',
] as const

export function readToken(name: string, fallback = '#888888'): string {
  if (typeof window === 'undefined') return fallback
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback
}

/** Resolve a segment colour from an explicit value or the shared palette. */
export function segmentColor(segment: Segment, index: number): string {
  if (segment.color) return segment.color
  const token = SEGMENT_TOKENS[index % SEGMENT_TOKENS.length] ?? '--primary'
  return readToken(token)
}

/** Format a share as a short percent string without inventing precision. */
export function sharePercent(value: number, total: number): string {
  if (!Number.isFinite(value) || !Number.isFinite(total) || total <= 0) return '—'
  return `${((value / total) * 100).toFixed(value / total >= 0.1 ? 0 : 1).replace('.', ',')} %`
}

/** Shared tooltip look for the compact charts. */
export function tooltipStyle(): Record<string, unknown> {
  return {
    confine: true,
    backgroundColor: readToken('--raised', '#1d2028'),
    borderColor: readToken('--border', '#ffffff12'),
    borderWidth: 1,
    textStyle: { color: readToken('--text', '#e9eaed'), fontSize: 12 },
  }
}
