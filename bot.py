import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

import requests
from dotenv import load_dotenv

from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ConversationHandler,
    CallbackContext,
)

# === Загрузка токенов ===
load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
YANDEX_TRACKER_TOKEN = os.getenv("YANDEX_TRACKER_TOKEN")
YANDEX_ORG_ID = os.getenv("YANDEX_ORG_ID")

YANDEX_API_URL = "https://api.tracker.yandex.net/v2/issues/_search"

# Очереди
QUEUE_ZAPROSY_KEY = "ZAPROSY"
QUEUE_TEKHNIKA_KEY = "TEKHNIKA"

SPECIAL_USER_EMAIL = "da@megi.ru"

USER_EMAILS = {
    "bulat@megi.ru": "8000000000000029",
    SPECIAL_USER_EMAIL: "1130000021604901",
    "mel@megi.ru": "1130000054271942",
    "a.sasha@megi.ru": "1130000050854559",
    "mrobert@megi.ru": "1130000021603735",
}

HEADERS = {
    "Authorization": f"OAuth {YANDEX_TRACKER_TOKEN}",
    "X-Org-ID": YANDEX_ORG_ID,
    "Content-Type": "application/json",
}

# === Простое логирование только в консоль ===
import logging
logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.WARNING
)
logger = logging.getLogger(__name__)

# === Состояния ===
TASK_SUMMARY, TASK_DESCRIPTION = range(2)

# === Глобальные данные ===
user_mapping: dict = {}          # yandex_id -> telegram_id
user_jobs: dict = {}
user_task_cache: dict = {}
user_emails: dict = {}
global_task_cache: dict = {}

MAPPING_FILE = Path("user_mapping.json")
TASK_CACHE_FILE = Path("task_cache.json")


def load_json(file_path: Path):
    if file_path.exists():
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"Ошибка загрузки {file_path}: {e}")
    return {}


def save_json(data, file_path: Path):
    try:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Ошибка сохранения {file_path}: {e}")


def main_menu_keyboard():
    return ReplyKeyboardMarkup(
        [["Проверить задачи"], ["Создать задачу"]],
        resize_keyboard=True
    )


# ====================== КОМАНДЫ ======================
async def start(update: Update, context: CallbackContext) -> None:
    tg_id = update.effective_user.id
    if tg_id in user_emails:
        await update.message.reply_text(
            f"Вы уже авторизованы как {user_emails[tg_id]}. Хотите сменить (/switch)?",
            reply_markup=main_menu_keyboard()
        )
    else:
        await update.message.reply_text(
            "Привет! Введите вашу рабочую почту для авторизации.",
            reply_markup=ReplyKeyboardMarkup([["Сменить аккаунт"]], resize_keyboard=True)
        )


async def logout_user(tg_id: int, context: CallbackContext):
    if tg_id in user_jobs:
        user_jobs[tg_id].schedule_removal()
        del user_jobs[tg_id]

    user_mapping.pop(next((k for k, v in user_mapping.items() if v == str(tg_id)), None), None)
    save_json(user_mapping, MAPPING_FILE)

    user_task_cache.pop(tg_id, None)
    user_emails.pop(tg_id, None)

    await context.bot.send_message(tg_id, "Аккаунт выведен. Введите новую почту.")


async def switch_account(update: Update, context: CallbackContext) -> None:
    tg_id = update.effective_user.id
    if tg_id in user_emails:
        await logout_user(tg_id, context)
        await update.message.reply_text("Введите новую почту.")
    else:
        await update.message.reply_text("Сначала /start.")


