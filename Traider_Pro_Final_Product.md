# Traider Pro — нормативная спецификация готового продукта

Для Coding Agent. База: снимок combined-code(2).txt, commit 9a14d32, 155 файлов. Документ описывает целевое состояние, а не утверждает, что оно уже реализовано. При конфликте с прежними документами действует эта спецификация. Не создавать демонстрационные данные в рабочем режиме. Не подменять реализацию заглушками. Все новые контракты ниже являются требованиями, а не обнаруженными API.

## Архитектурный контракт

Один локальный продукт, один рынок MOEX, один брокер БКС, произвольное число виртуальных счетов и 0..N счетов БКС. Без счета доступны все исследования. Реальный режим закрыт до подтверждения официального API, прав и сверки. Никаких вымышленных адресов БКС. Сохраняется интерфейс BrokerExecution для Paper и BCS, но не каталог других брокеров. Основная установка local-first: SQLite WAL, один владелец записи и планировщика, Parquet, DuckDB, локальный content-addressed cache. Не требовать Redis, PostgreSQL, Kafka, Kubernetes, MinIO или Ray для работы на одном ПК. Один тяжелый эксперимент одновременно; легкие подписки и ручная торговля не блокируются. Отдельный процесс обучения с ограничением CPU/RAM, отменой и журналом; единственный диспетчер задач. Не запускать одновременно production и dev на одной БД. Серверный профиль PostgreSQL допустим отдельно, но не часть обязательного локального продукта.

```mermaid
flowchart LR
 UI[Vue UI] --> API[FastAPI]
 API --> J[Job manager]
 API --> OMS[Risk + OMS + Ledger]
 J --> M[MOEX discovery and history]
 M --> D[Parquet + coverage]
 D --> S[Historical screener]
 S --> F[Point-in-time universe + feature DAG]
 F --> C[Prepared tensor cache]
 C --> T[Trainer process]
 T --> R[Model registry]
 R --> OMS
 OMS --> P[Paper / Replay]
 OMS --> B[BCS gated]
 API --> DB[SQLite WAL]
```

## Docker: обязательная модель эксплуатации

Текущий снимок уже содержит Dockerfile.pydev, Dockerfile.webdev и compose с bind mount /src; Python dev устанавливает только extra test, production использует --no-dev, поэтому RL не гарантирован. Имеется отдельный UI на Vite preview и SPA внутри API — это дублирование. Lock-файлы упоминаются, но их содержимое не включено в снимок. Целевой продукт: два dependency-образа (Python CPU и Node), один release-образ с собранным SPA. Для локальной работы только два сервиса API и web, исходники монтируются, зависимости вне монтируемой директории или в отдельном volume. Образы именуются по хешу lockfile и платформе, а не latest. Пример ниже использует локальные теги для удобства; manifest релиза фиксирует их image ID и SHA256 lock-файлов. GPU — отдельный образ после проверки драйвера и CUDA; CPU обязателен. Никаких pip install, npm install, npx, uv sync в entrypoint. При изменении зависимостей требуется новый подготовленный образ; при изменении исходников — нет. Сеть для MOEX не является сетью установки пакетов.

### Dockerfile.python-deps (целевой пример)

```dockerfile
FROM python:3.12-slim-bookworm
WORKDIR /opt/project
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy \
    PYTHONPATH=/src/packages/core PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 PATH=/opt/venv/bin:$PATH
COPY pyproject.toml uv.lock README.md ./
RUN pip install uv==0.13.9 && uv sync --frozen --no-install-project --extra rl --extra rl-contrib --extra test
WORKDIR /src
```

Версию uv из текущего Dockerfile проверить на доступность; закрепить фактически проверенную. Обновленный pyproject обязан содержать все выбранные ML/feature dependencies; lock разрешается на целевой платформе. CPU wheels PyTorch закрепить через явный индекс в uv, не через unsafe-best-match. TA-Lib включить только после проверки wheel либо собрать системную библиотеку на стадии подготовки. Не скачивать веса нейросетей при запуске. Все обучение локальное.

### Dockerfile.node-deps

```dockerfile
FROM node:22-bookworm-slim
WORKDIR /src/apps/web
COPY apps/web/package.json apps/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
WORKDIR /src/apps/web
```

Для разрешения ESM/Vite зависимости должны находиться в /src/apps/web/node_modules. Вариант без устаревающего named volume: монтировать исходники web/src, public и конфигурацию отдельно, а зависимости хранить в образе именно в /src/apps/web/node_modules. Ниже выбран этот вариант. package.json и lockfile монтируются read-only; проверка хеша перед запуском обязательна. Не монтировать весь web поверх зависимостей.

### compose.yaml (локальный рабочий режим)

```yaml
name: traider-pro
services:
  api:
    image: traider-python-deps:local
    pull_policy: never
    init: true
    working_dir: /src
    command: [uvicorn, traider.api:app, --host, 0.0.0.0, --port, '8000']
    environment:
      CACHE_DIR: /var/lib/traider/cache
      OMS_DB: /var/lib/traider/oms.sqlite3
      JOBS_DB: /var/lib/traider/jobs.sqlite3
      MODELS_DB: /var/lib/traider/models.sqlite3
      TRAIDER_ADMIN_TOKEN: ${TRAIDER_ADMIN_TOKEN:-}
    volumes:
      - .:/src:ro
      - traider-data:/var/lib/traider
    healthcheck:
      test: [CMD, python, -c, "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
      interval: 15s
      timeout: 5s
      retries: 5
  web:
    image: traider-node-deps:local
    pull_policy: never
    init: true
    working_dir: /src/apps/web
    command: [npm, run, dev, --, --host, 0.0.0.0]
    environment:
      VITE_API_TARGET: http://api:8000
      npm_config_offline: 'true'
    ports: ['127.0.0.1:5173:5173']
    depends_on:
      api: {condition: service_healthy}
    volumes:
      - ./apps/web/src:/src/apps/web/src:ro
      - ./apps/web/index.html:/src/apps/web/index.html:ro
      - ./apps/web/vite.config.ts:/src/apps/web/vite.config.ts:ro
      - ./apps/web/tsconfig.json:/src/apps/web/tsconfig.json:ro
      - ./apps/web/tsconfig.app.json:/src/apps/web/tsconfig.app.json:ro
      - ./apps/web/tsconfig.node.json:/src/apps/web/tsconfig.node.json:ro
      - ./apps/web/package.json:/src/apps/web/package.json:ro
      - ./apps/web/package-lock.json:/src/apps/web/package-lock.json:ro
  web-build:
    profiles: [tools]
    image: traider-node-deps:local
    pull_policy: never
    working_dir: /src/apps/web
    command: [npm, run, build]
    network_mode: none
    environment:
      VITE_OUT_DIR: /output
      npm_config_offline: 'true'
    volumes:
      - ./apps/web/src:/src/apps/web/src:ro
      - ./apps/web/index.html:/src/apps/web/index.html:ro
      - ./apps/web/vite.config.ts:/src/apps/web/vite.config.ts:ro
      - ./apps/web/tsconfig.json:/src/apps/web/tsconfig.json:ro
      - ./apps/web/tsconfig.app.json:/src/apps/web/tsconfig.app.json:ro
      - ./apps/web/tsconfig.node.json:/src/apps/web/tsconfig.node.json:ro
      - ./apps/web/package.json:/src/apps/web/package.json:ro
      - ./apps/web/package-lock.json:/src/apps/web/package-lock.json:ro
      - ./dist:/output
volumes:
  traider-data:
```

