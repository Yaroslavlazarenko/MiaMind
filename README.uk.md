[🇬🇧 English](README.md) | [🇷🇺 Русский](README.ru.md) | [🇺🇦 Українська](README.uk.md)

# Мія

Мія — співрозмовниця з власним характером. Вона пам'ятає людей, бачить фото й відео, слухає голосові та відповідає текстом, голосом, картинкою чи музикою. Живе вона в Telegram, але це лише один з її клієнтів: з тим самим ядром вона може спілкуватися будь-де.

## Будова

```
clients/      telegram/, console.py          де Мія спілкується
   │
core/         mia.py, agent.py, scheduler.py  як вона думає і пам'ятає
   │
connectors/   memory, tasks, music, mcp, …   що вона вміє
providers/    gemini, openai, anthropic      на якій моделі працює
```

Ядро нічого не знає ні про Telegram, ні про конкретні інструменти, ні про конкретну модель. За цим стежить тест `tests/test_structure.py`.

| Що додати | Що написати | Приклад |
|---|---|---|
| місце для спілкування: Discord, сайт | `ChatClient` у `clients/` | `clients/console.py` |
| інструмент | метод з `@tool` у `Connector` в `connectors/` | `connectors/tasks.py` |
| сервіс моделей | `LLMProvider` у `providers/` | `providers/openai.py` |

## Що вона вміє

- **Будь-яка модель.** Gemini, GPT і Claude, зокрема через шлюзи з тим самим API. Основна й легка модель можуть бути від різних сервісів.
- **Групи без спаму.** Легка модель читає кожне повідомлення групи й вирішує, чи варто Мії відповідати.
- **Пам'ять.** Факти про людей, особисті нотатки й повна історія з пошуком за словами та датами. Особистий факт лишається в тому чаті, де його розповіли.
- **Довгі розмови.** Старі повідомлення стають стислими переказами, недавні зберігаються дослівно.
- **Медіа.** Фото, PDF, відео, кружечки, стікери та посилання на TikTok. Мовлення розпізнає Groq Whisper. Саме відео дивиться лише Gemini, інші моделі отримують мовлення та примітку.
- **Голос, картинки, музика.** Для голосових і малювання потрібен ключ Gemini, хоч би яка модель вела розмову.
- **Ініціатива.** Нагадування й повторювані завдання, власне читання в інтернеті, а іноді й перше повідомлення.
- **MCP.** Інструменти будь-якого MCP-сервера через HTTP або SSE.

## Швидкий старт

Потрібні Docker з Compose, токен від [@BotFather](https://t.me/BotFather) і ключ хоча б одного сервісу моделей.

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

Усі змінні описані в `.env.example`. Щоб Мія читала в групі все, зробіть її адміністратором або вимкніть Group Privacy в @BotFather.

Розмова в терміналі, без Telegram: `docker compose exec bot python -m clients.console`

## Налаштування

Налаштування зберігаються в MongoDB і діють з наступного повідомлення:

```bash
docker compose exec bot python manage.py show
docker compose exec bot python manage.py set model gemini:gemini-3.5-flash
docker compose exec -T bot python manage.py set system_instruction - < system_instructions.md
```

MCP-сервери задаються налаштуванням `mcp_servers_config` або змінною `MCP_SERVERS_CONFIG` у `.env`:

```json
{
  "search": {"url": "https://mcp.exa.ai/mcp", "headers": {"Authorization": "Bearer YOUR_KEY"}},
  "images": {"url": "http://mcp-images:5173/sse", "type": "sse"}
}
```

Якщо серверу потрібні файли з чату, під'єднайте до нього том `gemini_shared_media` у `/tmp/gemini_media`.

## Дані

У `./data` на хості лежать логи та, за бажанням, `cookies.txt`. Це cookies акаунта YouTube у форматі Netscape. Їх використовує лише конектор музики: без них YouTube часто не віддає пісні серверам. Візьміть запасний акаунт.

`scripts/backup.sh ТЕКА` копіює базу й cookies і зберігає останні 14 копій; запускайте його щодня через cron.

## Якщо щось зламалося

- **Перезапуск або падіння.** Повідомлення без відповіді зберігаються в базі, і Мія відповідає на них після запуску.
- **Зависання.** Після двох хвилин без ознак життя Мія завершує себе, і Docker запускає її знову.
- **Помилки.** Мія пише в `OWNER_CHAT` (ваш Telegram id), про одну проблему один раз.
- **Мія зовсім не запускається.** Замість неї повідомить `scripts/watch.sh ТЕКА_З_КОПІЯМИ`; запускайте його кожні 5 хвилин через cron.

## Тести

```bash
pip install -r requirements.txt pytest
docker run -d --rm -p 27017:27017 --ulimit nofile=64000 mongo:6.0
MONGO_TEST_URI=mongodb://localhost:27017 pytest tests
```

## Ліцензія

MIT. Дякуємо [GeminiMCPRelay](https://github.com/Kirillka999/GeminiMCPRelay.git) за перший MCP-шлюз.
