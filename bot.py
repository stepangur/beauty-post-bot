"""Telegram-бот: фото (+ заметки) -> готовый пост в стиле канала.

Работает короткими запусками в GitHub Actions: забирает накопившиеся
сообщения через getUpdates, отвечает и завершается. Только стандартная
библиотека Python, ничего устанавливать не нужно.

Переменные окружения:
  TELEGRAM_TOKEN     - токен бота от @BotFather (секрет)
  ANTHROPIC_API_KEY  - ключ Claude API (секрет)
  ALLOWED_USER_IDS   - ID пользователей через запятую, кому можно пользоваться ботом
  CLAUDE_MODEL       - (необязательно) модель; по умолчанию берётся новейшая Sonnet
  POLL_SECONDS       - (необязательно) сколько секунд ждать новые сообщения, по умолчанию 40
  VARIANTS_COUNT     - (необязательно) сколько вариантов поста предлагать, по умолчанию 2
  GITHUB_TOKEN       - (необязательно) токен с правом contents:write — чтобы команда
                        «обновить стиль» могла сама закоммитить style.md/examples.txt
  GITHUB_REPOSITORY  - (обычно задаётся GitHub Actions автоматически) "owner/repo"

Кросспостинг (необязательно; без этих переменных кнопки не показываются):
  THREADS_ACCESS_TOKEN   - long-lived токен Threads API (секрет)
  THREADS_USER_ID        - (необязательно) ID профиля Threads, по умолчанию берётся через /me
  PINTEREST_ACCESS_TOKEN - токен Pinterest API (секрет) — ИЛИ тройка ниже для автообновления:
  PINTEREST_APP_ID, PINTEREST_APP_SECRET, PINTEREST_REFRESH_TOKEN (секреты)
  PINTEREST_BOARD_ID     - (необязательно) доска по умолчанию; без неё бот предложит выбрать доску
  PINTEREST_SANDBOX      - (необязательно) "1" — публиковать в sandbox (для Trial-доступа)
  CHANNEL_URL            - (необязательно) ссылка, которая ставится в пин, например https://t.me/xxx
  MAX_BOT_TOKEN          - токен бота MAX (секрет); бот должен быть администратором канала MAX
  MAX_CHAT_ID            - (необязательно) ID канала MAX; без него бот предложит выбрать канал
  INSTAGRAM_ACCESS_TOKEN - токен системного пользователя Instagram API (секрет, не истекает)
  INSTAGRAM_USER_ID      - ID профессионального аккаунта Instagram (секрет или переменная)
  INSTAGRAM_HASHTAGS     - (необязательно) "comment" (по умолчанию) — хэштеги первым комментарием, "off" — без хэштегов
"""
import base64
import html as htmlmod
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.client import HTTPException
from pathlib import Path

HERE = Path(__file__).parent

# настройки из config.txt (строки вида КЛЮЧ=значение), если файл есть
_cfg = HERE / "config.txt"
if _cfg.exists():
    for _line in _cfg.read_text(encoding="utf-8-sig").splitlines():
        if "=" in _line and not _line.strip().startswith("#"):
            _k, _v = _line.split("=", 1)
            if _v.strip():
                os.environ.setdefault(_k.strip(), _v.strip())

TG_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
ALLOWED = {s.strip() for s in os.environ.get("ALLOWED_USER_IDS", "").split(",") if s.strip()}
POLL_SECONDS = int(os.environ.get("POLL_SECONDS") or 0)  # 0 = работать постоянно
VARIANTS = max(1, int(os.environ.get("VARIANTS_COUNT") or 2))
OWNER_FILE = HERE / "owner.txt"
if not ALLOWED and OWNER_FILE.exists():
    ALLOWED = {s.strip() for s in OWNER_FILE.read_text().split(",") if s.strip()}
TG = f"https://api.telegram.org/bot{TG_TOKEN}"
MAX_IMAGES = 5  # сколько фото отдаём Claude для написания поста
MAX_POST_PHOTOS = 20  # сколько фото запоминаем для кросспостинга (Threads — карусель до 20)
PIN_MAX_PHOTOS = 5  # Pinterest — пин-карусель до 5 фото
VARIANT_SEP = "===ВАРИАНТ==="
# Новое сообщение автора -> выбор: сгенерировать пост или опубликовать как есть (без Claude и правок)
READY_NOTEXT = "🖼 Пост без текста (только фото)"
CHOICE_TEXT = "Что сделать с этим постом?"
PUBLISHED = {}  # (chat_id, message_id поста, сеть) -> ссылка: повторное нажатие кнопки не публикует дубль
PENDING = {}  # (chat_id, message_id выбора) -> сообщения автора, пока не нажали «Сгенерировать/Опубликовать»

THREADS_TOKEN = os.environ.get("THREADS_ACCESS_TOKEN", "").strip()
THREADS_USER = os.environ.get("THREADS_USER_ID", "").strip()
PIN_TOKEN = os.environ.get("PINTEREST_ACCESS_TOKEN", "").strip()
PIN_APP_ID = os.environ.get("PINTEREST_APP_ID", "").strip()
PIN_APP_SECRET = os.environ.get("PINTEREST_APP_SECRET", "").strip()
PIN_REFRESH = os.environ.get("PINTEREST_REFRESH_TOKEN", "").strip()
PIN_BOARD = os.environ.get("PINTEREST_BOARD_ID", "").strip()
PIN_API = "https://api-sandbox.pinterest.com/v5" if os.environ.get("PINTEREST_SANDBOX", "").strip() == "1" else "https://api.pinterest.com/v5"
CHANNEL_URL = os.environ.get("CHANNEL_URL", "").strip()
MAX_TOKEN = os.environ.get("MAX_BOT_TOKEN", "").strip()
MAX_CHAT = os.environ.get("MAX_CHAT_ID", "").strip()
MAX_API = os.environ.get("MAX_API_URL", "").strip() or "https://platform-api2.max.ru"
MAX_TEXT_LIMIT = 4000
MAX_MAX_PHOTOS = 12  # MAX — до 12 вложений в сообщении
IG_TOKEN = os.environ.get("INSTAGRAM_ACCESS_TOKEN", "").strip()
IG_USER = os.environ.get("INSTAGRAM_USER_ID", "").strip()
IG_API = os.environ.get("INSTAGRAM_API_URL", "").strip() or "https://graph.facebook.com"
# хэштеги: "comment" (по умолчанию) — первым комментарием к посту, "off" — не писать совсем
IG_HASHTAGS = (os.environ.get("INSTAGRAM_HASHTAGS", "").strip().lower() or "comment")
IG_TAGS_MARK = "Хэштеги (уйдут первым комментарием): "
IG_CAPTION_LIMIT = 2200  # Instagram — подпись до 2200 символов
IG_MAX_PHOTOS = 10  # карусель до 10 фото
IG_STORY_MAX = 10  # сколько фото отправляем в сторис (каждое — отдельной сториз)
THREADS_ON = bool(THREADS_TOKEN)
MAX_ON = bool(MAX_TOKEN)
IG_ON = bool(IG_TOKEN and IG_USER)
PIN_ON = bool(PIN_TOKEN or (PIN_APP_ID and PIN_APP_SECRET and PIN_REFRESH))

POST_BUTTONS = {
    "inline_keyboard": [
        [
            {"text": "✏️ Короче", "callback_data": "ei_short"},
            {"text": "📝 Подробнее", "callback_data": "ei_detailed"},
            {"text": "💫 Эмоциональнее", "callback_data": "ei_emotional"},
        ],
        [
            {"text": "😄 Легче", "callback_data": "ei_casual"},
            {"text": "🔄 Ещё вариант", "callback_data": "ei_more"},
            {"text": "✍️ Свой вариант", "callback_data": "ei_custom"},
        ],
    ]
}
_xp_row = ([{"text": "🧵 В Threads", "callback_data": "xp_threads"}] if THREADS_ON else []) + (
    [{"text": "📌 В Pinterest", "callback_data": "xp_pin"}] if PIN_ON else []
) + ([{"text": "💬 В MAX", "callback_data": "xp_max"}] if MAX_ON else [])
if _xp_row:
    POST_BUTTONS["inline_keyboard"].append(_xp_row)
if IG_ON:
    POST_BUTTONS["inline_keyboard"].append([{"text": "📷 В Instagram", "callback_data": "xp_ig"},
                                            {"text": "📱 В Stories", "callback_data": "xp_igs"}])
EDIT_INSTRUCTIONS = {
    "ei_short": "сделай его короче, убери не самое важное",
    "ei_detailed": "сделай его подробнее, добавь больше деталей о продукте/месте (если нужно уточнить факты — поищи их в интернете)",
    "ei_emotional": "сделай его более живым и эмоциональным, добавь личных впечатлений",
    "ei_casual": "сделай тон легче и более разговорным",
}
CUSTOM_PROMPT = "✍️ Напишите, что поправить, ответом на это сообщение."


# ---------- HTTP ----------
NET_RETRIES = 3  # попыток при обрыве связи (Connection reset by peer, таймаут и т.п.)


def _transient(e):
    """Временный сетевой сбой, после которого запрос можно повторить."""
    if isinstance(e, urllib.error.HTTPError):
        return False
    if isinstance(e, urllib.error.URLError):
        return not isinstance(e.reason, ssl.SSLCertVerificationError)
    return isinstance(e, (ConnectionError, TimeoutError, HTTPException))


def urlopen_read(req, timeout=60, retries=NET_RETRIES, context=None):
    """urlopen + read с повторами при обрыве связи. HTTP-ошибки не повторяем — их разбирает вызывающий.
    retries=1 — для запросов, повтор которых может создать дубль публикации."""
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=context) as r:
                return r.read()
        except Exception as e:
            if attempt == retries - 1 or not _transient(e):
                raise
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            log(f"Сетевой сбой ({e}), повтор {attempt + 2}/{retries}: {url.split('?')[0][:80]}")
            time.sleep(3 * (attempt + 1))


def http(url, data=None, headers=None, timeout=120, method=None, retries=NET_RETRIES):
    body = json.dumps(data).encode() if data is not None else None
    h = {"Content-Type": "application/json"} if body else {}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method=method or ("POST" if body else "GET"))
    try:
        return json.loads(urlopen_read(req, timeout, retries))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:500]}") from None


def tg(method, **params):
    res = http(f"{TG}/{method}", params, timeout=params.get("timeout", 0) + 30)
    if not res.get("ok"):
        raise RuntimeError(f"Telegram {method}: {res}")
    return res["result"]


def download_file_bytes(file_id):
    path = tg("getFile", file_id=file_id)["file_path"]
    return urlopen_read(f"https://api.telegram.org/file/bot{TG_TOKEN}/{path}", timeout=60)


def download_photo(file_id):
    return base64.b64encode(download_file_bytes(file_id)).decode()


# ---------- GitHub (для команды «обновить стиль») ----------
def github_commit_file(path, content, message):
    """Коммитит файл в репозиторий бота через Contents API. Возвращает True при успехе."""
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not repo or not token:
        return False
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    sha = None
    try:
        sha = http(url, headers=headers, timeout=30).get("sha")
    except RuntimeError:
        pass  # файла ещё нет — создадим новый
    body = {"message": message, "content": base64.b64encode(content.encode()).decode()}
    if sha:
        body["sha"] = sha
    http(url, body, headers=headers, method="PUT", timeout=60)
    return True