Если в проекте появятся public, локальные шрифты или дополнительные конфиги — добавить явные mounts в оба web-сервиса. Vite config должен читать process.env.VITE_API_TARGET и VITE_OUT_DIR с приоритетом над loadEnv; текущая конфигурация требует проверки. npm build не должен вызывать генерацию с сетевым доступом. OpenAPI types генерируются локально из app.openapi(), а не через удаленный URL. API reload по умолчанию выключен, чтобы не прерывать тренировки; перезапуск после изменения Python осознанный. HMR Vue работает. Для Windows Docker Desktop при проблемах watcher использовать polling только по необходимости. API не публикуется наружу; Vite proxy /api и /health. Для release FastAPI обслуживает dist и API с одного порта, без Vite preview. Секреты только серверные, не VITE_*. Не хранить исходники и данные в одном volume.

### Release Dockerfile (без скачивания после подготовки)

```dockerfile
FROM traider-python-deps:local
WORKDIR /src
COPY packages/core/traider /src/packages/core/traider
COPY dist /src/packages/core/traider/web/dist
EXPOSE 8000
CMD ["uvicorn","traider.api:app","--host","0.0.0.0","--port","8000"]
```

Команды первоначальной подготовки (требуют сеть или заранее сохраненные base images и пакеты):

```sh
docker build -f Dockerfile.python-deps -t traider-python-deps:local .
docker build -f Dockerfile.node-deps -t traider-node-deps:local .
docker save -o traider-deps.tar traider-python-deps:local traider-node-deps:local
```

На автономной машине: docker load -i traider-deps.tar; docker compose up --no-build --pull never; docker compose --profile tools run --rm --no-deps web-build; docker build --network=none --pull=false -f Dockerfile.release -t traider-pro:local . Для release compose использовать только image traider-pro:local, pull_policy never, volume traider-data, порт 127.0.0.1:8000. Не запускать его параллельно dev. Для тестов отдельный временный volume и network_mode none; заранее установить браузеры Playwright и системные зависимости в отдельном тестовом образе. Проверить холодный запуск после docker load без сети, сборку после изменения Vue, импорт Python после изменения файла, отсутствие попыток скачивания и сохранение данных после down/up. docker compose down -v запрещен для штатной эксплуатации. Backup SQLite через backup API, Parquet и manifest по согласованному snapshot. Архив образов не содержит пользовательские данные и токены. Проверять архитектуру CPU и ОС контейнеров.

## API: общие правила

FastAPI/Pydantic v2, extra=forbid, строгие DTO, UTC ISO8601, денежные значения decimal strings, курсоры пагинации, request_id, структурированные ошибки code/message/field_errors/retryable. OpenAPI — единственный источник типов. GET не запускает тяжелые операции. POST jobs возвращает 202 и job_id/events_url; Idempotency-Key обязателен для заявок и запуска эксперимента. SSE Last-Event-ID, повторное подключение и дедупликация, GET snapshot после разрыва. Ошибки 409 busy/conflict, 422 invalid, 503 provider unavailable. Не возвращать фиктивный успех. Для локального режима сохранить защиту мутаций, не публиковать сервис на LAN без полноценной аутентификации. Реальные заявки требуют отдельного подтверждения, серверного риска и сверки.


## Предметная реализация: MOEX, скринер, обучение, признаки и UI

Ниже нормативные контракты и примеры из предыдущей спецификации, без этапов реализации. NEW означает целевой новый API.

## 4. Автоматический сбор MOEX

На первом запуске предложить «Подготовить рынок» без токена брокера. Автоматически получить список инструментов, досок, валют, лотов, шагов цены, статуса торгов. Использовать стабильный ключ security+board, не тикер. ISS: проверить официальную документацию и доступность securities/candles, интервалы, ограничения и лицензии. Типовые маршруты-кандидаты: `/iss/engines/stock/markets/shares/securities.json`, `/iss/engines/stock/markets/shares/boards/{board}/securities/{secid}/candles.json`; проверить на реальном API, не считать гарантированными. Поддержать пагинацию по метаданным ответа, ограничение параллелизма, HTTPX, Tenacity с backoff, Retry-After, таймауты. Не запрашивать произвольный URL от пользователя. Получать минимальный поддерживаемый интервал, агрегировать 5–360 минут по сессиям, не склеивать ночь. Хранить raw и Parquet по инструменту/дате; DuckDB/Polars для coverage. Инкрементально загружать только пробелы и новые свечи, фиксировать ревизии. Не считать текущий список акций историческим составом рынка. При отсутствии архивного состава явно показывать survivorship bias. ISS импорт сейчас помечает availability unverified; не подменять аттестацию автоматически. Исследовательский режим с явно описанной консервативной задержкой отдельно от допуска live.

UI: карточки «Акции обнаружены», «История готова», «Пропуски», «Последнее обновление». Кнопки Обновить рынок, Дозагрузить, Пауза, Повторить ошибки. Автообновление после закрытия свечи с учетом задержки источника, планировщик APScheduler или отдельный worker с durable lease. Не запускать повторно при перезапуске.

## 5. Автоматический скринер

Не просто сортировка роста цены. На каждом cutoff сначала фильтр торгуемости (ликвидность, число наблюдений, пропуски, stale, торговый статус, лот, доступный капитал). Затем вычислить причинные факторы momentum, mean reversion, ATR/волатильность, относительный объем, оборот. Затем оценить заранее заданные стратегии: breakout, momentum, mean reversion, VWAP reversion при доступных данных. Горизонты 5/15/30/60/120/180/360 минут. Исполнение на следующей доступной котировке, комиссия, проскальзывание, ограничения ликвидности, отсутствие сделки при отсутствии цены. Не использовать максимум/минимум будущей свечи для выбора сделки. При неоднозначном порядке стоп/тейк консервативный исход.

Ранжировать по validation walk-forward: net expectancy, медианная доходность сделок, доля положительных окон, drawdown, turnover, число сделок, неопределенность. Пример начального score: 35% rank net expectancy + 25% rank стабильности + 20% rank ликвидности + 20% rank обратной просадки; веса настраиваются только на train/validation. Минимум сделок и порог ликвидности — параметры пресета, не универсальная истина. Отдельно показывать test только после фиксации правил. Не выбирать акции по результату будущего тестового периода. При обучении динамический universe пересчитывается только на историческом cutoff. N позиций, K кандидатов, Kmax фиксированная размерность; удерживаемые позиции сохраняются в слотах. Hysteresis входа/выхода. Если нет подходящих акций, держать cash.

Экран: сверху статус автообновления и кнопка «Сканировать сейчас», пресет «Сбалансированный / Высокая волатильность / Ликвидные», горизонт, N. Таблица: акция, score, net expectancy, число сделок, drawdown, оборот, стабильность, свежесть, причина отбора. Сортировка, фильтры, виртуализация, карточка подробностей с графиком и walk-forward. Кнопки «В лабораторию», «Сохранить набор», «Исключить», «Добавить в наблюдение». Не показывать ожидаемую прибыль как гарантию.

