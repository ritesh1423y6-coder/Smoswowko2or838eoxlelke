import datetime
import logging
import os
import queue
import random
import re
import threading
import time
from typing import Any, Optional

import telebot
from pymongo import MongoClient, UpdateOne
from pymongo.collection import Collection
from pymongo.database import Database as MongoDatabase
from telebot import types

BOT_TOKEN = "9155850550:AAGYyJFxwaUGaDmYUMPe6RjFEJcTOZc6g2A"
OWNER_ID = 8686340235
COMMUNITY_URL = "https://t.me/Anonymous_coms"
MONGO_URI = os.environ.get(
    "MONGO_URI",
    "mongodb+srv://Cricket_231:Rohit1616%40@zolmdho.mongodb.net/?appName=Cluster0",
)
MONGO_DB_NAME = os.environ.get("MONGO_DB_NAME", "stranger_chat_bot")

FREE_DAILY_SEARCHES = 40
PREMIUM_DAILY_SEARCHES = 180
MAX_BLOCK_LIMIT = 40
PREMIUM_STARS_PRICE = 75

# Free users: gender-to-gender priority; opposite/random match sirf 15% chance
FREE_CROSS_GENDER_CHANCE = 0.15

# Fast in-memory cache settings (reduces DB round-trips during high traffic)
USER_CACHE_TTL_SEC = 30.0
BLOCK_CACHE_TTL_SEC = 30.0
DB_FLUSH_INTERVAL_SEC = 1.5
RELAY_WORKERS = 12
LINK_BLOCK_MSG = "⚠️ Links are not allowed in chat. Your message was not sent."

SUPPORTED_LANGS = {"en", "ru", "ar"}

LANG_TIMEZONES: dict[str, datetime.tzinfo] = {
    "en": datetime.timezone(datetime.timedelta(hours=5, minutes=30), name="IST"),
    "ru": datetime.timezone(datetime.timedelta(hours=3), name="MSK"),
    "ar": datetime.timezone(datetime.timedelta(hours=3), name="AST"),
}

PREMIUM_EMOJIS: dict[str, str] = {
    "✅": "5123248930124989216",
    "❌": "5210952531676504517",
    "⚠️": "5420323339723881652",
    "💰": "5893473283696759404",
    "📊": "5895444149699612825",
    "👥": "6021690418398239007",
    "🤖": "5258093637450866522",
    "💡": "6023897907034330805",
    "👨‍💻": "5444965061749644170",
    "🔐": "6019568309417023812",
    "⏱": "6034973034257848185",
    "📅": "6023880246128810031",
    "🛡": "6019328362479097179",
    "👑": "6021428854889913572",
    "✏️": "5879841310902324730",
    "🌐": "6019205852831947754",
    "➡️": "5807462045288766810",
    "💬": "6034831751308644168",
    "🔗": "6021344879689341042",
}

# Link / @username / t.me / domain / obfuscated link patterns
URL_OR_BOT_REGEX = re.compile(
    r"(?iu)"
    r"(?:@[a-z0-9_]{3,})"
    r"|(?:(?:https?|ftp|tg|ton|www)://\S+)"
    r"|(?:t\.me/\S+|telegram\.me/\S+|telegram\.dog/\S+|x\.com/\S+|twitter\.com/\S+|instagram\.com/\S+|youtube\.com/\S+|youtu\.be/\S+|discord\.gg/\S+|wa\.me/\S+|bit\.ly/\S+|tinyurl\.com/\S+)"
    r"|(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|net|org|io|me|gg|tv|co|in|ru|xyz|pro|bot|app|link|site|online|store|club|live|dev|ai|sh|to|cc|tk|ml|ga|cf|gq)(?:/\S*)?)",
)


def pe(emoji_char: str) -> str:
    eid = PREMIUM_EMOJIS.get(emoji_char)
    if eid:
        return f'<tg-emoji emoji-id="{eid}">{emoji_char}</tg-emoji>'
    return emoji_char


def now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def now_for_lang(lang: Optional[str]) -> datetime.datetime:
    tz = LANG_TIMEZONES.get(lang or "en", datetime.UTC)
    return now_utc().astimezone(tz)


def today_str_for_lang(lang: Optional[str]) -> str:
    return now_for_lang(lang).date().isoformat()


def _normalize_obfuscated_text(raw: str) -> str:
    # Handles spaced/dotted/bracketed tricks like "t . me / abc", "example [dot] com", "@ my_bot", monospace/code formatting
    cleaned = raw.replace("\u200b", "").replace("\ufeff", "")
    cleaned = re.sub(r"\s*(\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\})\s*", ".", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*([./:@])\s*", r"\1", cleaned)
    return cleaned


def _collect_strings_from_obj(obj: Any, out: list[str]) -> None:
    if obj is None:
        return
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj)
        return
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_strings_from_obj(v, out)
        return
    if isinstance(obj, (list, tuple, set)):
        for item in obj:
            _collect_strings_from_obj(item, out)
        return
    # Telegram Telethon/PyTeleBot objects
    for attr in ("url", "user", "username", "title", "sender_user", "chat", "sender_chat"):
        val = getattr(obj, attr, None)
        if val is not None:
            _collect_strings_from_obj(val, out)


def message_contains_link_or_bot(message: types.Message) -> bool:
    candidates: list[str] = []

    if message.text:
        candidates.append(message.text)
    if message.caption:
        candidates.append(message.caption)

    # Any text/url/code/pre/mention/text_link entities in text or caption
    for ents in (message.entities, message.caption_entities):
        if ents:
            for ent in ents:
                if getattr(ent, "url", None):
                    candidates.append(str(ent.url))
                u = getattr(ent, "user", None)
                if u and getattr(u, "username", None):
                    candidates.append(f"@{u.username}")
                if message.text and getattr(ent, "offset", None) is not None and getattr(ent, "length", None) is not None:
                    off = int(ent.offset)
                    ln = int(ent.length)
                    candidates.append(message.text[off : off + ln])
                if message.caption and getattr(ent, "offset", None) is not None and getattr(ent, "length", None) is not None:
                    off = int(ent.offset)
                    ln = int(ent.length)
                    candidates.append(message.caption[off : off + ln])

    # Forwarded messages (including forwarded from bots/channels/users with usernames)
    for fwd_attr in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name"):
        val = getattr(message, fwd_attr, None)
        if val is not None:
            _collect_strings_from_obj(val, candidates)

    # Reply / quote context if present
    if getattr(message, "reply_to_message", None):
        rt = message.reply_to_message
        if getattr(rt, "text", None):
            candidates.append(str(rt.text))
        if getattr(rt, "caption", None):
            candidates.append(str(rt.caption))
        if getattr(rt, "from_user", None) and getattr(rt.from_user, "username", None):
            candidates.append(f"@{rt.from_user.username}")

    # Inline reply markup buttons if any
    rm = getattr(message, "reply_markup", None)
    if rm and getattr(rm, "keyboard", None):
        for row in rm.keyboard:
            for btn in row:
                if getattr(btn, "url", None):
                    candidates.append(str(btn.url))
                if getattr(btn, "text", None):
                    candidates.append(str(btn.text))

    # Media metadata (document file_name, sticker emoji/set_name, audio title/performer)
    if getattr(message, "document", None) and getattr(message.document, "file_name", None):
        candidates.append(str(message.document.file_name))
    if getattr(message, "sticker", None):
        if getattr(message.sticker, "set_name", None):
            candidates.append(str(message.sticker.set_name))
        if getattr(message.sticker, "emoji", None):
            candidates.append(str(message.sticker.emoji))

    for item in candidates:
        if URL_OR_BOT_REGEX.search(item):
            return True
        norm = _normalize_obfuscated_text(item)
        if URL_OR_BOT_REGEX.search(norm):
            return True

    return False