# ---------- Разбор экспорта чата Telegram (для команды «обновить стиль») ----------
_ENTITY_TAGS = {"bold": "b", "italic": "i", "underline": "u", "strikethrough": "s", "code": "code"}


def _entities_to_html(entities):
    out = []
    for e in entities:
        if isinstance(e, str):
            out.append(e)
            continue
        t, txt = e.get("type"), e.get("text", "")
        if t == "blockquote":
            out.append(f"<blockquote>{txt}</blockquote>")
        elif t in _ENTITY_TAGS:
            out.append(f"<{_ENTITY_TAGS[t]}>{txt}</{_ENTITY_TAGS[t]}>")
        else:
            out.append(txt)
    return "".join(out)


def tg_entities_to_html(text, entities):
    """Восстанавливает Telegram HTML из текста сообщения + entities (формат Bot API,
    офсеты в UTF-16 code units) — используется, когда нажата инлайн-кнопка под постом."""
    text = text or ""
    if not entities:
        return htmlmod.escape(text, quote=False)
    u16 = text.encode("utf-16-le")

    def cut(a, b):
        return htmlmod.escape(u16[a * 2 : b * 2].decode("utf-16-le", errors="ignore"), quote=False)

    out, pos = [], 0
    for e in sorted(entities, key=lambda e: e["offset"]):
        start, end = e["offset"], e["offset"] + e["length"]
        if start < pos:
            continue  # пропускаем вложенные/перекрывающиеся — в наших постах их не бывает
        out.append(cut(pos, start))
        seg = cut(start, end)
        tag = _ENTITY_TAGS.get(e.get("type"))
        if tag:
            seg = f"<{tag}>{seg}</{tag}>"
        elif e.get("type") == "text_link" and e.get("url"):
            seg = f'<a href="{htmlmod.escape(e["url"])}">{seg}</a>'
        elif e.get("type") in ("blockquote", "expandable_blockquote"):
            seg = f"<blockquote>{seg}</blockquote>"
        out.append(seg)
        pos = end
    out.append(cut(pos, len(u16) // 2))
    return "".join(out)


def extract_posts_from_export(raw, limit=25):
    """Достаёт тексты постов (в телеграм HTML) из result.json — экспорта истории чата."""
    data = json.loads(raw.decode("utf-8-sig"))
    msgs = data.get("messages") if isinstance(data, dict) else data
    posts = []
    for m in msgs or []:
        if m.get("type") != "message":
            continue
        ents = m.get("text_entities")
        html = _entities_to_html(ents) if ents else (m.get("text") or "")
        if not isinstance(html, str):
            html = _entities_to_html(html)
        html = html.strip()
        if len(html) >= 80:  # пропускаем короткие служебные/медийные сообщения без текста
            posts.append((m.get("date", ""), html))
    posts.sort(key=lambda p: p[0])
    return [h for _, h in posts[-limit:]]


# ---------- Claude ----------
_model = None


def model():
    global _model
    if _model:
        return _model
    _model = os.environ.get("CLAUDE_MODEL", "").strip()
    if not _model:
        try:
            models = http("https://api.anthropic.com/v1/models?limit=100", headers=claude_headers())["data"]
            _model = next(m["id"] for m in models if "sonnet" in m["id"])
        except Exception as e:
            print("Не удалось получить список моделей:", e)
            _model = "claude-sonnet-4-5"
    print("Модель:", _model)
    return _model


def claude_headers():
    return {"x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01"}


def _style_md():
    return (HERE / "style.md").read_text(encoding="utf-8")


def _examples_txt():
    return (HERE / "examples.txt").read_text(encoding="utf-8")


def system_prompt():
    return [
        {"type": "text", "text": _style_md()},
        {
            "type": "text",
            "text": "Примеры настоящих постов канала по рубрикам (в Telegram HTML). Пиши так же:\n\n"
            + _examples_txt()
            + "\n\nОтвечай ТОЛЬКО текстом готового поста в Telegram HTML (и при необходимости строкой NOTE), без пояснений и без тегов <post>.",
            "cache_control": {"type": "ephemeral"},
        },
    ]


WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 6}


def ask_claude(content, search=True):
    """Запрос к Claude. С search=True модель сначала ищет в интернете реальную информацию."""
    messages = [{"role": "user", "content": content}]
    body = {"model": model(), "max_tokens": 4000, "system": system_prompt(), "messages": messages}
    if search:
        body["tools"] = [WEB_SEARCH]
    for _ in range(4):  # pause_turn: модель просит продолжить долгий поиск
        try:
            res = http("https://api.anthropic.com/v1/messages", body, headers=claude_headers(), timeout=300)
        except RuntimeError as e:
            if search and "web_search" in str(e):  # поиск недоступен — пишем без него
                log(f"Поиск недоступен: {e}")
                body.pop("tools", None)
                search = False
                continue
            raise
        if res.get("stop_reason") == "pause_turn":
            messages.append({"role": "assistant", "content": res["content"]})
            continue
        break
    blocks = res["content"]
    # берём только текст после последнего результата поиска (без «сейчас поищу…»)
    last = max([i for i, b in enumerate(blocks) if b.get("type") == "web_search_tool_result"], default=-1)
    return "".join(b.get("text", "") for b in blocks[last + 1 :] if b.get("type") == "text").strip()


# ---------- Логика ----------
HELP = (
    "Пришлите фото (или несколько одним альбомом) и в подписи напишите заметки: "
    "бренд, название, впечатления, цену, адрес — всё, что важно. В ответ придут "
    + (f"{VARIANTS} варианта готового поста." if VARIANTS > 1 else "готовый пост.") + "\n\n"
    "Под каждым постом — кнопки «Короче», «Подробнее», «Эмоциональнее», «Легче», «Ещё вариант», "
    "можно просто нажать. Кнопка «Свой вариант» попросит написать правку текстом — для того, чего нет "
    "среди кнопок.\n"
    "Без фото тоже можно: просто пришлите заметки текстом.\n\n"
    "Любое присланное сообщение бот сначала спросит: «Сгенерировать пост» (как раньше) или «Опубликовать как есть» "
    "— тогда он возьмёт ваш текст и фото без изменений и предложит выбрать сеть: в Instagram и MAX пост уйдёт как есть, а для Threads сначала покажет превью с адаптацией текста (правка, «ещё вариант» и т.д.).\n\n"
    "Чтобы обновить стиль по новому экспорту канала — пришлите файл result.json "
    "(Telegram Desktop → ⋮ у канала → Экспорт истории чата → JSON)."
)


def send(chat_id, text, reply_to=None, buttons=False, markup=None):
    """Отправляет текст (длинный — кусками). Возвращает message_id последнего куска."""
    chunks = [text[i : i + 4000] for i in range(0, len(text), 4000)] or [""]
    last_id = None
    for i, chunk in enumerate(chunks):
        params = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if buttons and i == len(chunks) - 1:  # кнопки только под последним куском длинного поста
            params["reply_markup"] = POST_BUTTONS
        elif markup and i == len(chunks) - 1:
            params["reply_markup"] = markup
        try:
            last_id = tg("sendMessage", **params)["message_id"]
        except RuntimeError:  # сломанная разметка — отправим как простой текст
            params.pop("parse_mode")
            last_id = tg("sendMessage", **params)["message_id"]
    return last_id


def drop_status(chat_id, status_id):
    """Удаляет сообщение «идёт обработка», когда пост готов."""
    if status_id:
        try:
            tg("deleteMessage", chat_id=chat_id, message_id=status_id)
        except Exception:
            pass


def do_update_style(chat_id, doc, reply_to):
    status_id = None
    try:
        status_id = tg("sendMessage", chat_id=chat_id, text="📚 Разбираю экспорт канала и обновляю стиль, это займёт пару минут…",
                        reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True})["message_id"]
    except Exception:
        pass
    try:
        posts = extract_posts_from_export(download_file_bytes(doc["file_id"]))
        if not posts:
            drop_status(chat_id, status_id)
            send(chat_id, "❌ Не нашла текстовых постов в этом файле. Нужен экспорт канала "
                           "(Telegram Desktop → ⋮ у канала → Экспорт истории чата → формат JSON).")
            return
        prompt = (
            f"Вот текущий файл style.md канала:\n\n{_style_md()}\n\n"
            f"Вот текущий файл examples.txt (примеры постов):\n\n{_examples_txt()}\n\n"
            f"Вот {len(posts)} новых постов из свежего экспорта канала, в хронологическом порядке от старых к новым:\n\n"
            + "\n\n".join(f"<post>\n{p}\n</post>" for p in posts)
            + "\n\nЗадача:\n"
            "1. Проверь, не изменился ли стиль канала по сравнению с текущим style.md (новые приёмы, рубрики, "
            "слова-паразиты, структура постов). Если есть заметные изменения — обнови style.md, сохранив его "
            "структуру и примерный объём; если изменений нет — верни style.md почти без изменений.\n"
            "2. Собери новый examples.txt: замени секцию самых свежих постов (в начале файла) на 20-25 самых "
            "свежих и показательных постов из присланных (как есть, в Telegram HTML), обновив в заголовке секции "
            f"указание на период — сейчас {time.strftime('%B %Y')}. Секции старых примеров по рубрикам ниже "
            "оставь без изменений.\n\n"
            "Ответь СТРОГО в формате, без пояснений до, между и после:\n"
            "===STYLE.MD===\n<полный новый текст style.md>\n===EXAMPLES.TXT===\n<полный новый текст examples.txt>"
        )
        body = {"model": model(), "max_tokens": 16000, "messages": [{"role": "user", "content": prompt}]}
        res = http("https://api.anthropic.com/v1/messages", body, headers=claude_headers(), timeout=280)
        text = "".join(b.get("text", "") for b in res["content"] if b.get("type") == "text")
        if "===STYLE.MD===" not in text or "===EXAMPLES.TXT===" not in text:
            raise RuntimeError("модель не вернула ожидаемый формат ответа")
        _, rest = text.split("===STYLE.MD===", 1)
        new_style, new_examples = rest.split("===EXAMPLES.TXT===", 1)
        new_style, new_examples = new_style.strip(), new_examples.strip()
        (HERE / "style.md").write_text(new_style, encoding="utf-8")
        (HERE / "examples.txt").write_text(new_examples, encoding="utf-8")
        committed = False
        try:
            committed = (
                github_commit_file("style.md", new_style, "Обновление style.md из нового экспорта канала")
                and github_commit_file("examples.txt", new_examples, "Обновление examples.txt из нового экспорта канала")
            )
        except Exception as e:
            log(f"Не удалось закоммитить обновлённый стиль на GitHub: {e}")
        drop_status(chat_id, status_id)
        where = "и сохранила в репозиторий на GitHub" if committed else "сохранила только локально — на GitHub нужно загрузить вручную через Upload files"
        send(chat_id, f"✅ Разобрала {len(posts)} постов из экспорта и обновила style.md и examples.txt, {where}.")
    except Exception as e:
        drop_status(chat_id, status_id)
        send(chat_id, f"❌ Не получилось обновить стиль: {str(e)[:300]}")
        raise