## 6. Лаборатория: обучение без технических знаний

Один основной CTA «Обучить модель». Шаг 1: цель (портфель, прогноз, сравнение моделей), рынок автоматически MOEX. Шаг 2: акции автоматически из скринера или сохраненного набора, период 3/6/12 месяцев либо свой, N=5/10/20 или число. Шаг 3: стиль торговли и горизонт; отдельно base bar, частота решений, прогноз и max hold. Пресеты: быстрый 5/5/15/30; внутридневной 5/15/60/120; длительный 5/30/180/360 (минуты, проверять сетку и календарь). Шаг 4: модель: Ridge как baseline, CatBoost/LightGBM для ранжирования, PPO для распределения портфеля; SAC/TD3 после реализации. Шаг 5: признаки автоматически, бюджет, капитал, комиссии и риск. Шаг 6: автоматический preflight, подготовка отсутствующих данных, старт. В простом режиме объединить шаги в одну страницу с раскрываемыми блоками; технические поля скрыть. После изменения параметра сбрасывать preflight, проверять снова перед запуском. Показывать реальные ошибки и доступные исправления.

Результат: график equity, benchmark cash/equal/momentum, validation и test раздельно, net PnL, max drawdown, turnover, число сделок, покрытие, причинность, cache hit, длительность. Кнопки «Сравнить», «Повторить», «В виртуальную торговлю» (после paper approval), «Скачать отчет». Не запускать live автоматически. При отсутствии данных предложить подготовку, а не пустой select.

## 7. Конвейер признаков — не экспериментальная игрушка

По умолчанию скрыть граф за вкладкой «Расширенные настройки». Пресеты: базовый (log return, volatility, relative volume, masks); технический (EMA ratio, RSI, ATR/price, MACD/price, Bollinger z-score); портфельный (cross-sectional ranks, exposure, cash, holdings). Индикаторы через NumPy/Polars и TA-Lib при проверенной совместимости. Scikit-learn StandardScaler/RobustScaler fit только на train каждого fold; causal rolling и cross-sectional ranks по доступным данным. Никакого backfill из будущего. Признаки и labels отдельно. Граф: Source → Resample → Indicators → Normalize → Assemble → Model input. Label отдельная ветка только для train/eval. Каждый узел: типизированные порты, единицы, warmup, параметры, доступность, версия, shape. Vue Flow для графа, справа inspector с Select/InputNumber, ошибки на узлах, кнопки «Применить пресет», «Проверить», «Предпросмотр», «Сохранить версию», «Использовать в обучении». Сохраненная версия и hash входят в JobRequest NEW и реально используются всеми trainer adapters; до этого не утверждать интеграцию. Текущий feature graph API вычисляет отдельный артефакт на cutoff, не является автоматически входом PPO.

## 8. Кэш и причинность

Сохранить ArtifactCache и PreparedScenarioStore. Уровни raw, bars, feature, split, scaler, tensors. Ключ: dataset content hash, revision policy, cutoff/calendar, universe policy, graph hash, implementation/dependency version, fold, dtype, horizon. Scaler cache включает train indices и fit policy. Labels отдельный namespace, никогда в observation. Read-through до вычислений, lock per key, checksum, atomic publish, lease, pin активных моделей. Parquet/Zstd для таблиц, NumPy memmap для больших тензоров; Redis необязателен. UI: попадания, промахи, объем, экономия времени, очистка с preview и запретом удаления активных артефактов. Тест: повторный запуск не вызывает builder, изменение графа вызывает miss. Тест future perturbation: изменить будущие бары, прошлые observations/selection/orders неизменны. Проверить available_at <= decision_at, purge по реальному времени окончания label, embargo, закрытые свечи, train-only fit. Исторический replay не использует финальную ревизию, неизвестную на момент исполнения.

## 9. Модели и библиотеки

Сохранить Gymnasium, SB3 PPO, Ridge. Добавить CatBoost и LightGBM с cross-sectional ranking и chronological folds; PyTorch shared per-asset encoder (TCN/GRU), masked cross-asset attention, portfolio context, actor/critic. PPO continuous target weights через Box, cash slot, независимая risk projection, маски, lot rounding; проверить существующий action contract перед миграцией. SAC/TD3 из stable-baselines3, RecurrentPPO/TQC из sb3-contrib, только после end-to-end тестов. Optuna с бюджетом и pruning по validation, MLflow опционально для артефактов, TensorBoard для кривых. Не добавлять Ray до необходимости. Сравнение на одинаковых folds, costs, universe. Checkpoint содержит weights, optimizer, RNG, scaler, env state, dataset hash; если точное восстановление невозможно, обозначить warm restart. Не выдавать повтор job за resume.

## 10. Новый дизайн и верстка

Не повторять старую панель из одинаковых карточек. Компактная оболочка: слева 64px rail с раскрытием до 220px, сверху 56px контекстная строка, основной экран с одним главным действием. Стекло только chrome, toolbar, drawer, popover; таблицы и графики непрозрачные. Светлая тема белая, темная графитовая. PrimeVue 4 + @primeuix/themes, Tailwind 4, Vue Query, Pinia, Vue Flow, Dockview Vue, ECharts, Lightweight Charts уже объявлены. Использовать их вместо самодельных таблиц и select. Добавить Playwright, axe-core, TanStack Virtual при необходимости. Проверить фактическую установку и версии. Ниже примеры целевой верстки, не готовые файлы репозитория.

```css
:root {
  color-scheme: light;
  --canvas: #f5f7fb; --surface: #fff; --glass: rgb(255 255 255 / 82%);
  --text: #172033; --muted: #526174; --line: #dce3ed;
  --accent: #2459d3; --on-accent: #fff; --gain: #087c49; --loss: #b91c1c;
  --warning: #925300; --focus: #2563eb; --radius: 14px;
  --shadow: 0 8px 28px rgb(25 42 70 / 8%);
}
:root[data-theme='dark'] {
  color-scheme: dark;
  --canvas: #0c111a; --surface: #151d29; --glass: rgb(21 29 41 / 86%);
  --text: #edf2fa; --muted: #a7b5c8; --line: #344154;
  --accent: #8ab4ff; --on-accent: #10203a; --gain: #5de3a1; --loss: #ff9393;
  --warning: #ffd08a; --focus: #93c5fd; --shadow: 0 8px 28px rgb(0 0 0 / 28%);
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--canvas); color: var(--text); font: 14px/1.5 system-ui,sans-serif; }
.glass { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); }
@supports (backdrop-filter: blur(16px)) {
 .glass { background: var(--glass); backdrop-filter: blur(16px) saturate(135%); box-shadow: var(--shadow); }
}
.surface { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius); min-width: 0; }
:focus-visible { outline: 2px solid var(--focus); outline-offset: 3px; }
.shell { display: grid; grid-template-columns: 64px minmax(0,1fr); min-height: 100dvh; }
.workspace { min-width: 0; padding: 16px; }
.lab-grid { display: grid; grid-template-columns: minmax(0,1fr) minmax(280px,340px); gap: 16px; }
@media(max-width: 1023px) { .lab-grid { grid-template-columns: 1fr; } }
@media(max-width: 599px) { .shell { display: block; padding-bottom: 72px; } .workspace { padding: 12px; } .rail { display:none; } }
@media(prefers-reduced-motion: reduce) { *, *::before, *::after { animation-duration: .01ms !important; transition-duration: .01ms !important; } }
```

