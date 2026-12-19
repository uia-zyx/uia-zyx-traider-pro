/** Human-readable Russian names for job kinds (API returns the machine code). */
const JOB_KIND_LABELS: Record<string, string> = {
  ai_news_scan: 'Анализ новостей ИИ',
  train_experiment: 'Обучение модели',
  rl_train: 'Обучение RL-политики',
  screener_run: 'Скрининг',
  data_sync: 'Синхронизация данных',
  market_discovery: 'Обновление справочника',
  replay_session: 'Повтор истории',
  feature_warmup: 'Подготовка признаков',
  backtest: 'Проверка на истории',
}

export function jobKindLabel(kind: string | null | undefined): string {
  if (!kind) return 'Задача'
  return JOB_KIND_LABELS[kind] ?? kind
}

/** Live stage names emitted by the backend handlers. */
const STAGE_LABELS: Record<string, string> = {
  news: 'Поиск новостей',
  technical: 'Технический анализ',
  catalyst: 'Катализаторы',
  critic: 'Контраргументы',
  portfolio: 'Распределение портфеля',
  execution: 'Проверка заявок',
  analysis: 'Анализ событий',
  risk: 'Проверка риска',
  queued: 'В очереди',
  starting: 'Запуск',
  preparing: 'Подготовка данных',
  preflight: 'Проверка конфигурации',
  loading: 'Загрузка данных',
  'Подготовка данных': 'Подготовка данных',
  folds: 'Разбиение на проверки',
  benchmarks: 'Расчёт ориентиров',
  test: 'Проверка контрольного периода',
  checkpoints: 'Сохранение моделей',
  features: 'Расчёт признаков',
  feature_warmup: 'Подготовка признаков',
  training: 'Обучение',
  fitting: 'Подгонка модели',
  validation: 'Проверка модели',
  backtest: 'Проверка на историческом периоде',
  evaluating: 'Оценка метрик',
  simulating: 'Симуляция',
  persisting: 'Сохранение результатов',
  artifact: 'Запись файлов кэша',
  done: 'Готово',
  finished: 'Завершено',
  failed: 'Ошибка',
  cancelled: 'Отменено',
}

export function jobStageLabel(stage: string | null | undefined): string {
  if (!stage) return ''
  return STAGE_LABELS[stage] ?? (stage.startsWith('fold:') ? 'Обучение на одном разбиении' : stage)
}