# ---------- Кросспостинг: Threads и Pinterest ----------
# Фото к постам и состояние превью храним в памяти текущего запуска. Если запуск сменился,
# фото берутся из самого превью (это фото-сообщение) или из исходного сообщения автора.
POST_PHOTOS = {}  # (chat_id, message_id поста) -> [file_id, ...]
ALBUM_POSTS = {}  # media_group_id -> [(chat_id, message_id), ...]: куда дописать фото альбома, пришедшие с опозданием
PREVIEWS = {}  # (chat_id, message_id превью) -> dict
THREADS_LIMIT = 500
_pin_token_cache = {"token": PIN_TOKEN, "until": 0 if not PIN_TOKEN else float("inf")}
_boards_cache = []


def http_form(url, params, headers=None, method="POST", timeout=60, retries=NET_RETRIES):
    """POST/DELETE с application/x-www-form-urlencoded (нужно Threads и OAuth Pinterest)."""
    body = urllib.parse.urlencode(params).encode()
    h = {"Content-Type": "application/x-www-form-urlencoded"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        return json.loads(urlopen_read(req, timeout, retries) or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:500]}") from None


def html_to_plain(text):
    text = re.sub(r"<br\s*/?>", "\n", text or "")
    text = re.sub(r"<[^>]+>", "", text)
    return htmlmod.unescape(text).strip()


def strip_variant_header(post_html):
    return re.sub(r"^\s*<b>Вариант \d+</b>\s*", "", post_html or "")


def threads_len(text):
    """Threads считает эмодзи по числу UTF-8 байт — считаем так же, с запасом."""
    return sum(1 if ord(ch) < 0x2000 else len(ch.encode()) for ch in text)


# Список фото к постам/превью сохраняем в state/photos.json ветки media репозитория,
# чтобы после перезапуска воркфлоу бот по-прежнему знал все фото альбома.
STATE_PATH = "state/photos.json"
STATE_KEEP = 400
_state_sha = {"sha": None, "loaded": False}


def load_photo_state():
    try:
        repo, h = _gh()
        res = http(f"https://api.github.com/repos/{repo}/contents/{STATE_PATH}?ref={MEDIA_BRANCH}", headers=h, timeout=30)
        _state_sha["sha"] = res.get("sha")
        data = json.loads(base64.b64decode(res.get("content", "")).decode() or "{}")
        for k, v in data.items():
            chat, mid = k.split(":")
            POST_PHOTOS.setdefault((int(chat), int(mid)), v)
        log(f"Загружено связей пост→фото: {len(data)}")
    except Exception as e:
        if "HTTP 404" not in str(e):
            log(f"Не удалось загрузить {STATE_PATH}: {e}")
    _state_sha["loaded"] = True


def save_photo_state():
    try:
        repo, h = _gh()
        _ensure_media_branch()
        items = list(POST_PHOTOS.items())[-STATE_KEEP:]
        data = json.dumps({f"{c}:{m}": v for (c, m), v in items}, ensure_ascii=False)
        body = {"message": "state: фото к постам", "content": base64.b64encode(data.encode()).decode(), "branch": MEDIA_BRANCH}
        url = f"https://api.github.com/repos/{repo}/contents/{STATE_PATH}"
        for _ in range(2):
            if _state_sha["sha"]:
                body["sha"] = _state_sha["sha"]
            try:
                res = http(url, body, headers=h, method="PUT", timeout=60)
                _state_sha["sha"] = res["content"]["sha"]
                return
            except RuntimeError as e:
                if "HTTP 409" not in str(e) and "HTTP 422" not in str(e):
                    raise
                try:  # sha устарел — перечитываем
                    _state_sha["sha"] = http(f"{url}?ref={MEDIA_BRANCH}", headers=h, timeout=30).get("sha")
                except RuntimeError:
                    _state_sha["sha"] = None
    except Exception as e:
        log(f"Не удалось сохранить {STATE_PATH}: {e}")


def group_photos(group):
    photos = [m["photo"][-1]["file_id"] for m in group if "photo" in m]
    photos += [m["document"]["file_id"] for m in group if m.get("document", {}).get("mime_type", "").startswith("image/")]
    return photos[:MAX_POST_PHOTOS]


def track_album(group, chat_id, message_id):
    """Запоминаем, к какому сообщению бота привязан альбом — чтобы дописать фото, пришедшие позже."""
    gid = group[0].get("media_group_id") if group else None
    if gid and message_id:
        ALBUM_POSTS.setdefault(gid, []).append((chat_id, message_id))
        while len(ALBUM_POSTS) > 50:
            ALBUM_POSTS.pop(next(iter(ALBUM_POSTS)))


def add_late_album_photos(chat_id, group):
    """Часть альбома пришла отдельной пачкой — дописываем фото к уже созданному выбору/посту, не начинаем новый."""
    targets = ALBUM_POSTS.get(group[0].get("media_group_id"))
    if not targets:
        return False
    extra = group_photos(group)
    total = 0
    for key in targets:
        if key in PENDING:
            PENDING[key].extend(group)
        if key in POST_PHOTOS:
            POST_PHOTOS[key] = (POST_PHOTOS[key] + [f for f in extra if f not in POST_PHOTOS[key]])[:MAX_POST_PHOTOS]
            total = max(total, len(POST_PHOTOS[key]))
    if THREADS_ON or PIN_ON or MAX_ON or IG_ON:
        save_photo_state()
    log(f"Альбом: догрузилось ещё {len(extra)} фото, всего {total}")
    send(chat_id, f"📎 Догрузилось ещё фото альбома ({len(extra)}) — добавила к посту, теперь фото: {total}.",
         reply_to=targets[-1][1])
    return True


def remember_photos(chat_id, message_id, photos):
    if message_id and photos:
        POST_PHOTOS.pop((chat_id, message_id), None)
        POST_PHOTOS[(chat_id, message_id)] = list(photos)[:MAX_POST_PHOTOS]
        if THREADS_ON or PIN_ON or MAX_ON or IG_ON:
            save_photo_state()


def photos_for_post(chat_id, msg):
    """Фото к посту: из сохранённых, иначе из сообщения автора, на которое отвечал бот."""
    got = POST_PHOTOS.get((chat_id, msg.get("message_id")))
    if got:
        return got
    src = msg.get("reply_to_message") or {}
    if src.get("photo"):
        return [src["photo"][-1]["file_id"]]
    if src.get("document", {}).get("mime_type", "").startswith("image/"):
        return [src["document"]["file_id"]]
    return []


# --- Адаптация текста через Claude ---
def adapt_for_threads(post_html, extra=""):
    plain = html_to_plain(strip_variant_header(post_html))
    prompt = (
        f"Вот пост из Telegram-канала:\n\n{plain}\n\n"
        "Адаптируй его для Threads. Требования:\n"
        "- обычный текст, БЕЗ HTML-тегов и без markdown;\n"
        "- строго не длиннее 430 символов (каждый эмодзи считай за 4 символа);\n"
        "- голос и стиль канала сохраняем: цепляющая первая строка, главное о продукте/месте, "
        "личное впечатление, если оно есть в посте; адрес/цена — если есть и влезают;\n"
        "- 1-2 эмодзи, без хэштегов в тексте;\n"
        "- не выдумывай фактов, которых нет в посте.\n"
        + (f"- дополнительно: {extra}\n" if extra else "")
        + "\nОтветь строго в формате:\nTEXT: <текст поста>\nTAG: <одна тема для Threads, 1-2 слова без #, например бьюти, книги, парфюм>"
    )
    for _ in range(2):
        out = ask_claude([{"type": "text", "text": prompt}], search=False)
        text, tag = out, ""
        if "TAG:" in out:
            text, tag = out.rsplit("TAG:", 1)
        text = html_to_plain(text.replace("TEXT:", "", 1))
        tag = re.sub(r"[.&#\n]", "", tag).strip()[:50]
        if threads_len(text) <= THREADS_LIMIT:
            return text, tag
        prompt += f"\n\nПрошлый вариант был слишком длинным ({threads_len(text)} символов). Сократи сильнее."
    while threads_len(text) > THREADS_LIMIT - 1:  # крайний случай — режем по предложению/слову
        text = text[: text.rfind(" ", 0, len(text) - 5)].rstrip(" ,.;:-")
    return text + "…", tag


def adapt_for_instagram(post_html, extra=""):
    plain = html_to_plain(strip_variant_header(post_html))
    prompt = (
        f"Вот пост из Telegram-канала:\n\n{plain}\n\n"
        "Адаптируй его в подпись к посту в Instagram. Требования:\n"
        "- обычный текст, БЕЗ HTML-тегов и без markdown, абзацы разделяй пустой строкой;\n"
        "- строго не длиннее 1800 символов;\n"
        "- первая строка — цепляющий заголовок (её видно до «ещё»), дальше главное о продукте/месте, "
        "личное впечатление, если оно есть в посте, адрес и цены, если есть;\n"
        "- голос и стиль канала сохраняем, 1-3 эмодзи;\n"
        "- в подписи НЕТ хэштегов вообще;\n"
        "- не выдумывай фактов, которых нет в посте.\n"
        + (f"- дополнительно: {extra}\n" if extra else "")
        + ("\nОтветь строго в формате:\nTEXT: <подпись>\nTAGS: <5-8 релевантных хэштегов через пробел, каждый с #>"
           if IG_HASHTAGS == "comment" else "\nОтветь только текстом подписи.")
    )
    for _ in range(2):
        out = ask_claude([{"type": "text", "text": prompt}], search=False).replace("<post>", "").replace("</post>", "")
        text, tags = out, ""
        if "TAGS:" in out:
            text, tags = out.rsplit("TAGS:", 1)
        text = html_to_plain(text.replace("TEXT:", "", 1))
        text = re.sub(r"(?:\s*#[\w]+)+\s*$", "", text).strip()  # на случай, если модель всё же дописала хэштеги
        tags = " ".join(re.findall(r"#\w+", tags))[:300] if IG_HASHTAGS == "comment" else ""
        if len(text) <= IG_CAPTION_LIMIT:
            return text, tags
        prompt += f"\n\nПрошлый вариант был слишком длинным ({len(text)} символов). Сократи сильнее."
    return text[: IG_CAPTION_LIMIT - 1].rstrip(" ,.;:-") + "…", tags


def adapt_for_pinterest(post_html, extra=""):
    plain = html_to_plain(strip_variant_header(post_html))
    prompt = (
        f"Вот пост из Telegram-канала:\n\n{plain}\n\n"
        "Сделай из него описание пина для Pinterest (русскоязычная аудитория). Требования:\n"
        "- TITLE: цепляющий заголовок с ключевыми словами (бренд, продукт, категория), не длиннее 90 символов;\n"
        "- DESCRIPTION: 2-4 предложения, до 450 символов, естественно вплети поисковые ключевые слова, "
        "в конце 3-5 хэштегов; без HTML;\n"
        "- ALT: описание того, что на фото, для незрячих, до 200 символов;\n"
        "- не выдумывай фактов, которых нет в посте.\n"
        + (f"- дополнительно: {extra}\n" if extra else "")
        + "\nОтветь строго в формате трёх строк:\nTITLE: ...\nDESCRIPTION: ...\nALT: ..."
    )
    out = ask_claude([{"type": "text", "text": prompt}], search=False)
    m = re.search(r"TITLE:\s*(.*?)\s*DESCRIPTION:\s*(.*?)\s*(?:ALT:\s*(.*))?$", out, re.S)
    if not m:
        raise RuntimeError("модель не вернула заголовок/описание пина")
    title, desc, alt = (html_to_plain(x or "") for x in m.groups())
    return title[:100], desc[:500], alt[:500]