TEXTS: dict[str, dict[str, str]] = {
    "en": {
        "choose_lang": f"{pe('🌐')} Please choose your language / Выберите язык / اختر لغتك:",
        "lang_saved": f"{pe('✅')} Language set to English.",
        "welcome_setup": (
            f"{pe('💬')} <b>Welcome to Anonymous Chat!</b>\n\n"
            "Talk to random people anonymously. No names, no pressure.\n"
            "First, let's quickly set up your profile.\n\n"
            f"{pe('📅')} Send your age (18-80):"
        ),
        "welcome_back": f"{pe('💬')} <b>Welcome back to Anonymous Chat!</b>",
        "need_start": f"{pe('⚠️')} Please send /start first to set up your profile.",
        "invalid_age": f"{pe('❌')} Please send a valid age between 18 and 80:",
        "select_gender": f"{pe('👥')} Select your gender:",
        "gender_selected": f"{pe('✅')} Gender selected: {{gender}}",
        "send_country": f"{pe('🌐')} Send your country (e.g. India):",
        "invalid_country": f"{pe('❌')} Please send a valid country name (e.g. India):",
        "reg_complete": f"{pe('✅')} <b>Registration complete!</b>",
        "btn_next": ">> Next",
        "btn_stop": "Stop",
        "btn_find_girl": "Find Girl",
        "btn_find_boy": "Find Boy",
        "btn_profile": "Profile",
        "btn_community": "Anonymous Community",
        "btn_male": "Male",
        "btn_female": "Female",
        "btn_other": "Other",
        "btn_age": "Age",
        "btn_gender": "Gender",
        "btn_country": "Country",
        "btn_premium": "Premium",
        "btn_language": "Language",
        "btn_back": "Back",
        "btn_back_profile": "Back to Profile",
        "btn_buy_stars": "Pay with Stars ({stars} ⭐)",
        "btn_like": "Like (+2)",
        "btn_dislike": "Dislike (-2)",
        "btn_block": "Block user",
        "btn_report": "Report user",
        "btn_share_link": "Share Profile",
        "btn_cancel": "Cancel",
        "profile_card": (
            f"{pe('📅')} Age: {{age}}\n"
            f"{pe('👥')} Gender: {{gender}}\n"
            f"{pe('🌐')} Country: {{country}}\n"
            f"{pe('📊')} Searches left today: {{searches_left}}/{{max_quota}}\n"
            f"{pe('👑')} Status: {{status}}\n"
            f"{pe('⏱')} Local time: {{local_time}}"
        ),
        "status_active": "Active",
        "status_inactive": "Not active",
        "premium_only_gender": f"{pe('👑')} Find Girl / Find Boy is a Premium feature.",
        "premium_benefits": (
            f"{pe('👑')} <b>Premium Benefits (Stars Only)</b>\n"
            f"• Find Girl / Find Boy: search by gender\n"
            f"• {{prem_quota}} daily searches (free: {{free_quota}})\n"
            f"• /block, /unblock: block up to {{max_block}} users\n"
            f"• /del: delete your sent messages\n"
            f"• Premium badge shown to your partners\n\n"
            f"{pe('💰')} Price: {{stars}} Telegram Stars\n"
            f"{pe('📊')} Status: {{status}}"
        ),
        "stars_invoice_title": "Anonymous Chat Premium",
        "stars_invoice_desc": "Unlock gender search, 180 daily searches, /block, /del, and Premium badge.",
        "stars_success": f"{pe('✅')} Payment successful! Premium is now Active.",
        "no_searches": f"{pe('⚠️')} You have no searches left today. They reset tomorrow or get Premium with Stars.",
        "searching": f"{pe('⏱')} Looking for a partner{{mode}}...\n/stop - stop searching",
        "search_stopped": f"{pe('❌')} Searching stopped.",
        "partner_found": (
            f"{pe('💬')} <b>Partner found | {{badge}}</b>\n"
            f"{pe('🌐')} Country: {{country}} | Age: {{age}}\n\n"
            f"{pe('➡️')} /next - skip to a new partner\n"
            f"{pe('❌')} /stop - end the dialogue\n"
            f"{pe('🔗')} /link - share your telegram profile"
        ),
        "badge_premium": "Premium user",
        "badge_normal": "Normal user",
        "not_in_chat": f"{pe('💡')} You are not in a chat. Use the buttons below or /next to find a partner.",
        "you_stopped": f"{pe('❌')} You stopped the chat.\n/next - find a new partner",
        "partner_stopped": f"{pe('⚠️')} Your partner has stopped the chat.\n/next - find a new partner",
        "feedback_prompt": f"{pe('📊')} How was your chat?\nLike -&gt; partner gets +2 searches\nDislike -&gt; partner gets -2 searches",
        "feedback_recorded": f"{pe('✅')} Feedback recorded: {{label}} (Partner searches left: {{quota}})",
        "thanks_feedback": "Thanks for your feedback!",
        "link_prompt": f"{pe('🔗')} Do you want to share your Telegram profile with your partner?",
        "link_sent": f"{pe('🔗')} Your partner shared their profile: {{ref}}",
        "link_shared_ok": f"{pe('✅')} Profile shared with your partner.",
        "link_cancelled": f"{pe('❌')} Cancelled. Your profile was not shared.",
        "chat_ended": f"{pe('⚠️')} Chat already ended.",
        "prem_only_del": f"{pe('👑')} /del is a Premium feature.",
        "no_msg_to_del": f"{pe('⚠️')} No recent sent message found to delete.",
        "msg_deleted": f"{pe('✅')} Your last sent message was deleted from partner's chat.",
        "msg_del_failed": f"{pe('❌')} Could not delete the message.",
        "prem_only_block": f"{pe('👑')} Blocking is a Premium feature.",
        "block_usage": f"{pe('💡')} Use /block &lt;user_id&gt; or use it during/after a chat.",
        "block_self": f"{pe('❌')} You cannot block yourself.",
        "block_exists": f"{pe('⚠️')} This user is already blocked.",
        "block_limit": f"{pe('⚠️')} You can block up to {{max_block}} users.",
        "block_ok": f"{pe('✅')} User blocked.",
        "unblock_usage": f"{pe('💡')} Usage: /unblock &lt;user_id&gt;",
        "unblock_ok": f"{pe('✅')} User unblocked.",
        "unblock_not_found": f"{pe('❌')} User was not in your blocked list.",
        "report_sent": f"{pe('✅')} User reported. Our team will review it.",
        "reported_toast": "Reported.",
        "edit_age_prompt": f"{pe('✏️')} Send your new age (18-80):",
        "edit_gender_prompt": f"{pe('✏️')} Select your new gender:",
        "edit_country_prompt": f"{pe('✏️')} Send your new country (e.g. India):",
        "age_updated": f"{pe('✅')} Age updated!",
        "gender_updated": f"{pe('✅')} Gender updated!",
        "country_updated": f"{pe('✅')} Country updated!",
        "banned": f"{pe('🔐')} Your account is restricted.",
        "maintenance_on": f"{pe('🛡')} Bot is currently under maintenance. Please try again later.",
    },
    "ru": {
        "choose_lang": f"{pe('🌐')} Выберите язык / Please choose your language / اختر لغتك:",
        "lang_saved": f"{pe('✅')} Язык изменён на Русский.",
        "welcome_setup": (
            f"{pe('💬')} <b>Добро пожаловать в анонимный чат!</b>\n\n"
            "Общайтесь со случайными людьми анонимно. Без имён и лишнего давления.\n"
            "Сначала быстро настроим ваш профиль.\n\n"
            f"{pe('📅')} Укажите ваш возраст (18-80):"
        ),
        "welcome_back": f"{pe('💬')} <b>С возвращением в анонимный чат!</b>",
        "need_start": f"{pe('⚠️')} Сначала отправьте /start, чтобы настроить профиль.",
        "invalid_age": f"{pe('❌')} Введите корректный возраст от 18 до 80:",
        "select_gender": f"{pe('👥')} Выберите ваш пол:",
        "gender_selected": f"{pe('✅')} Пол выбран: {{gender}}",
        "send_country": f"{pe('🌐')} Укажите вашу страну (например, Россия или India):",
        "invalid_country": f"{pe('❌')} Введите корректное название страны:",
        "reg_complete": f"{pe('✅')} <b>Регистрация завершена!</b>",
        "btn_next": ">> Далее",
        "btn_stop": "Стоп",
        "btn_find_girl": "Найти девушку",
        "btn_find_boy": "Найти парня",
        "btn_profile": "Профиль",
        "btn_community": "Анонимное сообщество",
        "btn_male": "Мужской",
        "btn_female": "Женский",
        "btn_other": "Другой",
        "btn_age": "Возраст",
        "btn_gender": "Пол",
        "btn_country": "Страна",
        "btn_premium": "Премиум",
        "btn_language": "Язык",
        "btn_back": "Назад",
        "btn_back_profile": "Назад в профиль",
        "btn_buy_stars": "Оплатить Звёздами ({stars} ⭐)",
        "btn_like": "Лайк (+2)",
        "btn_dislike": "Дизлайк (-2)",
        "btn_block": "Заблокировать",
        "btn_report": "Пожаловаться",
        "btn_share_link": "Поделиться профилем",
        "btn_cancel": "Отмена",
        "profile_card": (
            f"{pe('📅')} Возраст: {{age}}\n"
            f"{pe('👥')} Пол: {{gender}}\n"
            f"{pe('🌐')} Страна: {{country}}\n"
            f"{pe('📊')} Поисков осталось сегодня: {{searches_left}}/{{max_quota}}\n"
            f"{pe('👑')} Статус: {{status}}\n"
            f"{pe('⏱')} Местное время: {{local_time}}"
        ),
        "status_active": "Активен",
        "status_inactive": "Не активен",
        "premium_only_gender": f"{pe('👑')} Поиск по полу доступен только в Премиум.",
        "premium_benefits": (
            f"{pe('👑')} <b>Преимущества Премиум (только за Звёзды)</b>\n"
            f"• Поиск девушки / парня по полу\n"
            f"• {{prem_quota}} поисков в день (бесплатно: {{free_quota}})\n"
            f"• /block, /unblock: блокировка до {{max_block}} пользователей\n"
            f"• /del: удаление отправленных сообщений\n"
            f"• Значок Премиум виден собеседнику\n\n"
            f"{pe('💰')} Цена: {{stars}} Telegram Stars\n"
            f"{pe('📊')} Статус: {{status}}"
        ),
        "stars_invoice_title": "Премиум для анонимного чата",
        "stars_invoice_desc": "Поиск по полу, 180 поисков в день, /block, /del и значок Премиум.",
        "stars_success": f"{pe('✅')} Оплата прошла успешно! Премиум активирован.",
        "no_searches": f"{pe('⚠️')} На сегодня поиски закончились. Лимит обновится завтра или оформите Премиум за Звёзды.",
        "searching": f"{pe('⏱')} Ищем собеседника{{mode}}...\n/stop - отменить поиск",
        "search_stopped": f"{pe('❌')} Поиск остановлен.",
        "partner_found": (
            f"{pe('💬')} <b>Собеседник найден | {{badge}}</b>\n"
            f"{pe('🌐')} Страна: {{country}} | Возраст: {{age}}\n\n"
            f"{pe('➡️')} /next - следующий собеседник\n"
            f"{pe('❌')} /stop - завершить диалог\n"
            f"{pe('🔗')} /link - поделиться профилем Telegram"
        ),
        "badge_premium": "Премиум пользователь",
        "badge_normal": "Обычный пользователь",
        "not_in_chat": f"{pe('💡')} Вы сейчас не в чате. Используйте кнопки ниже или /next для поиска.",
        "you_stopped": f"{pe('❌')} Вы завершили чат.\n/next - найти нового собеседника",
        "partner_stopped": f"{pe('⚠️')} Собеседник завершил чат.\n/next - найти нового собеседника",
        "feedback_prompt": f"{pe('📊')} Как прошёл чат?\nЛайк -&gt; собеседник получит +2 поиска\nДизлайк -&gt; собеседник потеряет -2 поиска",
        "feedback_recorded": f"{pe('✅')} Оценка сохранена: {{label}} (Поисков у собеседника: {{quota}})",
        "thanks_feedback": "Спасибо за оценку!",
        "link_prompt": f"{pe('🔗')} Поделиться вашим профилем Telegram с собеседником?",
        "link_sent": f"{pe('🔗')} Собеседник поделился профилем: {{ref}}",
        "link_shared_ok": f"{pe('✅')} Профиль отправлен собеседнику.",
        "link_cancelled": f"{pe('❌')} Отменено. Ваш профиль не отправлен.",
        "chat_ended": f"{pe('⚠️')} Чат уже завершён.",
        "prem_only_del": f"{pe('👑')} /del доступен только для Премиум.",
        "no_msg_to_del": f"{pe('⚠️')} Нет недавних отправленных сообщений для удаления.",
        "msg_deleted": f"{pe('✅')} Ваше последнее сообщение удалено из чата собеседника.",
        "msg_del_failed": f"{pe('❌')} Не удалось удалить сообщение.",
        "prem_only_block": f"{pe('👑')} Блокировка доступна только для Премиум.",
        "block_usage": f"{pe('💡')} Используйте /block &lt;user_id&gt; или во время/после чата.",
        "block_self": f"{pe('❌')} Нельзя заблокировать самого себя.",
        "block_exists": f"{pe('⚠️')} Пользователь уже заблокирован.",
        "block_limit": f"{pe('⚠️')} Максимум можно заблокировать {{max_block}} пользователей.",
        "block_ok": f"{pe('✅')} Пользователь заблокирован.",
        "unblock_usage": f"{pe('💡')} Использование: /unblock &lt;user_id&gt;",
        "unblock_ok": f"{pe('✅')} Пользователь разблокирован.",
        "unblock_not_found": f"{pe('❌')} Пользователь не найден в списке заблокированных.",
        "report_sent": f"{pe('✅')} Жалоба отправлена. Команда проверит её.",
        "reported_toast": "Жалоба отправлена.",
        "edit_age_prompt": f"{pe('✏️')} Введите новый возраст (18-80):",
        "edit_gender_prompt": f"{pe('✏️')} Выберите новый пол:",
        "edit_country_prompt": f"{pe('✏️')} Введите новую страну:",
        "age_updated": f"{pe('✅')} Возраст обновлён!",
        "gender_updated": f"{pe('✅')} Пол обновлён!",
        "country_updated": f"{pe('✅')} Страна обновлёна!",
        "banned": f"{pe('🔐')} Ваш аккаунт ограничен.",
        "maintenance_on": f"{pe('🛡')} Бот временно на техническом обслуживании. Попробуйте позже.",
    },
    "ar": {
        "choose_lang": f"{pe('🌐')} اختر لغتك / Please choose your language / Выберите язык:",
        "lang_saved": f"{pe('✅')} تم تعيين اللغة إلى العربية.",
        "welcome_setup": (
            f"{pe('💬')} <b>مرحبًا بك في الدردشة المجهولة!</b>\n\n"
            "تحدث مع أشخاص عشوائيين بسرية تامة. بدون أسماء وبدون ضغوط.\n"
            "أولًا، لنقم بإعداد ملفك الشخصي بسرعة.\n\n"
            f"{pe('📅')} أرسل عمرك (18-80):"
        ),
        "welcome_back": f"{pe('💬')} <b>مرحبًا بعودتك إلى الدردشة المجهولة!</b>",
        "need_start": f"{pe('⚠️')} يرجى إرسال /start أولًا لإعداد ملفك الشخصي.",
        "invalid_age": f"{pe('❌')} يرجى إرسال عمر صحيح بين 18 و 80:",
        "select_gender": f"{pe('👥')} اختر جنسك:",
        "gender_selected": f"{pe('✅')} تم اختيار الجنس: {{gender}}",
        "send_country": f"{pe('🌐')} أرسل بلدك (مثال: India أو مصر):",
        "invalid_country": f"{pe('❌')} يرجى إرسال اسم بلد صحيح:",
        "reg_complete": f"{pe('✅')} <b>اكتمل التسجيل!</b>",
        "btn_next": ">> التالي",
        "btn_stop": "إيقاف",
        "btn_find_girl": "بحث عن فتاة",
        "btn_find_boy": "بحث عن شاب",
        "btn_profile": "الملف الشخصي",
        "btn_community": "مجتمع المجهولين",
        "btn_male": "ذكر",
        "btn_female": "أنثى",
        "btn_other": "آخر",
        "btn_age": "العمر",
        "btn_gender": "الجنس",
        "btn_country": "البلد",
        "btn_premium": "مميز",
        "btn_language": "اللغة",
        "btn_back": "رجوع",
        "btn_back_profile": "العودة للملف الشخصي",
        "btn_buy_stars": "الدفع بالنجوم ({stars} ⭐)",
        "btn_like": "إعجاب (+2)",
        "btn_dislike": "عدم إعجاب (-2)",
        "btn_block": "حظر المستخدم",
        "btn_report": "إبلاغ عن المستخدم",
        "btn_share_link": "مشاركة الحساب",
        "btn_cancel": "إلغاء",
        "profile_card": (
            f"{pe('📅')} العمر: {{age}}\n"
            f"{pe('👥')} الجنس: {{gender}}\n"
            f"{pe('🌐')} البلد: {{country}}\n"
            f"{pe('📊')} عمليات البحث المتبقية اليوم: {{searches_left}}/{{max_quota}}\n"
            f"{pe('👑')} الحالة: {{status}}\n"
            f"{pe('⏱')} الوقت المحلي: {{local_time}}"
        ),
        "status_active": "نشط",
        "status_inactive": "غير نشط",
        "premium_only_gender": f"{pe('👑')} البحث حسب الجنس ميزة مدفوعة (Premium).",
        "premium_benefits": (
            f"{pe('👑')} <b>مزايا Premium (بالنجوم فقط)</b>\n"
            f"• بحث عن فتاة / شاب حسب الجنس\n"
            f"• {{prem_quota}} بحث يوميًا (المجاني: {{free_quota}})\n"
            f"• /block, /unblock: حظر حتى {{max_block}} مستخدمين\n"
            f"• /del: حذف الرسائل التي أرسلتها\n"
            f"• شارة Premium تظهر لشريكك\n\n"
            f"{pe('💰')} السعر: {{stars}} نجوم تيليجرام\n"
            f"{pe('📊')} الحالة: {{status}}"
        ),
        "stars_invoice_title": "اشتراك Premium للدردشة المجهولة",
        "stars_invoice_desc": "تفعيل البحث حسب الجنس، 180 بحث يوميًا، /block، /del، وشارة Premium.",
        "stars_success": f"{pe('✅')} تم الدفع بنجاح! تم تفعيل Premium.",
        "no_searches": f"{pe('⚠️')} انتهت عمليات البحث المتاحة لليوم. يتم التحديث غدًا أو اشترك بـ Premium عبر النجوم.",
        "searching": f"{pe('⏱')} جارٍ البحث عن شريك{{mode}}...\n/stop - إيقاف البحث",
        "search_stopped": f"{pe('❌')} تم إيقاف البحث.",
        "partner_found": (
            f"{pe('💬')} <b>تم العثور على شريك | {{badge}}</b>\n"
            f"{pe('🌐')} البلد: {{country}} | العمر: {{age}}\n\n"
            f"{pe('➡️')} /next - الانتقال لشريك آخر\n"
            f"{pe('❌')} /stop - إنهاء المحادثة\n"
            f"{pe('🔗')} /link - مشاركة حسابك في تيليجرام"
        ),
        "badge_premium": "مستخدم مميز",
        "badge_normal": "مستخدم عادي",
        "not_in_chat": f"{pe('💡')} أنت لست في محادثة حاليًا. استخدم الأزرار بالأسفل أو /next للبحث عن شريك.",
        "you_stopped": f"{pe('❌')} لقد أنهيت المحادثة.\n/next - ابحث عن شريك جديد",
        "partner_stopped": f"{pe('⚠️')} أنهى الشريك المحادثة.\n/next - ابحث عن شريك جديد",
        "feedback_prompt": f"{pe('📊')} كيف كانت المحادثة؟\nإعجاب -&gt; يحصل الشريك على +2 بحث\nعدم إعجاب -&gt; يخصم -2 بحث من الشريك",
        "feedback_recorded": f"{pe('✅')} تم تسجيل التقييم: {{label}} (البحث المتبقي للشريك: {{quota}})",
        "thanks_feedback": "شكرًا لتقييمك!",
        "link_prompt": f"{pe('🔗')} هل تريد مشاركة حسابك في تيليجرام مع الشريك؟",
        "link_sent": f"{pe('🔗')} شارك الشريك حسابه: {{ref}}",
        "link_shared_ok": f"{pe('✅')} تمت مشاركة حسابك مع الشريك.",
        "link_cancelled": f"{pe('❌')} تم الإلغاء. لم يتم مشاركة حسابك.",
        "chat_ended": f"{pe('⚠️')} انتهت المحادثة بالفعل.",
        "prem_only_del": f"{pe('👑')} الأمر /del متاح لمشتركي Premium فقط.",
        "no_msg_to_del": f"{pe('⚠️')} لا توجد رسالة مرسلة حديثًا لحذفها.",
        "msg_deleted": f"{pe('✅')} تم حذف آخر رسالة أرسلتها من دردشة الشريك.",
        "msg_del_failed": f"{pe('❌')} تعذر حذف الرسالة.",
        "prem_only_block": f"{pe('👑')} الحظر متاح لمشتركي Premium فقط.",
        "block_usage": f"{pe('💡')} استخدم /block &lt;user_id&gt; أو أثناء/بعد المحادثة.",
        "block_self": f"{pe('❌')} لا يمكنك حظر نفسك.",
        "block_exists": f"{pe('⚠️')} هذا المستخدم محظور بالفعل.",
        "block_limit": f"{pe('⚠️')} يمكنك حظر حتى {{max_block}} مستخدمين كحد أقصى.",
        "block_ok": f"{pe('✅')} تم حظر المستخدم.",
        "unblock_usage": f"{pe('💡')} الاستخدام: /unblock &lt;user_id&gt;",
        "unblock_ok": f"{pe('✅')} تم إلغاء حظر المستخدم.",
        "unblock_not_found": f"{pe('❌')} المستخدم غير موجود في قائمة المحظورين.",
        "report_sent": f"{pe('✅')} تم إرسال البلاغ. سيقوم فريقنا بمراجعته.",
        "reported_toast": "تم الإبلاغ.",
        "edit_age_prompt": f"{pe('✏️')} أرسل عمرك الجديد (18-80):",
        "edit_gender_prompt": f"{pe('✏️')} اختر جنسك الجديد:",
        "edit_country_prompt": f"{pe('✏️')} أرسل بلدك الجديد:",
        "age_updated": f"{pe('✅')} تم تحديث العمر!",
        "gender_updated": f"{pe('✅')} تم تحديث الجنس!",
        "country_updated": f"{pe('✅')} تم تحديث البلد!",
        "banned": f"{pe('🔐')} حسابك مقيد.",
        "maintenance_on": f"{pe('🛡')} البوت حاليًا في وضع الصيانة. يرجى المحاولة لاحقًا.",
    },
}

