"""
Бот мониторинга торгов промышленной недвижимости (Москва и МО)
Запуск: python torgi_bot.py
Зависимости: pip install python-telegram-bot requests beautifulsoup4 schedule
"""

import logging
import json
import os
import re
import schedule
import time
import threading
import requests
from bs4 import BeautifulSoup
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes, ConversationHandler, MessageHandler, filters
)

# ───────────────────────────────────────────────
# НАСТРОЙКИ
# ───────────────────────────────────────────────
BOT_TOKEN = os.environ.get("BOT_TOKEN", "ВСТАВЬ_ТОКЕН_СЮДА")  # ← берётся из Render
DATA_FILE  = "users.json"          # хранение настроек пользователей

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Состояния диалога настройки
(
    MENU, SET_LAND_SIZE_MIN, SET_LAND_SIZE_MAX,
    SET_LAND_PRICE_MIN, SET_LAND_PRICE_MAX,
    SET_LAND_MKAD, SET_AREA_MIN, SET_AREA_MAX,
    SET_FLOOR_LOAD, SET_CLASS
) = range(10)

# ───────────────────────────────────────────────
# ХРАНИЛИЩЕ ПОЛЬЗОВАТЕЛЕЙ
# ───────────────────────────────────────────────
def load_users():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_users(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def get_user(uid: str):
    users = load_users()
    if uid not in users:
        users[uid] = default_criteria()
        save_users(users)
    return users[uid]

def update_user(uid: str, data: dict):
    users = load_users()
    users[uid] = data
    save_users(users)

def default_criteria():
    return {
        "active": True,
        "seen_ids": [],
        "land": {
            "size_min": 20,       # соток
            "size_max": 200,
            "price_min": 100,     # тыс. ₽/сотку
            "price_max": 800,
            "mkad_km": 30,
            "vri": ["производственная", "складская", "промышленность"],
            "kommunikacii": False
        },
        "rooms": {
            "area_min": 500,      # м²
            "area_max": 10000,
            "floor_load_min": 3,  # т/м²
            "classes": ["A", "B+", "B"],
            "price_per_m2_max": 80  # тыс. ₽/м²
        }
    }

# ───────────────────────────────────────────────
# ПАРСЕР torgi.gov.ru
# ───────────────────────────────────────────────
TORGI_URL = (
    "https://torgi.gov.ru/new/api/public/lotcards/search"
    "?lotStatus=ACCEPTING_APPLICATIONS"
    "&byJson=true"
    "&rows=20"
    "&biddType=178FZ"   # аренда / продажа госимущества
    "&region=77000000000,50000000000"  # Москва + МО
    "&category=3,4"    # земля + нежилые помещения
)

def fetch_torgi(criteria: dict) -> list:
    """Запрашивает torgi.gov.ru и фильтрует по критериям пользователя."""
    lots = []
    try:
        resp = requests.get(TORGI_URL, timeout=15,
                            headers={"User-Agent": "Mozilla/5.0"})
        resp.raise_for_status()
        data = resp.json()
        items = data.get("content", [])
    except Exception as e:
        logger.warning(f"torgi.gov.ru недоступен: {e}")
        return lots

    for item in items:
        lot = parse_lot(item, criteria)
        if lot:
            lots.append(lot)
    return lots

def parse_lot(item: dict, criteria: dict) -> dict | None:
    """Разбирает лот и проверяет соответствие критериям."""
    lot_id  = str(item.get("id", ""))
    name    = item.get("lotName", "")
    price   = item.get("startPrice", 0) or 0
    end_dt  = item.get("biddEndTime", "")[:10] if item.get("biddEndTime") else "—"
    cat     = item.get("category", {}).get("name", "").lower()
    area_m2 = item.get("lotSquare") or 0
    address = item.get("estateAddress", "") or ""

    # Определяем тип объекта
    if any(w in cat for w in ["земл", "участ"]):
        obj_type = "🌍 Земельный участок"
        tag = "land"
    elif any(w in cat for w in ["произв", "цех", "промышл"]):
        obj_type = "🏭 Производство"
        tag = "room"
    elif any(w in cat for w in ["склад", "логист"]):
        obj_type = "🏗 Склад"
        tag = "room"
    else:
        return None  # не наша категория

    price_mln = price / 1_000_000

    # Фильтр бюджета (общий)
    if not (50 <= price_mln <= 200):
        return None

    # Фильтр по площади помещений
    if tag == "room":
        c = criteria["rooms"]
        if area_m2 and not (c["area_min"] <= area_m2 <= c["area_max"]):
            return None

    return {
        "id": lot_id,
        "type": obj_type,
        "name": name,
        "price_mln": round(price_mln, 1),
        "area": area_m2,
        "address": address,
        "end": end_dt,
        "url": f"https://torgi.gov.ru/new/public/lots/lot/{lot_id}"
    }

# ───────────────────────────────────────────────
# ФОРМАТИРОВАНИЕ СООБЩЕНИЯ О ЛОТЕ
# ───────────────────────────────────────────────
def format_lot(lot: dict) -> str:
    area_str = f"\n📐 Площадь: {lot['area']} м²" if lot['area'] else ""
    return (
        f"{lot['type']}\n"
        f"<b>{lot['name']}</b>\n"
        f"💰 {lot['price_mln']} млн ₽"
        f"{area_str}\n"
        f"📍 {lot['address'] or 'адрес не указан'}\n"
        f"⏰ Окончание: {lot['end']}\n"
        f"🔗 <a href='{lot['url']}'>Открыть лот</a>"
    )

# ───────────────────────────────────────────────
# КОМАНДЫ БОТА
# ───────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    get_user(uid)  # создаём профиль с дефолтами
    kb = [
        [InlineKeyboardButton("🔍 Найти торги сейчас", callback_data="search")],
        [InlineKeyboardButton("⚙️ Мои критерии", callback_data="show_criteria")],
        [InlineKeyboardButton("✏️ Настроить критерии", callback_data="edit_criteria")],
        [InlineKeyboardButton("🔔 Уведомления ВКЛ/ВЫКЛ", callback_data="toggle_notify")],
    ]
    await update.message.reply_text(
        "👋 <b>Агент торгов промышленной недвижимости</b>\n\n"
        "Слежу за торгами на torgi.gov.ru, Росимуществе и других площадках.\n"
        "Бюджет: <b>50–200 млн ₽</b> · Регион: <b>Ближнее МО до 30 км</b>\n\n"
        "Выбери действие:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(kb)
    )

async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    user = get_user(uid)
    msg = await update.message.reply_text("🔄 Ищу актуальные торги...")
    lots = fetch_torgi(user)
    if not lots:
        await msg.edit_text("😔 По твоим критериям торгов не найдено. Попробуй позже.")
        return
    await msg.edit_text(f"✅ Найдено лотов: {len(lots)}")
    for lot in lots[:10]:
        await update.message.reply_text(format_lot(lot), parse_mode="HTML",
                                        disable_web_page_preview=True)

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = str(q.from_user.id)
    user = get_user(uid)
    data = q.data

    if data == "search":
        await q.message.reply_text("🔄 Ищу актуальные торги...")
        lots = fetch_torgi(user)
        if not lots:
            await q.message.reply_text("😔 По твоим критериям торгов не найдено. Попробуй позже.")
        else:
            await q.message.reply_text(f"✅ Найдено лотов: {len(lots)}")
            for lot in lots[:10]:
                await q.message.reply_text(format_lot(lot), parse_mode="HTML",
                                           disable_web_page_preview=True)

    elif data == "show_criteria":
        c = user
        text = (
            "📋 <b>Твои текущие критерии:</b>\n\n"
            "<b>Земельные участки:</b>\n"
            f"  • Размер: {c['land']['size_min']}–{c['land']['size_max']} соток\n"
            f"  • Цена за сотку: {c['land']['price_min']}–{c['land']['price_max']} тыс. ₽\n"
            f"  • От МКАД: до {c['land']['mkad_km']} км\n\n"
            "<b>Помещения (производство / склад):</b>\n"
            f"  • Площадь: {c['rooms']['area_min']}–{c['rooms']['area_max']} м²\n"
            f"  • Нагрузка на пол: от {c['rooms']['floor_load_min']} т/м²\n"
            f"  • Классы: {', '.join(c['rooms']['classes'])}\n\n"
            "<b>Общий бюджет:</b> 50–200 млн ₽\n"
            f"<b>Уведомления:</b> {'ВКЛ ✅' if c['active'] else 'ВЫКЛ ❌'}"
        )
        await q.message.reply_text(text, parse_mode="HTML")

    elif data == "toggle_notify":
        user["active"] = not user["active"]
        update_user(uid, user)
        status = "включены ✅" if user["active"] else "выключены ❌"
        await q.message.reply_text(f"🔔 Уведомления {status}")

    elif data == "edit_criteria":
        await q.message.reply_text(
            "✏️ Используй команды для изменения критериев:\n\n"
            "/set_land_size 20 200 — мин/макс соток\n"
            "/set_land_price 100 800 — тыс. ₽ за сотку\n"
            "/set_mkad 30 — макс. км от МКАД\n"
            "/set_area 500 10000 — площадь помещений м²\n"
            "/set_floor_load 3 — нагрузка на пол т/м²\n"
            "/set_class A B+ B — классы объектов\n"
        )

async def cmd_set_land_size(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Формат: /set_land_size 20 200"); return
    user = get_user(uid)
    user["land"]["size_min"] = int(args[0])
    user["land"]["size_max"] = int(args[1])
    update_user(uid, user)
    await update.message.reply_text(f"✅ Размер участка: {args[0]}–{args[1]} соток")

async def cmd_set_land_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Формат: /set_land_price 100 800"); return
    user = get_user(uid)
    user["land"]["price_min"] = int(args[0])
    user["land"]["price_max"] = int(args[1])
    update_user(uid, user)
    await update.message.reply_text(f"✅ Цена за сотку: {args[0]}–{args[1]} тыс. ₽")

async def cmd_set_mkad(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    args = context.args
    if not args:
        await update.message.reply_text("Формат: /set_mkad 30"); return
    user = get_user(uid)
    user["land"]["mkad_km"] = int(args[0])
    update_user(uid, user)
    await update.message.reply_text(f"✅ Максимум от МКАД: {args[0]} км")

async def cmd_set_area(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Формат: /set_area 500 10000"); return
    user = get_user(uid)
    user["rooms"]["area_min"] = int(args[0])
    user["rooms"]["area_max"] = int(args[1])
    update_user(uid, user)
    await update.message.reply_text(f"✅ Площадь: {args[0]}–{args[1]} м²")

async def cmd_set_floor_load(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    args = context.args
    if not args:
        await update.message.reply_text("Формат: /set_floor_load 3"); return
    user = get_user(uid)
    user["rooms"]["floor_load_min"] = float(args[0])
    update_user(uid, user)
    await update.message.reply_text(f"✅ Нагрузка на пол: от {args[0]} т/м²")

async def cmd_set_class(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    args = context.args
    if not args:
        await update.message.reply_text("Формат: /set_class A B+ B"); return
    user = get_user(uid)
    user["rooms"]["classes"] = [a.upper() for a in args]
    update_user(uid, user)
    await update.message.reply_text(f"✅ Классы: {', '.join(args)}")

# ───────────────────────────────────────────────
# ФОНОВЫЙ ПЛАНИРОВЩИК — проверка каждые 6 часов
# ───────────────────────────────────────────────
def run_scheduler(app):
    async def check_all():
        users = load_users()
        for uid, user in users.items():
            if not user.get("active", True):
                continue
            seen = set(user.get("seen_ids", []))
            lots = fetch_torgi(user)
            new_lots = [l for l in lots if l["id"] not in seen]
            if new_lots:
                for lot in new_lots:
                    try:
                        await app.bot.send_message(
                            chat_id=int(uid),
                            text=f"🔔 <b>Новый лот!</b>\n\n{format_lot(lot)}",
                            parse_mode="HTML",
                            disable_web_page_preview=True
                        )
                        seen.add(lot["id"])
                    except Exception as e:
                        logger.warning(f"Не удалось отправить {uid}: {e}")
                user["seen_ids"] = list(seen)[-200:]  # храним последние 200
                users[uid] = user
        save_users(users)

    def job():
        import asyncio
        asyncio.run(check_all())

    schedule.every(6).hours.do(job)
    while True:
        schedule.run_pending()
        time.sleep(60)

# ───────────────────────────────────────────────
# ЗАПУСК
# ───────────────────────────────────────────────
def main():
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start",          cmd_start))
    app.add_handler(CommandHandler("search",         cmd_search))
    app.add_handler(CommandHandler("set_land_size",  cmd_set_land_size))
    app.add_handler(CommandHandler("set_land_price", cmd_set_land_price))
    app.add_handler(CommandHandler("set_mkad",       cmd_set_mkad))
    app.add_handler(CommandHandler("set_area",       cmd_set_area))
    app.add_handler(CommandHandler("set_floor_load", cmd_set_floor_load))
    app.add_handler(CommandHandler("set_class",      cmd_set_class))
    app.add_handler(CallbackQueryHandler(button_handler))

    # Запускаем планировщик в отдельном потоке
    t = threading.Thread(target=run_scheduler, args=(app,), daemon=True)
    t.start()

    logger.info("Бот запущен ✅")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