def adapt_for_max(post_html, extra=""):
    """В MAX уходит тот же пост, что и в канал (HTML). Claude нужен только для правок."""
    post_html = strip_variant_header(post_html).strip()
    if not extra:
        return post_html
    prompt = (f"Вот пост:\n\n{post_html}\n\nЗадача: {extra}.\nСохрани стиль канала и Telegram HTML-разметку "
              f"(<b>, <i>, <blockquote>, <a>). Не длиннее {MAX_TEXT_LIMIT - 300} символов. Ответь только текстом поста.")
    out = ask_claude([{"type": "text", "text": prompt}], search=False)
    return out.replace("<post>", "").replace("</post>", "").strip()


# --- Превью ---
def preview_caption(p):
    n = len(p.get("photos") or [])
    if p["platform"] == "threads":
        head = f"🧵 Превью для Threads (фото: {n}, тема: {p.get('tag') or '—'})"
        body = htmlmod.escape(p["text"])
    elif p["platform"] == "instagram":
        head = f"📷 Превью для Instagram (фото: {min(n, IG_MAX_PHOTOS)})"
        body = htmlmod.escape(p["text"])
        if p.get("tags"):
            body += f"\n\n<b>{htmlmod.escape(IG_TAGS_MARK.strip())}</b> {htmlmod.escape(p['tags'])}"
        if len(p["text"]) > IG_CAPTION_LIMIT:
            body += f"\n\n⚠️ Длиннее {IG_CAPTION_LIMIT} символов — Instagram не примет, сократите через «✍️ Править»."
    elif p["platform"] == "instagram_story":
        head = f"📱 Превью для Instagram Stories (фото: {min(n, IG_STORY_MAX)})"
        body = ("Каждое фото уйдёт отдельной сториз. Через API нельзя добавить текст, стикеры, музыку и ссылки — "
                "это будет просто фото.")
    elif p["platform"] == "max":
        head = f"💬 Превью для MAX (фото: {min(n, MAX_MAX_PHOTOS)})"
        body = p["text"]
        if len(html_to_plain(body)) > MAX_TEXT_LIMIT:
            body += f"\n\n⚠️ Длиннее {MAX_TEXT_LIMIT} символов — MAX не примет, сократите через «✍️ Править»."
    else:
        head = f"📌 Превью для Pinterest (фото: {min(n, PIN_MAX_PHOTOS)})"
        body = (f"<b>Заголовок:</b> {htmlmod.escape(p['title'])}\n<b>Описание:</b> {htmlmod.escape(p['desc'])}\n"
                f"<b>Alt:</b> {htmlmod.escape(p['alt'])}")
    if not n:
        body += "\n\n⚠️ Не нашла фото к посту — пришлите фото ответом на это сообщение."
    if p["platform"] == "instagram_story":
        body += "\n\n<i>Чтобы заменить фото — ответьте на это сообщение фотографиями.</i>"
    else:
        body += "\n\n<i>Чтобы поправить — ответьте на это сообщение текстом или нажмите «✍️ Править».</i>"
    return f"{head}\n\n{body}"


def preview_buttons(p):
    rows = []
    if p["platform"] == "threads":
        rows.append([{"text": "✅ Опубликовать в Threads", "callback_data": "xpub_t"}])
    elif p["platform"] == "instagram":
        rows.append([{"text": "✅ Опубликовать в Instagram", "callback_data": "xpub_ig"}])
    elif p["platform"] == "instagram_story":
        rows.append([{"text": "✅ Опубликовать в Stories", "callback_data": "xpub_igs"}])
        rows.append([{"text": "❌ Отмена", "callback_data": "xp_cancel"}])
        return {"inline_keyboard": rows}
    elif p["platform"] == "max":
        if MAX_CHAT:
            rows.append([{"text": "✅ Опубликовать в MAX", "callback_data": f"mc:{MAX_CHAT}"}])
        else:
            try:
                chats = max_channels()
            except Exception as e:
                log(f"MAX: не удалось получить каналы: {e}")
                chats = []
            for c in chats[:8]:
                rows.append([{"text": f"💬 {(c.get('title') or str(c['chat_id']))[:40]}", "callback_data": f"mc:{c['chat_id']}"}])
            if not chats:
                rows.append([{"text": "⚠️ Каналы не найдены — сделайте бота админом канала MAX", "callback_data": "xp_noop"}])
    elif PIN_BOARD:
        rows.append([{"text": "✅ Опубликовать в Pinterest", "callback_data": f"pb:{PIN_BOARD}"}])
    else:
        try:
            boards = pin_boards()
        except Exception as e:
            log(f"Pinterest: не удалось получить доски: {e}")
            boards = []
        for b in boards[:8]:
            rows.append([{"text": f"📌 {b['name'][:40]}", "callback_data": f"pb:{b['id']}"}])
        if not boards:
            rows.append([{"text": "⚠️ Доски не найдены — создайте доску в Pinterest", "callback_data": "xp_noop"}])
    rows.append([{"text": "✍️ Править", "callback_data": "xp_edit"}, {"text": "🔄 Другой вариант", "callback_data": "xp_redo"},
                 {"text": "❌ Отмена", "callback_data": "xp_cancel"}])
    return {"inline_keyboard": rows}


def send_preview(chat_id, p, reply_to=None):
    params = {"chat_id": chat_id, "parse_mode": "HTML", "reply_markup": preview_buttons(p)}
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    caption = preview_caption(p)
    if p.get("photos") and len(caption) <= 1024:
        sent = tg("sendPhoto", photo=p["photos"][0], caption=caption, **params)
    else:
        sent = tg("sendMessage", text=caption, link_preview_options={"is_disabled": True}, **params)
    PREVIEWS[(chat_id, sent["message_id"])] = p
    remember_photos(chat_id, sent["message_id"], p.get("photos") or [])
    return sent["message_id"]


def preview_from_message(msg):
    """Восстанавливает превью из самого сообщения, если бот успел перезапуститься."""
    text = msg.get("caption") or msg.get("text") or ""
    if text.startswith("💬"):  # для MAX нужна разметка — восстанавливаем HTML из entities
        text = tg_entities_to_html(text, msg.get("caption_entities") or msg.get("entities"))
    photos = POST_PHOTOS.get((msg.get("chat", {}).get("id"), msg.get("message_id"))) or (
        [msg["photo"][-1]["file_id"]] if msg.get("photo") else [])
    head, _, body = text.partition("\n\n")
    body = re.split(r"\n\n(?:<i>)?(?:⚠️ Не нашла фото|⚠️ Длиннее|Чтобы поправить|Чтобы заменить)", body, 1)[0]
    if head.startswith("💬"):
        return {"platform": "max", "text": body.strip(), "photos": photos, "source": body.strip()}
    if head.startswith("📷"):
        cap, _, tags = body.partition("\n\n" + IG_TAGS_MARK)
        return {"platform": "instagram", "text": cap.strip(), "tags": tags.strip(), "photos": photos,
                "source": cap.strip()}
    if head.startswith("📱"):
        return {"platform": "instagram_story", "photos": photos, "source": ""}
    if head.startswith("🧵"):
        m = re.search(r"тема: (.*?)\)", head)
        tag = m.group(1) if m and m.group(1) != "—" else ""
        return {"platform": "threads", "text": body.strip(), "tag": tag, "photos": photos, "source": body.strip()}
    if head.startswith("📌"):
        m = re.search(r"Заголовок:\s*(.*?)\nОписание:\s*(.*?)\nAlt:\s*(.*)$", body, re.S)
        if m:
            title, desc, alt = (x.strip() for x in m.groups())
            return {"platform": "pinterest", "title": title, "desc": desc, "alt": alt, "photos": photos,
                    "source": f"{title}\n{desc}"}
    return None


def make_preview(platform, source_html, photos, extra=""):
    p = {"platform": platform, "source": source_html, "photos": photos}
    if platform == "threads":
        p["text"], p["tag"] = adapt_for_threads(source_html, extra)
    elif platform == "max":
        p["text"] = adapt_for_max(source_html, extra)
    elif platform == "instagram":
        p["text"], p["tags"] = adapt_for_instagram(source_html, extra)
    elif platform == "instagram_story":
        pass  # у сториз нет текста — только фото
    else:
        p["title"], p["desc"], p["alt"] = adapt_for_pinterest(source_html, extra)
    return p


def edit_preview(p, instruction):
    """Правка превью по пожеланию автора. Готовый текст целиком ставится почти как есть."""
    if p["platform"] == "max":
        extra = (f"внеси правку автора: «{instruction}». Меняй только то, о чём просит автор, остальное оставь "
                 "дословно. Если автор прислала готовый текст целиком — используй его дословно")
        new_p = make_preview("max", p["text"], p.get("photos") or [], extra=extra)
        new_p["source"] = p["source"]
        return new_p
    if p["platform"] == "instagram_story":
        return p
    if p["platform"] == "threads":
        current = p["text"]
    elif p["platform"] == "instagram":
        current = p["text"] + (f"\n\nХэштеги: {p['tags']}" if p.get("tags") else "")
    else:
        current = f"Заголовок: {p['title']}\nОписание: {p['desc']}\nAlt: {p['alt']}"
    combined = f"{p['source']}\n\nТЕКУЩАЯ ВЕРСИЯ ДЛЯ ПЛОЩАДКИ (её и правим):\n{current}"
    extra = (f"возьми за основу ТЕКУЩУЮ ВЕРСИЮ и внеси правку автора: «{instruction}». Меняй только то, о чём просит "
             "автор, остальное оставь как есть. Если автор прислала готовый текст целиком — используй его дословно "
             "(только сократи, если не влезает в лимит)")
    new_p = make_preview(p["platform"], combined, p.get("photos") or [], extra=extra)
    new_p["source"] = p["source"]
    return new_p


# --- Хостинг фото для Threads (Threads берёт картинку только по публичной ссылке) ---
MEDIA_BRANCH = "media"


def _gh():
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not repo or not token:
        raise RuntimeError("для Threads нужен GITHUB_TOKEN и GITHUB_REPOSITORY (временный хостинг фото)")
    return repo, {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}


def _ensure_media_branch():
    repo, h = _gh()
    try:
        http(f"https://api.github.com/repos/{repo}/git/ref/heads/{MEDIA_BRANCH}", headers=h, timeout=30)
        return
    except RuntimeError as e:
        if "HTTP 404" not in str(e):
            raise
    default = http(f"https://api.github.com/repos/{repo}", headers=h, timeout=30)["default_branch"]
    sha = http(f"https://api.github.com/repos/{repo}/git/ref/heads/{default}", headers=h, timeout=30)["object"]["sha"]
    http(f"https://api.github.com/repos/{repo}/git/refs", {"ref": f"refs/heads/{MEDIA_BRANCH}", "sha": sha}, headers=h, timeout=30)