logging.basicConfig(level=logging.INFO)
bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True, num_threads=16)
lock = threading.RLock()
relay_queue: queue.Queue[tuple[int, int, int, int]] = queue.Queue()


# ==========================================
# SAFE BUTTON BUILDERS WITH STYLE SUPPORT
# ==========================================
def _ibtn(
    text: str,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    style: Optional[str] = None,
) -> types.InlineKeyboardButton:
    kwargs: dict[str, Any] = {"text": text}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    if style:
        kwargs["style"] = style
    try:
        return types.InlineKeyboardButton(**kwargs)
    except TypeError:
        kwargs.pop("style", None)
        return types.InlineKeyboardButton(**kwargs)


def _kbtn(text: str, style: Optional[str] = None) -> types.KeyboardButton:
    kwargs: dict[str, Any] = {"text": text}
    if style:
        kwargs["style"] = style
    try:
        return types.KeyboardButton(**kwargs)
    except TypeError:
        kwargs.pop("style", None)
        return types.KeyboardButton(**kwargs)


def _community_inline_row(lang: str) -> list[types.InlineKeyboardButton]:
    return [_ibtn(tr(lang, "btn_community"), url=COMMUNITY_URL, style="primary")]


def _community_reply_row(lang: str) -> list[types.KeyboardButton]:
    return [_kbtn(tr(lang, "btn_community"), style="primary")]


