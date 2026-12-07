# Збирач графіків Маячка

Раз на ~15 хв GitHub Actions качає графік відключень (дзеркало + сайт оператора) і дописує кожну нову версію.
Дані лежать у `docs/data` і доступні на сайті: https://daskr997.github.io/Mayachok/data/schedules/mykolaiv__5.2.json

- `schedules/<оператор>__<черга>.json` — підсумок для Ритму (30 діб + stats)
- `versions/<оператор>__<черга>.json` — сирі версії за 3 доби
- `schedules/_status.json` — «збирач живий» (час останньої перевірки)

Графіки відключень і так публікує обленерго: тут лише історія, коли й як вони змінювались. Особистих даних немає.
Запуск вручну: `python collector/collect.py --out docs/data`. Тести: `python -m pytest collector -q`.
