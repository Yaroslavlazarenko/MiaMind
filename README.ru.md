[🇬🇧 English](README.md) | [🇷🇺 Русский](README.ru.md) | [🇺🇦 Українська](README.uk.md)

# Мия

Мия — собеседница с собственным характером. Она помнит людей, видит фото и видео, слушает голосовые и отвечает текстом, голосом, картинкой или музыкой. Живёт она в Telegram, но это лишь один из её клиентов: с тем же ядром она может общаться где угодно.

## Устройство

```
clients/      telegram/, console.py          где Мия общается
   │
core/         mia.py, agent.py, scheduler.py  как она думает и помнит
   │
connectors/   memory, tasks, music, mcp, …   что она умеет
providers/    gemini, openai, anthropic      на какой модели работает
```

Ядро ничего не знает ни о Telegram, ни о конкретных инструментах, ни о конкретной модели. За этим следит тест `tests/test_structure.py`.

| Что добавить | Что написать | Пример |
|---|---|---|
| место для общения: Discord, сайт | `ChatClient` в `clients/` | `clients/console.py` |
| инструмент | метод с `@tool` в `Connector` в `connectors/` | `connectors/tasks.py` |
| сервис моделей | `LLMProvider` в `providers/` | `providers/openai.py` |

## Что она умеет

- **Любая модель.** Gemini, GPT и Claude, в том числе через шлюзы с тем же API. Основная и лёгкая модель могут быть от разных сервисов.
- **Группы без спама.** Лёгкая модель читает каждое сообщение группы и решает, стоит ли Мие отвечать.
- **Память.** Факты о людях, личные заметки и полная история с поиском по словам и датам. Личный факт остаётся в том чате, где его рассказали.
- **Долгие разговоры.** Старые сообщения превращаются в краткие пересказы, недавние хранятся дословно.
- **Медиа.** Фото, PDF, видео, кружочки, стикеры и ссылки на TikTok. Речь распознаёт Groq Whisper. Само видео смотрит только Gemini, другие модели получают речь и пометку.
- **Голос, картинки, музыка.** Для голосовых и рисования нужен ключ Gemini, какая бы модель ни вела разговор.
- **Инициатива.** Напоминания и повторяющиеся задачи, собственное чтение в интернете, а иногда и первое сообщение.
- **MCP.** Инструменты любого MCP-сервера по HTTP или SSE.

## Быстрый старт

Нужны Docker с Compose, токен от [@BotFather](https://t.me/BotFather) и ключ хотя бы одного сервиса моделей.

```bash
git clone https://github.com/Yaroslavlazarenko/MiaMind.git
cd MiaMind
cp .env.example .env
```

```env
BOT_TOKEN=...
OWNER_CHAT=...
MODEL=anthropic:claude-opus-5-6
LIGHT_MODEL=openai:gpt-4o
ANTHROPIC_API_KEY=...
OPENAI_API_KEY=...
```

```bash
mkdir -p data && sudo chown 1001 data
docker compose up -d --build
```

Все переменные описаны в `.env.example`. Чтобы Мия читала в группе всё, сделайте её администратором или отключите Group Privacy в @BotFather.

Разговор в терминале, без Telegram: `docker compose exec bot python -m clients.console`

## Настройки

Настройки хранятся в MongoDB и действуют со следующего сообщения:

```bash
docker compose exec bot python manage.py show
docker compose exec bot python manage.py set model gemini:gemini-3.5-flash
docker compose exec -T bot python manage.py set system_instruction - < system_instructions.md
```

MCP-серверы задаются настройкой `mcp_servers_config` или переменной `MCP_SERVERS_CONFIG` в `.env`:

```json
{
  "search": {"url": "https://mcp.exa.ai/mcp", "headers": {"Authorization": "Bearer YOUR_KEY"}},
  "images": {"url": "http://mcp-images:5173/sse", "type": "sse"}
}
```

Если серверу нужны файлы из чата, подключите к нему том `gemini_shared_media` в `/tmp/gemini_media`.

## Данные

В `./data` на хосте лежат логи и, по желанию, `cookies.txt`. Это cookies аккаунта YouTube в формате Netscape. Их использует только коннектор музыки: без них YouTube часто не отдаёт песни серверам. Возьмите запасной аккаунт.

`scripts/backup.sh ПАПКА` копирует базу и cookies и хранит последние 14 копий; запускайте его каждый день через cron.

## Если что-то сломалось

- **Перезапуск или падение.** Сообщения без ответа хранятся в базе, и Мия отвечает на них после запуска.
- **Зависание.** После двух минут без признаков жизни Мия завершает себя, и Docker запускает её снова.
- **Ошибки.** Мия пишет в `OWNER_CHAT` (ваш Telegram id), об одной проблеме один раз.
- **Мия совсем не запускается.** Вместо неё сообщит `scripts/watch.sh ПАПКА_С_КОПИЯМИ`; запускайте его каждые 5 минут через cron.

## Тесты

```bash
pip install -r requirements.txt pytest
docker run -d --rm -p 27017:27017 --ulimit nofile=64000 mongo:6.0
MONGO_TEST_URI=mongodb://localhost:27017 pytest tests
```

## Лицензия

MIT. Спасибо [GeminiMCPRelay](https://github.com/Kirillka999/GeminiMCPRelay.git) за первый MCP-шлюз.