### Пример лаборатории Vue (контракт props/emits для будущего контейнера)

```vue
<script setup lang="ts">
import Select from 'primevue/select'
import Button from 'primevue/button'
import InputNumber from 'primevue/inputnumber'
import { computed, ref } from 'vue'
const props = defineProps<{ busy: boolean; algorithms: {label:string; value:string}[]; ready: boolean }>()
const emit = defineEmits<{ prepare: [config: {algorithm:string; horizon:number; positions:number}]; start: [] }>()
const algorithm = ref('Ridge')
const horizon = ref(30)
const positions = ref(5)
const horizons = [5,15,30,60,120,180,360].map(value=>({value,label:`${value} мин`}))
const config = computed(()=>({algorithm:algorithm.value,horizon:horizon.value,positions:positions.value}))
</script>
<template>
  <main class="workspace">
    <header><h1>Лаборатория</h1><p>Обучение модели на акциях Московской биржи</p></header>
    <div class="lab-grid">
      <section class="surface" style="padding:20px">
        <h2>Настройка эксперимента</h2>
        <p>Акции и история подбираются автоматически.</p>
        <label for="algorithm">Модель</label>
        <Select inputId="algorithm" v-model="algorithm" :options="algorithms" optionLabel="label" optionValue="value" fluid />
        <label for="horizon">Горизонт прогноза</label>
        <Select inputId="horizon" v-model="horizon" :options="horizons" optionLabel="label" optionValue="value" fluid />
        <label for="positions">Максимум позиций</label>
        <InputNumber inputId="positions" v-model="positions" :min="1" :max="50" showButtons fluid />
        <Button label="Подготовить и проверить" :loading="busy" @click="emit('prepare',config)" />
      </section>
      <aside class="glass" style="padding:20px">
        <h2>Итог эксперимента</h2><p>{{ algorithm }} · {{ horizon }} мин · {{ positions }} акций</p>
        <p>{{ ready ? 'Проверка пройдена' : 'Требуется подготовка' }}</p>
        <Button label="Начать обучение" :disabled="!ready || busy" @click="emit('start')" fluid />
      </aside>
    </div>
  </main>
</template>
```

Контейнер обязан привязать ready к hash текущей конфигурации, сбрасывать при изменениях, получать алгоритмы с backend, обрабатывать nullable InputNumber и не отправлять некорректные значения. Пример демонстрирует layout, не завершенный runtime.

### Пример таблицы скринера

```vue
<DataTable :value="rows" dataKey="instrumentId" :loading="loading"
  scrollable scrollHeight="flex" :virtualScrollerOptions="{ itemSize: 44 }">
  <Column field="symbol" header="Акция" sortable />
  <Column field="score" header="Рейтинг" sortable />
  <Column field="netExpectancy" header="Доходность сделки (ист.)" sortable />
  <Column field="maxDrawdown" header="Просадка" sortable />
  <Column field="tradeCount" header="Сделки" sortable />
  <Column header="Действия"><template #body="{ data }">
    <Button label="Подробнее" text @click="openDetails(data.instrumentId)" />
  </template></Column>
  <template #empty>Нет подходящих акций. Измените фильтр или обновите историю.</template>
</DataTable>
```

rows и openDetails предоставляет контейнер; форматирование процентов и missing values отдельными компонентами. Для больших наборов серверная сортировка/пагинация вместо полной загрузки.

## 11. API и кнопки

| Действие | Контракт | Статус |
|---|---|---|
| Обновить рынок | POST /api/v1/market/discovery | NEW job |
| Подготовить историю | POST /api/v1/data/sync | NEW job |
| Состояние рынка | GET /api/v1/market/status | NEW |
| Сканировать | POST /api/screeners/runs | EXISTS, расширить исторический режим через job NEW |
| Детали сканирования | GET /api/screeners/runs/{run_id} | EXISTS |
| Сохранить universe | POST /api/universes/build | EXISTS |
| Выбрать dataset | GET /api/v1/catalog/datasets | EXISTS |
| Выбрать алгоритм | GET /api/v1/catalog/algorithm-schemas | EXISTS |
| Проверить граф | POST /api/feature-graphs/validate | EXISTS |
| Предпросмотр графа | POST /api/datasets/{manifest_id}/feature-graphs/run | EXISTS |
| Сохранить граф | POST /api/v1/feature-pipelines | NEW |
| Проверить обучение | POST /api/v1/research/preflight | EXISTS, расширить |
| Запуск | POST /api/v1/jobs | EXISTS, новые kind только после адаптеров |
| Прогресс | GET /api/v1/jobs/{job_id}/events | EXISTS SSE |
| Отмена | POST /api/v1/jobs/{job_id}/cancel | EXISTS |
| Повтор | POST /api/v1/jobs/{job_id}/resume | EXISTS, фактически повтор |
| Модели | GET /api/models | EXISTS |
| Причинность | GET /api/runs/{run_id}/causality-report | EXISTS |
| Paper approval | POST /api/models/{model_id}/approvals | EXISTS |
| Replay | POST /api/arena/sessions | EXISTS |
| Счета | GET/POST /api/v1/accounts | EXISTS |
| Подключить БКС | POST /api/v1/bcs/connections | NEW, gated |
| Кэш | GET /api/cache/stats | EXISTS |

Все mutation: disable while pending, idempotency key где поддерживается, backend validation, query invalidation после успеха, error message и retry только безопасных операций. SSE Last-Event-ID, reconnect, dedup, polling fallback. Секреты только backend, не localStorage. OpenAPI регенерировать после изменения схем. Pinia только UI context, Vue Query server state. Не вызывать outbox ack/fills из пользовательской формы.

## 12. Экраны и адаптивность

Обзор: рынок, задачи, модели, счета; CTA «Обучить». Скринер: автоматический режим, таблица и drawer деталей. Лаборатория: один мастер, история экспериментов, вкладка признаков. Модели: сравнение, метрики, approval. Симуляции: отдельный экран с replay, timeline и сделками. Терминал: watchlist, график, ticket, позиции/заявки/сделки, Dockview на desktop; на mobile график и нижний drawer. Счета: виртуальные и БКС раздельно, aggregate только read-only. Данные: автоматический sync, coverage, кэш. Настройки: Light/Dark/System, плотность, расписание, БКС. Задачи: глобальный drawer, логи и отмена. На 360px нижняя навигация Обзор/Скринер/Лаборатория/Терминал/Еще, таблицы с приоритетными колонками, горизонтальный scroll только внутри таблицы. Touch target 44px, keyboard, ARIA, contrast AA, reduced motion. Цвет не единственный индикатор прибыли или ошибки. Все кнопки с реальным handler или disabled с причиной.


