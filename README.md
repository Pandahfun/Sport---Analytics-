# Football Events Telegram Bot (API-Football)

Фільтри: день → топ-ліги / країна → ліга.

## Змінні оточення
| Змінна | Обов'язкова | Значення |
|---|---|---|
| BOT_TOKEN | так | токен від @BotFather |
| API_FOOTBALL_KEY | так | ключ з dashboard.api-football.com |
| ANTHROPIC_API_KEY | для AI-аналізу | ключ з console.anthropic.com |
| ANTHROPIC_MODEL | ні | claude-haiku-5-5 (за замовчуванням) |
| API_FOOTBALL_HOST | ні | v3.football.api-sports.io (за замовчуванням) |
| TIMEZONE | ні | Europe/Kyiv (за замовчуванням) |

## Запуск
pip install -r requirements.txt && python bot.py

## Railway
Deploy from GitHub repo → Variables → додати змінні вище.
