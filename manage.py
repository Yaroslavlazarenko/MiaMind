"""Mia's settings from the command line. They live in MongoDB and apply to the next message, no restart needed.

  docker compose exec bot python manage.py show
  docker compose exec bot python manage.py get system_instruction > character.md
  docker compose exec -T bot python manage.py set system_instruction - < character.md
  docker compose exec bot python manage.py set model anthropic:claude-opus-5-6
  docker compose exec bot python manage.py set proactive.messaging_probability 0.2

A model is written as provider:model with the provider gemini, openai or anthropic; its key comes from `.env`.
An empty model means the older setting gemini_api_model or gemini_gatekeeper_model.

voice_instruction is her character for voice channels. Empty means system_instruction, but what that says about writing makes her dull there.

New sticker packs (sticker_set_names) are loaded when the bot starts.
"""
import asyncio
import json
import sys

from core.config import Config
from core.database import DatabaseManager
from core.llm import split_model
from providers import PROVIDERS

TEXT = ("model", "light_model", "gemini_api_model", "gemini_gatekeeper_model", "gemini_base_url", "gemini_api_key", "gemini_api_keys",
        "system_instruction", "voice_instruction", "sticker_set_names", "mcp_servers_config", "avatar_prompt")
SECRET = ("gemini_api_key", "gemini_api_keys", "mcp_servers_config")


def new_value(settings: dict, name: str, raw: str):
    """Check the value and return (field for MongoDB, value)."""
    if name.startswith("proactive."):
        old = (settings.get("proactive") or {}).get(name.split(".", 1)[1])
        if old is None:
            raise ValueError(f"unknown setting: {name}")
        value = raw if isinstance(old, str) else json.loads(raw)
        numbers = (int, float)
        same = isinstance(value, bool) == isinstance(old, bool) and (
            isinstance(value, type(old)) or (isinstance(value, numbers) and isinstance(old, numbers)))
        if not same:
            raise ValueError(f"{name} must look like {old!r}")
        return name, value
    if name not in TEXT:
        raise ValueError(f"unknown setting: {name}")
    if name == "system_instruction" and not raw.strip():
        raise ValueError("the character description must not be empty")
    if name in ("model", "light_model") and raw and split_model(raw)[0] not in PROVIDERS:
        raise ValueError(f"write the model as provider:model, with one of {', '.join(PROVIDERS)}")
    if name == "mcp_servers_config" and not isinstance(json.loads(raw or "{}"), dict):
        raise ValueError("mcp_servers_config must be a JSON object")
    return name, raw


def show(settings: dict) -> str:
    lines = []
    for name in TEXT:
        value = str(settings.get(name) or "")
        if name in SECRET and value:
            value = f"(set, {len(value)} characters)"
        elif len(value) > 80:
            value = f"{value[:77]}... ({len(value)} characters)"
        lines.append(f"{name} = {value!s}".replace("\n", " "))
    lines += [f"proactive.{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in (settings.get("proactive") or {}).items()]
    return "\n".join(lines)


async def main(args: list) -> int:
    if not args or args[0] not in ("show", "get", "set") or len(args) != {"show": 1, "get": 2, "set": 3}[args[0]]:
        print(__doc__)
        return 2
    config = Config()
    db = DatabaseManager(uri=config.mongo_uri, db_name=config.mongo_db_name)
    await db.connect()
    try:
        settings = await db.get_system_settings()
        if args[0] == "show":
            print(show(settings))
        elif args[0] == "get":
            value = settings
            for part in args[1].split("."):
                value = (value or {}).get(part)
            print("" if value is None else value)
        else:
            field, value = new_value(settings, args[1], sys.stdin.read() if args[2] == "-" else args[2])
            await db.update_system_settings({field: value})
            print(f"{field} saved")
    except ValueError as e:
        print(f"Not saved: {e}", file=sys.stderr)
        return 1
    finally:
        await db.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
