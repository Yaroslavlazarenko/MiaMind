import logging
from datetime import datetime
from motor.motor_asyncio import AsyncIOMotorClient
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

class ChatContext:
    """A unified interface for interacting with the current chat context (User or Group)."""
    def __init__(self, db_manager, context_id: int, is_group: bool, document: Dict[str, Any]):
        self._db = db_manager
        self.id = context_id
        self.is_group = is_group
        self.doc = document
        self.settings = document.get("settings", {})
        self.history = document.get("history", [])

    @property
    def is_disabled(self) -> bool:
        return self.settings.get("is_global_disabled", False)

    def responds_to(self, msg_type: str) -> bool:
        """Check if the context allows responding to a specific message type (e.g., 'text', 'voice')."""
        return self.settings.get(f"responds_to_{msg_type}", True)

    async def add_message(
        self,
        role: str,
        text: str,
        message_id: int,
        timestamp: str = None,
        reactions: list = None,
        pending: bool = False,
        media_type: str = None,
        file_id: str = None,
    ):
        """Add a message to the history and permanent log.

        If pending=True, the message is saved to DB immediately (crash-safe),
        but marked as pending in-memory so _convert_history_to_gemini() skips it.
        Call confirm_message() after generation to clear the pending flag.
        """
        msg = {"role": role, "text": text, "message_id": message_id}
        if timestamp:
            msg["timestamp"] = timestamp
        if reactions:
            msg["reactions"] = reactions
        if media_type:
            msg["media_type"] = media_type
        if file_id:
            msg["file_id"] = file_id
        if pending:
            msg["pending"] = True

        # Permanent storage
        perm_msg = {
            "chat_id": self.id,
            "role": role,
            "text": text,
            "message_id": message_id,
            "date": datetime.utcnow(),
            "timestamp_str": timestamp
        }
        if media_type:
            perm_msg["media_type"] = media_type
        if file_id:
            perm_msg["file_id"] = file_id
        await self._db.messages.insert_one(perm_msg)

        # Strip the pending flag before writing to DB — it's only for in-memory use
        db_msg = {k: v for k, v in msg.items() if k != "pending"}
        if self.is_group:
            await self._db.append_group_history(self.id, db_msg)
        else:
            await self._db.append_user_history(self.id, db_msg)
        self.history.append(msg)

    def confirm_message(self, message_id: int):
        """Remove the pending flag from a message in-memory after generation completes.

        This is a pure in-memory operation — the DB copy was already written
        correctly without the pending flag.
        """
        for msg in self.history:
            if msg.get("message_id") == message_id and msg.get("pending"):
                msg.pop("pending", None)
                break

    async def update_user_message_text(self, message_id: int, new_text: str, edited_at_str: str) -> Optional[str]:
        """
        Updates an existing user message in history when edited.
        Records edit history (old_text, new_text, edited_at_str).
        Returns the previous text if found.
        """
        old_text = None
        for msg in self.history:
            if msg.get("message_id") == message_id:
                old_text = msg.get("text", "")
                msg["text"] = new_text
                edits = msg.setdefault("edit_history", [])
                edits.append({
                    "old_text": old_text,
                    "new_text": new_text,
                    "edited_at_str": edited_at_str,
                    "edited_at": datetime.utcnow()
                })
                break

        if old_text is None:
            perm = await self._db.messages.find_one({"chat_id": self.id, "message_id": message_id})
            if perm:
                old_text = perm.get("text", "")

        try:
            collection = self._db.groups if self.is_group else self._db.users
            query_field = "telegram_chat_id" if self.is_group else "telegram_id"
            await collection.update_one(
                {query_field: self.id, "history.message_id": message_id},
                {
                    "$set": {"history.$.text": new_text},
                    "$push": {
                        "history.$.edit_history": {
                            "old_text": old_text or "",
                            "new_text": new_text,
                            "edited_at_str": edited_at_str,
                            "edited_at": datetime.utcnow()
                        }
                    }
                }
            )
        except Exception as e:
            pass

        try:
            await self._db.messages.update_one(
                {"chat_id": self.id, "message_id": message_id},
                {
                    "$set": {"text": new_text, "edited_at": datetime.utcnow(), "edited_at_str": edited_at_str},
                    "$push": {
                        "edit_history": {
                            "old_text": old_text or "",
                            "new_text": new_text,
                            "edited_at_str": edited_at_str,
                            "edited_at": datetime.utcnow()
                        }
                    }
                }
            )
        except Exception as e:
            pass

        return old_text

    async def edit_bot_message(self, message_id: int, new_text: str) -> Optional[str]:
        """
        Edits an existing bot message in history, marking old text and new text.
        Returns the old text if found and edited, or None.
        """
        old_text = None
        # 1. Update in-memory history
        for msg in self.history:
            if msg.get("message_id") == message_id:
                old_text = msg.get("text", "")
                msg["text"] = new_text
                # Track edit history in metadata
                edits = msg.setdefault("edit_history", [])
                edits.append({
                    "old_text": old_text,
                    "new_text": new_text,
                    "edited_at": datetime.utcnow()
                })
                break

        if old_text is None:
            # Check permanent messages collection if not in short memory
            perm = await self._db.messages.find_one({"chat_id": self.id, "message_id": message_id})
            if perm:
                old_text = perm.get("text", "")

        # 2. Update DB recent history array
        try:
            if self.is_group:
                await self._db.groups.update_one(
                    {"telegram_chat_id": self.id, "history.message_id": message_id},
                    {
                        "$set": {"history.$.text": new_text},
                        "$push": {
                            "history.$.edit_history": {
                                "old_text": old_text or "",
                                "new_text": new_text,
                                "edited_at": datetime.utcnow()
                            }
                        }
                    }
                )
            else:
                await self._db.users.update_one(
                    {"telegram_id": self.id, "history.message_id": message_id},
                    {
                        "$set": {"history.$.text": new_text},
                        "$push": {
                            "history.$.edit_history": {
                                "old_text": old_text or "",
                                "new_text": new_text,
                                "edited_at": datetime.utcnow()
                            }
                        }
                    }
                )
        except Exception as e:
            pass

        # 3. Update permanent messages log
        try:
            await self._db.messages.update_one(
                {"chat_id": self.id, "message_id": message_id},
                {
                    "$set": {"text": new_text, "edited_at": datetime.utcnow()},
                    "$push": {
                        "edit_history": {
                            "old_text": old_text or "",
                            "new_text": new_text,
                            "edited_at": datetime.utcnow()
                        }
                    }
                }
            )
        except Exception as e:
            pass

        return old_text

    async def update_settings(self, settings: Dict[str, Any]):
        """Update settings for the current context."""
        if self.is_group:
            await self._db.update_group_settings(self.id, settings)
        else:
            await self._db.update_user_settings(self.id, settings)
        self.settings.update(settings)

    async def clear_history(self):
        """Clear the entire history for the current context."""
        if self.is_group:
            await self._db.clear_group_history(self.id)
        else:
            await self._db.clear_user_history(self.id)
        self.history = []

    async def replace_history(self, new_history: list):
        """Replace the entire history with a summarized version."""
        if self.is_group:
            await self._db.groups.update_one(
                {"telegram_chat_id": self.id},
                {"$set": {"history": new_history}}
            )
        else:
            await self._db.users.update_one(
                {"telegram_id": self.id},
                {"$set": {"history": new_history}}
            )
        self.history = new_history

    async def update_message_reactions(self, message_id: int, reactions: list):
        """Update reactions for a message in local memory and database."""
        # Update in-memory
        for msg in self.history:
            if msg.get("message_id") == message_id:
                msg["reactions"] = reactions
                break
        # Update in database
        await self._db.update_message_reactions(self.id, self.is_group, message_id, reactions)


