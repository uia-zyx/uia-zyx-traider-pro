# Обучение RL на NVIDIA GPU (по выбору)

Лаборатория → устройство обучения: **Автоматически**, **CPU**, **NVIDIA GPU**.
Режим «Автоматически» выбирает CUDA только при подтверждённой доступности
PyTorch CUDA, иначе CPU. Явный GPU возвращает ошибку, а не скрыто переходит на CPU.
Фактическое устройство пишется в журнал и метрики обучения. PPO, SAC, TD3
переносят нейросети и оптимизацию на выбранное устройство; исполнение сделок,
обработка данных и одиночная Gymnasium-среда остаются на CPU. GPU не гарантирует
ускорение малого эксперимента или рост доходности.

## Docker

Нужны драйвер NVIDIA и доступ видеокарты из Docker (NVIDIA Container Toolkit
на Linux либо поддерживаемый GPU-режим Docker Desktop/WSL2).
Основной CPU-образ и lockfile не меняются. Отдельный образ использует PyTorch
2.7.1 + CUDA 12.8 и согласованные SB3/SB3-contrib 2.7.1.
[Официальные варианты PyTorch](https://pytorch.org/get-started/previous-versions/).

```bash
# Если CPU-образ ещё не собран:
docker build -f Dockerfile.python-deps -t traider-python-deps:local .
docker build -f Dockerfile.python-gpu -t traider-python-gpu:local .
docker run --rm --gpus all traider-python-gpu:local python -c "import torch; assert torch.cuda.is_available(); print(torch.cuda.get_device_name(0))"
# Не запускайте одновременно release и API на том же хранилище.
docker compose --profile release stop release
docker compose -f compose.yaml -f compose.gpu.yaml up -d api web
```

Для release сначала пересобрать локальный web (`dist/`), остановить api/web,
затем `docker compose -f compose.yaml -f compose.gpu.yaml --profile release up -d release`.
Существующий том данных сохраняется. GPU не требуется для использования CPU-образа.

На среде разработки не было CUDA и Docker; GPU-образ и реальные CUDA-вычисления
не проверены. Проверены CPU-обучение, автоопределение и отказ явного GPU без CUDA
(тесты с заменой детектора). Ускорение CatBoost/LightGBM в эту правку не входит.