## Дизайн-система и каталог компонентов

## 2. Дизайн Liquid Glass
Светлая тема: фон #F3F5F9, поверхность #FFFFFF, текст #172033, граница #E2E8F0, акцент #2563EB. Темная: #0B0F17, #171E2B, #F1F5F9, #303B4C, #60A5FA. Семантические цвета прибыли, убытка, риска и ML должны иметь отдельные контрастные варианты для каждой темы. Цвет не единственный носитель смысла: знак, подпись, иконка.

Стекло применять к навигации, плавающим панелям, диалогам и меню; таблицы, графики и формы — почти непрозрачные. CSS backdrop-filter с fallback, размытие 12–20px как стартовая настройка, тонкая граница, мягкая тень, радиусы 8/12/16/24px. Не накладывать много слоев blur. Без декоративных бликов поверх текста. Темы Light/Dark/System, плотность compact/comfortable, настройка прозрачности, reduced motion, режим без стекла. Сохранение предпочтений без вспышки неправильной темы. Графики, порталы, подсказки и нативные контролы синхронизировать с темой. Типографика Inter/system, табличные цифры, масштабируемый текст. Анимации 120–220ms, не анимировать каждую котировку.

## 3. Библиотеки
Обязательные: существующий стек, PrimeVue 4 и @primeuix/themes (единая система токенов), lucide-vue-next, @vueuse/core, @tanstack/vue-query, openapi-typescript и openapi-fetch, vee-validate и Zod с совместимым адаптером. Графики: lightweight-charts для свечей, echarts для аналитики. Формы и визуализация: @vue-flow/core для графа, dockview-vue для desktop docking после проверки совместимости, @tanstack/vue-virtual для списков без встроенной виртуализации. Дополнительно: decimal.js для точного отображения и предварительного расчета, papaparse для CSV, dexie для черновиков без секретов, motion-v для необязательных анимаций. Тесты: Vitest, @vue/test-utils, Playwright, MSW, axe-core, Storybook для Vue/Vite, ESLint, Prettier, vue-tsc. Не ставить конкурирующие UI kits. Проверить peer dependencies, лицензии и lockfile; подключать по этапам, а не все сразу.

## 4. Архитектура
App Shell: верхняя панель, контекст счета, режим Paper/Replay/Shadow, состояние соединения, глобальный поиск, центр задач, уведомления, настройки. Sidebar с группами и свернутым режимом. Shared UI: токены, формы, таблицы, диалоги, графики. Domain components: селекторы и редакторы. Features: торговля, исследования, данные, модели, развертывания. Страницы только композируют features. Pinia хранит UI, выбранный контекст, черновики; Vue Query владеет серверным состоянием. API генерируется из OpenAPI, ошибки типизированы, мутации имеют идемпотентность там, где поддерживается. SSE отдельный сервис с подписками по job ID, восстановлением курсора, дедупликацией, очисткой подписок, fallback polling. Не скрывать ошибки пустым catch. Не хранить токены в постоянных настройках. Сохранить существующий механизм авторизации до отдельного backend-рефакторинга.

## 5. Каталог компонентов
Поверхности: GlassPanel, GlassCard, GlassToolbar, GlassDialog, GlassPopover. Навигация: AppSidebar, WorkspaceTabs, Breadcrumb, CommandPalette, DockPanel, SplitPane, Drawer. Формы: FormField, FormSection, FormWizard, FormSummary, Select, MultiSelect, AutoComplete, TreeSelect, SelectButton, InputNumber, Slider, DatePicker, DateRangePicker, Switch, Checkbox, FileUpload, DropZone. Таблицы: DataTable, TreeTable, VirtualTable, ColumnSelector, FilterBar, SavedViews, BulkActionBar. Состояния: Skeleton, EmptyState, ErrorState, RetryPanel, Toast, ConfirmDialog, ProgressBar, StatusIndicator, FreshnessIndicator, ConnectionStatus. Аналитика: MetricCard, Sparkline, CandleChart, EquityChart, DrawdownChart, Heatmap, CorrelationMatrix, AllocationChart, Timeline, LogViewer. Доменные компоненты: InstrumentSelect, InstrumentMultiSelect, ExchangeSelect, MarketSelect, BoardSelect, ProviderSelect, BrokerSelect, AccountSelect, DatasetSelect, ModelSelect, AlgorithmSelect, UniverseSelect, RiskProfileSelect, FeatureSelect, IndicatorSelect, TimeframeSelect, HorizonSelect, CheckpointSelect, NormalizationSelect, RewardEditor, PortfolioAllocator, OrderTicket, TrainingConfigurator, SimulationConfigurator, DatasetCoverage, ModelCompatibility, JobProgress, PipelineEditor.

Каждый компонент имеет строгие props/events, loading/empty/error/disabled/read-only состояния, доступные подписи, keyboard navigation, обе темы, адаптивность и Storybook stories. Селекторы возвращают ID внутри приложения, но показывают название, метаданные, статус и причину несовместимости. Большие каталоги — серверный поиск с debounce, пагинацией и отменой устаревших запросов.

## 6. Минимум действий
Убрать ручные manifest ID, model ID, universe ID, feature hash, lot size, price tick, quote time из обычного UI. Выбирать сущности по названиям; хеш схемы из модели; лот и тик из справочника; время из котировки или часов replay. Если справочник отсутствует, блокировать действие или явно обозначить экспертный ввод в симуляции. Не придумывать данные. Даты: пресеты сегодня/неделя/месяц/квартал/год и произвольный диапазон. Числа: пресеты и точный InputNumber. JSON только экспертный режим с валидацией. Недавние и избранные, сохраненные шаблоны, дублирование конфигурации, автозаполнение из контекста, зависимые селекторы, предварительная проверка. Не выбирать реальный счет автоматически. Не менять риск или отправлять заявку без явного действия. Не повторять подтверждение безопасных операций; необратимые операции требуют отдельного подтверждения.


## 8. Адаптивность
До 599px: одна колонка, нижняя навигация из 4–5 пунктов, остальное в меню, полноэкранные формы и bottom sheets, таблицы с приоритетными колонками и деталями по нажатию. 600–1023px: компактная боковая панель, 1–2 колонки, drawers. 1024–1439px: sidebar и двухпанельные рабочие пространства. От 1440px: docking, 3 панели, использование всей ширины; 4K с регулируемой плотностью. Container queries для отдельных панелей, ResizeObserver для графиков, touch targets 44px на мобильных, отсутствие горизонтального скролла всей страницы. Docking отключить на телефонах, сохранить desktop layout отдельно. Проверить 360, 390, 768, 1024, 1440, 1920, 2560px и масштаб 200%. На мобильном торговая заявка сохраняет контекст, но не отправляется случайным касанием.

## 9. Контракты backend
Использовать существующие API моделей, задач, датасетов, провайдеров, счетов, feature graphs и arena. До реализации селекторов проверить наличие каталогов, пагинации и метаданных. При отсутствии добавить read-only endpoints справочников инструментов, Universe, риск-профилей, совместимости, поддерживаемых параметров алгоритмов, признаков, пресетов и покрытия. Сервер — источник истины для лимитов, доступности, комиссии, округления и торгового режима. Не считать SAC/TD3 доступными только из-за установленной библиотеки: в текущем каталоге адаптеры отмечены как не реализованные. Live approval текущим API запрещен. Состояния: available, optional, unavailable, stale, incompatible, unauthorized; UI объясняет причину. Предварительная проверка запуска не заменяет серверную валидацию.