def upload_public_image(data):
    """Кладёт фото во временную ветку media репозитория. Возвращает (url, path, sha)."""
    repo, h = _gh()
    _ensure_media_branch()
    path = f"tmp/{uuid.uuid4().hex}.jpg"
    res = http(f"https://api.github.com/repos/{repo}/contents/{path}",
               {"message": "tmp: фото для Threads", "content": base64.b64encode(data).decode(), "branch": MEDIA_BRANCH},
               headers=h, method="PUT", timeout=60)
    return f"https://raw.githubusercontent.com/{repo}/{MEDIA_BRANCH}/{path}", path, res["content"]["sha"]


def delete_public_image(path, sha):
    try:
        repo, h = _gh()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/contents/{path}",
            data=json.dumps({"message": "tmp: удалить фото", "sha": sha, "branch": MEDIA_BRANCH}).encode(),
            headers={**h, "Content-Type": "application/json"}, method="DELETE")
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        log(f"Не удалось удалить временное фото {path}: {e}")


# --- Threads API ---
TH_API = "https://graph.threads.net/v1.0"


def threads_refresh_token():
    """Продлевает long-lived токен Threads (действует 60 дней). Вызывается при старте запуска."""
    global THREADS_TOKEN
    if not THREADS_TOKEN:
        return
    try:
        res = http(f"https://graph.threads.net/refresh_access_token?grant_type=th_refresh_token&access_token={THREADS_TOKEN}", timeout=30)
        THREADS_TOKEN = res.get("access_token") or THREADS_TOKEN
        days = int(res.get("expires_in", 0)) // 86400
        log(f"Threads: токен продлён, действует ещё ~{days} дн.")
    except Exception as e:
        log(f"Threads: не удалось продлить токен: {e}")
        notify_owners("⚠️ Не получилось продлить токен Threads — возможно, он истёк. "
                      "Сгенерируйте новый и обновите секрет THREADS_ACCESS_TOKEN.")


def threads_user():
    global THREADS_USER
    if not THREADS_USER:
        THREADS_USER = http(f"{TH_API}/me?fields=id&access_token={THREADS_TOKEN}", timeout=30)["id"]
    return THREADS_USER


def _threads_wait(container_id):
    for _ in range(20):
        st = http(f"{TH_API}/{container_id}?fields=status,error_message&access_token={THREADS_TOKEN}", timeout=30)
        if st.get("status") == "FINISHED":
            return
        if st.get("status") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Threads: контейнер {st.get('status')}: {st.get('error_message', '')}")
        time.sleep(3)
    raise RuntimeError("Threads: фото слишком долго обрабатывается")


def threads_publish(text, tag, photo_ids):
    uid = threads_user()
    uploaded = []
    try:
        urls = []
        for fid in photo_ids[:MAX_POST_PHOTOS]:
            url, path, sha = upload_public_image(download_file_bytes(fid))
            uploaded.append((path, sha))
            urls.append(url)
        base = {"access_token": THREADS_TOKEN}
        if len(urls) > 1:
            children = []
            for u in urls:
                c = http_form(f"{TH_API}/{uid}/threads", {**base, "media_type": "IMAGE", "image_url": u, "is_carousel_item": "true"})
                children.append(c["id"])
            for c in children:
                _threads_wait(c)
            params = {**base, "media_type": "CAROUSEL", "children": ",".join(children), "text": text}
        elif urls:
            params = {**base, "media_type": "IMAGE", "image_url": urls[0], "text": text}
        else:
            params = {**base, "media_type": "TEXT", "text": text}
        if tag:
            params["topic_tag"] = tag
        cid = http_form(f"{TH_API}/{uid}/threads", params)["id"]
        _threads_wait(cid)
        mid = http_form(f"{TH_API}/{uid}/threads_publish", {**base, "creation_id": cid}, retries=1)["id"]
        try:
            return http(f"{TH_API}/{mid}?fields=permalink&access_token={THREADS_TOKEN}", timeout=30).get("permalink", "")
        except Exception:
            return ""
    finally:
        for path, sha in uploaded:
            delete_public_image(path, sha)


# --- Instagram API (Graph API, токен системного пользователя — не истекает) ---
def ig_call(path, params=None, method="POST", retries=NET_RETRIES):
    prm = {**(params or {}), "access_token": IG_TOKEN}
    if method == "GET":
        return http(f"{IG_API}/{path}?{urllib.parse.urlencode(prm)}", timeout=60)
    return http_form(f"{IG_API}/{path}", prm, retries=retries)


def ig_check():
    try:
        me = ig_call(IG_USER, {"fields": "username"}, "GET")
        log(f"Instagram: аккаунт @{me.get('username')} (id {IG_USER})")
    except Exception as e:
        log(f"Instagram: токен или ID не работают: {e}")
        notify_owners("⚠️ Instagram: токен или ID аккаунта не работают — проверьте секреты INSTAGRAM_ACCESS_TOKEN "
                      f"и INSTAGRAM_USER_ID.\n{htmlmod.escape(str(e)[:300])}")


def _ig_wait(container_id):
    for _ in range(40):
        st = ig_call(container_id, {"fields": "status_code,status"}, "GET")
        code = st.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram: контейнер {code}: {st.get('status', '')}")
        time.sleep(3)
    raise RuntimeError("Instagram: фото слишком долго обрабатывается")


def jpeg_info(data):
    """Размеры и вес JPEG для диагностики качества (читаем заголовок SOF)."""
    try:
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            m = data[i + 1]
            if m in (0xC0, 0xC1, 0xC2):
                h = int.from_bytes(data[i + 5:i + 7], "big")
                w = int.from_bytes(data[i + 7:i + 9], "big")
                return f"{w}x{h}, {len(data) // 1024} КБ"
            if m == 0xFF:
                i += 1
                continue
            i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    except Exception:
        pass
    return f"размер не определён, {len(data) // 1024} КБ"


def _ig_log_result(media_id):
    """В лог: какое фото Instagram реально отдаёт после публикации (для разбора качества)."""
    try:
        r = ig_call(media_id, {"fields": "media_type,media_url,children{media_url}"}, "GET")
        url = r.get("media_url") or (((r.get("children") or {}).get("data") or [{}])[0]).get("media_url")
        if url:
            with urllib.request.urlopen(url, timeout=30) as resp:
                log(f"Instagram: итоговое фото в Instagram — {jpeg_info(resp.read())}")
    except Exception as e:
        log(f"Instagram: не удалось проверить итоговое фото: {e}")


def _ig_permalink(media_id):
    try:
        return ig_call(media_id, {"fields": "permalink"}, "GET").get("permalink", "")
    except Exception:
        return ""


def ig_publish_post(caption, photo_ids, tags=""):
    photo_ids = list(photo_ids)[:IG_MAX_PHOTOS]
    if not photo_ids:
        raise RuntimeError("для поста в Instagram нужно фото — пришлите его ответом на превью")
    if len(caption) > IG_CAPTION_LIMIT:
        raise RuntimeError(f"подпись длиннее {IG_CAPTION_LIMIT} символов — сократите через «✍️ Править»")
    uploaded = []
    try:
        urls = []
        for fid in photo_ids:
            data = download_file_bytes(fid)
            log(f"Instagram: исходное фото — {jpeg_info(data)}")
            url, path, sha = upload_public_image(data)
            uploaded.append((path, sha))
            urls.append(url)
        if len(urls) > 1:
            children = [ig_call(f"{IG_USER}/media", {"image_url": u, "is_carousel_item": "true"})["id"] for u in urls]
            for c in children:
                _ig_wait(c)
            cid = ig_call(f"{IG_USER}/media", {"media_type": "CAROUSEL", "children": ",".join(children),
                                               "caption": caption})["id"]
        else:
            cid = ig_call(f"{IG_USER}/media", {"image_url": urls[0], "caption": caption})["id"]
        _ig_wait(cid)
        mid = ig_call(f"{IG_USER}/media_publish", {"creation_id": cid}, retries=1)["id"]
        _ig_log_result(mid)
        if tags and IG_HASHTAGS == "comment":
            try:
                ig_call(f"{mid}/comments", {"message": tags})
            except Exception as e:  # пост уже вышел — не валим публикацию, просто сообщаем
                log(f"Instagram: не удалось добавить комментарий с хэштегами: {e}")
                notify_owners("⚠️ Пост в Instagram опубликован, но комментарий с хэштегами не добавился: "
                              f"{htmlmod.escape(str(e)[:300])}")
        return _ig_permalink(mid)
    finally:
        for path, sha in uploaded:
            delete_public_image(path, sha)


def ig_publish_stories(photo_ids):
    photo_ids = list(photo_ids)[:IG_STORY_MAX]
    if not photo_ids:
        raise RuntimeError("для сториз нужно фото — пришлите его ответом на превью")
    uploaded = []
    link = ""
    try:
        for fid in photo_ids:
            url, path, sha = upload_public_image(download_file_bytes(fid))
            uploaded.append((path, sha))
            cid = ig_call(f"{IG_USER}/media", {"media_type": "STORIES", "image_url": url})["id"]
            _ig_wait(cid)
            mid = ig_call(f"{IG_USER}/media_publish", {"creation_id": cid}, retries=1)["id"]
            link = link or _ig_permalink(mid)
        return link
    finally:
        for path, sha in uploaded:
            delete_public_image(path, sha)


# --- Pinterest API ---
def pin_token():
    c = _pin_token_cache
    if c["token"] and time.time() < c["until"]:
        return c["token"]
    auth = base64.b64encode(f"{PIN_APP_ID}:{PIN_APP_SECRET}".encode()).decode()
    res = http_form(f"{PIN_API}/oauth/token", {"grant_type": "refresh_token", "refresh_token": PIN_REFRESH},
                    headers={"Authorization": f"Basic {auth}"}, timeout=30)
    c["token"] = res["access_token"]
    c["until"] = time.time() + int(res.get("expires_in", 3600)) - 300
    return c["token"]


def pin_boards():
    if not _boards_cache:
        res = http(f"{PIN_API}/boards?page_size=50", headers={"Authorization": f"Bearer {pin_token()}"}, timeout=30)
        _boards_cache.extend({"id": b["id"], "name": b.get("name", "")} for b in res.get("items", []))
    return _boards_cache


def pin_publish(board_id, title, desc, alt, photo_ids):
    """Один фото — обычный пин, 2-5 фото — пин-карусель."""
    photo_ids = list(photo_ids)[:PIN_MAX_PHOTOS]
    body = {"board_id": board_id, "title": title, "description": desc, "alt_text": alt}
    if CHANNEL_URL:
        body["link"] = CHANNEL_URL
    single = {"source_type": "image_base64", "content_type": "image/jpeg", "data": download_photo(photo_ids[0])}
    if len(photo_ids) > 1:
        items = [{"content_type": "image/jpeg", "data": download_photo(fid), "title": title[:100], "description": desc[:500],
                  **({"link": CHANNEL_URL} if CHANNEL_URL else {})} for fid in photo_ids]
        body["media_source"] = {"source_type": "multiple_image_base64", "items": items, "index": 0}
    else:
        body["media_source"] = single
    headers = {"Authorization": f"Bearer {pin_token()}"}
    try:
        res = http(f"{PIN_API}/pins", body, headers=headers, timeout=180)
    except RuntimeError as e:
        if len(photo_ids) < 2:
            raise
        log(f"Pinterest: карусель не прошла ({e}), публикую одним фото")
        body["media_source"] = single
        res = http(f"{PIN_API}/pins", body, headers=headers, timeout=120)
    return f"https://www.pinterest.com/pin/{res['id']}/"