async def authorize_user(update: Update, context: CallbackContext) -> None:
    email = update.message.text.strip().lower()
    tg_id = update.effective_user.id

    if tg_id in user_emails and user_emails[tg_id] != email:
        await logout_user(tg_id, context)

    if email in USER_EMAILS:
        yandex_id = USER_EMAILS[email]
        user_emails[tg_id] = email
        user_mapping[yandex_id] = str(tg_id)
        save_json(user_mapping, MAPPING_FILE)
        user_task_cache[tg_id] = set()

        if tg_id in user_jobs:
            user_jobs[tg_id].schedule_removal()

        job = context.application.job_queue.run_repeating(
            check_all_tasks_for_user,
            interval=15.0,
            first=5.0,
            chat_id=tg_id,
            name=str(tg_id),
            data={"yandex_user_id": yandex_id, "email": email}
        )
        user_jobs[tg_id] = job

        await update.message.reply_text(f"Авторизованы как {email}. Мониторинг запущен.", reply_markup=main_menu_keyboard())
    else:
        await update.message.reply_text("Почта не найдена. Попробуйте снова.")


# === Создание задачи ===
async def create_task_start(update: Update, context: CallbackContext) -> int:
    tg_id = update.effective_user.id
    if tg_id not in user_emails:
        await update.message.reply_text("Сначала /start.", reply_markup=main_menu_keyboard())
        return ConversationHandler.END

    context.user_data.clear()
    await update.message.reply_text("Введите название задачи:", reply_markup=ReplyKeyboardMarkup([["Отмена"]], resize_keyboard=True))
    return TASK_SUMMARY


async def get_task_summary(update: Update, context: CallbackContext) -> int:
    if update.message.text == "Отмена":
        return await cancel_create_task(update, context)
    context.user_data["summary"] = update.message.text
    await update.message.reply_text("Введите описание задачи:")
    return TASK_DESCRIPTION


async def get_task_description(update: Update, context: CallbackContext) -> int:
    if update.message.text == "Отмена":
        return await cancel_create_task(update, context)
    context.user_data["description"] = update.message.text
    await send_task_to_tracker(update, context)
    return ConversationHandler.END


async def cancel_create_task(update: Update, context: CallbackContext) -> int:
    context.user_data.clear()
    await update.message.reply_text("Создание отменено.", reply_markup=main_menu_keyboard())
    return ConversationHandler.END


async def send_task_to_tracker(update: Update, context: CallbackContext):
    tg_id = update.effective_user.id
    summary = context.user_data.get("summary", "").strip()
    description = context.user_data.get("description", "").strip()

    if not summary:
        await update.message.reply_text("Название не может быть пустым.", reply_markup=main_menu_keyboard())
        return

    payload = {
        "summary": summary,
        "description": description,
        "queue": {"id": "40", "key": QUEUE_ZAPROSY_KEY}
    }

    try:
        r = requests.post("https://api.tracker.yandex.net/v3/issues/", headers=HEADERS, json=payload, timeout=15)
        r.raise_for_status()
        task = r.json()
        key = task.get("key", "N/A")
        await update.message.reply_text(
            f"Задача создана!\nКлюч: {key}\nhttps://tracker.yandex.ru/{key}",
            reply_markup=main_menu_keyboard()
        )
    except Exception as e:
        logger.error(f"Ошибка создания задачи: {e}")
        await update.message.reply_text("Ошибка при создании задачи.", reply_markup=main_menu_keyboard())


# === Проверка задач ===
async def check_all_tasks_for_user(context: CallbackContext):
    data = context.job.data
    await get_and_send_tasks_for_user(data["yandex_user_id"], context.job.chat_id, context.bot, data["email"])


async def get_and_send_tasks_for_user(yandex_id: str, tg_id: int, bot, email: str, only_new: bool = True):
    try:
        queues = [QUEUE_ZAPROSY_KEY]
        if email == SPECIAL_USER_EMAIL:
            queues.append(QUEUE_TEKHNIKA_KEY)

        payload = {"filter": {"queue": queues, "status": "open"}}
        if email != SPECIAL_USER_EMAIL:
            payload["filter"]["assignee"] = yandex_id

        r = requests.post(YANDEX_API_URL, headers=HEADERS, json=payload, timeout=15)
        r.raise_for_status()
        tasks = r.json() or []

        current_ids = {t["id"] for t in tasks}
        known = user_task_cache.get(tg_id, set())

        tasks_to_send = [t for t in tasks if only_new and t["id"] not in known] if only_new else tasks

        user_task_cache[tg_id] = current_ids

        for task in tasks_to_send:
            queue_key = task.get("queue", {}).get("key", QUEUE_ZAPROSY_KEY)
            msg = format_new_task_message(task, queue_key)
            await bot.send_message(tg_id, msg, parse_mode='HTML')

    except Exception as e:
        logger.error(f"Ошибка получения задач для {tg_id}: {e}")
        if not only_new:
            await bot.send_message(tg_id, "Ошибка при проверке задач.")