def safe_edit_text(
    text: str,
    chat_id: int,
    message_id: int,
    reply_markup: Optional[types.InlineKeyboardMarkup] = None,
) -> None:
    try:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=reply_markup)
    except Exception:
        pass


# ==========================================
# FAST CACHED MONGODB LAYER + BATCH FLUSHER
# ==========================================
class MongoDB:
    def __init__(self, uri: str, db_name: str) -> None:
        try:
            import dns.resolver

            resolver = dns.resolver.Resolver(configure=False)
            resolver.nameservers = ["8.8.8.8", "1.1.1.1"]
            dns.resolver.default_resolver = resolver
        except Exception:
            pass

        self.client: MongoClient = MongoClient(
            uri,
            serverSelectionTimeoutMS=8000,
            maxPoolSize=50,
            minPoolSize=5,
            socketTimeoutMS=8000,
            connectTimeoutMS=8000,
        )
        self.db: MongoDatabase = self.client[db_name]
        self.users: Collection = self.db["users"]
        self.admins: Collection = self.db["admins"]
        self.blocks: Collection = self.db["blocks"]
        self.reports: Collection = self.db["reports"]
        self.settings: Collection = self.db["bot_settings"]

        # In-memory caches
        self._user_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._dirty_users: dict[int, dict[str, Any]] = {}
        self._block_cache: dict[int, tuple[float, set[int]]] = {}
        self._admin_cache: tuple[float, set[int]] = (0.0, set())
        self._maint_cache: tuple[float, bool] = (0.0, False)

        self._init_defaults()
        self._start_background_flusher()

    def _start_background_flusher(self) -> None:
        def _flusher_loop() -> None:
            while True:
                time.sleep(DB_FLUSH_INTERVAL_SEC)
                try:
                    self.flush_dirty_users()
                except Exception as exc:
                    logging.warning("Background flush error: %s", exc)

        t = threading.Thread(target=_flusher_loop, daemon=True, name="mongo-flusher")
        t.start()

    def flush_dirty_users(self) -> None:
        with lock:
            if not self._dirty_users:
                return
            batch = dict(self._dirty_users)
            self._dirty_users.clear()

        ops: list[UpdateOne] = []
        for uid, udoc in batch.items():
            payload = {k: v for k, v in udoc.items() if k not in {"_id", "user_id"}}
            ops.append(UpdateOne({"_id": int(uid)}, {"$set": payload}, upsert=True))

        if ops:
            try:
                self.users.bulk_write(ops, ordered=False)
            except Exception as exc:
                logging.warning("Bulk user write failed, re-queuing: %s", exc)
                with lock:
                    for uid, udoc in batch.items():
                        self._dirty_users.setdefault(uid, udoc)

    def _init_defaults(self) -> None:
        with lock:
            self.settings.update_one(
                {"_id": "maintenance"},
                {"$setOnInsert": {"value": "0"}},
                upsert=True,
            )
            if OWNER_ID:
                self.admins.update_one(
                    {"_id": int(OWNER_ID)},
                    {"$setOnInsert": {"added_by": int(OWNER_ID), "created_at": now_utc().isoformat()}},
                    upsert=True,
                )

    def is_maintenance(self) -> bool:
        now_ts = time.monotonic()
        with lock:
            ts, val = self._maint_cache
            if now_ts - ts < 5.0:
                return val
            doc = self.settings.find_one({"_id": "maintenance"})
            flag = bool(doc and str(doc.get("value")) == "1")
            self._maint_cache = (now_ts, flag)
            return flag

    def toggle_maintenance(self) -> bool:
        current = self.is_maintenance()
        new_val = "0" if current else "1"
        flag = new_val == "1"
        with lock:
            self.settings.update_one({"_id": "maintenance"}, {"$set": {"value": new_val}}, upsert=True)
            self._maint_cache = (time.monotonic(), flag)
        return flag

    def is_owner(self, user_id: int) -> bool:
        return bool(OWNER_ID and int(user_id) == int(OWNER_ID))

    def _refresh_admins_locked(self, now_ts: float) -> set[int]:
        docs = list(self.admins.find({}, {"_id": 1}))
        ids = {int(d["_id"]) for d in docs}
        if OWNER_ID:
            ids.add(int(OWNER_ID))
        self._admin_cache = (now_ts, ids)
        return ids

    def is_admin(self, user_id: int) -> bool:
        if self.is_owner(user_id):
            return True
        now_ts = time.monotonic()
        with lock:
            ts, admin_set = self._admin_cache
            if now_ts - ts >= 15.0:
                admin_set = self._refresh_admins_locked(now_ts)
            return int(user_id) in admin_set

    def add_admin(self, target_id: int, added_by: int) -> bool:
        if int(target_id) == int(OWNER_ID):
            return False
        with lock:
            res = self.admins.update_one(
                {"_id": int(target_id)},
                {"$setOnInsert": {"added_by": int(added_by), "created_at": now_utc().isoformat()}},
                upsert=True,
            )
            self._refresh_admins_locked(time.monotonic())
            return res.upserted_id is not None

    def remove_admin(self, target_id: int) -> bool:
        if int(target_id) == int(OWNER_ID):
            return False
        with lock:
            res = self.admins.delete_one({"_id": int(target_id)})
            self._refresh_admins_locked(time.monotonic())
            return res.deleted_count > 0

    def list_admins(self) -> list[int]:
        with lock:
            _, admin_set = self._admin_cache
            if not admin_set:
                admin_set = self._refresh_admins_locked(time.monotonic())
            return sorted(admin_set)

    def _normalize_user_doc(self, uid: int, doc: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        user = dict(doc)
        user["_id"] = uid
        user["user_id"] = uid
        lang_code = str(user.get("lang") or "en")
        today = today_str_for_lang(lang_code)
        changed = False
        if user.get("last_reset_date") != today:
            default_quota = PREMIUM_DAILY_SEARCHES if user.get("is_premium") else FREE_DAILY_SEARCHES
            user["searches_left"] = default_quota
            user["last_reset_date"] = today
            changed = True
        return user, changed

    def get_user(self, user_id: int, force_db: bool = False) -> Optional[dict[str, Any]]:
        uid = int(user_id)
        now_ts = time.monotonic()

        with lock:
            if not force_db and uid in self._user_cache:
                ts, cached = self._user_cache[uid]
                if now_ts - ts < USER_CACHE_TTL_SEC:
                    user, changed = self._normalize_user_doc(uid, cached)
                    if changed:
                        self._user_cache[uid] = (now_ts, user)
                        self._dirty_users[uid] = user
                    return user

            doc = self.users.find_one({"_id": uid})
            if not doc:
                if uid in self._dirty_users:
                    user, _ = self._normalize_user_doc(uid, self._dirty_users[uid])
                    self._user_cache[uid] = (now_ts, user)
                    return user
                return None

            user, changed = self._normalize_user_doc(uid, doc)
            self._user_cache[uid] = (now_ts, user)
            if changed:
                self._dirty_users[uid] = user
            return user

    def get_all_user_ids(self) -> list[int]:
        self.flush_dirty_users()
        with lock:
            docs = list(self.users.find({}, {"_id": 1}))
            return [int(d["_id"]) for d in docs]

    def get_stats(self) -> dict[str, int]:
        self.flush_dirty_users()
        with lock:
            total_users = int(self.users.count_documents({}))
            male_users = int(self.users.count_documents({"gender": "Male"}))
            female_users = int(self.users.count_documents({"gender": "Female"}))
            other_users = int(self.users.count_documents({"gender": "Other"}))
            en_users = int(self.users.count_documents({"lang": "en"}))
            ru_users = int(self.users.count_documents({"lang": "ru"}))
            ar_users = int(self.users.count_documents({"lang": "ar"}))
            prem_users = int(self.users.count_documents({"is_premium": 1}))
            banned_users = int(self.users.count_documents({"is_banned": 1}))
            total_reports = int(self.reports.count_documents({}))
            total_admins = len(self.list_admins())
        return {
            "total_users": total_users,
            "male_users": male_users,
            "female_users": female_users,
            "other_users": other_users,
            "en_users": en_users,
            "ru_users": ru_users,
            "ar_users": ar_users,
            "prem_users": prem_users,
            "banned_users": banned_users,
            "total_reports": total_reports,
            "total_admins": total_admins,
        }

    def set_lang(self, user_id: int, lang: str) -> None:
        if lang not in SUPPORTED_LANGS:
            return
        uid = int(user_id)
        today = today_str_for_lang(lang)
        with lock:
            user = self.get_user(uid)
            if user:
                user["lang"] = lang
                user["last_reset_date"] = today
                self._user_cache[uid] = (time.monotonic(), user)
                self._dirty_users[uid] = user
            else:
                self.users.update_one({"_id": uid}, {"$set": {"lang": lang, "last_reset_date": today}})

    def upsert_user(self, user_id: int, lang: str, age: int, gender: str, country: str) -> dict[str, Any]:
        uid = int(user_id)
        lang_code = lang if lang in SUPPORTED_LANGS else "en"
        existing = self.get_user(uid)
        today = today_str_for_lang(lang_code)
        with lock:
            if existing:
                updated = dict(existing)
                updated.update(
                    {
                        "_id": uid,
                        "user_id": uid,
                        "lang": lang_code,
                        "age": int(age),
                        "gender": str(gender),
                        "country": str(country),
                    }
                )
            else:
                updated = {
                    "_id": uid,
                    "user_id": uid,
                    "lang": lang_code,
                    "age": int(age),
                    "gender": str(gender),
                    "country": str(country),
                    "searches_left": FREE_DAILY_SEARCHES,
                    "last_reset_date": today,
                    "is_premium": 0,
                    "is_banned": 0,
                    "likes": 0,
                    "dislikes": 0,
                    "created_at": now_utc().isoformat(),
                }
            self._user_cache[uid] = (time.monotonic(), updated)
            self._dirty_users[uid] = updated
        self.flush_dirty_users()
        return dict(updated)

    def update_field(self, user_id: int, field: str, value: Any) -> None:
        allowed = {"lang", "age", "gender", "country", "searches_left", "is_premium", "is_banned", "likes", "dislikes"}
        if field not in allowed:
            return
        uid = int(user_id)
        with lock:
            user = self.get_user(uid)
            if not user:
                return
            updated = dict(user)
            updated[field] = value
            self._user_cache[uid] = (time.monotonic(), updated)
            self._dirty_users[uid] = updated

    def activate_premium(self, user_id: int) -> dict[str, Any]:
        uid = int(user_id)
        with lock:
            user = self.get_user(uid)
            new_quota = max(int(user["searches_left"]) if user else 0, PREMIUM_DAILY_SEARCHES)
            updated = dict(user or {"_id": uid, "user_id": uid})
            updated["is_premium"] = 1
            updated["searches_left"] = new_quota
            self._user_cache[uid] = (time.monotonic(), updated)
            self._dirty_users[uid] = updated
        self.flush_dirty_users()
        return dict(updated)

    def adjust_searches(self, user_id: int, delta: int) -> int:
        uid = int(user_id)
        with lock:
            user = self.get_user(uid)
            if not user:
                return 0
            max_cap = PREMIUM_DAILY_SEARCHES * 2 if user.get("is_premium") else FREE_DAILY_SEARCHES * 2
            new_val = max(0, min(max_cap, int(user.get("searches_left", 0)) + int(delta)))
            updated = dict(user)
            updated["searches_left"] = new_val
            self._user_cache[uid] = (time.monotonic(), updated)
            self._dirty_users[uid] = updated
            return new_val

    def add_rating(self, target_id: int, is_like: bool) -> int:
        uid = int(target_id)
        with lock:
            user = self.get_user(uid)
            if not user:
                return 0
            updated = dict(user)
            if is_like:
                updated["likes"] = int(updated.get("likes", 0)) + 1
                self._user_cache[uid] = (time.monotonic(), updated)
                self._dirty_users[uid] = updated
                return self.adjust_searches(uid, 2)
            updated["dislikes"] = int(updated.get("dislikes", 0)) + 1
            self._user_cache[uid] = (time.monotonic(), updated)
            self._dirty_users[uid] = updated
            return self.adjust_searches(uid, -2)

    def get_blocked_ids(self, blocker_id: int) -> set[int]:
        uid = int(blocker_id)
        now_ts = time.monotonic()
        with lock:
            if uid in self._block_cache:
                ts, cached = self._block_cache[uid]
                if now_ts - ts < BLOCK_CACHE_TTL_SEC:
                    return set(cached)
            docs = list(self.blocks.find({"blocker_id": uid}, {"blocked_id": 1}))
            blocked = {int(d["blocked_id"]) for d in docs}
            self._block_cache[uid] = (now_ts, blocked)
            return set(blocked)

    def block_user(self, blocker_id: int, blocked_id: int, lang: str) -> tuple[bool, str]:
        uid_a = int(blocker_id)
        uid_b = int(blocked_id)
        if uid_a == uid_b:
            return False, tr(lang, "block_self")
        blocked = self.get_blocked_ids(uid_a)
        if uid_b in blocked:
            return True, tr(lang, "block_exists")
        if len(blocked) >= MAX_BLOCK_LIMIT:
            return False, tr(lang, "block_limit", max_block=MAX_BLOCK_LIMIT)
        with lock:
            self.blocks.update_one(
                {"blocker_id": uid_a, "blocked_id": uid_b},
                {"$setOnInsert": {"created_at": now_utc().isoformat()}},
                upsert=True,
            )
            blocked.add(uid_b)
            self._block_cache[uid_a] = (time.monotonic(), blocked)
        return True, tr(lang, "block_ok")

    def unblock_user(self, blocker_id: int, blocked_id: int) -> bool:
        uid_a = int(blocker_id)
        uid_b = int(blocked_id)
        with lock:
            res = self.blocks.delete_one({"blocker_id": uid_a, "blocked_id": uid_b})
            if uid_a in self._block_cache:
                _, cached = self._block_cache[uid_a]
                cached.discard(uid_b)
                self._block_cache[uid_a] = (time.monotonic(), cached)
            return res.deleted_count > 0

    def add_report(self, reporter_id: int, reported_id: int, reason: str = "Abuse / inappropriate behavior") -> None:
        with lock:
            self.reports.insert_one(
                {
                    "reporter_id": int(reporter_id),
                    "reported_id": int(reported_id),
                    "reason": reason,
                    "created_at": now_utc().isoformat(),
                }
            )


db = MongoDB(MONGO_URI, MONGO_DB_NAME)

temp_lang: dict[int, str] = {}
user_step: dict[int, str] = {}
draft_profile: dict[int, dict[str, Any]] = {}
edit_msg_target: dict[int, tuple[int, int]] = {}
waiting_users: dict[int, dict[str, Optional[str]]] = {}
active_pairs: dict[int, int] = {}
last_partners: dict[int, int] = {}
relayed_messages: dict[tuple[int, int], int] = {}


def _relay_worker() -> None:
    while True:
        sender_uid, partner_id, src_chat_id, src_msg_id = relay_queue.get()
        try:
            with lock:
                if active_pairs.get(sender_uid) != partner_id:
                    continue
            copied = bot.copy_message(chat_id=partner_id, from_chat_id=src_chat_id, message_id=src_msg_id)
            with lock:
                relayed_messages[(sender_uid, copied.message_id)] = partner_id
                if len(relayed_messages) > 5000:
                    oldest = next(iter(relayed_messages))
                    relayed_messages.pop(oldest, None)
        except Exception as exc:
            logging.debug("Relay copy failed (%s -> %s): %s", sender_uid, partner_id, exc)
        finally:
            relay_queue.task_done()


for _i in range(RELAY_WORKERS):
    threading.Thread(target=_relay_worker, daemon=True, name=f"relay-worker-{_i}").start()


def tr(lang: Optional[str], key: str, **kwargs: Any) -> str:
    code = lang if lang in TEXTS else "en"
    template = TEXTS[code].get(key) or TEXTS["en"][key]
    return template.format(**kwargs) if kwargs else template


def get_lang(user_id: int) -> str:
    user = db.get_user(user_id)
    if user and user.get("lang") in SUPPORTED_LANGS:
        return str(user["lang"])
    return temp_lang.get(user_id, "en")


# ==========================================
# KEYBOARDS (WITH COMMUNITY BUTTON AT BOTTOM)
# ==========================================
def language_kb(prefix: str = "start_lang", include_back: bool = False, lang: str = "en") -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(
        _ibtn("English", callback_data=f"{prefix}:en", style="primary"),
        _ibtn("Русский", callback_data=f"{prefix}:ru", style="primary"),
    )
    kb.row(_ibtn("العربية", callback_data=f"{prefix}:ar", style="success"))
    if include_back:
        kb.row(_ibtn(tr(lang, "btn_back"), callback_data="profile:show"))
    kb.row(*_community_inline_row(lang))
    return kb


def main_kb(lang: str) -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(_kbtn(tr(lang, "btn_next"), style="success"), _kbtn(tr(lang, "btn_stop"), style="danger"))
    kb.row(_kbtn(tr(lang, "btn_find_girl"), style="primary"), _kbtn(tr(lang, "btn_find_boy"), style="primary"))
    kb.row(_kbtn(tr(lang, "btn_profile")))
    kb.row(*_community_reply_row(lang))
    return kb


def chat_kb(lang: str) -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(_kbtn(tr(lang, "btn_next"), style="success"), _kbtn(tr(lang, "btn_stop"), style="danger"))
    kb.row(_kbtn(tr(lang, "btn_profile")))
    kb.row(*_community_reply_row(lang))
    return kb


def gender_kb(lang: str, prefix: str = "reg_gender", include_back: bool = False) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(
        _ibtn(tr(lang, "btn_male"), callback_data=f"{prefix}:Male", style="primary"),
        _ibtn(tr(lang, "btn_female"), callback_data=f"{prefix}:Female", style="primary"),
    )
    kb.row(_ibtn(tr(lang, "btn_other"), callback_data=f"{prefix}:Other"))
    if include_back:
        kb.row(_ibtn(tr(lang, "btn_back"), callback_data="profile:show"))
    kb.row(*_community_inline_row(lang))
    return kb


def back_only_kb(lang: str, callback_data: str = "profile:show") -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(_ibtn(tr(lang, "btn_back"), callback_data=callback_data))
    kb.row(*_community_inline_row(lang))
    return kb


def profile_kb(lang: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(
        _ibtn(tr(lang, "btn_age"), callback_data="edit:age"),
        _ibtn(tr(lang, "btn_gender"), callback_data="edit:gender"),
    )
    kb.row(
        _ibtn(tr(lang, "btn_country"), callback_data="edit:country"),
        _ibtn(tr(lang, "btn_premium"), callback_data="premium:menu", style="success"),
    )
    kb.row(_ibtn(tr(lang, "btn_language"), callback_data="edit:lang", style="primary"))
    kb.row(*_community_inline_row(lang))
    return kb


def stars_kb(lang: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(_ibtn(tr(lang, "btn_buy_stars", stars=PREMIUM_STARS_PRICE), callback_data="stars:buy", style="success"))
    kb.row(_ibtn(tr(lang, "btn_back"), callback_data="profile:show"))
    kb.row(*_community_inline_row(lang))
    return kb


def feedback_kb(lang: str, partner_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(
        _ibtn(tr(lang, "btn_like"), callback_data=f"rate:like:{partner_id}", style="success"),
        _ibtn(tr(lang, "btn_dislike"), callback_data=f"rate:dislike:{partner_id}", style="danger"),
    )
    kb.row(_ibtn(tr(lang, "btn_block"), callback_data=f"act:block:{partner_id}", style="danger"))
    kb.row(_ibtn(tr(lang, "btn_report"), callback_data=f"act:report:{partner_id}", style="danger"))
    kb.row(*_community_inline_row(lang))
    return kb


def link_kb(lang: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(
        _ibtn(tr(lang, "btn_share_link"), callback_data="link:confirm", style="success"),
        _ibtn(tr(lang, "btn_cancel"), callback_data="link:cancel", style="danger"),
    )
    kb.row(*_community_inline_row(lang))
    return kb


def format_profile(user: dict[str, Any], lang: str) -> str:
    max_quota = PREMIUM_DAILY_SEARCHES if user.get("is_premium") else FREE_DAILY_SEARCHES
    status = tr(lang, "status_active") if user.get("is_premium") else tr(lang, "status_inactive")
    local_time = now_for_lang(lang).strftime("%Y-%m-%d %H:%M:%S")
    return tr(
        lang,
        "profile_card",
        age=user.get("age"),
        gender=user.get("gender"),
        country=user.get("country"),
        searches_left=user.get("searches_left", 0),
        max_quota=max_quota,
        status=status,
        local_time=local_time,
    )


def format_premium(user: dict[str, Any], lang: str) -> str:
    status = tr(lang, "status_active") if user.get("is_premium") else tr(lang, "status_inactive")
    return tr(
        lang,
        "premium_benefits",
        prem_quota=PREMIUM_DAILY_SEARCHES,
        free_quota=FREE_DAILY_SEARCHES,
        max_block=MAX_BLOCK_LIMIT,
        stars=PREMIUM_STARS_PRICE,
        status=status,
    )


def send_stars_invoice(chat_id: int, lang: str) -> None:
    bot.send_invoice(
        chat_id=chat_id,
        title=tr(lang, "stars_invoice_title"),
        description=tr(lang, "stars_invoice_desc"),
        invoice_payload="premium_stars_plan",
        provider_token="",
        currency="XTR",
        prices=[types.LabeledPrice(label="Premium", amount=PREMIUM_STARS_PRICE)],
    )


def notify_admins_report(reporter_id: int, reported_id: int, reason: str) -> None:
    rep_user = db.get_user(reporter_id)
    tgt_user = db.get_user(reported_id)
    text = (
        f"{pe('⚠️')} <b>New User Report</b>\n"
        f"• Reporter ID: <code>{reporter_id}</code> (Lang: {rep_user.get('lang') if rep_user else 'N/A'})\n"
        f"• Reported ID: <code>{reported_id}</code>\n"
        f"• Reported Profile: Age={tgt_user.get('age') if tgt_user else 'N/A'}, "
        f"Gender={tgt_user.get('gender') if tgt_user else 'N/A'}, "
        f"Country={tgt_user.get('country') if tgt_user else 'N/A'}, "
        f"Lang={tgt_user.get('lang') if tgt_user else 'N/A'}\n"
        f"• Reason: {reason}"
    )
    for admin_id in db.list_admins():
        try:
            bot.send_message(admin_id, text)
        except Exception:
            pass


def _can_match_strict_lang_and_gender(
    uid_a: int,
    user_a: dict[str, Any],
    target_a: Optional[str],
    uid_b: int,
    user_b: dict[str, Any],
    target_b: Optional[str],
    allow_free_cross_gender: bool = True,
) -> bool:
    if uid_a == uid_b or user_a.get("is_banned") or user_b.get("is_banned"):
        return False

    if str(user_a.get("lang") or "en") != str(user_b.get("lang") or "en"):
        return False

    if uid_b in db.get_blocked_ids(uid_a) or uid_a in db.get_blocked_ids(uid_b):
        return False

    if target_a and user_b.get("gender") != target_a:
        return False
    if target_b and user_a.get("gender") != target_b:
        return False

    if not target_a and not target_b and not allow_free_cross_gender:
        if user_a.get("gender") != user_b.get("gender"):
            return False

    return True


def end_dialogue(user_id: int, notify_both: bool = True) -> None:
    lang = get_lang(user_id)
    with lock:
        if user_id in waiting_users:
            waiting_users.pop(user_id, None)
            bot.send_message(user_id, tr(lang, "search_stopped"), reply_markup=main_kb(lang))
            return

        partner_id = active_pairs.pop(user_id, None)
        if not partner_id:
            bot.send_message(user_id, tr(lang, "not_in_chat"), reply_markup=main_kb(lang))
            return

        active_pairs.pop(partner_id, None)
        last_partners[user_id] = partner_id
        last_partners[partner_id] = user_id

    if notify_both:
        p_lang = get_lang(partner_id)
        bot.send_message(user_id, tr(lang, "you_stopped"), reply_markup=main_kb(lang))
        bot.send_message(user_id, tr(lang, "feedback_prompt"), reply_markup=feedback_kb(lang, partner_id))
        bot.send_message(partner_id, tr(p_lang, "partner_stopped"), reply_markup=main_kb(p_lang))
        bot.send_message(partner_id, tr(p_lang, "feedback_prompt"), reply_markup=feedback_kb(p_lang, user_id))


def start_search(user_id: int, target_gender: Optional[str] = None) -> None:
    lang = get_lang(user_id)
    user = db.get_user(user_id)
    if not user:
        bot.send_message(user_id, tr(lang, "need_start"))
        return
    if user.get("is_banned"):
        bot.send_message(user_id, tr(lang, "banned"))
        return
    if user_id in active_pairs:
        end_dialogue(user_id, notify_both=True)
    if target_gender and not user.get("is_premium"):
        bot.send_message(
            user_id,
            tr(lang, "premium_only_gender") + "\n\n" + format_premium(user, lang),
            reply_markup=stars_kb(lang),
        )
        return
    if int(user.get("searches_left", 0)) <= 0:
        bot.send_message(user_id, tr(lang, "no_searches"), reply_markup=stars_kb(lang))
        return

    with lock:
        waiting_users.pop(user_id, None)

        candidates: list[tuple[int, dict[str, Any], Optional[str]]] = []
        for cand_id, cand_cfg in list(waiting_users.items()):
            if cand_id in active_pairs:
                waiting_users.pop(cand_id, None)
                continue
            cand_user = db.get_user(cand_id)
            if not cand_user:
                waiting_users.pop(cand_id, None)
                continue
            candidates.append((cand_id, cand_user, cand_cfg.get("target_gender")))

        chosen_partner: Optional[tuple[int, dict[str, Any]]] = None

        for cand_id, cand_user, cand_target in candidates:
            if _can_match_strict_lang_and_gender(
                user_id, user, target_gender, cand_id, cand_user, cand_target, allow_free_cross_gender=False
            ):
                chosen_partner = (cand_id, cand_user)
                break

        if not chosen_partner and not target_gender:
            allow_cross = bool(user.get("is_premium")) or (random.random() < FREE_CROSS_GENDER_CHANCE)
            if allow_cross:
                for cand_id, cand_user, cand_target in candidates:
                    if _can_match_strict_lang_and_gender(
                        user_id, user, target_gender, cand_id, cand_user, cand_target, allow_free_cross_gender=True
                    ):
                        chosen_partner = (cand_id, cand_user)
                        break

        if chosen_partner:
            cand_id, cand_user = chosen_partner
            waiting_users.pop(cand_id, None)
            db.adjust_searches(user_id, -1)
            db.adjust_searches(cand_id, -1)
            active_pairs[user_id] = cand_id
            active_pairs[cand_id] = user_id

            c_lang = get_lang(cand_id)
            u_badge = tr(c_lang, "badge_premium") if user.get("is_premium") else tr(c_lang, "badge_normal")
            c_badge = tr(lang, "badge_premium") if cand_user.get("is_premium") else tr(lang, "badge_normal")

            bot.send_message(
                user_id,
                tr(lang, "partner_found", badge=c_badge, country=cand_user.get("country"), age=cand_user.get("age")),
                reply_markup=chat_kb(lang),
            )
            bot.send_message(
                cand_id,
                tr(c_lang, "partner_found", badge=u_badge, country=user.get("country"), age=user.get("age")),
                reply_markup=chat_kb(c_lang),
            )
            return

        waiting_users[user_id] = {"target_gender": target_gender}

    mode = f" ({target_gender})" if target_gender else ""
    bot.send_message(user_id, tr(lang, "searching", mode=mode), reply_markup=chat_kb(lang))


# ==========================================
# ADMIN COMMANDS
# ==========================================
@bot.message_handler(commands=["admincmd"])
def on_admincmd(message: types.Message) -> None:
    uid = message.from_user.id
    if not db.is_admin(uid):
        return
    role = "Owner" if db.is_owner(uid) else "Admin"
    text = (
        f"{pe('👨‍💻')} <b>Admin Commands ({role})</b>\n\n"
        f"• /admincmd - View all admin commands\n"
        f"• /reportbot - Full bot statistics & live status\n"
        f"• /broadcast &lt;message&gt; - Broadcast message to all users\n"
        f"• /maintenance - Toggle bot maintenance mode ON/OFF\n"
        f"• /addadmin &lt;user_id&gt; - Add a bot admin\n"
        f"• /removeadmin &lt;user_id&gt; - Remove a bot admin"
    )
    bot.send_message(uid, text)


@bot.message_handler(commands=["addadmin"])
def on_addadmin(message: types.Message) -> None:
    uid = message.from_user.id
    if not db.is_admin(uid):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().isdigit():
        bot.send_message(uid, f"{pe('💡')} Usage: /addadmin &lt;user_id&gt;")
        return
    target_id = int(parts[1].strip())
    if db.add_admin(target_id, uid):
        bot.send_message(uid, f"{pe('✅')} Admin added: <code>{target_id}</code>")
    else:
        bot.send_message(uid, f"{pe('⚠️')} Could not add admin (already admin or Owner ID).")


@bot.message_handler(commands=["removeadmin"])
def on_removeadmin(message: types.Message) -> None:
    uid = message.from_user.id
    if not db.is_admin(uid):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().isdigit():
        bot.send_message(uid, f"{pe('💡')} Usage: /removeadmin &lt;user_id&gt;")
        return
    target_id = int(parts[1].strip())
    if db.remove_admin(target_id):
        bot.send_message(uid, f"{pe('✅')} Admin removed: <code>{target_id}</code>")
    else:
        bot.send_message(uid, f"{pe('❌')} Admin not found or Owner cannot be removed.")


@bot.message_handler(commands=["reportbot"])
def on_reportbot(message: types.Message) -> None:
    uid = message.from_user.id
    if not db.is_admin(uid):
        return
    stats = db.get_stats()
    with lock:
        q_count = len(waiting_users)
        p_count = len(active_pairs) // 2
    maint_status = "ON (Closed)" if db.is_maintenance() else "OFF (Running)"
    admins_str = ", ".join(f"<code>{aid}</code>" for aid in db.list_admins()) or "None"
    ist_now = now_for_lang("en").strftime("%Y-%m-%d %H:%M:%S")
    msk_now = now_for_lang("ru").strftime("%Y-%m-%d %H:%M:%S")
    ast_now = now_for_lang("ar").strftime("%Y-%m-%d %H:%M:%S")

    text = (
        f"{pe('📊')} <b>Bot Full Report</b>\n\n"
        f"• Status / Maintenance: <b>{maint_status}</b>\n"
        f"• Total Users: <b>{stats['total_users']}</b>\n"
        f"• Active Chats: <b>{p_count}</b> | Waiting Queue: <b>{q_count}</b>\n"
        f"• Premium Users: <b>{stats['prem_users']}</b> | Banned: <b>{stats['banned_users']}</b>\n"
        f"• Total Reports Logged: <b>{stats['total_reports']}</b>\n"
        f"• Admins ({stats['total_admins']}): {admins_str}\n\n"
        f"{pe('👥')} <b>By Gender:</b> Male: {stats['male_users']} | Female: {stats['female_users']} | Other: {stats['other_users']}\n"
        f"{pe('🌐')} <b>By Language:</b> EN: {stats['en_users']} | RU: {stats['ru_users']} | AR: {stats['ar_users']}\n\n"
        f"{pe('⏱')} <b>Timezones:</b>\n"
        f"• EN (IST): {ist_now}\n"
        f"• RU (MSK): {msk_now}\n"
        f"• AR (AST): {ast_now}"
    )
    bot.send_message(uid, text)


@bot.message_handler(commands=["maintenance"])
def on_maintenance(message: types.Message) -> None:
    uid = message.from_user.id
    if not db.is_admin(uid):
        return
    now_maint = db.toggle_maintenance()
    if now_maint:
        with lock:
            waiting_users.clear()
            active_pairs.clear()
        bot.send_message(uid, f"{pe('🛡')} Maintenance mode is now <b>ON</b>. Bot closed for users.")
    else:
        bot.send_message(uid, f"{pe('✅')} Maintenance mode is now <b>OFF</b>. Bot started again.")


@bot.message_handler(commands=["broadcast"])
def on_broadcast(message: types.Message) -> None:
    uid = message.from_user.id
    if not db.is_admin(uid):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        bot.send_message(uid, f"{pe('💡')} Usage: /broadcast &lt;your message&gt;")
        return
    payload_text = f"{pe('💬')} <b>Announcement</b>\n\n{parts[1].strip()}"
    all_uids = db.get_all_user_ids()
    sent = 0
    failed = 0
    for target_uid in all_uids:
        try:
            bot.send_message(target_uid, payload_text)
            sent += 1
        except Exception:
            failed += 1
    bot.send_message(uid, f"{pe('✅')} Broadcast complete. Sent: <b>{sent}</b> | Failed: <b>{failed}</b>")


# ==========================================
# USER COMMANDS & FLOWS
# ==========================================
@bot.message_handler(commands=["start"])
def on_start(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    user_step.pop(uid, None)
    draft_profile.pop(uid, None)
    edit_msg_target.pop(uid, None)
    lang = get_lang(uid)
    user_step[uid] = "start_lang"
    bot.send_message(uid, tr(lang, "choose_lang"), reply_markup=language_kb("start_lang", include_back=False, lang=lang))


@bot.message_handler(commands=["lang"])
def on_lang_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    lang = get_lang(uid)
    bot.send_message(uid, tr(lang, "choose_lang"), reply_markup=language_kb("change_lang", include_back=False, lang=lang))


@bot.message_handler(commands=["profile"])
def on_profile_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    lang = get_lang(uid)
    user = db.get_user(uid)
    if not user:
        bot.send_message(uid, tr(lang, "need_start"))
        return
    bot.send_message(uid, format_profile(user, lang), reply_markup=profile_kb(lang))


@bot.message_handler(commands=["next"])
def on_next_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    start_search(uid, target_gender=None)


@bot.message_handler(commands=["stop"])
def on_stop_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    end_dialogue(uid, notify_both=True)


@bot.message_handler(commands=["link"])
def on_link_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    lang = get_lang(uid)
    if uid not in active_pairs:
        bot.send_message(uid, tr(lang, "not_in_chat"))
        return
    user_step[uid] = "link_confirm"
    bot.send_message(uid, tr(lang, "link_prompt"), reply_markup=link_kb(lang))


@bot.message_handler(commands=["del"])
def on_del_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    lang = get_lang(uid)
    user = db.get_user(uid)
    if not user or not user.get("is_premium"):
        bot.send_message(
            uid,
            tr(lang, "prem_only_del") + "\n\n" + format_premium(user or {"is_premium": 0}, lang),
            reply_markup=stars_kb(lang),
        )
        return

    with lock:
        keys = [k for k in relayed_messages.keys() if k[0] == uid]
        if not keys:
            bot.send_message(uid, tr(lang, "no_msg_to_del"))
            return
        _, sent_id = keys[-1]
        partner_chat = relayed_messages.pop((uid, sent_id), None)

    if partner_chat:
        try:
            bot.delete_message(partner_chat, sent_id)
            bot.send_message(uid, tr(lang, "msg_deleted"))
        except Exception:
            bot.send_message(uid, tr(lang, "msg_del_failed"))


@bot.message_handler(commands=["block"])
def on_block_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    lang = get_lang(uid)
    user = db.get_user(uid)
    if not user or not user.get("is_premium"):
        bot.send_message(
            uid,
            tr(lang, "prem_only_block") + "\n\n" + format_premium(user or {"is_premium": 0}, lang),
            reply_markup=stars_kb(lang),
        )
        return

    parts = (message.text or "").split(maxsplit=1)
    target_id: Optional[int] = None
    if len(parts) == 2 and parts[1].strip().isdigit():
        target_id = int(parts[1].strip())
    elif uid in active_pairs:
        target_id = active_pairs[uid]
    elif uid in last_partners:
        target_id = last_partners[uid]

    if not target_id:
        bot.send_message(uid, tr(lang, "block_usage"))
        return

    _, msg = db.block_user(uid, target_id, lang)
    bot.send_message(uid, msg)


@bot.message_handler(commands=["unblock"])
def on_unblock_cmd(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return
    lang = get_lang(uid)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().isdigit():
        bot.send_message(uid, tr(lang, "unblock_usage"))
        return
    ok = db.unblock_user(uid, int(parts[1].strip()))
    bot.send_message(uid, tr(lang, "unblock_ok") if ok else tr(lang, "unblock_not_found"))


@bot.pre_checkout_query_handler(func=lambda q: True)
def on_pre_checkout(pre_checkout_query: types.PreCheckoutQuery) -> None:
    bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)


@bot.message_handler(content_types=["successful_payment"])
def on_successful_payment(message: types.Message) -> None:
    uid = message.from_user.id
    lang = get_lang(uid)
    user = db.activate_premium(uid)
    bot.send_message(uid, tr(lang, "stars_success") + "\n\n" + format_profile(user, lang), reply_markup=main_kb(lang))


@bot.callback_query_handler(func=lambda c: True)
def on_callback(call: types.CallbackQuery) -> None:
    uid = call.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.answer_callback_query(call.id, tr(get_lang(uid), "maintenance_on"), show_alert=True)
        return

    data = call.data or ""
    lang = get_lang(uid)
    chat_id = call.message.chat.id
    msg_id = call.message.message_id

    if data.startswith("start_lang:"):
        chosen = data.split(":", 1)[1]
        if chosen not in SUPPORTED_LANGS:
            chosen = "en"
        temp_lang[uid] = chosen
        existing = db.get_user(uid)
        if existing:
            db.set_lang(uid, chosen)
            user_step.pop(uid, None)
            safe_edit_text(
                tr(chosen, "welcome_back") + "\n\n" + format_profile(existing, chosen),
                chat_id,
                msg_id,
                reply_markup=profile_kb(chosen),
            )
            bot.send_message(uid, tr(chosen, "lang_saved"), reply_markup=main_kb(chosen))
        else:
            draft_profile[uid] = {"lang": chosen}
            user_step[uid] = "reg_age"
            safe_edit_text(tr(chosen, "welcome_setup"), chat_id, msg_id)
        bot.answer_callback_query(call.id)
        return

    if data.startswith("change_lang:"):
        chosen = data.split(":", 1)[1]
        if chosen not in SUPPORTED_LANGS:
            chosen = "en"
        temp_lang[uid] = chosen
        db.set_lang(uid, chosen)
        user = db.get_user(uid)
        if user:
            safe_edit_text(
                tr(chosen, "lang_saved") + "\n\n" + format_profile(user, chosen),
                chat_id,
                msg_id,
                reply_markup=profile_kb(chosen),
            )
        else:
            safe_edit_text(tr(chosen, "lang_saved"), chat_id, msg_id, reply_markup=back_only_kb(chosen))
        bot.answer_callback_query(call.id)
        return

    if data.startswith("reg_gender:"):
        gender = data.split(":", 1)[1]
        draft_profile.setdefault(uid, {})["gender"] = gender
        user_step[uid] = "reg_country"
        safe_edit_text(
            tr(lang, "gender_selected", gender=gender) + "\n\n" + tr(lang, "send_country"),
            chat_id,
            msg_id,
        )
        bot.answer_callback_query(call.id)
        return

    if data == "profile:show":
        user_step.pop(uid, None)
        edit_msg_target.pop(uid, None)
        user = db.get_user(uid)
        if user:
            safe_edit_text(format_profile(user, lang), chat_id, msg_id, reply_markup=profile_kb(lang))
        bot.answer_callback_query(call.id)
        return

    if data == "edit:lang":
        safe_edit_text(
            tr(lang, "choose_lang"),
            chat_id,
            msg_id,
            reply_markup=language_kb("change_lang", include_back=True, lang=lang),
        )
        bot.answer_callback_query(call.id)
        return

    if data == "edit:age":
        user_step[uid] = "edit_age"
        edit_msg_target[uid] = (chat_id, msg_id)
        safe_edit_text(tr(lang, "edit_age_prompt"), chat_id, msg_id, reply_markup=back_only_kb(lang))
        bot.answer_callback_query(call.id)
        return

    if data == "edit:gender":
        safe_edit_text(
            tr(lang, "edit_gender_prompt"),
            chat_id,
            msg_id,
            reply_markup=gender_kb(lang, "edit_gender", include_back=True),
        )
        bot.answer_callback_query(call.id)
        return

    if data.startswith("edit_gender:"):
        gender = data.split(":", 1)[1]
        db.update_field(uid, "gender", gender)
        user = db.get_user(uid)
        if user:
            safe_edit_text(
                tr(lang, "gender_updated") + "\n\n" + format_profile(user, lang),
                chat_id,
                msg_id,
                reply_markup=profile_kb(lang),
            )
        bot.answer_callback_query(call.id)
        return

    if data == "edit:country":
        user_step[uid] = "edit_country"
        edit_msg_target[uid] = (chat_id, msg_id)
        safe_edit_text(tr(lang, "edit_country_prompt"), chat_id, msg_id, reply_markup=back_only_kb(lang))
        bot.answer_callback_query(call.id)
        return

    if data == "premium:menu":
        user = db.get_user(uid)
        if user:
            safe_edit_text(format_premium(user, lang), chat_id, msg_id, reply_markup=stars_kb(lang))
        bot.answer_callback_query(call.id)
        return

    if data == "stars:buy":
        send_stars_invoice(uid, lang)
        bot.answer_callback_query(call.id)
        return

    if data.startswith("rate:"):
        _, action, target_str = data.split(":", 2)
        target_id = int(target_str)
        is_like = action == "like"
        quota = db.add_rating(target_id, is_like=is_like)
        label = tr(lang, "btn_like") if is_like else tr(lang, "btn_dislike")
        safe_edit_text(tr(lang, "feedback_recorded", label=label, quota=quota), chat_id, msg_id)
        bot.answer_callback_query(call.id, tr(lang, "thanks_feedback"))
        return

    if data.startswith("act:"):
        _, action, target_str = data.split(":", 2)
        target_id = int(target_str)
        if action == "block":
            user = db.get_user(uid)
            if not user or not user.get("is_premium"):
                safe_edit_text(
                    tr(lang, "prem_only_block") + "\n\n" + format_premium(user or {"is_premium": 0}, lang),
                    chat_id,
                    msg_id,
                    reply_markup=stars_kb(lang),
                )
                bot.answer_callback_query(call.id)
                return
            _, msg = db.block_user(uid, target_id, lang)
            safe_edit_text(msg, chat_id, msg_id)
            bot.answer_callback_query(call.id)
        elif action == "report":
            reason = "Abuse / inappropriate behavior"
            db.add_report(uid, target_id, reason=reason)
            notify_admins_report(uid, target_id, reason=reason)
            safe_edit_text(tr(lang, "report_sent"), chat_id, msg_id)
            bot.answer_callback_query(call.id, tr(lang, "reported_toast"))
        return

    if data == "link:confirm":
        user_step.pop(uid, None)
        partner_id = active_pairs.get(uid)
        if not partner_id:
            safe_edit_text(tr(lang, "chat_ended"), chat_id, msg_id)
            bot.answer_callback_query(call.id)
            return
        p_lang = get_lang(partner_id)
        uname = call.from_user.username
        ref = f"@{uname}" if uname else f"tg://user?id={uid}"
        bot.send_message(partner_id, tr(p_lang, "link_sent", ref=ref))
        safe_edit_text(tr(lang, "link_shared_ok"), chat_id, msg_id)
        bot.answer_callback_query(call.id)
        return

    if data == "link:cancel":
        user_step.pop(uid, None)
        safe_edit_text(tr(lang, "link_cancelled"), chat_id, msg_id)
        bot.answer_callback_query(call.id)
        return


@bot.message_handler(
    content_types=["text", "photo", "video", "voice", "audio", "document", "sticker", "animation", "video_note"]
)
def on_message(message: types.Message) -> None:
    uid = message.from_user.id
    if db.is_maintenance() and not db.is_admin(uid):
        bot.send_message(uid, tr(get_lang(uid), "maintenance_on"))
        return

    lang = get_lang(uid)
    step = user_step.get(uid)
    text = (message.text or "").strip()

    if step == "reg_age":
        if not text.isdigit() or not (18 <= int(text) <= 80):
            bot.send_message(uid, tr(lang, "invalid_age"))
            return
        draft_profile.setdefault(uid, {})["age"] = int(text)
        user_step[uid] = "reg_gender"
        bot.send_message(uid, tr(lang, "select_gender"), reply_markup=gender_kb(lang, "reg_gender", include_back=False))
        return

    if step == "reg_country":
        if len(text) < 2 or len(text) > 50:
            bot.send_message(uid, tr(lang, "invalid_country"))
            return
        draft = draft_profile.pop(uid, {})
        user_step.pop(uid, None)
        chosen_lang = draft.get("lang") or lang
        user = db.upsert_user(
            uid,
            chosen_lang,
            int(draft.get("age", 18)),
            str(draft.get("gender", "Other")),
            text.title(),
        )
        bot.send_message(
            uid,
            tr(chosen_lang, "reg_complete") + "\n\n" + format_profile(user, chosen_lang),
            reply_markup=main_kb(chosen_lang),
        )
        return

    if step == "edit_age":
        if not text.isdigit() or not (18 <= int(text) <= 80):
            bot.send_message(uid, tr(lang, "invalid_age"))
            return
        db.update_field(uid, "age", int(text))
        user_step.pop(uid, None)
        target = edit_msg_target.pop(uid, None)
        user = db.get_user(uid)
        if user:
            if target:
                safe_edit_text(
                    tr(lang, "age_updated") + "\n\n" + format_profile(user, lang),
                    target[0],
                    target[1],
                    reply_markup=profile_kb(lang),
                )
            else:
                bot.send_message(uid, tr(lang, "age_updated") + "\n\n" + format_profile(user, lang), reply_markup=profile_kb(lang))
        return

    if step == "edit_country":
        if len(text) < 2 or len(text) > 50:
            bot.send_message(uid, tr(lang, "invalid_country"))
            return
        db.update_field(uid, "country", text.title())
        user_step.pop(uid, None)
        target = edit_msg_target.pop(uid, None)
        user = db.get_user(uid)
        if user:
            if target:
                safe_edit_text(
                    tr(lang, "country_updated") + "\n\n" + format_profile(user, lang),
                    target[0],
                    target[1],
                    reply_markup=profile_kb(lang),
                )
            else:
                bot.send_message(uid, tr(lang, "country_updated") + "\n\n" + format_profile(user, lang), reply_markup=profile_kb(lang))
        return

    # Menu buttons
    if text == tr(lang, "btn_next"):
        start_search(uid, target_gender=None)
        return
    if text == tr(lang, "btn_stop"):
        end_dialogue(uid, notify_both=True)
        return
    if text == tr(lang, "btn_find_girl"):
        start_search(uid, target_gender="Female")
        return
    if text == tr(lang, "btn_find_boy"):
        start_search(uid, target_gender="Male")
        return
    if text == tr(lang, "btn_profile"):
        user = db.get_user(uid)
        if not user:
            bot.send_message(uid, tr(lang, "need_start"))
        else:
            bot.send_message(uid, format_profile(user, lang), reply_markup=profile_kb(lang))
        return
    if text == tr(lang, "btn_community"):
        bot.send_message(uid, f"{pe('🔗')} <b>{tr(lang, 'btn_community')}</b>\n{COMMUNITY_URL}")
        return

    with lock:
        partner_id = active_pairs.get(uid)

    if not partner_id:
        user = db.get_user(uid)
        if not user:
            bot.send_message(uid, tr(lang, "need_start"))
        else:
            bot.send_message(uid, tr(lang, "not_in_chat"), reply_markup=main_kb(lang))
        return

    # Block ANY link, bot @username, forward source, quoted/replied link, or obfuscated domain
    if message_contains_link_or_bot(message):
        bot.send_message(uid, LINK_BLOCK_MSG)
        return

    # Offload network copy_message to worker pool so incoming messages never stall
    relay_queue.put((uid, partner_id, message.chat.id, message.message_id))


if __name__ == "__main__":
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("BOT_TOKEN set karein pehle.")
    logging.info("Starting fast stranger chat bot with cached MongoDB...")
    try:
        bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=25)
    finally:
        db.flush_dirty_users()
