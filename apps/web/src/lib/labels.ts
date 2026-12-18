/**
 * Русские подписи для кодов, которые приходят с сервера.
 *
 * Сервер отдаёт машинные коды (`intraday`, `complete`, `idle`) — это правильно:
 * контракт стабилен, подписи могут меняться. Но правила языка требуют русского
 * текста в интерфейсе, поэтому перевод кодов живёт в одном месте, а не
 * дублируется по экранам с расхождениями.
 *
 * Неизвестный код не переводим и не прячем: показываем как есть, чтобы новый
 * статус бэкенда был заметен, а не превращался в «—».
 */

const PRESET_LABELS: Record<string, string> = {
  balanced: 'Сбалансированный',
  volatile: 'Высокая волатильность',
  liquid: 'Ликвидные',
  intraday: 'Внутридневной',
  scalp: 'Скальпинг',
}

const RUN_STATUS_LABELS: Record<string, string> = {
  queued: 'в очереди',
  running: 'выполняется',
  complete: 'завершён',
  completed: 'завершён',
  failed: 'ошибка',
  cancelled: 'отменён',
  interrupted: 'прерван',
}

const MODE_LABELS: Record<string, string> = {
  daily: 'дневной',
  intraday: 'внутридневной',
  paper: 'виртуальный',
  replay: 'повтор истории',
}

/** Пресет скринера по коду. */
export function presetLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return PRESET_LABELS[code] ?? code
}

/** Статус прогона по коду. */
export function runStatusLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return RUN_STATUS_LABELS[code] ?? code
}

/** Режим работы (скринер, счёт, рынок) по коду. */
export function modeLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return MODE_LABELS[code] ?? code
}
