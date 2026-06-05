import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional convenience for local runs
    load_dotenv = None


if load_dotenv:
    load_dotenv()


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def data_file_from_env() -> Path:
    explicit_path = os.getenv("DATA_FILE", "").strip()
    if explicit_path:
        return Path(explicit_path)

    railway_volume_path = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    if railway_volume_path:
        return Path(railway_volume_path) / "chats.json"

    return Path("chats.json")


BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
DATA_FILE = data_file_from_env()
POLL_TIMEOUT_SECONDS = int(os.getenv("POLL_TIMEOUT_SECONDS", "30"))
QUEUE_POLL_SECONDS = int(os.getenv("QUEUE_POLL_SECONDS", "5"))
QUEUE_MAX_SENDS_PER_TICK = int(os.getenv("QUEUE_MAX_SENDS_PER_TICK", "100"))
CHAT_INFO_TTL_SECONDS = int(os.getenv("CHAT_INFO_TTL_SECONDS", "21600"))

# Telegram's free broadcast limit is about 30 messages/second. Keep a margin.
GLOBAL_MESSAGES_PER_SECOND = float(os.getenv("GLOBAL_MESSAGES_PER_SECOND", "25"))
SINGLE_CHAT_MIN_SECONDS = float(os.getenv("SINGLE_CHAT_MIN_SECONDS", "1.05"))
GROUP_CHAT_MIN_SECONDS = float(os.getenv("GROUP_CHAT_MIN_SECONDS", "3.1"))
SLOW_MODE_BUFFER_SECONDS = float(os.getenv("SLOW_MODE_BUFFER_SECONDS", "1.0"))
FLOOD_RETRY_BUFFER_SECONDS = float(os.getenv("FLOOD_RETRY_BUFFER_SECONDS", "1.0"))
MAX_SEND_ATTEMPTS = int(os.getenv("MAX_SEND_ATTEMPTS", "5"))
COMMAND_MAX_WAIT_SECONDS = float(os.getenv("COMMAND_MAX_WAIT_SECONDS", "10"))
ALLOW_PAID_BROADCAST = env_bool("ALLOW_PAID_BROADCAST", False)

ADMIN_USER_IDS = {
    int(part)
    for part in os.getenv("ADMIN_USER_IDS", "").replace(";", ",").split(",")
    if part.strip().lstrip("-").isdigit()
}

API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
GROUP_TYPES = {"group", "supergroup"}
BOT_USER_ID: int | None = None
NEXT_GLOBAL_SEND_AT = 0.0
CHAT_LAST_SEND_AT: dict[str, float] = {}


class TelegramApiError(RuntimeError):
    def __init__(self, method: str, payload: dict[str, Any] | None, description: str):
        self.method = method
        self.payload = payload or {}
        self.error_code = self.payload.get("error_code")
        self.description = description
        self.parameters = self.payload.get("parameters") or {}
        super().__init__(f"{method}: {description}")

    @property
    def retry_after(self) -> int | None:
        value = self.parameters.get("retry_after")
        return int(value) if isinstance(value, int) else None

    @property
    def migrate_to_chat_id(self) -> int | None:
        value = self.parameters.get("migrate_to_chat_id")
        return int(value) if isinstance(value, int) else None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_ts() -> float:
    return time.time()


def target_key(chat_id: int | str, message_thread_id: int | None = None) -> str:
    if message_thread_id:
        return f"{chat_id}:{message_thread_id}"
    return str(chat_id)


def load_state() -> dict[str, Any]:
    if not DATA_FILE.exists():
        return {"offset": None, "chats": {}, "queue": [], "last_sent_by_chat": {}}

    with DATA_FILE.open("r", encoding="utf-8") as file:
        state = json.load(file)

    state.setdefault("offset", None)
    state.setdefault("chats", {})
    state.setdefault("queue", [])
    state.setdefault("last_sent_by_chat", {})
    return state


def save_state(state: dict[str, Any]) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = DATA_FILE.with_suffix(DATA_FILE.suffix + ".tmp")
    with tmp_file.open("w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")
    tmp_file.replace(DATA_FILE)