## 10. Производительность и безопасность
Lazy routes и тяжелые библиотеки по требованию. Виртуализация таблиц, server-side pagination, агрегация длинных рядов, обновление графиков пакетами, отсутствие полного rerender на каждую котировку. Ограничить blur на слабых устройствах. Целевые бюджеты для проверки на согласованном устройстве: INP p75 до 200ms, LCP p75 до 2.5s, CLS до 0.1; это цели, не измеренные показатели. Не хранить секреты в Dexie/localStorage. Не вставлять HTML из API без санитизации. При stale котировке или неизвестном результате мутации блокировать повторную заявку до сверки. Ошибки сети, 403, 409, 422, 503 отображать с понятными действиями. WCAG 2.2 AA, focus trap, Escape, видимый фокус, screen reader, reduced motion.


## 12. Точные дизайн-токены

| Токен | Light | Dark | Назначение |
|---|---|---|---|
| canvas | #F3F5F9 | #0B0F17 | Фон |
| surface | #FFFFFF | #171E2B | Таблицы и графики |
| raised | #FFFFFF | #202A39 | Диалоги |
| glass | #FFFFFFD9 | #171E2BE6 | Навигация |
| hover | #E9EEF6 | #263348 | Наведение |
| selected | #DBEAFE | #233C60 | Выбор |
| border | #D7DFEA | #303B4C | Граница |
| text | #172033 | #F1F5F9 | Основной текст |
| muted | #526176 | #A8B5C8 | Вторичный текст |
| primary | #2563EB | #60A5FA | Акцент |
| on-primary | #FFFFFF | #0B0F17 | Текст кнопки |
| focus | #1D4ED8 | #93C5FD | Фокус |
| positive | #15803D | #4ADE80 | Прибыль/покупка |
| negative | #B91C1C | #F87171 | Убыток/продажа |
| warning | #92400E | #FBBF24 | Риск |
| research | #6D28D9 | #C4B5FD | ML |
| disabled | #E5E7EB | #293344 | Недоступность |
| chart-grid | #E5EAF1 | #273344 | Сетка |
| chart-crosshair | #64748B | #94A3B8 | Курсор |

Размеры: сетка 4px; отступы 4/8/12/16/24/32; радиусы 6/10/14/20; кнопки 32/40/48px; иконки 16/20/24px; строки таблицы 32/40/48px; шрифт 12/14/16/20/24/32px, табличные цифры. Sidebar 232px или 56px, header 56px, statusbar 28px. Стекло blur 16px, только оболочка и overlay; непрозрачный fallback. Анимации 150ms, reduced motion отключает переходы. Контраст проверять на фактическом композитном фоне, не считать палитру автоматически сертифицированной WCAG. Кнопки: primary заливка, secondary граница, tertiary текст, danger красная граница/заливка при подтверждении. Disabled имеет объяснение рядом или через доступный tooltip. Loading сохраняет ширину и блокирует повторную отправку.

## 13. Схемы экранов и потоков

**Desktop:** верхняя строка [логотип | контекст счета | поиск | задачи | уведомления | тема]; ниже [sidebar 232 | рабочая область flex | инспектор 320]; снизу statusbar. Терминал: [watchlist 240 | график flex | заявка 320], нижняя панель [позиции | заявки | сделки]. Lab: [шаблоны 240 | мастер/граф | параметры 320], снизу результаты. Data: [фильтры | каталог | детали].

**Tablet:** sidebar 56; инспектор в Drawer; график занимает доступную ширину; нижние таблицы во вкладках. **Mobile:** header 48; одна колонка; нижняя навигация Обзор / Терминал / Портфель / Модели / Еще; формы полноэкранные; таблицы карточками; кнопка заявки закреплена с учетом safe area, не перекрывает контент. При 320px и 200% zoom не терять критические действия.

**Поток запроса:** действие → локальная проверка → проверка возможностей → API → pending → успех/ошибка → обновление затронутых query → уведомление. Для мутаций без поддержки идемпотентности не повторять автоматически. Для заявки при неопределенном ответе сверить список заявок по клиентскому ID, не отправлять новую вслепую.

**Поток обучения:** выбор датасета → алгоритм → пресет горизонта → проверка покрытия и причинности → обзор → очередь → SSE → результат → проверка модели → paper approval → replay. Holdout не доступен для оптимизации. Replay не запрашивает свечи после виртуального времени.

**Поток счета:** нет счета → создать виртуальный либо продолжить исследование без счета → выбор счета → портфель → заявка. Реальный режим не активируется автоматически; текущий live approval запрещен backend.


## Матрица действий и API

Историческая матрица из снимка 119 файлов используется как перечень требований, не как доказательство наличия маршрута в текущем коммите. При конфликте действует актуальный реестр ниже.

## 15. Нормативная матрица кнопок и сценариев

Общие правила для всех строк: чтение показывает skeleton, пустое состояние и Retry; мутация показывает pending, блокирует повтор, сохраняет форму при ошибке, обновляет только связанные сущности после подтверждения сервера. Скрывать невозможные действия, а необходимые, но заблокированные — показывать с причиной. Все кнопки имеют доступное имя, иконку Lucide и keyboard focus. «Новый» не реализовывать как фиктивный успех.