async def update_global_task_cache(context: CallbackContext):
    # (оставил минимальную версию — если нужно полностью убрать глобальный кэш, скажите)
    try:
        payload = {"filter": {"queue": [QUEUE_ZAPROSY_KEY, QUEUE_TEKHNIKA_KEY]}}
        r = requests.post(YANDEX_API_URL, headers=HEADERS, json=payload, timeout=15)
        r.raise_for_status()
        tasks = r.json() or []
        global_task_cache.clear()
        global_task_cache.update({t["id"]: t for t in tasks})
        save_json(global_task_cache, TASK_CACHE_FILE)
    except Exception as e:
        logger.error(f"Ошибка глобального обновления: {e}")


def format_new_task_message(task: dict, queue: str) -> str:
    key = task.get("key", "N/A")
    summary = task.get("summary", "Без названия")
    desc = task.get("description", "")[:1000] + ("..." if len(task.get("description", "")) > 1000 else "")
    assignee = task.get("assignee", {}).get("display", "Не назначен")
    created = task.get("createdAt", "")
    try:
        if created:
            created = datetime.strptime(created, "%Y-%m-%dT%H:%M:%S.%f%z").strftime("%d.%m.%Y %H:%M")
    except:
        created = "Неизвестно"

    queue_name = "Заявки" if queue == QUEUE_ZAPROSY_KEY else "Техника"
    return f"<b>Новая задача в {queue_name}</b>\n\n<b>Ключ:</b> {key}\n<b>Название:</b> {summary}\n<b>Исполнитель:</b> {assignee}\n<b>Создана:</b> {created}\n\n<b>Описание:</b>\n{desc}\n\n<a href='https://tracker.yandex.ru/{key}'>Открыть в Tracker</a>"


# === Обработчики кнопок и текста ===
async def handle_text(update: Update, context: CallbackContext):
    text = update.message.text.strip()
    if text == "Проверить задачи":
        await force_check(update, context)
    elif text == "Создать задачу":
        await create_task_start(update, context)
    elif text == "Сменить аккаунт":
        await logout_user(update.effective_user.id, context)
        await update.message.reply_text("Введите новую почту.")
    else:
        await authorize_user(update, context)


async def force_check(update: Update, context: CallbackContext):
    tg_id = update.effective_user.id
    if tg_id not in user_emails:
        await update.message.reply_text("Сначала авторизуйтесь /start.")
        return
    email = user_emails[tg_id]
    yandex_id = next((yid for yid, tid in user_mapping.items() if tid == str(tg_id)), None)
    if yandex_id:
        await update.message.reply_text("Проверяю задачи...")
        await get_and_send_tasks_for_user(yandex_id, tg_id, context.bot, email, only_new=False)


# ====================== ЗАПУСК ======================
async def main():
    global user_mapping, global_task_cache

    user_mapping = load_json(MAPPING_FILE)
    global_task_cache = load_json(TASK_CACHE_FILE)

    # Восстановление user_emails
    for yid, tid_str in user_mapping.items():
        for email, uid in USER_EMAILS.items():
            if uid == yid:
                user_emails[int(tid_str)] = email
                break

    application = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    application.job_queue.run_repeating(update_global_task_cache, interval=15.0, first=10.0)

    conv_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Создать задачу$"), create_task_start)],
        states={
            TASK_SUMMARY: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_task_summary)],
            TASK_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_task_description)],
        },
        fallbacks=[CommandHandler("cancel", cancel_create_task)],
    )

    application.add_handler(conv_handler)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("switch", switch_account))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    print("Бот успешно запущен на сервере...")
    await application.run_polling()


if __name__ == "__main__":
    asyncio.run(main())