def api(method: str, **params: Any) -> Any:
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

    try:
        response = requests.post(
            f"{API_BASE}/{method}",
            json=params,
            timeout=POLL_TIMEOUT_SECONDS + 10,
        )
        payload = response.json()
    except ValueError as error:
        raise TelegramApiError(method, None, f"Invalid JSON response: {response.text}") from error
    except requests.RequestException as error:
        raise TelegramApiError(method, None, str(error)) from error

    if not payload.get("ok"):
        description = payload.get("description", "Telegram API error")
        raise TelegramApiError(method, payload, description)
    return payload.get("result")


def get_bot_user_id() -> int:
    global BOT_USER_ID

    if BOT_USER_ID is None:
        BOT_USER_ID = int(api("getMe")["id"])
    return BOT_USER_ID


def chat_title(chat: dict[str, Any]) -> str:
    title = chat.get("title")
    if title:
        return title

    name_parts = [chat.get("first_name"), chat.get("last_name")]
    full_name = " ".join(part for part in name_parts if part)
    return full_name or chat.get("username") or str(chat["id"])


def extract_command(text: str) -> tuple[str | None, str]:
    if not text.startswith("/"):
        return None, ""

    first, _, rest = text.partition(" ")
    command = first[1:].split("@", 1)[0].lower()
    return command, rest.strip()


def is_bot_admin(user_id: int | None) -> bool:
    return user_id in ADMIN_USER_IDS


def is_chat_admin(chat_id: int, user_id: int) -> bool:
    try:
        member = api("getChatMember", chat_id=chat_id, user_id=user_id)
    except TelegramApiError:
        return False
    return member.get("status") in {"creator", "administrator"}


def can_manage_subscription(chat: dict[str, Any], user_id: int | None) -> bool:
    if user_id is None:
        return False
    if is_bot_admin(user_id):
        return True
    if chat.get("type") == "private":
        return True
    if chat.get("type") in GROUP_TYPES:
        return is_chat_admin(chat["id"], user_id)
    return False


def bot_can_send(member: dict[str, Any], chat_record: dict[str, Any]) -> bool:
    status = member.get("status")
    chat_type = chat_record.get("type")

    if status == "creator":
        return True
    if status == "administrator":
        if chat_type == "channel":
            return bool(member.get("can_post_messages"))
        return True
    if status == "restricted":
        return bool(member.get("is_member") and member.get("can_send_messages"))
    if status == "member":
        permissions = chat_record.get("permissions") or {}
        if chat_type in GROUP_TYPES and permissions.get("can_send_messages") is False:
            return False
        return chat_type != "channel"
    return False


def refresh_chat_record(state: dict[str, Any], record: dict[str, Any], force: bool = False) -> None:
    checked_at = float(record.get("metadata_checked_at") or 0)
    if not force and now_ts() - checked_at < CHAT_INFO_TTL_SECONDS:
        return

    full_chat = api("getChat", chat_id=record["chat_id"])
    record["chat_id"] = full_chat["id"]
    record["title"] = chat_title(full_chat)
    record["type"] = full_chat.get("type", record.get("type", "unknown"))
    record["is_forum"] = bool(full_chat.get("is_forum"))
    record["slow_mode_delay"] = int(full_chat.get("slow_mode_delay") or 0)
    record["permissions"] = full_chat.get("permissions") or {}
    record["metadata_checked_at"] = now_ts()

    if record["type"] == "private":
        record["bot_status"] = "member"
        record["bot_can_manage_chat"] = False
        record["bot_can_send_messages"] = True
        record["updated_at"] = utc_now()
        return

    member = api("getChatMember", chat_id=record["chat_id"], user_id=get_bot_user_id())
    record["bot_status"] = member.get("status")
    record["bot_can_manage_chat"] = bool(
        member.get("status") == "creator" or member.get("can_manage_chat")
    )
    record["bot_can_send_messages"] = bot_can_send(member, record)
    record["updated_at"] = utc_now()

    new_key = target_key(record["chat_id"], record.get("message_thread_id"))
    old_keys = [key for key, item in state["chats"].items() if item is record]
    for old_key in old_keys:
        if old_key != new_key:
            state["chats"][new_key] = record
            del state["chats"][old_key]
            for queue_item in state.get("queue", []):
                if queue_item.get("chat_key") == old_key:
                    queue_item["chat_key"] = new_key
                    queue_item["chat_id"] = record["chat_id"]


