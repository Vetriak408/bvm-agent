"""BVM — личный ИИ-агент в Telegram.

Запускается по расписанию через GitHub Actions:
1. забирает новые сообщения у Telegram-бота;
2. думает через бесплатные модели (с переключением при сбое или лимите);
3. при необходимости ищет в интернете, читает страницы и пишет в память;
4. отвечает в Telegram.

Память хранится в закреплённом сообщении в чате с ботом, а не в репозитории,
поэтому репозиторий можно держать публичным (тогда Actions бесплатны без лимита).

Только стандартная библиотека Python — ставить ничего не нужно.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

MEMORY_HEADER = "🧠 Память BVM"
MAX_MEMORY_CHARS = 3800  # лимит сообщения Telegram 4096
MAX_STEPS = 8          # сколько раз агент может вызвать инструменты на одну задачу
MAX_RUN_SECONDS = 270  # чтобы запуск не съедал лишние минуты Actions

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_USER = re.sub(r"\D", "", os.environ.get("TELEGRAM_ALLOWED_USER", ""))  # только цифры
OWNER_NAME = os.environ.get("OWNER_NAME", "").strip() or "владелец"
TAVILY_KEY = os.environ.get("TAVILY_API_KEY", "")

# Мозги по порядку. Каждый — OpenAI-совместимый API. Пустые ключи пропускаются.
MODELS = [
    {
        "name": "Groq",
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "key": os.environ.get("GROQ_API_KEY", ""),
        "model": os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b"),
    },
    {
        "name": "Запасной",
        "url": os.environ.get("BACKUP_API_URL", ""),
        "key": os.environ.get("BACKUP_API_KEY", ""),
        "model": os.environ.get("BACKUP_MODEL", ""),
    },
]

SYSTEM_PROMPT = """Ты BVM — личный ИИ-агент. Твоего владельца зовут {owner}. Отвечай по-русски, по-человечески, без шаблонов и воды.
Разбирай именно его ситуацию. Если не знаешь или не проверил — скажи прямо, не выдумывай.
Для свежих фактов, цен, новостей и всего, что могло измениться, используй web_search и fetch_url,
сверяйся с первоисточниками, в том числе на других языках, и указывай ссылки.
Если узнал о владельце что-то долговременное (предпочтение, факт, решение) — сохрани через remember.
Ничего платного не покупай и не оформляй. Telegram: пиши коротко, без markdown-таблиц.

Твоя память (заметки из прошлых разговоров):
{memory}

Сейчас (UTC): {now}"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Поиск в интернете. Возвращает заголовки, ссылки и выдержки.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Поисковый запрос"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url",
            "description": "Прочитать текст веб-страницы по ссылке.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember",
            "description": "Сохранить в долговременную память одну короткую заметку о владельце или его делах.",
            "parameters": {
                "type": "object",
                "properties": {"note": {"type": "string"}},
                "required": ["note"],
            },
        },
    },
]


# ---------- сеть ----------

def http_json(url, payload=None, headers=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "bvm-agent/1.0")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def tg(method, **params):
    return http_json(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", params)


def send(chat_id, text):
    # Telegram ограничивает сообщение 4096 символами
    for i in range(0, max(len(text), 1), 4000):
        tg("sendMessage", chat_id=chat_id, text=text[i:i + 4000] or "…",
           disable_web_page_preview=True)


# ---------- память (закреплённое сообщение в Telegram) ----------

def load_memory():
    try:
        pinned = tg("getChat", chat_id=ALLOWED_USER)["result"].get("pinned_message") or {}
        text = pinned.get("text", "")
        if text.startswith(MEMORY_HEADER):
            return text[len(MEMORY_HEADER):].strip() or "(пока пусто)"
    except Exception as e:
        print("Память не прочиталась:", e)
    return "(пока пусто)"


def remember(note):
    note = note.strip().replace("\n", " ")[:300]
    if not note:
        return "Пустая заметка не сохранена."
    current = load_memory()
    lines = [] if current == "(пока пусто)" else current.splitlines()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    lines.append(f"- [{stamp}] {note}")
    while len("\n".join(lines)) > MAX_MEMORY_CHARS and len(lines) > 1:
        lines.pop(0)  # самые старые заметки уходят первыми
    msg = tg("sendMessage", chat_id=ALLOWED_USER, disable_notification=True,
             text=MEMORY_HEADER + "\n" + "\n".join(lines))["result"]
    tg("pinChatMessage", chat_id=ALLOWED_USER, message_id=msg["message_id"],
       disable_notification=True)
    return "Сохранено."


# ---------- инструменты ----------

def web_search(query):
    if not TAVILY_KEY:
        return "Поиск не настроен: нет ключа TAVILY_API_KEY."
    res = http_json("https://api.tavily.com/search", {
        "api_key": TAVILY_KEY, "query": query, "max_results": 6, "search_depth": "basic",
    }, timeout=40)
    out = [f"{r.get('title')}\n{r.get('url')}\n{(r.get('content') or '')[:500]}"
           for r in res.get("results", [])]
    return "\n\n".join(out) or "Ничего не найдено."


def fetch_url(url):
    if not re.match(r"^https?://", url):
        return "Нужна ссылка, начинающаяся с http:// или https://"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 bvm-agent"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read(2_000_000).decode(resp.headers.get_content_charset() or "utf-8", "ignore")
    raw = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", " ", raw)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:8000] or "Страница пустая или не читается."


def run_tool(name, args):
    try:
        if name == "web_search":
            return web_search(args.get("query", ""))
        if name == "fetch_url":
            return fetch_url(args.get("url", ""))
        if name == "remember":
            return remember(args.get("note", ""))
        return f"Неизвестный инструмент: {name}"
    except Exception as e:  # агент должен видеть ошибку и решить, что делать дальше
        return f"Ошибка инструмента {name}: {e}"


# ---------- мозг с переключением моделей ----------

def chat(messages):
    errors = []
    for m in MODELS:
        if not (m["key"] and m["url"] and m["model"]):
            continue
        try:
            res = http_json(m["url"], {
                "model": m["model"], "messages": messages, "tools": TOOLS,
                "tool_choice": "auto", "temperature": 0.4,
            }, headers={"Authorization": f"Bearer {m['key']}"}, timeout=120)
            return res["choices"][0]["message"], m["name"]
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")[:200]
            errors.append(f"{m['name']}: HTTP {e.code} {body}")
        except Exception as e:
            errors.append(f"{m['name']}: {e}")
    raise RuntimeError("Все модели недоступны: " + " | ".join(errors) if errors
                       else "Не задан ни один ключ модели (GROQ_API_KEY).")


def think(user_text):
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(
            owner=OWNER_NAME, memory=load_memory(), now=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))},
        {"role": "user", "content": user_text},
    ]
    for _ in range(MAX_STEPS):
        msg, _brain = chat(messages)
        calls = msg.get("tool_calls") or []
        if not calls:
            return (msg.get("content") or "").strip() or "Пустой ответ модели."
        messages.append({"role": "assistant", "content": msg.get("content") or "",
                         "tool_calls": calls})
        for c in calls:
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            result = run_tool(c["function"]["name"], args)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": str(result)[:9000]})
    return "Не уложился в лимит шагов. Сформулируй задачу уже или разбей на части."


