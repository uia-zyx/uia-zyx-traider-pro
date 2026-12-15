/** Human-readable Russian names for job kinds (API returns the machine code). */
const JOB_KIND_LABELS: Record<string, string> = {
  train_experiment: 'Обучение модели',
  screener_run: 'Скрининг',
  data_sync: 'Синхронизация данных',
  market_discovery: 'Обновление справочника',
  replay_session: 'Воспроизведение',
  feature_warmup: 'Прогрев признаков',
  backtest: 'Бэктест',
}

export function jobKindLabel(kind: string | null | undefined): string {
  if (!kind) return 'Задача'
  return JOB_KIND_LABELS[kind] ?? kind
}

/** Live stage names emitted by the backend handlers. */
const STAGE_LABELS: Record<string, string> = {
  queued: 'В очереди',
  starting: 'Запуск',
  preparing: 'Подготовка данных',
  preflight: 'Проверка конфигурации',
  loading: 'Загрузка данных',
  'Подготовка данных': 'Подготовка данных',
  folds: 'Построение фолдов',
  benchmarks: 'Расчёт бенчмарков',
  test: 'Оценка тестовой выборки',
  checkpoints: 'Сохранение моделей',
  features: 'Расчёт признаков',
  feature_warmup: 'Прогрев кэша признаков',
  training: 'Обучение',
  fitting: 'Подгонка модели',
  validation: 'Валидация',
  backtest: 'Проверка на историческом периоде',
  evaluating: 'Оценка метрик',
  simulating: 'Симуляция',
  persisting: 'Сохранение результатов',
  artifact: 'Запись артефактов',
  done: 'Готово',
  finished: 'Завершено',
  failed: 'Ошибка',
  cancelled: 'Отменено',
}

export function jobStageLabel(stage: string | null | undefined): string {
  if (!stage) return ''
  return STAGE_LABELS[stage] ?? (stage.startsWith('fold:') ? 'Обучение на фолде' : stage)
}
