# Traider Pro

Локальный продукт для исследования рынка Московской биржи и виртуальной (paper) торговли.
Один рынок — MOEX, один брокер — БКС (реальный режим закрыт до подтверждения официального API),
произвольное число виртуальных счетов. Без счёта доступны все исследования.

## Быстрый старт (локально, без Docker)

```sh
uv sync --frozen --extra test --extra ml --extra rl --extra rl-contrib
uv run uvicorn traider.api:app --host 127.0.0.1 --port 8000
```

SPA собирается отдельно в `apps/web` и обслуживается FastAPI из `packages/core/traider/web/dist`.

## Docker (штатная модель эксплуатации)

Зависимости устанавливаются **только** при подготовке образов; entrypoint не скачивает пакеты.

```sh
# 1. Подготовка (требует сеть один раз)
docker build -f Dockerfile.python-deps -t traider-python-deps:local .
docker build -f Dockerfile.node-deps   -t traider-node-deps:local .
docker save -o traider-deps.tar traider-python-deps:local traider-node-deps:local

# 2. Автономная машина
docker load -i traider-deps.tar
docker compose up --no-build --pull never                      # api + web (dev, исходники смонтированы)
docker compose --profile tools run --rm --no-deps web-build    # сборка SPA в ./dist
docker build --network=none --pull=false -f Dockerfile.release -t traider-pro:local .
docker compose --profile release up -d --no-build --pull never # SPA + API на порту 8000
```

Release-профиль обслуживает SPA и API с одного порта `127.0.0.1:8000` без Vite preview.
`docker compose down -v` для штатной эксплуатации запрещён: данные лежат в volume `traider-data`.

### Сертификаты MOEX

MOEX ISS предъявляет цепочку, корень которой — российский национальный корневой сертификат
(«Russian Trusted Root CA» / Минцифры России). В Debian `ca-certificates` его нет, поэтому
обычный контейнер получал `CERTIFICATE_VERIFY_FAILED` на каждом запросе к ISS.
Публичный корень добавлен в `docker/certs/moex-russian-trusted-ca.pem` и устанавливается в
`Dockerfile.python-deps` (`update-ca-certificates` + `SSL_CERT_FILE`). **Проверка TLS остаётся
включённой** — отключать её нельзя. Для нестандартного прокси можно задать свой `SSL_CERT_FILE`.

## Переменные окружения

| Переменная | Назначение |
| --- | --- |
| `TRAIDER_DATA_DIR` | Каталог данных (SQLite WAL + Parquet + кэш) |
| `TRAIDER_ENV` | `development` (по умолчанию) или `production` |
| `SSL_CERT_FILE` | Путь к бандлу CA для исходящих HTTPS-запросов |

Аутентификации в сервисе нет: это локальное однопользовательское приложение,
API слушает только `127.0.0.1`. Отдельного токена/логина не требуется; от
межсайтовых мутаций защищает проверка `Origin`, а не пароль.

Допуск модели к paper-торговле — одно действие без полей подписи: в UI нет полей
«кто принимает решение», «причина решения» и admin-токена, а сервер сам пишет в
журнал нейтрального актора и автоматическую причину (`POST /api/models/{id}/approvals`
с телом `{"kind": "paper"}`; `actor`/`reason` остаются необязательными для API-клиентов).
Живая торговля этим действием не открывается.

## Архитектура

```
Vue UI -> FastAPI -> Job manager -> MOEX discovery/history -> Parquet + coverage
                                   -> Historical screener -> point-in-time universe
                                   -> Feature DAG -> prepared tensor cache
                                   -> Trainer process -> model registry -> OMS
        -> Risk + OMS + Ledger -> Paper / Replay
        -> BCS (gated)
        -> SQLite WAL
```

* Один владелец записи и планировщика (`var/owner.lock`); SQLite WAL; Parquet для баров;
  DuckDB для coverage.
* Один тяжёлый эксперимент одновременно; легкие подписки и ручная торговля не блокируются.
* Redis/PostgreSQL/Kafka/Kubernetes/MinIO/Ray не требуются.
* Деньги — точный `Decimal` в виде строк; фиктивного успеха и демо-данных нет.
* Отсутствующие возможности возвращают структурированную ошибку (`503`/`501`), а не заглушку.

## Проверки

```sh
# backend (без сети)
docker run --rm --network=none -v "${PWD}:/src:ro" -e PYTHONPATH=/src/packages/core \
  -w /src/packages/core traider-python-deps:local python -m pytest tests/ -q \
  -p no:cacheprovider --ignore=tests/test_moex_live.py

# живой MOEX (сеть)
docker run --rm -v "${PWD}:/src:ro" -e PYTHONPATH=/src/packages/core \
  -w /src/packages/core traider-python-deps:local python -m pytest tests/test_moex_live.py -q

# сквозная приёмка через реальный HTTP и реальный MOEX
docker run --rm -v "${PWD}:/src" -e PYTHONPATH=/src/packages/core \
  -e TRAIDER_DATA_DIR=/tmp/smoke -w /src \
  traider-python-deps:local python scripts/acceptance_smoke.py

# фронтенд
cd apps/web && npm ci && npm run typecheck && npm run build
```

Сквозная приёмка (`scripts/acceptance_smoke.py`) проверяет весь путь:
discovery → загрузка MOEX через `POST /api/providers/moex-iss/datasets` → screener →
preflight → обучение Ridge → валидация и approval модели → создание paper-счёта →
preview и отправка заявки → сверка журнала. Скрипт падает с ненулевым кодом, если
хотя бы один шаг не дал реального результата.

Контракт API: `docs/api-contract.json` — машинный дамп OpenAPI
(генерируется `python scripts/dump_api_contract.py docs/api-contract.json`).

## Известные ограничения

* **BCS live** — не реализован; UI и API явно сообщают `live_trading_forbidden` (403).
  Реальные заявки требуют отдельного подтверждения, серверного риска и сверки.
* **Стакан (DOM)** — ISS не отдаёт order book; `GET /api/v1/market/orderbook` → 503.
* **SAC/TD3** — адаптеры не реализованы и помечены как недоступные в каталоге алгоритмов
  (независимо от установленной библиотеки).
* **Survivorship bias** — текущий список акций не является историческим составом рынка;
  это всегда отображается явно (`survivorship_bias: true`).
* **CSV-импорт** — `POST /api/datasets` отвечает 501: история грузится из MOEX ISS.
* **Пропуски в истории** считаются только внутри торговой сессии; ночные, выходные и
  обеденные разрывы не считаются пропусками.
* **Интервалы**: MOEX отдаёт 1/10/60/24 минуты; сетка продукта 5–360 минут строится
  локальной агрегацией по сессиям из 1-минутных баров. Однократная загрузка 1 минуты
  сохраняет все интервалы продукта (5, 10, 15, 30, 60, 120, 180, 360).

Приёмка продукта и полный перечень контрактов — в `Traider_Pro_Final_Product.md`.