# --- MAX ---
_max_ssl = {"ctx": None}


def _max_request(url, body=None, headers=None, method=None, timeout=60, retries=NET_RETRIES):
    """Запрос к MAX. У platform-api2.max.ru сертификат Минцифры / неполная цепочка —
    если стандартная проверка падает, повторяем без неё (так же сделано в putevka-autopost)."""
    h = {"Authorization": MAX_TOKEN}
    h.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=h, method=method or ("POST" if body is not None else "GET"))
    for attempt in range(2):
        try:
            raw = urlopen_read(req, timeout, retries, context=_max_ssl["ctx"])
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"MAX HTTP {e.code}: {e.read().decode(errors='replace')[:400]}") from None
        except (ssl.SSLCertVerificationError, urllib.error.URLError) as e:
            reason = e.reason if isinstance(e, urllib.error.URLError) else e
            if attempt or _max_ssl["ctx"] is not None or not isinstance(reason, ssl.SSLCertVerificationError):
                raise
            log("MAX: сертификат не прошёл стандартную проверку — работаю без неё")
            _max_ssl["ctx"] = ssl._create_unverified_context()


def max_api(method, path, params=None, data=None, retries=NET_RETRIES):
    url = f"{MAX_API}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    body = json.dumps(data).encode() if data is not None else None
    return _max_request(url, body, {"Content-Type": "application/json"} if body else None, method=method, retries=retries)


def max_check():
    try:
        me = max_api("GET", "/me")
        log(f"MAX: бот {me.get('first_name')} (@{me.get('username')}), канал {MAX_CHAT or 'выбирается при публикации'}")
        if not MAX_CHAT:
            for c in max_channels():
                log(f"MAX: доступен чат {c.get('chat_id')} ({c.get('type')}): {c.get('title')}")
    except Exception as e:
        log(f"MAX: проверка токена не прошла: {e}")


def max_channels():
    """Каналы и чаты, где состоит бот MAX (каналы — первыми). GET /chats отдаёт не всё,
    поэтому дополнительно смотрим события bot_added в /updates."""
    found = {}
    try:
        for c in max_api("GET", "/chats", {"count": 100}).get("chats", []):
            if c.get("status", "active") == "active" and c.get("chat_id"):
                found[c["chat_id"]] = c
    except Exception as e:
        log(f"MAX: /chats не ответил: {e}")
    try:
        ups = max_api("GET", "/updates", {"types": "bot_added", "timeout": 0, "limit": 100}).get("updates", [])
        for u in ups:
            cid = u.get("chat_id")
            if cid and cid not in found:
                try:
                    found[cid] = max_api("GET", f"/chats/{cid}")
                except Exception:
                    found[cid] = {"chat_id": cid, "title": str(cid)}
    except Exception as e:
        log(f"MAX: /updates не ответил: {e}")
    return sorted(found.values(), key=lambda c: c.get("type") != "channel")


def max_upload_image(data):
    up = max_api("POST", "/uploads", {"type": "image"})
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"data\"; filename=\"photo.jpg\"\r\n"
            f"Content-Type: image/jpeg\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    res = _max_request(up["url"], body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=120)
    photos = res.get("photos") or {}
    token = next(iter(photos.values()), {}).get("token") or res.get("token") or up.get("token")
    if not token:
        raise RuntimeError(f"MAX не вернул токен картинки: {str(res)[:200]}")
    return token


def to_max_html(post_html):
    """Telegram HTML -> HTML MAX: убираем то, чего MAX не знает (спойлеры, кастомные эмодзи)."""
    t = re.sub(r"<blockquote[^>]*>", "<blockquote>", post_html or "")
    t = re.sub(r"</?(?:tg-spoiler|tg-emoji|span)[^>]*>", "", t)
    return t.strip()


def max_publish(chat_id, post_html, photo_ids):
    text = to_max_html(post_html)
    if len(html_to_plain(text)) > MAX_TEXT_LIMIT:
        raise RuntimeError(f"текст длиннее {MAX_TEXT_LIMIT} символов — сократите через «✍️ Править»")
    attachments = []
    photo_ids = list(photo_ids)[:MAX_MAX_PHOTOS]
    for n, fid in enumerate(photo_ids, 1):
        try:
            attachments.append({"type": "image", "payload": {"token": max_upload_image(download_file_bytes(fid))}})
        except Exception as e:  # не публикуем пост с неполным набором фото
            log(f"MAX: фото {n} из {len(photo_ids)} не загрузилось: {e}")
            raise RuntimeError(f"фото {n} из {len(photo_ids)} не загрузилось в MAX ({e}) — пост не опубликован, нажмите кнопку ещё раз") from None
    body = {"text": text, "format": "html"}
    if attachments:
        body["attachments"] = attachments
    for delay in (0, 2, 4, 8, 15):  # MAX обрабатывает фото после загрузки — ждём attachment.not.ready
        time.sleep(delay)
        try:
            res = max_api("POST", "/messages", {"chat_id": int(chat_id)}, body, retries=1)
            break
        except RuntimeError as e:
            if "attachment.not.ready" not in str(e) or delay == 15:
                raise
    msg = res.get("message", {})
    return (msg.get("stat") or {}).get("url") or msg.get("url") or ""


def notify_owners(text):
    for uid in ALLOWED:
        try:
            send(int(uid), text)
        except Exception:
            pass


# --- Обработка кнопок кросспостинга ---
def handle_crosspost_callback(cq, chat_id, msg, data):
    key = (chat_id, msg.get("message_id"))

    def answer(text=None):
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], **({"text": text} if text else {}))
        except Exception:
            pass

    if data == "xp_noop":
        answer()
        return
    if data in ("xp_threads", "xp_pin", "xp_max", "xp_ig", "xp_igs"):  # кнопка под постом — готовим превью
        platform = {"xp_threads": "threads", "xp_pin": "pinterest", "xp_max": "max", "xp_ig": "instagram",
                    "xp_igs": "instagram_story"}[data]
        answer("Готовлю превью…")
        source = tg_entities_to_html(msg.get("text"), msg.get("entities"))
        try:
            tg("sendChatAction", chat_id=chat_id, action="typing")
            p = make_preview(platform, source, photos_for_post(chat_id, msg))
            send_preview(chat_id, p, reply_to=msg.get("message_id"))
        except Exception as e:
            send(chat_id, f"❌ Не получилось подготовить превью: {htmlmod.escape(str(e)[:300])}", reply_to=msg.get("message_id"))
        return

    p = PREVIEWS.get(key) or preview_from_message(msg)
    if not p:
        answer("Не нашла данные превью — нажмите кнопку под постом ещё раз")
        return
    if data == "xp_cancel":
        answer("Отменено")
        PREVIEWS.pop(key, None)
        try:
            tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
        except Exception:
            pass
        return
    if data == "xp_edit":
        answer()
        PREVIEWS[key] = p
        try:
            tg("sendMessage", chat_id=chat_id, text=f"{PREVIEW_EDIT_PROMPT} (превью #{msg['message_id']})",
               reply_parameters={"message_id": msg["message_id"], "allow_sending_without_reply": True},
               reply_markup={"force_reply": True, "input_field_placeholder": "Что поправить?"})
        except Exception:
            pass
        return
    if data == "xp_redo":
        answer("Переписываю…")
        try:
            tg("sendChatAction", chat_id=chat_id, action="typing")
            new_p = make_preview(p["platform"], p["source"], p.get("photos") or [],
                                 extra="сделай заметно другой вариант: другой заход и формулировки")
            send_preview(chat_id, new_p, reply_to=msg.get("message_id"))
        except Exception as e:
            send(chat_id, f"❌ Не получилось переписать: {htmlmod.escape(str(e)[:300])}")
        return
    if not p.get("photos") and p["platform"] in ("pinterest", "instagram", "instagram_story"):
        answer("Нужно фото — пришлите его ответом на превью")
        return
    answer("Публикую…")
    try:
        tg("editMessageReplyMarkup", chat_id=chat_id, message_id=msg["message_id"], reply_markup={"inline_keyboard": []})
    except Exception:
        pass
    smid = status_start(chat_id, "⏳ Публикую… Это может занять до минуты, повторно кнопку не нажимайте.", reply_to=msg.get("message_id"))
    try:
        if data == "xpub_t" and p["platform"] == "threads":
            link = threads_publish(p["text"], p.get("tag", ""), p.get("photos") or [])
            where = "Threads"
        elif data == "xpub_ig" and p["platform"] == "instagram":
            link = ig_publish_post(p["text"], p.get("photos") or [], p.get("tags", ""))
            where = "Instagram"
        elif data == "xpub_igs" and p["platform"] == "instagram_story":
            link = ig_publish_stories(p.get("photos") or [])
            where = "Instagram Stories"
        elif data.startswith("mc:") and p["platform"] == "max":
            link = max_publish(data[3:], p["text"], p.get("photos") or [])
            where = "MAX"
        elif data.startswith("pb:") and p["platform"] == "pinterest":
            link = pin_publish(data[3:], p["title"], p["desc"], p["alt"], p["photos"])
            where = "Pinterest" + (" (sandbox — пин виден только вам)" if "sandbox" in PIN_API else "")
        else:
            status_end(chat_id, smid)
            return
        PREVIEWS.pop(key, None)
        status_end(chat_id, smid)
        send(chat_id, f"✅ Опубликовано в {where}" + (f"\n{link}" if link else ""), reply_to=msg.get("message_id"))
        log(f"Кросспост в {where}: {link}")
    except Exception as e:
        status_end(chat_id, smid)
        try:
            tg("editMessageReplyMarkup", chat_id=chat_id, message_id=msg["message_id"], reply_markup=preview_buttons(p))
        except Exception:
            pass
        send(chat_id, f"❌ Не получилось опубликовать: {htmlmod.escape(str(e)[:400])}", reply_to=msg.get("message_id"))


PREVIEW_EDIT_PROMPT = "✍️ Напишите ответом, что поправить в превью, или пришлите готовый текст целиком"


def preview_for_reply(chat_id, reply):
    """Если автор ответила на превью или на подсказку «✍️ Править» — возвращает (key, p)."""
    text = reply.get("caption") or reply.get("text") or ""
    if not reply.get("from", {}).get("is_bot"):
        return None, None
    if text.startswith(PREVIEW_EDIT_PROMPT):
        m = re.search(r"превью #(\d+)", text)
        key = (chat_id, int(m.group(1))) if m else None
        return key, PREVIEWS.get(key) if key else None
    if text.startswith(("🧵 Превью", "📌 Превью", "💬 Превью", "📷 Превью", "📱 Превью")):
        key = (chat_id, reply.get("message_id"))
        return key, PREVIEWS.get(key) or preview_from_message(reply)
    return None, None