class DatabaseManager:
    def __init__(self, uri: str, db_name: str):
        self.client = AsyncIOMotorClient(uri)
        self.db = self.client[db_name]
        self.users = self.db['users']
        self.groups = self.db['groups']
        self.stickers = self.db['stickers']
        self.messages = self.db['messages']
        self.world_memory = self.db['world_memory']
        self.auto_memory = self.db['auto_memory']
        self.scheduled_tasks = self.db['scheduled_tasks']
        self.links = self.db['links']
        self.diary = self.db['diary']
        self.music_history = self.db['music_history']

    async def _setup_indexes(self):
        """Create necessary indexes for performance."""
        try:
            await self.users.create_index("telegram_id", unique=True)
            await self.groups.create_index("telegram_chat_id", unique=True)
            await self.links.create_index("members", unique=True)
            await self.diary.create_index([("start", 1)])
            await self.diary.create_index([("doing", "text"), ("happened", "text")], default_language="russian")
            await self.messages.create_index([("chat_id", 1), ("date", -1)])
            await self.messages.create_index([("text", "text")])
            await self.world_memory.create_index([("created_at", -1)])
            await self.world_memory.create_index([("compressed", 1), ("created_at", -1)])
            await self.auto_memory.create_index([("chat_id", 1), ("updated_at", -1)])
            await self.auto_memory.create_index([("chat_id", 1), ("topic", 1)], unique=True)
            await self.scheduled_tasks.create_index([("chat_id", 1), ("status", 1)])
            await self.scheduled_tasks.create_index([("status", 1), ("next_run_at", 1)])
            await self.music_history.create_index([("chat_id", 1), ("at", -1)])
            logger.info("MongoDB indexes created successfully.")
        except Exception as e:
            logger.error(f"Error creating MongoDB indexes: {e}")

    async def connect(self):
        """Verify connection and setup indexes."""
        try:
            # Ping the server to verify connection
            await self.client.admin.command('ping')
            logger.info("Successfully connected to MongoDB.")
            await self._setup_indexes()
        except Exception as e:
            logger.critical(f"Failed to connect to MongoDB: {e}")
            raise

    async def close(self):
        """Close the database connection."""
        self.client.close()
        logger.info("MongoDB connection closed.")

    # --- Several accounts of one person ---

    async def accounts_of(self, account_id: Any) -> List[Any]:
        """All accounts of the person, this one first. A group is only itself."""
        found = await self.links.find_one({"members": account_id})
        return [account_id] + [m for m in found["members"] if m != account_id] if found else [account_id]

    async def link_accounts(self, one: Any, other: Any):
        members = list(dict.fromkeys(await self.accounts_of(one) + await self.accounts_of(other)))
        await self.links.delete_many({"members": {"$in": members}})
        await self.links.insert_one({"members": members, "at": datetime.utcnow()})

    async def separate_account(self, account_id: Any):
        rest = (await self.accounts_of(account_id))[1:]
        await self.links.delete_many({"members": account_id})
        if len(rest) > 1:
            await self.links.insert_one({"members": rest, "at": datetime.utcnow()})

    async def _accounts_here(self, user_id: Any, chat_id: Any) -> List[Any]:
        """Whose facts may be used: all accounts of the person in their own private chats, elsewhere only this one."""
        accounts = await self.accounts_of(user_id)
        return accounts if chat_id in accounts else [user_id]

    # --- System Settings ---
    async def get_system_settings(self) -> Dict[str, Any]:
        """Get the global system settings, merging DB overrides with Config defaults if needed."""
        settings = await self.db['system_settings'].find_one({"_id": "global"})
        
        default_avatar_prompt = (
            "Опиши эту аватарку пользователя в Telegram в 2-3 предложениях. "
            "Что на ней изображено, какой стиль, цвета, атмосфера? "
            "Пиши от первого лица (ты — Мия Zareva), как будто ты сама смотришь на неё. "
            "Будь дружелюбной и подмечай интересные детали."
        )
        
        if not settings:
            try:
                with open("system_instructions.md", "r", encoding="utf-8") as f:
                    default_prompt = f.read()
            except Exception:
                default_prompt = "You are Mia Zareva."

            settings = {
                "_id": "global",
                "gemini_api_model": "",
                "gemini_gatekeeper_model": "",
                "gemini_base_url": "",
                "gemini_api_key": "",
                "gemini_api_keys": "",
                "mcp_servers_config": "{}",
                "system_instruction": default_prompt,
                "sticker_set_name": "MelieTheCat",
                "avatar_prompt": default_avatar_prompt
            }
            await self.db['system_settings'].insert_one(settings)
        else:
            # Ensure defaults exist
            updates = {}
            if "sticker_set_name" not in settings:
                updates["sticker_set_name"] = "MelieTheCat"
                settings["sticker_set_name"] = "MelieTheCat"
            if "avatar_prompt" not in settings:
                updates["avatar_prompt"] = default_avatar_prompt
                settings["avatar_prompt"] = default_avatar_prompt
            if "gemini_api_key" not in settings:
                updates["gemini_api_key"] = ""
                settings["gemini_api_key"] = ""
            if "gemini_api_keys" not in settings:
                updates["gemini_api_keys"] = ""
                settings["gemini_api_keys"] = ""
                
            if updates:
                await self.db['system_settings'].update_one({"_id": "global"}, {"$set": updates})
        return settings

    async def update_system_settings(self, updates: Dict[str, Any]):
        """Update the global system settings."""
        await self.db['system_settings'].update_one(
            {"_id": "global"},
            {"$set": updates},
            upsert=True
        )

    # --- User Methods ---

    async def get_or_create_user(self, telegram_id: int, username: str = None, first_name: str = None, last_name: str = None) -> Dict[str, Any]:
        user = await self.users.find_one({"telegram_id": telegram_id})
        if not user:
            user = {
                "telegram_id": telegram_id,
                "username": username,
                "first_name": first_name,
                "last_name": last_name,
                "settings": {
                    "is_global_disabled": False,
                    "responds_to_text": True,
                    "responds_to_voice": True,
                    "responds_to_photo": True,
                    "responds_to_video_note": True,
                    "responds_to_sticker": True,
                },
                "avatar_file_unique_id": None,
                "avatar_description": None,
                "avatar_last_checked": None,
                "history": []
            }
            await self.users.insert_one(user)
        else:
            # Dynamically update user metadata if changed
            updates = {}
            # Only what is known: background jobs ask for a user by id alone
            if username is not None and user.get("username") != username:
                updates["username"] = username
            if first_name is not None and user.get("first_name") != first_name:
                updates["first_name"] = first_name
            if last_name is not None and user.get("last_name") != last_name:
                updates["last_name"] = last_name
            
            if updates:
                await self.users.update_one({"telegram_id": telegram_id}, {"$set": updates})
                user.update(updates)
        return user

    async def update_user_settings(self, telegram_id: int, settings: Dict[str, Any]):
        await self.users.update_one(
            {"telegram_id": telegram_id},
            {"$set": {f"settings.{k}": v for k, v in settings.items()}}
        )

    async def save_user_fact(self, telegram_id: int, fact: str, source: str, chat_id: int, is_global: bool = False, category: str = "other", confidence: float = 1.0, expires_at: Optional[str] = None):
        """Save a persistent fact about a user. Scoped by chat_id to prevent leaking private info to groups.
        If expires_at (ISO date string YYYY-MM-DD) is specified, the fact is temporary and expires after that date."""
        await self.get_or_create_user(telegram_id)  # who has only spoken in a voice channel is not known yet
        await self.users.update_one(
            {"telegram_id": telegram_id},
            {"$push": {
                "facts": {
                    "fact": fact,
                    "source": source,
                    "chat_id": chat_id,
                    "is_global": is_global,
                    "category": category,
                    "confidence": confidence,
                    "date": datetime.utcnow(),
                    "last_confirmed": datetime.utcnow(),
                    "expires_at": expires_at,
                    "superseded_by": None
                }
            }}
        )

    async def get_user_facts(self, telegram_id: int, current_chat_id: int, also: Iterable = ()) -> List[Dict[str, Any]]:
        """Retrieve facts about a user that are either global or explicitly scoped to the current chat or the chats in `also`.
        Filters out superseded facts and expired temporary facts, sorting by last_confirmed descending."""
        accounts = await self._accounts_here(telegram_id, current_chat_id)
        users = await self.users.find({"telegram_id": {"$in": accounts}}, {"facts": 1}).to_list(None)
        all_facts = [f for user in users for f in user.get("facts", [])]
        here = {current_chat_id, *also, *(accounts if current_chat_id in accounts else ())}
        now_utc = datetime.utcnow()
        today_str = now_utc.strftime("%Y-%m-%d")
        filtered = []
        for f in all_facts:
            if f.get("superseded_by") is not None:
                continue
            if f.get("chat_id") not in here and not f.get("is_global", False):
                continue

            # Check if temporary fact has expired by date
            expires_at = f.get("expires_at")
            if expires_at and isinstance(expires_at, str):
                if expires_at < today_str:
                    continue  # Expired temporary fact

            # Fallback backward-compatibility for lifespan_days if any
            lifespan = f.get("lifespan_days")
            if lifespan is not None and lifespan > 0:
                last_time = f.get("last_confirmed") or f.get("date")
                if last_time:
                    delta_days = (now_utc - last_time.replace(tzinfo=None)).total_seconds() / 86400.0
                    if delta_days > lifespan:
                        continue

            filtered.append(f)

        def sort_key(f):
            return f.get("last_confirmed") or f.get("date") or datetime.min
        filtered.sort(key=sort_key, reverse=True)

        return filtered

    async def delete_user_fact(self, telegram_id: int, fact_text: str, chat_id: int):
        """Remove or mark a fact as deleted when it is no longer true or relevant."""
        try:
            await self.users.update_many(
                {"telegram_id": {"$in": await self._accounts_here(telegram_id, chat_id)}},
                {"$pull": {
                    "facts": {"fact": fact_text}
                }}
            )
            logger.info(f"Deleted user fact for {telegram_id}: '{fact_text[:50]}...'")
        except Exception as e:
            logger.error(f"Failed to delete user fact for {telegram_id}: {e}")

    async def supersede_user_fact(self, telegram_id: int, old_fact_text: str, new_fact_text: str, chat_id: int):
        """Mark an existing fact as superseded by a new contradicting fact.
        Uses arrayFilters to find and update the specific fact in the array."""
        try:
            await self.users.update_many(
                {"telegram_id": {"$in": await self._accounts_here(telegram_id, chat_id)}},
                {"$set": {
                    "facts.$[elem].superseded_by": new_fact_text,
                }},
                array_filters=[{
                    "elem.fact": old_fact_text,
                    "elem.superseded_by": None
                }]
            )
            logger.info(f"Superseded fact for user {telegram_id}: '{old_fact_text[:50]}...' -> '{new_fact_text[:50]}...'")
        except Exception as e:
            logger.error(f"Failed to supersede fact for user {telegram_id}: {e}")

    async def confirm_user_fact(self, telegram_id: int, fact_text: str, chat_id: int, expires_at: Optional[str] = None):
        """Update last_confirmed timestamp for an existing fact, and optionally update its expiration date."""
        try:
            update_fields: Dict[str, Any] = {
                "facts.$[elem].last_confirmed": datetime.utcnow()
            }
            if expires_at is not None:
                update_fields["facts.$[elem].expires_at"] = expires_at

            await self.users.update_many(
                {"telegram_id": {"$in": await self._accounts_here(telegram_id, chat_id)}},
                {"$set": update_fields},
                array_filters=[{
                    "elem.fact": fact_text,
                    "elem.superseded_by": None
                }]
            )
            logger.info(f"Confirmed fact for user {telegram_id}: '{fact_text[:50]}...'")
        except Exception as e:
            logger.error(f"Failed to confirm fact for user {telegram_id}: {e}")

    async def append_user_history(self, telegram_id: int, message: Dict[str, Any], max_history: int = 200):
        update_op: Dict[str, Any] = {
            "$push": {
                "history": {
                    "$each": [message],
                    "$slice": -max_history
                }
            },
            "$inc": {"private_message_count": 1}
        }

        await self.users.update_one(
            {"telegram_id": telegram_id},
            update_op
        )
        
    async def clear_user_history(self, telegram_id: int):
        await self.users.update_one(
            {"telegram_id": telegram_id},
            {"$set": {"history": []}}
        )

    # --- Group Methods ---

    async def get_or_create_group(self, telegram_chat_id: int, name: str) -> Dict[str, Any]:
        group = await self.groups.find_one({"telegram_chat_id": telegram_chat_id})
        if not group:
            group = {
                "telegram_chat_id": telegram_chat_id,
                "name": name,
                "settings": {
                    "is_global_disabled": False,
                    "responds_to_text": True,
                    "responds_to_voice": True,
                    "responds_to_photo": True,
                    "responds_to_video_note": True,
                    "responds_to_sticker": True,
                },
                "history": []
            }
            await self.groups.insert_one(group)
        else:
            if group.get("name") != name:
                await self.groups.update_one({"telegram_chat_id": telegram_chat_id}, {"$set": {"name": name}})
                group["name"] = name
        return group

    async def update_group_settings(self, telegram_chat_id: int, settings: Dict[str, Any]):
        await self.groups.update_one(
            {"telegram_chat_id": telegram_chat_id},
            {"$set": {f"settings.{k}": v for k, v in settings.items()}}
        )

    async def append_group_history(self, telegram_chat_id: int, message: Dict[str, Any], max_history: int = 200):
        await self.groups.update_one(
            {"telegram_chat_id": telegram_chat_id},
            {
                "$push": {
                    "history": {
                        "$each": [message],
                        "$slice": -max_history
                    }
                }
            }
        )

    async def clear_group_history(self, telegram_chat_id: int):
        await self.groups.update_one(
            {"telegram_chat_id": telegram_chat_id},
            {"$set": {"history": []}}
        )

    async def update_message_reactions(self, chat_id: int, is_group: bool, message_id: int, reactions: list):
        """Update reactions for a specific message in history."""
        collection = self.groups if is_group else self.users
        query_field = "telegram_chat_id" if is_group else "telegram_id"

        # Positional operator $ updates the specific element in the 'history' array matching message_id
        await collection.update_one(
            {query_field: chat_id, "history.message_id": message_id},
            {"$set": {"history.$.reactions": reactions}}
        )

    async def queue_research_topic(self, chat_id: int, user_id: Optional[int], search_query: str, topic_label: str):
        """Add a research topic request to the research queue (storing chat/user metadata purely for DB tracking)."""
        doc = {
            "chat_id": chat_id,
            "user_id": user_id,
            "search_query": search_query.strip(),
            "topic_label": topic_label.strip(),
            "created_at": datetime.utcnow()
        }
        await self.db['research_queue'].insert_one(doc)
        logger.info(f"Queued research topic: '{topic_label}' query: '{search_query}' (chat: {chat_id})")

    async def get_all_queued_research_topics(self) -> List[Dict[str, Any]]:
        """Retrieve all currently queued research topics."""
        return await self.db['research_queue'].find().sort("created_at", 1).to_list(50)

    async def delete_queued_research_topic(self, topic_id) -> bool:
        """Remove a queued topic after it has been researched."""
        result = await self.db['research_queue'].delete_one({"_id": topic_id})
        return result.deleted_count > 0

    # --- Auto Memory (Mia's personal notes per chat) ---

    async def save_auto_memory(self, chat_id: int, user_id: int, topic: str, content: str, max_entries: int = 30):
        """Save or update a personal memory note. Upserts by (chat_id, topic).
        If max_entries is exceeded, removes the least recently used entry."""
        now = datetime.utcnow()
        # A note about the same thing may have been made in another private chat of the person. Never write into a chat nearby:
        # a closed channel knows the open ones, but not the other way round
        existing = await self.auto_memory.find_one({"chat_id": {"$in": await self.accounts_of(chat_id)}, "topic": topic}, {"chat_id": 1})
        if existing:
            chat_id = existing["chat_id"]
        result = await self.auto_memory.update_one(
            {"chat_id": chat_id, "topic": topic},
            {
                "$set": {
                    "content": content,
                    "updated_at": now,
                    "user_id": user_id,
                },
                "$setOnInsert": {
                    "created_at": now,
                    "access_count": 0,
                }
            },
            upsert=True
        )

        # Enforce max entries per chat — remove LRU (oldest updated_at, lowest access_count)
        try:
            count = await self.auto_memory.count_documents({"chat_id": chat_id})
            if count > max_entries:
                # Find the least valuable entry: sort by access_count ASC, then updated_at ASC
                lru = await self.auto_memory.find(
                    {"chat_id": chat_id}
                ).sort([("access_count", 1), ("updated_at", 1)]).limit(1).to_list(1)
                if lru:
                    await self.auto_memory.delete_one({"_id": lru[0]["_id"]})
                    logger.info(f"Auto memory: evicted LRU entry '{lru[0].get('topic')}' for chat {chat_id}")
        except Exception as e:
            logger.error(f"Failed to enforce auto memory limit: {e}")

        action = "updated" if result.matched_count > 0 else "created"
        logger.info(f"Auto memory: {action} '{topic}' for chat {chat_id}")

    async def recall_auto_memory(self, chat_id: int, topic: str, also: Iterable = ()) -> Optional[Dict[str, Any]]:
        """Recall a memory by topic (case-insensitive partial match), first from this chat, then from those in `also`.
        Increments access_count and updates updated_at on access."""
        import re
        pattern = re.compile(re.escape(topic), re.IGNORECASE)
        entry = None
        for wanted in (topic, pattern):  # an exact match first
            for chats in (await self.accounts_of(chat_id), list(also)):
                entry = entry or await self.auto_memory.find_one({"chat_id": {"$in": chats}, "topic": wanted}, sort=[("updated_at", -1)])

        if entry:
            # Update access stats
            await self.auto_memory.update_one(
                {"_id": entry["_id"]},
                {
                    "$inc": {"access_count": 1},
                    "$set": {"updated_at": datetime.utcnow()}
                }
            )
            return entry
        return None

    async def get_auto_memory_topics(self, chat_id: int, limit: int = 20, also: Iterable = ()) -> List[Dict[str, Any]]:
        """Return topic labels and concise content previews for injection into the system prompt."""
        entries = await self.auto_memory.find(
            {"chat_id": {"$in": [*await self.accounts_of(chat_id), *also]}},
            {"topic": 1, "content": 1, "updated_at": 1, "_id": 0}
        ).sort("updated_at", -1).limit(limit).to_list(None)
        
        result = []
        for e in entries:
            content = e.get("content", "").replace("\n", " ").strip()
            preview = (content[:500] + "...") if len(content) > 500 else content
            result.append({
                "topic": e.get("topic", ""),
                "preview": preview,
                "updated_at": e.get("updated_at")
            })
        return result

    # --- Proactive Messaging State ---

    async def mark_chat_activity(self, chat_id: int, is_group: bool):
        """
        Called when a user/group sends any message to the bot.
        Resets the proactive 'awaiting_reply' flag and updates last activity time.
        """
        collection = self.groups if is_group else self.users
        query_field = "telegram_chat_id" if is_group else "telegram_id"

        await collection.update_one(
            {query_field: chat_id},
            {"$set": {
                "proactive.awaiting_reply": False,
                "proactive.last_user_message_at": datetime.utcnow(),
                "proactive.consecutive_ignored": 0
            }}
        )

    # --- Scheduled Tasks Management ---

    MAX_SCHEDULED_TASKS_PER_CHAT = 5
    MIN_RECURRING_INTERVAL_MINUTES = 30
    MAX_PREPARE_LEAD_MINUTES = 180

    @staticmethod
    def _parse_schedule_time(run_at_datetime: str) -> Optional[datetime]:
        from datetime import timezone, timedelta
        from zoneinfo import ZoneInfo

        odessa_tz = ZoneInfo("Europe/Kyiv")
        clean = (run_at_datetime or "").strip()
        if not clean:
            return None
        if len(clean) <= 5 and ":" in clean:
            try:
                parts = clean.split(":")
                h, m = int(parts[0]), int(parts[1])
                now_local = datetime.now(odessa_tz)
                target = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
                if target <= now_local:
                    target += timedelta(days=1)
                return target.astimezone(timezone.utc)
            except Exception:
                return None
        try:
            clean_iso = clean.replace(" ", "T")
            dt = datetime.fromisoformat(clean_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=odessa_tz)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _normalize_prepare_lead(minutes: Optional[int]) -> Optional[int]:
        if minutes is None:
            return None
        val = int(minutes)
        if val <= 0:
            return None
        return min(val, DatabaseManager.MAX_PREPARE_LEAD_MINUTES)

    async def create_scheduled_task(
        self,
        chat_id: int,
        creator_user_id: int,
        creator_name: str,
        task_description: str,
        delay_minutes: Optional[int] = None,
        run_at_datetime: Optional[str] = None,
        is_recurring: bool = False,
        interval_minutes: Optional[int] = None,
        is_group: bool = False,
        prepare_lead_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Create a scheduled task with chat limit and recurring interval enforcement."""
        import secrets
        from datetime import timezone, timedelta
        from zoneinfo import ZoneInfo
        ODESSA_TZ = ZoneInfo("Europe/Kyiv")

        # 1. Limit per chat check
        active_count = await self.scheduled_tasks.count_documents({
            "chat_id": chat_id,
            "status": "active"
        })
        if active_count >= self.MAX_SCHEDULED_TASKS_PER_CHAT:
            return {
                "error": f"Достигнут лимит активных задач для этого чата (максимум {self.MAX_SCHEDULED_TASKS_PER_CHAT}). "
                         f"Удалите неактуальные задачи через delete_scheduled_task, чтобы создать новую."
            }

        # 2. Enforce minimum interval for recurring tasks
        if is_recurring:
            if not interval_minutes or interval_minutes < self.MIN_RECURRING_INTERVAL_MINUTES:
                interval_minutes = max(int(interval_minutes or 60), self.MIN_RECURRING_INTERVAL_MINUTES)

        lead_minutes = self._normalize_prepare_lead(prepare_lead_minutes)

        # 3. Calculate initial execution time (next_run_at)
        now_utc = datetime.now(timezone.utc)
        next_run_at = None

        if delay_minutes is not None and delay_minutes > 0:
            next_run_at = now_utc + timedelta(minutes=delay_minutes)
        elif run_at_datetime:
            next_run_at = self._parse_schedule_time(run_at_datetime)

        if not next_run_at:
            # Fallback default: interval or 10 minutes
            default_delay = interval_minutes if (is_recurring and interval_minutes) else 10
            next_run_at = now_utc + timedelta(minutes=default_delay)

        # Ensure future time
        if next_run_at <= now_utc:
            next_run_at = now_utc + timedelta(minutes=5)

        task_id = f"task_{secrets.token_hex(3)}"
        task_doc = {
            "_id": task_id,
            "chat_id": chat_id,
            "is_group": is_group,
            "creator_user_id": creator_user_id,
            "creator_name": creator_name,
            "task_description": task_description,
            "is_recurring": is_recurring,
            "interval_minutes": interval_minutes if is_recurring else None,
            "prepare_lead_minutes": lead_minutes,
            "next_run_at": next_run_at,
            "last_run_at": None,
            "created_at": datetime.now(timezone.utc),
            "status": "active",
            "execution_count": 0,
            "last_error": None
        }

        await self.scheduled_tasks.insert_one(task_doc)
        local_run_str = next_run_at.astimezone(ODESSA_TZ).strftime("%Y-%m-%d %H:%M")

        return {
            "result": "Задача успешно создана и добавлена в расписание!",
            "task_id": task_id,
            "task_description": task_description,
            "next_run_at": f"{local_run_str} (время Одессы)",
            "is_recurring": is_recurring,
            "interval_minutes": interval_minutes if is_recurring else None,
            "prepare_minutes_before": lead_minutes,
            "active_tasks_in_chat": active_count + 1,
            "max_tasks_allowed": self.MAX_SCHEDULED_TASKS_PER_CHAT
        }

    async def get_scheduled_tasks(self, chat_id: int, status: str = "active") -> List[Dict[str, Any]]:
        """Retrieve scheduled tasks for a specific chat."""
        cursor = self.scheduled_tasks.find({
            "chat_id": chat_id,
            "status": status
        }).sort("next_run_at", 1)
        return await cursor.to_list(None)

    async def delete_scheduled_task(self, chat_id: int, task_id: str) -> bool:
        """Cancel and delete a scheduled task by ID in the given chat."""
        result = await self.scheduled_tasks.update_one(
            {"_id": task_id, "chat_id": chat_id, "status": "active"},
            {
                "$set": {"status": "cancelled", "cancelled_at": datetime.utcnow()},
                "$unset": {"prepared": "", "prep_retry_count": "", "next_prep_at": ""},
            }
        )
        return result.modified_count > 0

    async def edit_scheduled_task(
        self,
        chat_id: int,
        task_id: str,
        new_description: Optional[str] = None,
        new_next_run_at: Optional[datetime] = None,
        new_interval_minutes: Optional[int] = None,
        new_prepare_lead_minutes: Optional[int] = None,
    ) -> bool:
        """Update description, schedule time, recurrence interval, or preparation lead of an active task."""
        update_fields: Dict[str, Any] = {}
        if new_description:
            update_fields["task_description"] = new_description
        if new_next_run_at:
            update_fields["next_run_at"] = new_next_run_at
        if new_interval_minutes is not None:
            update_fields["interval_minutes"] = new_interval_minutes
        if new_prepare_lead_minutes is not None:
            update_fields["prepare_lead_minutes"] = self._normalize_prepare_lead(new_prepare_lead_minutes)

        if not update_fields:
            return False

        update_op: Dict[str, Any] = {"$set": update_fields}
        if new_description or new_next_run_at or new_prepare_lead_minutes is not None:
            update_op["$unset"] = {"prepared": "", "prep_retry_count": "", "next_prep_at": ""}

        result = await self.scheduled_tasks.update_one(
            {"_id": task_id, "chat_id": chat_id, "status": "active"},
            update_op
        )
        return result.modified_count > 0

    async def get_tasks_to_prepare(self, now: datetime) -> List[Dict[str, Any]]:
        """Find active tasks with `prepare_lead_minutes > 0` whose preparation window is open."""
        from datetime import timedelta

        cursor = self.scheduled_tasks.find({
            "status": "active",
            "prepare_lead_minutes": {"$gt": 0},
            "next_run_at": {"$gt": now},
        }).sort("next_run_at", 1).limit(20)
        candidates = await cursor.to_list(None)
        ready: List[Dict[str, Any]] = []
        now_utc = now if now.tzinfo else now.replace(tzinfo=None)
        for task in candidates:
            lead = int(task.get("prepare_lead_minutes") or 0)
            if lead <= 0:
                continue
            run_at = task.get("next_run_at")
            if run_at is None:
                continue
            run_cmp = run_at.replace(tzinfo=None) if run_at.tzinfo else run_at
            now_cmp = now_utc.replace(tzinfo=None) if now_utc.tzinfo else now_utc
            if now_cmp < run_cmp - timedelta(minutes=lead):
                continue
            prepared = task.get("prepared") or {}
            prep_for = prepared.get("for_run_at")
            if prep_for is not None:
                prep_cmp = prep_for.replace(tzinfo=None) if prep_for.tzinfo else prep_for
                if prep_cmp == run_cmp:
                    continue
            next_prep = task.get("next_prep_at")
            if next_prep is not None:
                next_prep_cmp = next_prep.replace(tzinfo=None) if next_prep.tzinfo else next_prep
                if now_cmp < next_prep_cmp:
                    continue
            ready.append(task)
        return ready

    async def save_prepared_scheduled_task(self, task_id: str, prepared: Dict[str, Any]) -> bool:
        """Persist a prepared answer for an active task's upcoming run."""
        result = await self.scheduled_tasks.update_one(
            {"_id": task_id, "status": "active"},
            {
                "$set": {"prepared": prepared, "last_error": None},
                "$unset": {"prep_retry_count": "", "next_prep_at": ""},
            }
        )
        return result.modified_count > 0

    async def set_scheduled_task_prep_failed(
        self,
        task_id: str,
        error: str,
        next_prep_at: Optional[datetime],
        prep_retry_count: int,
    ) -> None:
        """Schedule a preparation retry before `next_run_at`, or record the prep failure."""
        fields: Dict[str, Any] = {"last_error": error, "prep_retry_count": prep_retry_count}
        if next_prep_at is not None:
            fields["next_prep_at"] = next_prep_at
        await self.scheduled_tasks.update_one(
            {"_id": task_id, "status": "active"},
            {"$set": fields}
        )

    async def get_due_scheduled_tasks(self, now: datetime) -> List[Dict[str, Any]]:
        """Find active tasks whose scheduled run time has arrived."""
        cursor = self.scheduled_tasks.find({
            "status": "active",
            "next_run_at": {"$lte": now}
        }).sort("next_run_at", 1).limit(20)
        return await cursor.to_list(None)

    async def update_scheduled_task_after_run(
        self,
        task_id: str,
        next_run_at: Optional[datetime],
        is_recurring: bool,
        error: Optional[str] = None
    ):
        """Update task state after an execution cycle."""
        now = datetime.utcnow()
        update_doc: Dict[str, Any] = {
            "$inc": {"execution_count": 1},
            "$set": {
                "last_run_at": now,
                "last_error": error
            },
            "$unset": {
                "retry_count": "",
                "scheduled_for": "",
                "prepared": "",
                "prep_retry_count": "",
                "next_prep_at": "",
            }
        }
        if is_recurring and next_run_at:
            update_doc["$set"]["next_run_at"] = next_run_at
        else:
            update_doc["$set"]["status"] = "completed"

        await self.scheduled_tasks.update_one({"_id": task_id, "status": "active"}, update_doc)

    async def set_scheduled_task_failed(
        self,
        task_id: str,
        error: str,
        next_run_at: Optional[datetime],
        scheduled_for: Optional[datetime] = None,
        retry_count: int = 0
    ):
        """Plan another run after a failure, or end the task as `failed` when next_run_at is None.

        scheduled_for keeps the regular time while next_run_at points at a retry.
        """
        fields: Dict[str, Any] = {"last_error": error}
        update_doc: Dict[str, Any] = {"$set": fields}
        if next_run_at:
            fields["next_run_at"] = next_run_at
        else:
            fields["status"] = "failed"
        if scheduled_for:
            fields.update(scheduled_for=scheduled_for, retry_count=retry_count)
        else:
            update_doc["$unset"] = {
                "retry_count": "",
                "scheduled_for": "",
                "prepared": "",
                "prep_retry_count": "",
                "next_prep_at": "",
            }
        # The filter matters: the user may have cancelled the task while it was running
        await self.scheduled_tasks.update_one({"_id": task_id, "status": "active"}, update_doc)

    async def get_recent_messages(self, chat_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        """Retrieve the most recent messages for a chat in chronological order."""
        cursor = self.messages.find({"chat_id": chat_id}).sort("_id", -1).limit(limit)
        docs = await cursor.to_list(length=limit)
        docs.reverse()
        return docs

    async def record_played_music(
        self,
        chat_id: Any,
        track_id: str,
        title: str,
        performer: str = "",
        query: str = "",
        max_entries: int = 30,
    ) -> None:
        """Persist played track history per chat so repeats stay blocked across restarts and sessions."""
        await self.music_history.insert_one({
            "chat_id": chat_id,
            "track_id": track_id or "",
            "title": title or "",
            "performer": performer or "",
            "query": query or "",
            "at": datetime.utcnow(),
        })
        cursor = self.music_history.find({"chat_id": chat_id}, {"_id": 1}).sort("at", -1).skip(max_entries)
        stale_ids = [doc["_id"] for doc in await cursor.to_list(length=50)]
        if stale_ids:
            await self.music_history.delete_many({"_id": {"$in": stale_ids}})

    async def get_recent_music(self, chat_id: Any, limit: int = 20) -> List[Dict[str, Any]]:
        """Retrieve recently played tracks for a chat in chronological order (oldest to newest)."""
        cursor = self.music_history.find({"chat_id": chat_id}).sort("at", -1).limit(limit)
        docs = await cursor.to_list(length=limit)
        docs.reverse()
        return docs

    async def get_chat_context(self, chat_id: Any) -> ChatContext:
        """A chat by its id. Telegram groups have negative numbers, groups of other clients are known by their document."""
        group = await self.groups.find_one({"telegram_chat_id": chat_id})
        if group or (isinstance(chat_id, int) and chat_id < 0):
            return ChatContext(self, chat_id, True, group or await self.get_or_create_group(chat_id, "Group"))
        return ChatContext(self, chat_id, False, await self.get_or_create_user(chat_id))
