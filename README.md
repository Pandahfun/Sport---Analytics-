# Sports Events Telegram Bot

Бот показує спортивні події за обраним видом спорту, датою та лігою (дані: TheSportsDB).

## Локальний запуск
```
pip install -r requirements.txt
export BOT_TOKEN="токен"
python bot.py
```

## Деплой на Railway
1. Залий репозиторій на GitHub.
2. Railway → New Project → Deploy from GitHub repo.
3. Variables → додай `BOT_TOKEN`.
4. Деплой запуститься автоматично (`python bot.py`).