def handle_preview_reply(chat_id, reply, group, notes):
    """Ответ на превью: фото — заменяем фото превью; текст — правим превью. True, если обработано."""
    key, p = preview_for_reply(chat_id, reply)
    if key is None:
        return False
    if not p:
        send(chat_id, "Не нашла это превью после перезапуска — ответьте текстом прямо на сообщение превью.")
        return True
    photos = [m["photo"][-1]["file_id"] for m in group if "photo" in m]
    photos += [m["document"]["file_id"] for m in group if m.get("document", {}).get("mime_type", "").startswith("image/")]
    if photos:
        p = {**p, "photos": photos[:MAX_POST_PHOTOS]}
    if notes:
        status_id = None
        try:
            status_id = tg("sendMessage", chat_id=chat_id, text="✏️ Правлю превью…",
                           reply_parameters={"message_id": group[0]["message_id"], "allow_sending_without_reply": True})["message_id"]
        except Exception:
            pass
        try:
            tg("sendChatAction", chat_id=chat_id, action="typing")
            p = edit_preview(p, notes)
        except Exception as e:
            drop_status(chat_id, status_id)
            send(chat_id, f"❌ Не получилось поправить превью: {htmlmod.escape(str(e)[:300])}")
            return True
        drop_status(chat_id, status_id)
    elif not photos:
        return False
    send_preview(chat_id, p, reply_to=group[0]["message_id"])
    return True


def ask_choice(chat_id, group, reply_to, has_photo):
    """Новое сообщение автора: спрашиваем, генерировать пост или публиковать как есть."""
    markup = {"inline_keyboard": [[{"text": "✨ Сгенерировать пост", "callback_data": "ch_gen"},
                                   {"text": "📤 Опубликовать как есть", "callback_data": "ch_pub"}]]}
    mid = send(chat_id, CHOICE_TEXT, reply_to=reply_to, markup=markup)
    PENDING[(chat_id, mid)] = group
    remember_photos(chat_id, mid, group_photos(group))
    track_album(group, chat_id, mid)


def group_from_state(chat_id, msg):
    """Если бот перезапустился и PENDING потерян — собираем сообщения автора из reply_to и сохранённых фото."""
    src = msg.get("reply_to_message")
    if not src:
        return None
    photos = POST_PHOTOS.get((chat_id, msg.get("message_id"))) or []
    first = dict(src)
    for k in ("photo", "document"):
        first.pop(k, None)
    group = []
    for i, fid in enumerate(photos):
        m = dict(first) if i == 0 else {"chat": src.get("chat"), "message_id": src.get("message_id"), "from": src.get("from")}
        m["photo"] = [{"file_id": fid}]
        group.append(m)
    return group or [src]


def handle_choice_callback(cq, chat_id, msg, data):
    def answer(text=None):
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], **({"text": text} if text else {}))
        except Exception:
            pass

    group = PENDING.pop((chat_id, msg.get("message_id")), None) or group_from_state(chat_id, msg)
    if not group:
        answer("Не нашла исходное сообщение — пришлите пост ещё раз")
        return
    answer("Генерирую…" if data == "ch_gen" else "Готовлю публикацию…")
    try:
        tg("deleteMessage", chat_id=chat_id, message_id=msg["message_id"])
    except Exception:
        pass
    if data == "ch_gen":
        handle(group, force_gen=True)
    else:
        handle_ready_post(chat_id, group, group[0]["message_id"])


def ready_buttons():
    row1, row2 = [], []
    if THREADS_ON:
        row1.append({"text": "🧵 Threads", "callback_data": "xp_threads"})  # Threads: превью с адаптацией текста под его формат
    if IG_ON:
        row1.append({"text": "📷 Instagram", "callback_data": "rp_ig"})
        row1.append({"text": "📱 Stories", "callback_data": "rp_igs"})
    if MAX_ON:
        row2.append({"text": "💬 MAX", "callback_data": "rp_max"})
    if PIN_ON:
        row2.append({"text": "📌 Pinterest", "callback_data": "rp_pin"})
    rows = [r for r in (row1, row2) if r]
    if IG_ON and MAX_ON:
        rows.append([{"text": "🚀 Опубликовать в Instagram и MAX", "callback_data": "rp_all"}])
    return {"inline_keyboard": rows}


def handle_ready_post(chat_id, group, reply_to):
    """Готовый пост от автора: показываем его же текстом с кнопками сетей, публикуем без правок."""
    src = next((m for m in group if (m.get("caption") or m.get("text"))), None)
    html = ""
    if src:
        html = tg_entities_to_html(src.get("caption") or src.get("text"), src.get("caption_entities") or src.get("entities"))
    photos = group_photos(group)
    if not html.strip() and not photos:
        send(chat_id, "Не нашла ни текста, ни фото — пришлите пост ещё раз.")
        return
    markup = ready_buttons()
    if not markup["inline_keyboard"]:
        send(chat_id, "Ни одна сеть не подключена — нет секретов кросспостинга.")
        return
    mid = send(chat_id, html if html.strip() else READY_NOTEXT, reply_to=reply_to, markup=markup)
    remember_photos(chat_id, mid, photos)
    track_album(group, chat_id, mid)
    send(chat_id, f"⬆️ Выберите сеть (Threads — сначала покажу превью с адаптацией текста) или «Опубликовать в Instagram и MAX». Текст уйдёт ровно таким, как вы прислали, фото: {len(photos)}. "
                  "Можно нажать несколько кнопок подряд.", reply_to=mid)


def publish_ready(target, html, plain, photos):
    """Публикация готового поста без изменений. Если не помещается в лимит сети — ошибка, текст не трогаем."""
    if target == "th":
        if not THREADS_ON:
            raise RuntimeError("Threads не подключён")
        if threads_len(plain) > THREADS_LIMIT:
            raise RuntimeError(f"текст длиннее лимита Threads ({THREADS_LIMIT} символов, эмодзи считаются как 4)")
        return "Threads", threads_publish(plain, "", photos)
    if target == "ig":
        if not IG_ON:
            raise RuntimeError("Instagram не подключён")
        if len(plain) > IG_CAPTION_LIMIT:
            raise RuntimeError(f"текст длиннее лимита подписи Instagram ({IG_CAPTION_LIMIT} символов)")
        return "Instagram", ig_publish_post(plain, photos, "")
    if target == "igs":
        if not IG_ON:
            raise RuntimeError("Instagram не подключён")
        return "Instagram Stories", ig_publish_stories(photos)
    if target == "max":
        if not MAX_ON:
            raise RuntimeError("MAX не подключён")
        if not MAX_CHAT:
            raise RuntimeError("не задана переменная MAX_CHAT_ID — бот не знает, в какой канал MAX публиковать")
        return "MAX", max_publish(MAX_CHAT, html, photos)
    if target == "pin":
        if not PIN_ON:
            raise RuntimeError("Pinterest не подключён")
        if not PIN_BOARD:
            raise RuntimeError("не задана переменная PINTEREST_BOARD_ID")
        if not photos:
            raise RuntimeError("для пина нужно фото")
        title = plain.split("\n", 1)[0].strip()
        if not title or len(title) > 100:
            raise RuntimeError("для Pinterest первая строка поста — заголовок, он должен быть от 1 до 100 символов")
        if len(plain) > 500:
            raise RuntimeError("текст длиннее лимита описания Pinterest (500 символов)")
        return "Pinterest" + (" (sandbox — пин виден только вам)" if "sandbox" in PIN_API else ""), \
            pin_publish(PIN_BOARD, title, plain, title[:500], photos)
    raise RuntimeError("неизвестная кнопка")


def status_start(chat_id, text, reply_to=None):
    """Сообщение «⏳ Публикую…» сразу после нажатия — чтобы было видно, что публикация началась."""
    try:
        return send(chat_id, text, reply_to=reply_to)
    except Exception:
        return None


def status_end(chat_id, mid):
    if mid:
        try:
            tg("deleteMessage", chat_id=chat_id, message_id=mid)
        except Exception:
            pass


def handle_ready_callback(cq, chat_id, msg, data):
    try:
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Публикую…")
    except Exception:
        pass
    html = tg_entities_to_html(msg.get("text"), msg.get("entities"))
    if html.startswith(READY_NOTEXT):
        html = ""
    plain = html_to_plain(html)
    photos = photos_for_post(chat_id, msg)
    if not plain and not photos:
        send(chat_id, "❌ Не нашла текст и фото этого поста — пришлите его заново.")
        return
    if data == "rp_all":
        smid = status_start(chat_id, "⏳ Публикую в Instagram и MAX… Это займёт около минуты, повторно кнопку не нажимайте.",
                            reply_to=msg.get("message_id"))
        names = {"ig": ("Instagram", IG_ON), "max": ("MAX", MAX_ON)}  # Threads и Pinterest требуют адаптации текста — отдельными кнопками
        lines = []
        for t, (name, on) in names.items():
            if not on:
                continue
            if (chat_id, msg.get("message_id"), t) in PUBLISHED:
                lines.append(f"↩️ {name}: уже опубликовано, пропустила")
                continue
            try:
                where, link = publish_ready(t, html, plain, photos)
                PUBLISHED[(chat_id, msg.get("message_id"), t)] = link
                lines.append(f"✅ {where}" + (f": {link}" if link else ""))
                log(f"Свой пост (везде) в {where}: {link}")
            except Exception as e:
                lines.append(f"❌ {name}: {htmlmod.escape(str(e)[:300])}")
                log(f"Свой пост (везде): {name} не удалось: {e}")
        status_end(chat_id, smid)
        send(chat_id, "Итог публикации:\n" + "\n".join(lines), reply_to=msg.get("message_id"))
        return
    pkey = (chat_id, msg.get("message_id"), data[3:])
    if pkey in PUBLISHED:
        send(chat_id, "↩️ Этот пост уже опубликован в эту сеть, дубль не делаю." + (f"\n{PUBLISHED[pkey]}" if PUBLISHED[pkey] else ""),
             reply_to=msg.get("message_id"))
        return
    smid = status_start(chat_id, "⏳ Публикую… Это может занять до минуты, повторно кнопку не нажимайте.", reply_to=msg.get("message_id"))
    try:
        where, link = publish_ready(data[3:], html, plain, photos)
        PUBLISHED[pkey] = link
        status_end(chat_id, smid)
        send(chat_id, f"✅ Опубликовано в {where}" + (f"\n{link}" if link else ""), reply_to=msg.get("message_id"))
        log(f"Свой пост в {where}: {link}")
    except Exception as e:
        status_end(chat_id, smid)
        send(chat_id, f"❌ Не получилось опубликовать: {htmlmod.escape(str(e)[:400])}", reply_to=msg.get("message_id"))


