# Мониторинг кредитной модели

Практическое задание: CatBoost на `credit-g`, дата-дрифт и дискриминация в
Evidently, F1 и алерт в Prometheus.

Evidently и Prometheus здесь подходят напрямую: табличный датасет, сравнение
reference/current и порог по одной метрике. Заменять их не нужно.

## Что считается

1. Датасет OpenML `credit-g` (`sklearn.datasets.fetch_openml`).
2. Модель `CatBoostClassifier`. Пол в обучение не входит: он выводится из
   `personal_status` и используется только для fairness.
3. Дрифт на отложенной выборке:
   - `age + 5`;
   - 40% меток `good` переводятся в `bad` (сдвиг доли целевого класса).
4. Evidently:
   - `DataDriftPreset` — дрифт колонок, в том числе `age` и `target`;
   - `F1Score`, `Precision`, `TPR`, `FPR` и доля предсказаний `bad`
     (`MeanValue`) отдельно для `female` и `male`.
   `GroupBy` в Evidently 0.7.23 возвращает одну и ту же метрику всего датасета
   для каждой группы, поэтому группы считаются отдельными прогонами Evidently.
   Fairness считается на reference-выборке с исходными метками: сдвинутые
   метки current нужны для дрифта и падения F1, а не для оценки дискриминации.
   Дискриминация отмечается, если разрыв F1, TPR, FPR или selection rate ≥ 0.10.
5. В Prometheus экспортируются `credit_model_f1` и `credit_model_f1_drop`.
   Алерт `CreditModelF1Degraded` срабатывает, когда падение F1 больше 0.05.

Положительный класс для F1 — `bad` (проблемный кредит).

## Инструкция по запуску

Нужны Python 3.12–3.14, Poetry и запущенный Docker Desktop. Команды выполнять из корня репозитория.

1. Поставить зависимости мониторинга (один раз):

```bash
poetry install --with monitoring
```

2. Посчитать отчёты и поднять метрики. Этот процесс не завершается сам: он держит `http://127.0.0.1:9108/metrics`.

```bash
poetry run python -m monitoring --serve
```

В консоли будут F1, список дрейфующих колонок и fairness по полу. Файлы появятся в `monitoring/reports/`:

- `data_drift.html` — дрифт `age` и `target`
- `fairness_female.html`, `fairness_male.html` — качество по полу
- `summary.json` — все числа одним файлом

3. Во втором терминале запустить Prometheus:

```bash
docker compose -f monitoring/docker-compose.yml up -d
```

Подождать около 15 секунд и открыть:

- метрики: http://127.0.0.1:9108/metrics
- Prometheus: http://localhost:9090
- алерт: http://localhost:9090/alerts

Алерт `CreditModelF1Degraded` должен быть в состоянии **FIRING**: падение F1 больше 0.05.

4. Остановить:

```bash
docker compose -f monitoring/docker-compose.yml down
```

Процесс из шага 2 остановить в его терминале через Ctrl+C.

Только отчёты, без Prometheus:

```bash
poetry run python -m monitoring
```