| Экран | Кнопка / действие | API / статус | Результат и условие |
|---|---|---|---|
| Оболочка | Поиск, тема, язык, свернуть, раскладка | Локально | Без сетевой мутации; сохранить предпочтения |
| Оболочка | Выбрать счет | GET /api/accounts | Только существующий paper счет; не смешивать с registry ID |
| Обзор | Обновить | GET /api/cache/stats, /api/models, /api/v1/jobs/active | Независимые ошибки виджетов |
| Обзор | Новый запуск / терминал / импорт | Навигация | Передать текущий контекст без автоматического запуска |
| Терминал | Выбрать датасет и инструмент | GET /api/datasets/{manifest_id}/instruments, /bars | Отмена старого запроса, источник и время видимы |
| Терминал | Таймфрейм, индикаторы, масштаб | Локально + bars | Только доступные интервалы; расчет причинный |
| Терминал | Проверить заявку | POST /api/accounts/orders/preview | Показывает риск и причины; изменение любого поля сбрасывает preview |
| Терминал | Купить / продать | POST /api/accounts/orders | Только после валидного preview; client_order_id; сервер решает итог |
| Терминал | Отменить заявку | POST /api/orders/{order_id}/cancel | Только отменяемые статусы; обновить ledger/orders |
| Терминал | Стоп торговли | POST /api/risk/kill-switch | Подтверждение счета; не обещать закрытие позиций |
| Терминал | Сохранить правила инструмента | POST /api/instruments/rules | Экспертный режим; не подменять биржевой справочник |
| Счета | Создать paper | POST /api/accounts | Название, капитал, риск; показать созданный счет |
| Счета | Проверить ledger | GET /api/accounts/{account_id}/ledger/verify | Показать расхождения |
| Счета | Сверить | GET /api/accounts/{account_id}/reconcile | Только отчет; не считать исправлением |
| Счета | Ручное исполнение | POST /api/paper/orders/{order_id}/fills | Только экспертная симуляция, явно маркировать |
| Скринер | Найти акции | POST /api/screeners/runs | Снимок, as-of, фильтры; показать исключенные инструменты |
| Скринер | Создать Universe | POST /api/universes/build | Из результата скринера; показать состав и ограничения |
| Lab | Рассчитать признаки | POST /api/datasets/{manifest_id}/features | Только доступные на cutoff данные |
| Pipeline | Проверить / вычислить | POST /api/feature-graphs/validate; POST /api/datasets/{manifest_id}/feature-graphs/run | Ошибки узлов в inspector; не обещать обучение на графе |
| Lab | Проверить горизонт | POST /api/horizons/validate | Показать фактические параметры и purge |
| Lab | Запустить PPO / Ridge / AutoML | POST /api/v1/jobs | kind по каталогу; idempotency key; переход к задаче |
| Симуляции | Быстрый прогон | POST /api/simulations | Только один инструмент в текущем обработчике |
| Симуляции | Фоновый прогон | POST /api/v1/jobs | kind simulate; не обещать неподдерживаемые режимы |
| Модели | Проверить | POST /api/models/{model_id}/validate | Показать отчет |
| Модели | Разрешить paper | POST /api/models/{model_id}/approvals | actor, reason; live заблокирован |
| Модели | Назначить champion | POST /api/models/{model_id}/paper-champion | После допустимого статуса |
| Модели | Приостановить | POST /api/models/{model_id}/suspend | Причина обязательна |
| Arena | Запустить replay | POST /api/arena/sessions | Paper-approved модель и датасет; результаты только SUCCEEDED |
| Deployments | Создать registry account | POST /api/v1/accounts | Отдельный тип счета; явная привязка к paper OMS |
| Deployments | Привязать paper | POST /api/v1/accounts/{account_id}/paper-binding | Проверить соответствие счетов |
| Deployments | Проверить / создать | POST /api/v1/deployments/validate; POST /api/v1/deployments | Модель, Universe, схема, профиль; не запускать автоматически |
| Deployments | Старт / пауза / стоп | POST /api/v1/deployments/{deployment_id}/start, /pause, /stop | По статусу; обновить runtime |
| Deployments | Heartbeat | POST /api/v1/deployments/{deployment_id}/heartbeat | Экспертная диагностика; автоматический worker требует реализации |
| Jobs | Отмена / повтор | POST /api/v1/jobs/{job_id}/cancel, /resume | Повтор не называть восстановлением checkpoint |
| Jobs | Журнал | GET /api/v1/jobs/{job_id}/events | SSE cursor, reconnect, dedup, polling fallback |
| Data | Импорт CSV | POST /api/datasets | Mapping, preview, timezone, политика доступности |
| Data | Скачать MOEX | POST /api/providers/moex-iss/datasets | Только configured provider; диапазон и интервал |
| Data | Качество / покрытие | GET /api/datasets/{manifest_id}/quality, /coverage | Отдельно gaps и достоверность available_at |
| Cache | Прогреть | POST /api/cache/warmup или job feature_warmup | cutoff, window, pin; результат с manifest |
| Cache | Проверить | POST /api/cache/verify | Показать повреждения |
| Cache | Очистить | POST /api/cache/gc/preview затем /api/cache/gc | Подтверждение списка, admin token, защищенные артефакты |
| Settings | Сохранить тему / язык / плотность | Локально | Применить сразу; секреты не сохранять в Dexie |
| Settings | Проверить подключение | GET /ready, /api/capabilities | Не считать health доказательством доступа к брокеру |

## 16. Недостающие контракты для полного UX

Все пути ниже предлагаемые, не существующие гарантированно. Backend должен публиковать OpenAPI и capability flags до включения кнопок.

| Новый контракт | Вход | Ответ / потребитель |
|---|---|---|
| GET /api/v1/catalog/datasets | search, cursor, market, interval | ID, имя, диапазон, качество, instruments, next_cursor; DatasetSelect |
| GET /api/v1/catalog/instruments | search, exchange, board, cursor | ID, ticker, name, lot, tick, currency, source, timestamp; InstrumentSelect |
| GET /api/v1/catalog/universes | search, dataset, cursor | ID, имя, as-of, состав, N/K; UniverseSelect |
| GET /api/v1/catalog/risk-profiles | account_kind | ID, имя, лимиты, версия; RiskProfileSelect |
| GET /api/v1/catalog/algorithm-schemas | algorithm_id | JSON Schema, defaults, dependencies, supported horizons; DynamicForm |
| GET /api/v1/catalog/features | dataset, algorithm | indicator ID, inputs, params, warmup, causal flag; IndicatorSelect |
| GET /api/v1/catalog/checkpoints | model, run | ID, версия, совместимость, состояние; CheckpointSelect |
| POST /api/v1/research/preflight | dataset, algorithm, profile, features | errors, warnings, cache estimate, effective config; TrainingWizard |
| GET /api/v1/market/quotes | instruments | bid/ask/last, event/available time, source, delay; QuotePanel |
| GET /api/v1/market/orderbook | instrument, depth | bids/asks, sequence, timestamp; DOM |
| GET /api/v1/providers | market | capabilities, health, entitlement, delay; ProviderSelect |
| GET /api/v1/cache/artifacts | kind, cursor | size, dependencies, pins, leases; CacheTable |
| GET /api/v1/accounts/summary | account IDs | separate balances, currency, mode; PortfolioOverview |
| POST /api/v1/replay/sessions | dataset, start, end, account | replay ID, clock, status; ReplayToolbar |
| POST /api/v1/replay/{id}/control | play/pause/step/speed | clock and state; no future data |
| GET /api/v1/experiments/{id}/trials | cursor | metrics, params, status; AutoMLTable |

Для всех списков: стабильная сортировка, cursor pagination, поиск по названию, пустой результат без автосоздания. Для ошибок: HTTP 422 привязать к полям, 403 показать запрет, 409 конфликт/обновить состояние, 429 backoff, 503 недоступность. Серверные идентификаторы скрыты в обычном режиме. Все финансовые суммы и цены передавать согласно серверному контракту без потери точности; Decimal.js только для отображения и предварительного расчета.


## Реестр HTTP-маршрутов текущего снимка