def handle_callback(cq):
    """Нажатие на инлайн-кнопку под постом (стили правки, «Ещё вариант», «Свой вариант»)."""
    user_id = str(cq.get("from", {}).get("id", ""))
    msg = cq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    data = cq.get("data", "")
    if not chat_id:
        return
    if user_id not in ALLOWED:
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"], text="Доступ закрыт", show_alert=True)
        except Exception:
            pass
        return
    if data.startswith("ch_"):
        handle_choice_callback(cq, chat_id, msg, data)
        return
    if data.startswith("rp_"):
        handle_ready_callback(cq, chat_id, msg, data)
        return
    if data.startswith(("xp_", "xpub_", "pb:", "mc:")):
        handle_crosspost_callback(cq, chat_id, msg, data)
        return
    if data == "ei_custom":  # просим пользователя написать своё пожелание ответом на пост
        try:
            tg("answerCallbackQuery", callback_query_id=cq["id"])
        except Exception:
            pass
        try:
            tg("sendMessage", chat_id=chat_id, text=CUSTOM_PROMPT,
               reply_parameters={"message_id": msg.get("message_id"), "allow_sending_without_reply": True},
               reply_markup={"force_reply": True, "input_field_placeholder": "Что поправить?"})
        except Exception:
            pass
        return
    try:
        tg("answerCallbackQuery", callback_query_id=cq["id"], text="Переписываю…")
    except Exception:
        pass
    original = tg_entities_to_html(msg.get("text"), msg.get("entities"))
    if not original.strip():
        return
    if data == "ei_more":
        instruction = "Напиши ещё один вариант этого же поста: другой заголовок и ракурс подачи, но те же факты и тот же стиль канала."
        search = False
    else:
        instruction = f"Перепиши его в стиле канала: {EDIT_INSTRUCTIONS.get(data, 'поправь его')}."
        search = data == "ei_detailed"
    try:
        tg("sendChatAction", chat_id=chat_id, action="typing")
        content = [{"type": "text", "text": f"Вот пост:\n\n{original}\n\n{instruction}"}]
        new_post = ask_claude(content, search=search)
    except Exception as e:
        send(chat_id, f"❌ Не получилось переписать: {str(e)[:300]}", reply_to=msg.get("message_id"))
        return
    new_post = new_post.replace("<post>", "").replace("</post>", "").strip()
    if new_post:
        new_id = send(chat_id, new_post, reply_to=msg.get("message_id"), buttons=True)
        remember_photos(chat_id, new_id, photos_for_post(chat_id, msg))


def handle(group, force_gen=False):
    """group - список сообщений (альбом = несколько сообщений с общим media_group_id)."""
    first = group[0]
    chat_id = first["chat"]["id"]
    user_id = str(first.get("from", {}).get("id", ""))
    notes = "\n".join(m.get("caption") or m.get("text") or "" for m in group).strip()

    if not ALLOWED and user_id and not os.environ.get("GITHUB_ACTIONS"):  # первый, кто написал боту, становится владельцем
        ALLOWED.add(user_id)
        OWNER_FILE.write_text(user_id)
        send(chat_id, "Вы назначены владельцем бота ✅")
    if user_id not in ALLOWED:
        send(chat_id, f"Доступ закрыт. Ваш ID: <code>{user_id}</code>\nВладелец может добавить его в config.txt (ALLOWED_USER_IDS).")
        return
    if notes.startswith("/start") or notes.startswith("/help"):
        send(chat_id, HELP, markup={"remove_keyboard": True})
        return
    if not force_gen and first.get("media_group_id") and add_late_album_photos(chat_id, group):
        return

    style_doc = next(
        (m["document"] for m in group if "document" in m and not m["document"].get("mime_type", "").startswith("image/")),
        None,
    )
    if style_doc and (style_doc.get("file_name", "").lower().endswith(".json") or "/updatestyle" in notes.lower()):
        do_update_style(chat_id, style_doc, first["message_id"])
        return
    if notes.lower().startswith("/updatestyle"):
        send(chat_id, "Пришлите вместе с этой командой (или отдельно) файл result.json — экспорт истории канала из Telegram Desktop.")
        return

    reply = first.get("reply_to_message")
    if reply and handle_preview_reply(chat_id, reply, group, notes):
        return
    if reply and (reply.get("text") or "").startswith(CUSTOM_PROMPT) and reply.get("reply_to_message"):
        reply = reply["reply_to_message"]  # ответ на подсказку «✍️ Свой вариант» — берём исходный пост
    is_edit = bool(reply and reply.get("from", {}).get("is_bot") and not any("photo" in m for m in group))
    has_photo = any("photo" in m or m.get("document", {}).get("mime_type", "").startswith("image/") for m in group)
    if not is_edit and not force_gen and (has_photo or notes):
        ask_choice(chat_id, group, first["message_id"], has_photo)
        return
    if is_edit:
        status_text = "✏️ Переписываю пост…"
    elif has_photo:
        n = sum(1 for m in group if "photo" in m or "document" in m)
        status_text = ("📸 Фото получено" if n == 1 else f"📸 Получено фото: {n}") + ". Ищу информацию и пишу пост, это займёт до минуты…"
    else:
        status_text = "⏳ Ищу информацию и пишу пост, это займёт до минуты…"
    status_id = None
    if is_edit or has_photo or notes:
        try:
            status_id = tg("sendMessage", chat_id=chat_id, text=status_text,
                           reply_parameters={"message_id": first["message_id"], "allow_sending_without_reply": True})["message_id"]
        except Exception:
            pass
    photos = []
    try:
        if is_edit:
            photos = photos_for_post(chat_id, reply)
            original = tg_entities_to_html(reply.get("text"), reply.get("entities"))
            content = [{"type": "text", "text": f"Вот пост:\n\n{original}\n\nПерепиши его в стиле канала с учётом пожелания автора: {notes}\n\nЕсли автор дописала факты — используй их."}]
        else:
            photos = [m["photo"][-1]["file_id"] for m in group if "photo" in m]
            photos += [m["document"]["file_id"] for m in group if m.get("document", {}).get("mime_type", "").startswith("image/")]
            photos = photos[:MAX_POST_PHOTOS]  # все фото — для кросспостинга; Claude смотрит первые MAX_IMAGES
            if not photos and not notes:
                drop_status(chat_id, status_id)
                send(chat_id, HELP)
                return
            content = []
            for fid in photos[:MAX_IMAGES]:
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": download_photo(fid)}})
            task = "Напиши пост для канала по этим фото." + (f"\n\nЗаметки автора:\n{notes}" if notes else "\n\nЗаметок нет — опирайся на фото.")
            task += ("\n\nЕсли в заметках автора явно не указана рубрика (книга, косметика/уход, парфюм, "
                     "ресторан/еда, мероприятие, бокс/подарок, акция, лайфстайл) — определи её сама по содержанию "
                     "фото (обложка, упаковка, вывеска, интерьер и т.п.) и пиши строго по правилам этой рубрики из style.md.")
            if VARIANTS > 1:
                task += (f"\n\nСделай {VARIANTS} разных варианта подачи этого поста: разный заголовок и ракурс "
                          "изложения, но одни и те же факты и тот же стиль канала. Раздели варианты строкой "
                          f"{VARIANT_SEP} (каждый вариант — самостоятельный пост, без слова «вариант» внутри текста). "
                          "Если нужна уточняющая строка NOTE — напиши её один раз в самом конце, после последнего варианта.")
            content.append({"type": "text", "text": task})

        tg("sendChatAction", chat_id=chat_id, action="typing")
        post = ask_claude(content)
    except Exception as e:
        drop_status(chat_id, status_id)
        send(chat_id, f"❌ Не получилось сгенерировать пост: {str(e)[:300]}\nПопробуйте отправить ещё раз.")
        raise
    drop_status(chat_id, status_id)
    note = ""
    if "NOTE:" in post:
        post, note = post.split("NOTE:", 1)
        post, note = post.strip(), note.strip()
    variants = [p.replace("<post>", "").replace("</post>", "").strip() for p in post.split(VARIANT_SEP)]
    variants = [v for v in variants if v]
    if not variants:
        variants = [post.strip()]
    if len(variants) > 1:
        for i, v in enumerate(variants, 1):
            mid = send(chat_id, f"<b>Вариант {i}</b>\n\n{v}", reply_to=first["message_id"], buttons=True)
            remember_photos(chat_id, mid, photos)
    else:
        mid = send(chat_id, variants[0], reply_to=first["message_id"], buttons=True)
        remember_photos(chat_id, mid, photos)
    if note:
        send(chat_id, "💡 " + note)


def process(updates):
    if any(u.get("message", {}).get("media_group_id") for u in updates):
        for _ in range(6):  # даём альбому догрузиться: ждём, пока 2 с подряд не придёт новых фото (не дольше ~12 с)
            time.sleep(2)
            more = tg("getUpdates", offset=updates[-1]["update_id"] + 1, timeout=0, allowed_updates=["message", "callback_query"])
            updates += more
            if not any(u.get("message", {}).get("media_group_id") for u in more):
                break
    groups, order = {}, []  # собираем альбомы вместе
    callbacks = []
    for u in updates:
        if u.get("callback_query"):
            callbacks.append(u["callback_query"])
            continue
        m = u.get("message")
        if not m:
            continue
        key = m.get("media_group_id") or f"single{u['update_id']}"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(m)
    offset = updates[-1]["update_id"] + 1
    tg("getUpdates", offset=offset, timeout=0)  # подтверждаем, чтобы не обработать дважды
    for cq in callbacks:
        try:
            handle_callback(cq)
            log(f"Обработан callback от {cq.get('from', {}).get('id')}: {cq.get('data')}")
        except Exception as e:
            log(f"Ошибка callback: {e}")
    for key in order:
        try:
            handle(groups[key])
            log(f"Обработано сообщение от {groups[key][0].get('from', {}).get('id')}")
        except Exception as e:
            log(f"Ошибка: {e}")
    return offset


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with open(HERE / "bot.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def main():
    import socket
    lock = socket.socket()
    try:  # защита от двойного запуска
        lock.bind(("127.0.0.1", 47651))
    except OSError:
        print("Бот уже запущен.")
        return
    if not ANTHROPIC_KEY:
        log("ВНИМАНИЕ: не указан ANTHROPIC_API_KEY в config.txt")
    (HERE / "bot.pid").write_text(str(os.getpid()))
    log("Бот запущен, жду сообщения...")
    log(f"Кросспостинг: Threads {'вкл' if THREADS_ON else 'выкл'}, Pinterest {'вкл' if PIN_ON else 'выкл'} ({PIN_API}), "
        f"MAX {'вкл' if MAX_ON else 'выкл'}, Instagram {'вкл' if IG_ON else 'выкл'}")
    if MAX_ON:
        max_check()
    if IG_ON:
        ig_check()
    threads_refresh_token()
    if THREADS_ON or PIN_ON or MAX_ON or IG_ON:
        load_photo_state()
    deadline = time.time() + POLL_SECONDS if POLL_SECONDS else None
    offset = None
    while deadline is None or time.time() < deadline:
        try:
            wait = 50 if deadline is None else max(0, min(25, int(deadline - time.time())))
            updates = tg("getUpdates", offset=offset, timeout=wait, allowed_updates=["message", "callback_query"])
            if updates:
                offset = process(updates)
        except Exception as e:  # нет интернета и т.п. — ждём и пробуем снова
            log(f"Сетевая ошибка: {e}")
            time.sleep(10)


if __name__ == "__main__":
    main()