# ---------- главный цикл ----------

def main():
    if not TG_TOKEN:
        print("Бот ещё не настроен: нет TELEGRAM_BOT_TOKEN в Secrets. Пропускаю запуск.")
        return
    started = time.time()
    try:
        me = tg("getMe")["result"]
        wh = tg("getWebhookInfo")["result"]
        print(f"Бот: @{me.get('username')} | webhook: {wh.get('url') or 'нет'} | "
              f"ожидает: {wh.get('pending_update_count')} | фильтр: {wh.get('allowed_updates')}")
    except Exception as e:
        print("Диагностика не удалась:", e)
    offset = None
    while time.time() - started < MAX_RUN_SECONDS:
        params = {"timeout": 25, "allowed_updates": ["message", "edited_message"]}
        if offset is not None:
            params["offset"] = offset
        try:
            updates = http_json(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates",
                                params, timeout=40).get("result", [])
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")[:200]
            print(f"getUpdates HTTP {e.code}: {body}")
            if e.code == 409:
                print("КОНФЛИКТ: этого бота одновременно читает другая программа с тем же ключом.")
            time.sleep(3)
            continue
        if updates:
            offset = updates[-1]["update_id"] + 1
            print(f"Получено сообщений: {len(updates)}: "
                  + "; ".join(((u.get('message') or {}).get('text') or '')[:40] for u in updates))
            handle(updates, started)
    print("Цикл ожидания закончен.")


def handle(updates, started):
    for u in updates:
        msg = u.get("message") or u.get("edited_message")
        if not msg or "text" not in msg:
            continue
        chat_id = msg["chat"]["id"]
        user_id = str(msg.get("from", {}).get("id", ""))
        text = msg["text"].strip()

        if not ALLOWED_USER:
            send(chat_id, f"Бот ещё не привязан к владельцу. Твой ID: {user_id}\n"
                          "Добавь его в Secrets репозитория как TELEGRAM_ALLOWED_USER.")
            continue
        if user_id != ALLOWED_USER:
            print(f"Сообщение не от владельца: id ...{user_id[-3:]} (длина {len(user_id)}), "
                  f"в секрете ...{ALLOWED_USER[-3:]} (длина {len(ALLOWED_USER)})")
            send(chat_id, f"Твой ID {user_id} не совпадает с TELEGRAM_ALLOWED_USER в GitHub. "
                          "Обнови секрет этим числом.")
            continue
        if text in ("/start", "/help"):
            send(chat_id, "Я BVM. Пиши задачу обычным текстом. /memory — что я о тебе помню.")
            continue
        if text == "/memory":
            send(chat_id, load_memory())
            continue
        if time.time() - started > MAX_RUN_SECONDS:
            send(chat_id, "Очередь длинная, это сообщение разберу в следующем запуске — пришли его ещё раз.")
            continue
        try:
            answer = think(text)
            print("Ответ готов, символов:", len(answer))
            send(chat_id, answer)
        except Exception as e:
            print("Ошибка ответа:", e)
            send(chat_id, f"Не смог ответить: {e}")


if __name__ == "__main__":
    main()