| Метод | Путь | Файл |
|---|---|---|
| GET | `/` | `packages/core/traider/api.py` |
| GET | `/favicon.svg` | `packages/core/traider/api.py` |
| POST | `/api/datasets` | `packages/core/traider/api.py` |
| GET | `/api/datasets/{manifest_id}/manifest` | `packages/core/traider/api.py` |
| GET | `/api/datasets/{manifest_id}/quality` | `packages/core/traider/api.py` |
| POST | `/api/datasets/{manifest_id}/features` | `packages/core/traider/api.py` |
| POST | `/api/providers/moex-iss/datasets` | `packages/core/traider/api.py` |
| GET | `/api/cache/stats` | `packages/core/traider/api.py` |
| POST | `/api/feature-graphs/validate` | `packages/core/traider/api.py` |
| POST | `/api/datasets/{manifest_id}/feature-graphs/run` | `packages/core/traider/api.py` |
| GET | `/api/cache/artifacts/{artifact_id}` | `packages/core/traider/api.py` |
| POST | `/api/cache/warmup` | `packages/core/traider/api.py` |
| POST | `/api/cache/verify` | `packages/core/traider/api.py` |
| POST | `/api/cache/gc/preview` | `packages/core/traider/api.py` |
| POST | `/api/cache/gc` | `packages/core/traider/api.py` |
| POST | `/api/simulations` | `packages/core/traider/api.py` |
| POST | `/api/v1/jobs` | `packages/core/traider/api.py` |
| GET | `/api/v1/jobs/active` | `packages/core/traider/api.py` |
| GET | `/api/models` | `packages/core/traider/api.py` |
| GET | `/api/models/paper-champion` | `packages/core/traider/api.py` |
| GET | `/api/models/{model_id}` | `packages/core/traider/api.py` |
| POST | `/api/arena/sessions` | `packages/core/traider/api.py` |
| GET | `/api/arena/sessions/{session_id}` | `packages/core/traider/api.py` |
| GET | `/api/arena/sessions/{session_id}/results` | `packages/core/traider/api.py` |
| POST | `/api/models/{model_id}/validate` | `packages/core/traider/api.py` |
| POST | `/api/models/{model_id}/approvals` | `packages/core/traider/api.py` |
| POST | `/api/models/{model_id}/paper-champion` | `packages/core/traider/api.py` |
| POST | `/api/models/{model_id}/suspend` | `packages/core/traider/api.py` |
| GET | `/api/v1/jobs` | `packages/core/traider/api.py` |
| GET | `/api/v1/jobs/{job_id}` | `packages/core/traider/api.py` |
| GET | `/api/runs/{run_id}/causality-report` | `packages/core/traider/api.py` |
| GET | `/api/v1/jobs/{job_id}/events` | `packages/core/traider/api.py` |
| POST | `/api/v1/jobs/{job_id}/cancel` | `packages/core/traider/api.py` |
| POST | `/api/v1/jobs/{job_id}/resume` | `packages/core/traider/api.py` |
| GET | `/{spa_path:path}` | `packages/core/traider/api.py` |
| GET | `/api/v1/catalog/datasets` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/catalog/instruments` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/catalog/universes` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/catalog/screener-runs` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/catalog/risk-profiles` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/catalog/features` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/catalog/algorithm-schemas` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/catalog/cache-artifacts` | `packages/core/traider/routers/catalog.py` |
| POST | `/api/v1/research/preflight` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/experiments/{job_id}/trials` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/v1/providers` | `packages/core/traider/routers/catalog.py` |
| GET | `/api/datasets/{manifest_id}/instruments` | `packages/core/traider/routers/data.py` |
| GET | `/api/datasets/{manifest_id}/bars` | `packages/core/traider/routers/data.py` |
| GET | `/api/datasets/{manifest_id}/coverage` | `packages/core/traider/routers/data.py` |
| POST | `/api/instruments/rules` | `packages/core/traider/routers/paper.py` |
| POST | `/api/accounts` | `packages/core/traider/routers/paper.py` |
| GET | `/api/accounts/{account_id}` | `packages/core/traider/routers/paper.py` |
| GET | `/api/accounts` | `packages/core/traider/routers/paper.py` |
| GET | `/api/accounts/{account_id}/orders` | `packages/core/traider/routers/paper.py` |
| GET | `/api/accounts/{account_id}/ledger/verify` | `packages/core/traider/routers/paper.py` |
| POST | `/api/accounts/orders/preview` | `packages/core/traider/routers/paper.py` |
| POST | `/api/accounts/orders` | `packages/core/traider/routers/paper.py` |
| POST | `/api/paper/orders/{order_id}/fills` | `packages/core/traider/routers/paper.py` |
| POST | `/api/orders/{order_id}/cancel` | `packages/core/traider/routers/paper.py` |
| POST | `/api/risk/kill-switch` | `packages/core/traider/routers/paper.py` |
| GET | `/api/accounts/{account_id}/ledger` | `packages/core/traider/routers/portfolio.py` |
| GET | `/api/accounts/{account_id}/reconcile` | `packages/core/traider/routers/portfolio.py` |
| GET | `/health` | `packages/core/traider/routers/system.py` |
| GET | `/ready` | `packages/core/traider/routers/system.py` |
| GET | `/api/capabilities` | `packages/core/traider/routers/system.py` |
| GET | `/api/algorithms` | `packages/core/traider/routers/system.py` |
| GET | `/api/plugins` | `packages/core/traider/routers/system.py` |
| POST | `/api/screeners/runs` | `packages/core/traider/wave1_api.py` |
| GET | `/api/screeners/runs/{run_id}` | `packages/core/traider/wave1_api.py` |
| POST | `/api/universes/build` | `packages/core/traider/wave1_api.py` |
| GET | `/api/universes/{universe_id}` | `packages/core/traider/wave1_api.py` |
| POST | `/api/horizons/validate` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/accounts` | `packages/core/traider/wave1_api.py` |
| GET | `/api/v1/accounts` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/deployments/validate` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/deployments` | `packages/core/traider/wave1_api.py` |
| GET | `/api/v1/deployments` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/deployments/{deployment_id}/start` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/deployments/{deployment_id}/pause` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/deployments/{deployment_id}/stop` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/accounts/{account_id}/paper-binding` | `packages/core/traider/wave1_api.py` |
| GET | `/api/v1/deployments/{deployment_id}/runtime` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/deployments/{deployment_id}/heartbeat` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/deployments/{deployment_id}/decisions` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/intents` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/{account_id}/claim` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/{intent_id}/ack` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/{intent_id}/unknown` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/{intent_id}/fills` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/{intent_id}/cancel` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/reconcile` | `packages/core/traider/wave1_api.py` |
| POST | `/api/v1/outbox/kill-switch` | `packages/core/traider/wave1_api.py` |
| GET | `/api/v1/outbox/{account_id}/status` | `packages/core/traider/wave1_api.py` |
| GET | `/api/renderers` | `packages/core/traider/wave1_api.py` |
| GET | `/api/renderers/{renderer_id}/schema` | `packages/core/traider/wave1_api.py` |
| POST | `/api/renderers/equity/query` | `packages/core/traider/wave1_api.py` |

## Приемка готового продукта

Без счета пользователь загружает MOEX, отбирает акции, обучает модель, проверяет независимый период и запускает paper. Все метрики вычисляются, пустые состояния честные. Проверки: future mutation, prefix invariance, train-only fit, purge/embargo, PIT universe, next-event execution, cache parity, offline build/start, сохранение volume, обе темы, адаптивность, SSE reconnect, идемпотентность. Удалять дублирующие формы ResearchView, PaperView и экспериментальный Pipeline только после функционального паритета; сохранять историю и модели. Docker и API не запускались, lock-файлы не предоставлены, реальные образы не созданы.