def create_chat_record(
    chat: dict[str, Any],
    user_id: int | None,
    message_thread_id: int | None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    previous = previous or {}
    return {
        "active": True,
        "chat_id": chat["id"],
        "message_thread_id": message_thread_id,
        "title": chat_title(chat),
        "type": chat.get("type", "unknown"),
        "added_by": user_id,
        "created_at": previous.get("created_at", utc_now()),
        "updated_at": utc_now(),
        "last_sent_at": previous.get("last_sent_at"),
        "slow_mode_delay": int(previous.get("slow_mode_delay") or 0),
        "bot_can_manage_chat": bool(previous.get("bot_can_manage_chat")),
        "bot_can_send_messages": previous.get("bot_can_send_messages", True),
        "metadata_checked_at": previous.get("metadata_checked_at", 0),
    }


def subscribe_chat(
    state: dict[str, Any],
    chat: dict[str, Any],
    user: dict[str, Any] | None,
    message: dict[str, Any],
) -> str:
    user_id = user.get("id") if user else None
    if not can_manage_subscription(chat, user_id):
        return "Подписать этот чат может только админ чата или админ бота."

    message_thread_id = message.get("message_thread_id")
    key = target_key(chat["id"], message_thread_id)
    previous = state["chats"].get(key)
    record = create_chat_record(chat, user_id, message_thread_id, previous)
    state["chats"][key] = record

    try:
        refresh_chat_record(state, record, force=True)
    except TelegramApiError as error:
        record["active"] = False
        record["last_error"] = str(error)
        save_state(state)
        return f"Не смог проверить права бота в этом чате: {error.description}"

    if not record.get("bot_can_send_messages"):
        record["active"] = False
        record["last_error"] = "Bot cannot send messages to this chat"
        save_state(state)
        return "Бот видит чат, но не может отправлять сюда сообщения. Дайте ему право писать в группе/канале и повторите /subscribe."

    save_state(state)

    details = []
    if message_thread_id:
        details.append(f"тема: {message_thread_id}")
    if record.get("type") in GROUP_TYPES:
        details.append(f"лимит группы: 1 сообщение примерно раз в {GROUP_CHAT_MIN_SECONDS:g} сек")
    slow_mode = int(record.get("slow_mode_delay") or 0)
    if slow_mode and not record.get("bot_can_manage_chat"):
        details.append(f"slow mode: {slow_mode} сек")

    suffix = f" ({'; '.join(details)})" if details else ""
    return f"Готово. Этот чат подписан на рассылку{suffix}."


def unsubscribe_chat(
    state: dict[str, Any],
    chat: dict[str, Any],
    user: dict[str, Any] | None,
    message: dict[str, Any],
) -> str:
    user_id = user.get("id") if user else None
    if not can_manage_subscription(chat, user_id):
        return "Отписать этот чат может только админ чата или админ бота."

    key = target_key(chat["id"], message.get("message_thread_id"))
    if key not in state["chats"]:
        return "Этот чат/тема и так не были подписаны."

    state["chats"][key]["active"] = False
    state["chats"][key]["updated_at"] = utc_now()
    save_state(state)
    return "Готово. Этот чат/тема отписаны от рассылки."


def list_chats(state: dict[str, Any]) -> str:
    active_chats = [chat for chat in state["chats"].values() if chat.get("active")]
    if not active_chats:
        return "Активных подписанных чатов пока нет."

    lines = ["Активные подписанные чаты:"]
    for chat in sorted(active_chats, key=lambda item: item.get("title", "")):
        topic = f", topic {chat.get('message_thread_id')}" if chat.get("message_thread_id") else ""
        slow_mode = int(chat.get("slow_mode_delay") or 0)
        cooldown = f", slow mode {slow_mode}s" if slow_mode else ""
        lines.append(
            f"- {chat.get('title')} ({chat.get('type')}, {chat.get('chat_id')}{topic}{cooldown})"
        )
    return "\n".join(lines)


def queue_status(state: dict[str, Any]) -> str:
    queue = state.get("queue", [])
    if not queue:
        return "Очередь рассылки пустая."

    now = now_ts()
    due = sum(1 for item in queue if float(item.get("not_before") or 0) <= now)
    future = len(queue) - due
    next_item = min(queue, key=lambda item: float(item.get("not_before") or 0))
    wait_seconds = max(0, int(float(next_item.get("not_before") or 0) - now))
    return (
        f"В очереди: {len(queue)}. Готово к отправке сейчас: {due}. "
        f"Ждут cooldown: {future}. Ближайшая попытка через {wait_seconds} сек."
    )


def global_send_wait() -> None:
    global NEXT_GLOBAL_SEND_AT

    if GLOBAL_MESSAGES_PER_SECOND <= 0:
        return

    min_interval = 1 / GLOBAL_MESSAGES_PER_SECOND
    wait_seconds = NEXT_GLOBAL_SEND_AT - time.monotonic()
    if wait_seconds > 0:
        time.sleep(wait_seconds)

    NEXT_GLOBAL_SEND_AT = max(time.monotonic(), NEXT_GLOBAL_SEND_AT) + min_interval


def last_sent_at_for(state: dict[str, Any], record: dict[str, Any]) -> float:
    chat_id = str(record["chat_id"])
    values = [
        float(record.get("last_sent_at") or 0),
        float(state.get("last_sent_by_chat", {}).get(chat_id) or 0),
        CHAT_LAST_SEND_AT.get(chat_id, 0),
    ]
    return max(values)


def cooldown_seconds_for(record: dict[str, Any]) -> float:
    chat_type = record.get("type")
    cooldown = SINGLE_CHAT_MIN_SECONDS

    if chat_type in GROUP_TYPES:
        cooldown = max(cooldown, GROUP_CHAT_MIN_SECONDS)
        slow_mode = int(record.get("slow_mode_delay") or 0)
        if slow_mode and not record.get("bot_can_manage_chat"):
            cooldown = max(cooldown, slow_mode + SLOW_MODE_BUFFER_SECONDS)

    return cooldown


def next_allowed_at(state: dict[str, Any], record: dict[str, Any]) -> float:
    last_sent_at = last_sent_at_for(state, record)
    if last_sent_at <= 0:
        return now_ts()
    return last_sent_at + cooldown_seconds_for(record)


def mark_sent(state: dict[str, Any], record: dict[str, Any]) -> None:
    sent_at = now_ts()
    chat_id = str(record["chat_id"])
    CHAT_LAST_SEND_AT[chat_id] = sent_at
    state.setdefault("last_sent_by_chat", {})[chat_id] = sent_at
    record["last_sent_at"] = sent_at
    record["last_error"] = None
    record["updated_at"] = utc_now()


def send_message_once(record: dict[str, Any], text: str) -> None:
    params: dict[str, Any] = {
        "chat_id": record["chat_id"],
        "text": text,
        "link_preview_options": {"is_disabled": True},
    }
    if record.get("message_thread_id"):
        params["message_thread_id"] = record["message_thread_id"]
    if ALLOW_PAID_BROADCAST:
        params["allow_paid_broadcast"] = True

    api("sendMessage", **params)


def should_deactivate(error: TelegramApiError) -> bool:
    description = error.description.lower()
    inactive_markers = [
        "bot was blocked",
        "bot was kicked",
        "chat not found",
        "forbidden",
        "not enough rights",
        "have no rights to send",
        "can't send messages",
        "user is deactivated",
    ]
    return any(marker in description for marker in inactive_markers)


def migrate_chat_id(state: dict[str, Any], old_chat_id: int | str, new_chat_id: int) -> None:
    old_chat_key = str(old_chat_id)
    new_chat_key = str(new_chat_id)
    last_sent = state.get("last_sent_by_chat", {}).pop(old_chat_key, None)
    if last_sent is not None:
        state.setdefault("last_sent_by_chat", {})[new_chat_key] = last_sent
    if old_chat_key in CHAT_LAST_SEND_AT:
        CHAT_LAST_SEND_AT[new_chat_key] = CHAT_LAST_SEND_AT.pop(old_chat_key)

    for old_key, record in list(state["chats"].items()):
        if str(record.get("chat_id")) != str(old_chat_id):
            continue

        record["chat_id"] = new_chat_id
        record["updated_at"] = utc_now()
        new_key = target_key(new_chat_id, record.get("message_thread_id"))
        state["chats"][new_key] = record
        if new_key != old_key:
            del state["chats"][old_key]

    for item in state.get("queue", []):
        if str(item.get("chat_id")) == str(old_chat_id):
            item["chat_id"] = new_chat_id
            item["chat_key"] = target_key(new_chat_id, item.get("message_thread_id"))


def schedule_retry(item: dict[str, Any], delay_seconds: float, error: str | None = None) -> None:
    item["attempts"] = int(item.get("attempts") or 0) + 1
    item["not_before"] = now_ts() + max(1, delay_seconds)
    item["last_error"] = error


def generic_retry_delay(item: dict[str, Any]) -> float:
    attempts = int(item.get("attempts") or 0)
    return min(3600, 30 * (2 ** min(attempts, 6)))


def enqueue_broadcast(state: dict[str, Any], text: str, user_id: int | None) -> tuple[str, int]:
    broadcast_id = uuid.uuid4().hex[:8]
    queued = 0

    for record_key, record in list(state["chats"].items()):
        if not record.get("active"):
            continue

        state.setdefault("queue", []).append(
            {
                "id": uuid.uuid4().hex,
                "broadcast_id": broadcast_id,
                "chat_key": record_key,
                "chat_id": record["chat_id"],
                "message_thread_id": record.get("message_thread_id"),
                "text": text,
                "created_by": user_id,
                "created_at": utc_now(),
                "not_before": next_allowed_at(state, record),
                "attempts": 0,
            }
        )
        queued += 1

    save_state(state)
    return broadcast_id, queued


def process_send_queue(state: dict[str, Any]) -> dict[str, int]:
    queue = state.get("queue", [])
    stats = {"sent": 0, "failed": 0, "deferred": 0, "dropped": 0}
    if not queue:
        return stats

    changed = False
    processed = 0
    remaining: list[dict[str, Any]] = []

    for item in queue:
        if processed >= QUEUE_MAX_SENDS_PER_TICK:
            remaining.append(item)
            continue

        if float(item.get("not_before") or 0) > now_ts():
            stats["deferred"] += 1
            remaining.append(item)
            continue

        record = state["chats"].get(item.get("chat_key"))
        if not record:
            stats["dropped"] += 1
            changed = True
            continue
        if not record.get("active"):
            stats["dropped"] += 1
            changed = True
            continue

        try:
            refresh_chat_record(state, record)
            item["chat_id"] = record["chat_id"]
            item["chat_key"] = target_key(record["chat_id"], record.get("message_thread_id"))

            wait_until = next_allowed_at(state, record)
            if wait_until > now_ts():
                item["not_before"] = wait_until
                stats["deferred"] += 1
                remaining.append(item)
                changed = True
                continue

            if not record.get("bot_can_send_messages", True):
                record["active"] = False
                record["last_error"] = "Bot cannot send messages to this chat"
                record["updated_at"] = utc_now()
                stats["failed"] += 1
                changed = True
                continue

            global_send_wait()
            send_message_once(record, item["text"])
            mark_sent(state, record)
            stats["sent"] += 1
            processed += 1
            changed = True
        except TelegramApiError as error:
            processed += 1
            changed = True

            if error.migrate_to_chat_id:
                migrate_chat_id(state, item["chat_id"], error.migrate_to_chat_id)
                item["chat_id"] = error.migrate_to_chat_id
                item["chat_key"] = target_key(error.migrate_to_chat_id, item.get("message_thread_id"))
                item["not_before"] = now_ts()
                remaining.append(item)
                stats["deferred"] += 1
                continue

            if error.retry_after is not None and int(item.get("attempts") or 0) < MAX_SEND_ATTEMPTS:
                schedule_retry(item, error.retry_after + FLOOD_RETRY_BUFFER_SECONDS, error.description)
                remaining.append(item)
                stats["deferred"] += 1
                continue

            if should_deactivate(error):
                record["active"] = False
                record["last_error"] = error.description
                record["updated_at"] = utc_now()
                stats["failed"] += 1
                continue

            if int(item.get("attempts") or 0) < MAX_SEND_ATTEMPTS:
                schedule_retry(item, generic_retry_delay(item), error.description)
                remaining.append(item)
                stats["deferred"] += 1
                continue

            record["last_error"] = error.description
            record["updated_at"] = utc_now()
            stats["failed"] += 1

    state["queue"] = remaining
    if changed:
        save_state(state)
    return stats


def send_reply(state: dict[str, Any], message: dict[str, Any], text: str) -> None:
    chat = message["chat"]
    message_thread_id = message.get("message_thread_id")
    key = target_key(chat["id"], message_thread_id)
    record = state["chats"].get(key) or create_chat_record(chat, None, message_thread_id)

    for attempt in range(MAX_SEND_ATTEMPTS):
        wait_seconds = next_allowed_at(state, record) - now_ts()
        if wait_seconds > 0:
            if wait_seconds > COMMAND_MAX_WAIT_SECONDS:
                print(
                    f"Skipped command reply to {record['chat_id']}: cooldown {wait_seconds:.1f}s",
                    file=sys.stderr,
                    flush=True,
                )
                return
            time.sleep(wait_seconds)

        try:
            global_send_wait()
            send_message_once(record, text)
            mark_sent(state, record)
            save_state(state)
            return
        except TelegramApiError as error:
            if error.retry_after is not None and error.retry_after <= COMMAND_MAX_WAIT_SECONDS:
                time.sleep(error.retry_after + FLOOD_RETRY_BUFFER_SECONDS)
                continue
            print(f"Failed to send command reply: {error}", file=sys.stderr, flush=True)
            return


def help_text() -> str:
    return (
        "Команды:\n"
        "/subscribe - подписать текущий чат или текущую тему\n"
        "/unsubscribe - отписать текущий чат или текущую тему\n"
        "/id - показать ID пользователя, чата и темы\n"
        "/list - список подписанных чатов, только для админов бота\n"
        "/queue - состояние очереди рассылки, только для админов бота\n"
        "/broadcast текст - поставить рассылку в очередь, только для админов бота"
    )


def handle_message(state: dict[str, Any], message: dict[str, Any]) -> None:
    text = message.get("text") or ""
    chat = message["chat"]
    user = message.get("from")
    user_id = user.get("id") if user else None
    command, args = extract_command(text)

    if not command:
        return

    if command in {"start", "help"}:
        send_reply(state, message, help_text())
        return

    if command == "id":
        thread_id = message.get("message_thread_id")
        thread_line = f"\nmessage_thread_id: {thread_id}" if thread_id else ""
        send_reply(state, message, f"Ваш user_id: {user_id}\nchat_id: {chat['id']}{thread_line}")
        return

    if command == "subscribe":
        send_reply(state, message, subscribe_chat(state, chat, user, message))
        return

    if command == "unsubscribe":
        send_reply(state, message, unsubscribe_chat(state, chat, user, message))
        return

    if command == "list":
        if not is_bot_admin(user_id):
            send_reply(state, message, "Эта команда доступна только админам бота.")
            return
        send_reply(state, message, list_chats(state))
        return

    if command == "queue":
        if not is_bot_admin(user_id):
            send_reply(state, message, "Эта команда доступна только админам бота.")
            return
        send_reply(state, message, queue_status(state))
        return

    if command == "broadcast":
        if not is_bot_admin(user_id):
            send_reply(state, message, "Рассылку может запускать только админ бота.")
            return
        if not args:
            send_reply(state, message, "Напишите так: /broadcast текст сообщения")
            return
        if len(args) > 4096:
            send_reply(
                state,
                message,
                "Telegram принимает текстовые сообщения до 4096 символов. "
                "Сократите текст или отправляйте несколькими рассылками.",
            )
            return

        broadcast_id, queued = enqueue_broadcast(state, args, user_id)
        stats = process_send_queue(state)
        send_reply(
            state,
            message,
            (
                f"Рассылка {broadcast_id} поставлена в очередь. "
                f"Целей: {queued}. Отправлено сейчас: {stats['sent']}. "
                f"Осталось в очереди: {len(state.get('queue', []))}."
            ),
        )


def poll() -> None:
    state = load_state()
    print("Bot is running. Press Ctrl+C to stop.", flush=True)

    while True:
        try:
            process_send_queue(state)
            poll_timeout = (
                min(POLL_TIMEOUT_SECONDS, QUEUE_POLL_SECONDS)
                if state.get("queue")
                else POLL_TIMEOUT_SECONDS
            )
            updates = api(
                "getUpdates",
                offset=state.get("offset"),
                timeout=poll_timeout,
                allowed_updates=["message"],
            )
            for update in updates:
                if "message" in update:
                    handle_message(state, update["message"])
                state["offset"] = update["update_id"] + 1
                save_state(state)
        except KeyboardInterrupt:
            print("\nBot stopped.", flush=True)
            return
        except Exception as error:
            print(f"Error: {error}", file=sys.stderr, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    if not BOT_TOKEN:
        print("Set TELEGRAM_BOT_TOKEN before running the bot.", file=sys.stderr)
        sys.exit(1)
    if not ADMIN_USER_IDS:
        print("Set ADMIN_USER_IDS before running the bot.", file=sys.stderr)
        sys.exit(1)

    poll()
