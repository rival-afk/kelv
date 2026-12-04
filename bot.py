#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
kelv — ежедневный наставник по разработке rival-afk/noxc.

Поток:
  1) ежедневное напоминание: задача дня из плана + ТОЛЬКО нужные файлы (document'ами);
  2) ученик присылает файл (document с caption = путь) или задаёт вопрос;
  3) вопрос ->answers через Polza (дешёвая модель); файл -> LLM ревьюит ТОЛЬКО delta;
  4) вердикт ОК -> бот пушит изменения в GitHub через REST Data API (git не нужен),
     НЕ ОК -> объяснение, без пуша.

Граф проекта (модули + use crate::) и выбор файлов строятся ЧИСТЫМ КОДОМ, без LLM.
Бюджет: BUDGET_RUB=200, стоимость берётся из usage.cost_rub ответа Polza.
Только stdlib. Состояние — SQLite. Репо просто клонируется в ./repo через GitHub API.
"""

import base64
import difflib
import html
import io
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import traceback
import zipfile
import urllib.request
import urllib.error
from datetime import datetime, date, timedelta

try:
    from banners import banner_bytes
except ImportError:  # баннеры необязательны: бот работает и без ассетов
    banner_bytes = None

# ---------------- DoH fallback (у телефона сломан UDP/53) ----------------
_orig_getaddrinfo = socket.getaddrinfo
_doh_cache, _doh_lock = {}, __import__("threading").Lock()
_IPV4_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

def _doh_lookup(host):
    host = host.rstrip(".").lower()
    with _doh_lock:
        if host in _doh_cache:
            return _doh_cache[host]
    ips = []
    for ep in ("https://1.1.1.1/dns-query", "https://8.8.8.8/resolve"):
        try:
            req = urllib.request.Request(f"{ep}?name={host}&type=A", headers={"accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=6) as r:
                data = json.loads(r.read().decode())
            ips = [a["data"] for a in data.get("Answer", []) if a.get("type") == 1]
            if ips:
                break
        except Exception:
            continue
    with _doh_lock:
        _doh_cache[host] = ips
    return ips

def _patched_getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=0, flags=0):
    if isinstance(host, str) and not _IPV4_RE.match(host) and host != "localhost":
        try:
            return _orig_getaddrinfo(host, port, family, type, proto, flags)
        except Exception:
            ips = _doh_lookup(host)
            out = [(socket.AF_INET, type or socket.SOCK_STREAM, proto or 6, "", (ip, port)) for ip in ips]
            if out:
                return out
            raise
    return _orig_getaddrinfo(host, port, family, type, proto, flags)

socket.getaddrinfo = _patched_getaddrinfo

# ---------------- форматирование (без визуального шума) ----------------
_EMOJI_RE = re.compile("[\U0001f000-\U0001faff\u2600-\u27bf\u2300-\u23ff\u2b00-\u2bff\ufe0f]")

def strip_emoji(text):
    return _EMOJI_RE.sub("", str(text or ""))

def esc(text):
    return html.escape(str(text or ""), quote=False)

def clean_html(text):
    """LLM-текст -> безопасный HTML: без эмодзи, с <code>/<pre> вместо backticks."""
    t = strip_emoji(text or "")
    t = html.escape(t, quote=False)
    t = re.sub(r"```[a-zA-Z0-9]*\n?(.*?)```", lambda m: "<pre>" + m.group(1).strip() + "</pre>", t, flags=re.S)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    # Telegram HTML не понимает **markdown**, переводим в <b>
    t = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"__([^_\n]+)__", r"<b>\1</b>", t)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    return t

def kb(rows):
    return {"inline_keyboard": rows}

def btn(text, data):
    return {"text": text, "callback_data": data}


# ---------------- конфиг ----------------
BOT_TOKEN   = os.environ.get("BOT_TOKEN", "").strip()
POLZA_API   = os.environ.get("POLZA_API", "").strip() or os.environ.get("POLZA_AI_API_KEY", "").strip()
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_USER  = os.environ.get("GITHUB_USER", "rival-afk").strip()
GITHUB_REPO  = os.environ.get("GITHUB_REPO", "noxc").strip()
BRANCH       = os.environ.get("BRANCH", "master").strip()
FULL_REPO    = f"{GITHUB_USER}/{GITHUB_REPO}"

BASE_DIR     = os.path.dirname(os.path.abspath(__file__))
REPO_DIR     = os.environ.get("REPO_DIR", os.path.join(BASE_DIR, "repo"))
DB_PATH      = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "noxc.db"))
PLAN_START   = os.environ.get("PLAN_START", "2026-11-27")
BUDGET_RUB   = float(os.environ.get("BUDGET_RUB", "200"))
SKIPS_LIMIT  = int(os.environ.get("SKIPS_LIMIT", "3"))
POLZA_MODEL  = os.environ.get("POLZA_MODEL", "mistralai/mistral-nemo")
POLZA_URL    = os.environ.get("POLZA_URL", "https://polza.ai/api/v1/chat/completions")
# запасной расчёт, если API не вернёт cost_rub (₽ за 1M)
PRICE_IN     = float(os.environ.get("PRICE_IN_PER_1M", "1.96"))
PRICE_OUT    = float(os.environ.get("PRICE_OUT_PER_1M", "2.56"))

TZ_OFFSET_H  = float(os.environ.get("TZ_OFFSET_H", "3"))
WEEKDAY_REMINDER = os.environ.get("WEEKDAY_REMINDER", "20:30")
WEEKEND_REMINDER = os.environ.get("WEEKEND_REMINDER", "12:00")
ALLOWED_USERNAME = os.environ.get("ALLOWED_USERNAME", "itz_rival").strip().lstrip("@").lower()
MAX_REVIEW_CHARS = int(os.environ.get("MAX_REVIEW_CHARS", "9000"))
MAX_REPLY_TOKENS = int(os.environ.get("MAX_REPLY_TOKENS", "1200"))
TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ---------------- 30-дневный план по noxc ----------------
# (день, тема, задача, файлы) — файлы подбираются кодом, не LLM
# Это не "30 дней до финала", а первые 30 шагов бесконечного плана.
# После 30-го дня бот продолжает планировать по вехам из /ft.
PLAN = [
 (1, "Пустая цепь", "Добавь BC::is_empty() -> bool и используй его в main; тест на пустую цепь.", ["src/blockchain.rs", "src/main.rs"]),
 (2, "Валидация транзакции", "Transaction::is_valid(): сумма > 0, sender != receiver; проверка в BC::add.", ["src/transaction.rs", "src/blockchain.rs"]),
 (3, "Тесты calc_hash", "Одинаковые входы = одинаковый хэш, разные = разные. Пришли utils.rs.", ["src/utils.rs", "src/transaction.rs"]),
 (4, "Ссылки вместо &Vec", "Замени &Vec<Transaction> на &[Transaction] в calc_hash и вызовах.", ["src/utils.rs", "src/block.rs", "src/blockchain.rs"]),
 (5, "Genesis-функция", "Вынеси genesis в отдельную функцию, убери повтор String::from.", ["src/block.rs", "src/blockchain.rs"]),
 (6, "Проверка цепи", "Добавь тест на разорванную цепь в is_valid.", ["src/blockchain.rs", "src/block.rs"]),
 (7, "Балансы", "Исправь self-transfer/отрицательные в get_balance.", ["src/blockchain.rs", "src/transaction.rs"]),
 (8, "Ошибки вместо println", "BC::add -> Result<(), String>; main печатает только Err.", ["src/blockchain.rs", "src/main.rs"]),
 (9, "Сериализация", "serde + derive на Transaction и Block.", ["Cargo.toml", "src/transaction.rs", "src/block.rs"]),
 (10,"chain.json", "save/load цепи в JSON — цепь переживает перезапуск.", ["src/blockchain.rs", "Cargo.toml"]),
 (11,"Атомарная запись", "Пиши JSON через temp-файл и rename.", ["src/blockchain.rs", "src/main.rs"]),
 (12,"Единый тип ошибки", "Замени разрозненные String на enum ChainError (без внешних зависимостей).", ["src/blockchain.rs", "src/main.rs"]),
 (13,"gRPC: контракт", "Опиши node.proto: GetChain / SendTransaction / GetBalance. Пришли Cargo.toml и main.rs.", ["Cargo.toml", "src/main.rs"]),
 (14,"gRPC: каркас", "Добавь tonic/prost и build.rs, подними сервер с пустыми методами.", ["Cargo.toml", "src/main.rs"]),
 (15,"gRPC: GetChain", "Отдай цепь через сервис, ядро не должно печать в stdout.", ["src/blockchain.rs", "src/main.rs"]),
 (16,"gRPC: SendTransaction", "Приём транзакции -> BC::add -> Result в статус ответа.", ["src/blockchain.rs", "src/main.rs"]),
 (17,"gRPC: GetBalance", "Баланс по адресу и валюте через сервис.", ["src/blockchain.rs", "src/main.rs"]),
 (18,"PoA: валидатор", "Проверяй, что validator есть в authorities, до создания блока.", ["src/blockchain.rs", "src/main.rs"]),
 (19,"PoA: ротация", "add_authority/remove_authority с защитой genesis.", ["src/blockchain.rs", "src/main.rs"]),
 (20,"PoA: очередь", "Один валидатор = один блок подряд; повторная подпись — ошибка.", ["src/blockchain.rs", "src/block.rs"]),
 (21,"TransactionType", "enum Transfer / CreateCurrency / AddValidator в Transaction.", ["src/transaction.rs", "src/blockchain.rs"]),
 (22,"Мультивалютность", "add_currency() и запрет неизвестных валют в add().", ["src/blockchain.rs", "src/transaction.rs"]),
 (23,"Голосование", "Голоса валидаторов за CreateCurrency/AddValidator, порог большинства.", ["src/blockchain.rs", "src/transaction.rs"]),
 (24,"P2P: транспорт", "TCP-соединение между нодами, обмен hello.", ["src/main.rs", "src/blockchain.rs"]),
 (25,"P2P: синхронизация", "При разнице цепей отправляй недостающие блоки.", ["src/blockchain.rs", "src/main.rs"]),
 (26,"P2P: рассылка", "Новый блок рассылается всем подключённым нодам.", ["src/blockchain.rs", "src/main.rs"]),
 (27,"Кошелёк: ключи", "Генерация ed25519-ключей и pubkey как адреса.", ["Cargo.toml", "src/transaction.rs"]),
 (28,"Кошелёк: подпись", "Подпись транзакции вместо простого sender-поля.", ["src/transaction.rs", "src/blockchain.rs"]),
 (29,"Кошелёк: проверка", "Проверка подписи в BC::add, отказ при подмене.", ["src/blockchain.rs", "src/transaction.rs"]),
 (30,"Интеграция", "Тест init -> add -> save -> load -> validate + fmt/clippy.", ["src/blockchain.rs", "src/main.rs"]),
]

WEEKDAYS_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

def now_local():
    return datetime.utcnow() + timedelta(hours=TZ_OFFSET_H)

def today_local():
    return now_local().date()

def base_day():
    try:
        return (today_local() - date.fromisoformat(PLAN_START)).days + 1
    except Exception:
        return 1

def plan_day():
    """Если день пропущен — task_day держит ту же задачу, пока её не закроют."""
    carry = get_setting("task_day")
    if carry not in (None, ""):
        try:
            return int(carry)
        except Exception:
            pass
    return base_day() + int(get_setting("day_offset", "0"))

FT_QUESTIONS = [
    "Что ты хочешь получить от noxc? Одной фразой (например: PoA-сеть для друзей с API).",
    "Какой следующий приоритет: сохранность (serde/chain.json), API (gRPC), PoA-правила, мультивалютность, P2P, подписи ed25519?",
    "Что точно НЕ делать? (PoW, Merkle, CLI, 30-дневный потолок — подтверди или добавь своё).",
    "Что уже сделано в ядре? Кратко (например: add -> Result, calc_hash в utils.rs).",
    "Сколько времени на фичу: ~60 мин в будни / ~120 в выходных?",
]
FT_STATE = {}  # chat_id -> {"mode": "ft"|"change", "step": n, "answers": [...]}

def _brief_list(key):
    raw = get_setting(key, "")
    if not raw:
        legacy = get_setting("ft:brief", "") if key == "ft:briefs" else ""
        return [{"date": "ранее", "text": legacy}] if legacy else []
    try:
        items = json.loads(raw)
        return items if isinstance(items, list) else []
    except Exception:
        return []

def _append_brief(key, text):
    items = _brief_list(key)
    items.append({"date": now_local().date().isoformat(), "text": text.strip()[:2000]})
    set_setting(key, json.dumps(items[-12:], ensure_ascii=False))

def project_brief():
    briefs = _brief_list("ft:briefs")
    if not briefs:
        return "PoA-сеть для друзей; без PoW/Merkle/CLI; приоритет — gRPC API."
    parts = ["Бриф по датам (последний важнее):"]
    for b in briefs:
        parts.append(f"- {b.get('date', '—')}: {b.get('text', '')}")
    changes = _brief_list("ft:changes")
    if changes:
        parts.append("Отдельные правки:")
        for ch in changes:
            parts.append(f"- {ch.get('date', '—')}: {ch.get('text', '')}")
    return "\n".join(parts)

def cancel_flow(chat_id):
    if chat_id in FT_STATE:
        del FT_STATE[chat_id]
        tg_html(chat_id, "Опрос отменён (/ft, /change). Старый бриф не тронут.")
    else:
        tg_html(chat_id, "Активного опроса нет.")

def ft_start(chat_id):
    FT_STATE[chat_id] = {"mode": "ft", "step": 0, "answers": []}
    tg_html(chat_id, "<b>/ft — дополнение брифа.</b>\nСтарые ответы сохраняются, новый добавится как апдейт с датой. "
            "Отмена: /cancel.\n\n1) " + FT_QUESTIONS[0])

def change_start(chat_id):
    FT_STATE[chat_id] = {"mode": "change", "step": 0, "answers": []}
    tg_html(chat_id, "<b>/change — одна конкретная правка.</b>\nНапиши, что изменить в проекте "
            "(например: перейти с tonic на axum, или заменить JSON на SQLite). Отмена: /cancel.")

def regenerate_day_from_brief(n):
    """Перепланировать день целиком по брифу, а не по статичной заготовке PLAN."""
    brief = project_brief()
    fallback = (n, "Новая веха по брифу",
                f"Выбери минимальную фичу на ~60 мин, исходя из брифа: {brief}",
                ["src/blockchain.rs", "Cargo.toml"])
    if budget_exhausted():
        with db() as c:
            c.execute("INSERT OR REPLACE INTO plan_days(day,title,task,files,ts) VALUES(?,?,?,?,?)",
                      (n, fallback[1], fallback[2], json.dumps(fallback[3]),
                       now_local().isoformat(timespec="seconds")))
        return day_entry(n)
    prompt = (f"День {n}. Проект noxc. Старую заготовку дня считать УСТАРЕВШЕЙ.\n"
              f"Главный источник истины — бриф и правки автора:\n{brief}\n\n"
              f"Граф проекта:\n{graph_brief()}\n"
              f"Дерево репо:\n{repo_tree(60)}\n\n"
              "Предложи ОДНУ следующую небольшую фичу, которая следует последним правкам. "
              "Если правка заменяет технологию (например JSON -> RocksDB), задача должна быть "
              "про новую технологию, а не про старую. "
              "Ответь строго тремя строками:\nНазвание: ...\nЗадача: ...\nФайлы: file.rs, file.rs")
    text, err = polza([{"role": "user", "content": prompt}], "plan", max_tokens=350)
    if err or not text:
        with db() as c:
            c.execute("INSERT OR REPLACE INTO plan_days(day,title,task,files,ts) VALUES(?,?,?,?,?)",
                      (n, fallback[1], fallback[2], json.dumps(fallback[3]),
                       now_local().isoformat(timespec="seconds")))
        return day_entry(n)
    def grab(key):
        m = re.search(rf"^{key}:\s*(.+)$", text, re.M | re.I)
        return m.group(1).strip()[:300] if m else ""
    title = grab("Название") or fallback[1]
    task = grab("Задача") or fallback[2]
    files = re.findall(r"[\w./-]+\.(?:rs|toml|proto|md|yml|rocksdb)", grab("Файлы"))
    files = files[:4] or fallback[3]
    with db() as c:
        c.execute("INSERT OR REPLACE INTO plan_days(day,title,task,files,ts) VALUES(?,?,?,?,?)",
                  (n, title, task, json.dumps(files), now_local().isoformat(timespec="seconds")))
    return day_entry(n)

def refresh_after_brief():
    n = plan_day()
    with db() as c:
        c.execute("DELETE FROM specs WHERE day>=?", (n,))
        c.execute("DELETE FROM plan_days WHERE day>=?", (n,))
    try:
        regenerate_day_from_brief(n)
        plan_spec(n, force=True)
    except Exception:
        pass

def flow_answer(chat_id, text):
    st = FT_STATE.get(chat_id)
    if not st:
        return
    answer = text.strip()[:2000]
    if st["mode"] == "change":
        del FT_STATE[chat_id]
        _append_brief("ft:changes", answer)
        refresh_after_brief()
        tg_html(chat_id, f"<b>Правка от {now_local().date().isoformat()} сохранена:</b> {esc(answer)}\n"
                "План пересобран. /today — новая задача.")
        return
    st["answers"].append(answer[:600])
    st["step"] += 1
    if st["step"] < len(FT_QUESTIONS):
        tg_html(chat_id, f"{st['step'] + 1}) {FT_QUESTIONS[st['step']]}")
        return
    answers = st.pop("answers")
    del FT_STATE[chat_id]
    brief = "\n".join(f"{i + 1}. {FT_QUESTIONS[i]} — {a}" for i, a in enumerate(answers))
    _append_brief("ft:briefs", brief)
    refresh_after_brief()
    tg_html(chat_id, f"<b>Апдейт брифа от {now_local().date().isoformat()} добавлен.</b> "
            "Прошлые ответы остались в истории.\n/today — задача, /spec — пересобрать.")

def dynamic_entry(n):
    """Заготовка для дней после 30-го: живёт в БД, создаётся один раз."""
    with db() as c:
        row = c.execute("SELECT title,task,files FROM plan_days WHERE day=?", (n,)).fetchone()
    if row:
        return (n, row["title"], row["task"], json.loads(row["files"]))
    brief = project_brief()
    return (n, "Следующая веха",
            f"Выбери минимальную фичу на ~60 мин, исходя из брифа: {brief}",
            ["src/blockchain.rs", "src/main.rs"])

def ensure_day_entry(n, draft_chat_id=None):
    """После 30-го дня генерируем новую задачу по брифу и кэшируем — план бесконечен."""
    with db() as c:
        if c.execute("SELECT 1 FROM plan_days WHERE day=?", (n,)).fetchone():
            return day_entry(n)
    if n <= len(PLAN):
        return PLAN[n - 1]
    e = dynamic_entry(n)
    if budget_exhausted():
        return e
    prompt = (f"День {n} бесконечного плана проекта noxc.\n"
              f"Бриф (главный источник истины):\n{project_brief()}\n\n"
              f"Граф проекта:\n{graph_brief()}\n\n"
              "Предложи ОДНУ следующую небольшую фичу в рамках брифа. "
              "Ответь строго тремя строками:\nНазвание: ...\nЗадача: ...\nФайлы: file.rs, file.rs")
    text, err = polza([{"role": "user", "content": prompt}], "plan", max_tokens=300)
    if not err and text:
        def grab(key):
            m = re.search(rf"^{key}:\s*(.+)$", text, re.M | re.I)
            return m.group(1).strip()[:300] if m else ""
        title = grab("Название") or e[1]
        task = grab("Задача") or e[2]
        files = re.findall(r"[\w./-]+\.(?:rs|toml|proto|md|yml)", grab("Файлы"))
        files = files[:4] or e[3]
    else:
        title, task, files = e[1], e[2], e[3]
    with db() as c:
        c.execute("INSERT OR REPLACE INTO plan_days(day,title,task,files,ts) VALUES(?,?,?,?,?)",
                  (n, title, task, json.dumps(files), now_local().isoformat(timespec="seconds")))
    return day_entry(n)

def day_entry(n):
    # Перепланированный по /ft или /change день перекрывает статичный PLAN
    with db() as c:
        row = c.execute("SELECT title,task,files FROM plan_days WHERE day=?", (n,)).fetchone()
    if row:
        return (n, row["title"], row["task"], json.loads(row["files"]))
    return PLAN[n - 1] if 1 <= n <= len(PLAN) else dynamic_entry(n)

# ---------------- db ----------------
def db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS chats(chat_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT);
        CREATE TABLE IF NOT EXISTS progress(day INTEGER PRIMARY KEY, done INTEGER, done_at TEXT);
        CREATE TABLE IF NOT EXISTS llm_usage(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT,
                                             prompt_tokens INTEGER, completion_tokens INTEGER, cost_rub REAL);
        CREATE TABLE IF NOT EXISTS snapshots(path TEXT PRIMARY KEY, sha TEXT, content TEXT);
        CREATE TABLE IF NOT EXISTS pending(path TEXT PRIMARY KEY, content TEXT, ts TEXT, approved INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS specs(day INTEGER PRIMARY KEY, text TEXT, ts TEXT);
        CREATE TABLE IF NOT EXISTS plan_days(day INTEGER PRIMARY KEY, title TEXT, task TEXT, files TEXT, ts TEXT);
        CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, chat_id INTEGER, role TEXT, content TEXT);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, text TEXT);
        """)
    # миграция: статус файла в очереди
    with db() as c:
        cols = [r["name"] for r in c.execute("PRAGMA table_info(pending)")]
    if "status" not in cols:
        with db() as c:
            c.execute("ALTER TABLE pending ADD COLUMN status TEXT DEFAULT 'pending'")
    with db() as c:
        pcols = [r["name"] for r in c.execute("PRAGMA table_info(progress)")]
    if "note" not in pcols:
        with db() as c:
            c.execute("ALTER TABLE progress ADD COLUMN note TEXT DEFAULT ''")

def set_setting(k, v):
    with db() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))

def get_setting(k, default=None):
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
        return r["value"] if r else default

def del_setting(k):
    with db() as c:
        c.execute("DELETE FROM settings WHERE key=?", (k,))

def is_paused():
    return get_setting("bot:paused", "0") == "1"

def log_event(kind, text):
    with db() as c:
        c.execute("INSERT INTO events(ts,kind,text) VALUES(?,?,?)",
                  (now_local().isoformat(timespec="seconds"), kind, str(text)[:2000]))

def record_usage(kind, pt, ct, cost):
    with db() as c:
        c.execute("INSERT INTO llm_usage(ts,kind,prompt_tokens,completion_tokens,cost_rub) VALUES(?,?,?,?,?)",
                  (now_local().isoformat(timespec="seconds"), kind, pt, ct, cost))

def spent_rub():
    with db() as c:
        r = c.execute("SELECT COALESCE(SUM(cost_rub),0) AS s, COUNT(*) AS n FROM llm_usage").fetchone()
        return float(r["s"]), int(r["n"])

def budget_left():
    return max(0.0, BUDGET_RUB - spent_rub()[0])

def budget_exhausted():
    return budget_left() <= 0.0001

def owner_chats():
    with db() as c:
        return [r["chat_id"] for r in c.execute("SELECT chat_id FROM chats")]

def history_load(chat_id, limit=10):
    with db() as c:
        rows = c.execute("SELECT role,content FROM history WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                         (chat_id, limit)).fetchall()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

def history_append(chat_id, role, content):
    if not content:
        return
    with db() as c:
        c.execute("INSERT INTO history(ts,chat_id,role,content) VALUES(?,?,?,?)",
                  (now_local().isoformat(timespec="seconds"), chat_id, role, content[:8000]))
        c.execute("DELETE FROM history WHERE chat_id=? AND id NOT IN (SELECT id FROM history WHERE chat_id=? ORDER BY id DESC LIMIT 40)",
                  (chat_id, chat_id))

# ---------------- серия и заочный переход ----------------
def streak_now():
    return int(get_setting("streak", "0"))

def skips_used():
    return int(get_setting("skips_used", "0"))

def freezes_now():
    return int(get_setting("freezes", "0"))

def advance_day(auto=False):
    """Пропуск: та же задача остаётся активной и на следующий день."""
    n = plan_day()
    with db() as c:
        r = c.execute("SELECT done, note FROM progress WHERE day=?", (n,)).fetchone()
        already_done = bool(r and r["done"] == 1)
        if not r or (r["done"] != 1 and r["note"] != "skipped"):
            c.execute("INSERT OR REPLACE INTO progress(day,done,done_at,note) VALUES(?,0,?,'skipped')",
                      (n, now_local().isoformat(timespec="seconds")))
    used = skips_used()
    if used < SKIPS_LIMIT:
        set_setting("skips_used", str(used + 1))
        if not auto:
            pass
    else:
        # скипов больше нет — серия сгорает, но план всё равно двигается
        set_setting("streak", "0")
    # Закрытый день переносить нечего: просто убираем залипший carry.
    if already_done:
        del_setting("task_day")
    else:
        # Задача НЕ теряется: тот же день остаётся активным и завтра.
        set_setting("task_day", str(n))
    if not auto:
        set_setting("freeze_pending", "1")
    log_event("skip", f"day {n} перенесён на завтра, task_day={n} auto={auto}")
    return plan_day()

def rollover_check():
    """Если день прошёл без /done и без заочного перехода — скип тратится сам."""
    today = today_local().isoformat()
    if get_setting("last_rollover_date") == today:
        return
    last = get_setting("last_plan_day")
    if last is not None:
        prev = int(last)
        with db() as c:
            r = c.execute("SELECT done, note FROM progress WHERE day=?", (prev,)).fetchone()
        if not r or (r["done"] != 1 and r["note"] != "skipped"):
            if freezes_now() > 0:
                set_setting("freezes", str(freezes_now() - 1))
                log_event("freeze_used", f"day {prev}")
            elif skips_used() < SKIPS_LIMIT:
                advance_day(auto=True)
            else:
                set_setting("streak", "0")
                log_event("streak_lost", f"day {prev}")
            set_setting("freeze_pending", "0")
    set_setting("last_rollover_date", today)
    set_setting("last_plan_day", str(plan_day()))

# ---------------- Telegram ----------------
BTN_TODAY = kb([[btn("Скачать файлы", "files"), btn("Пересобрать ТЗ", "spec")],
                [btn("Задать вопрос", "ask"), btn("Следующий день (заочно)", "skip_day")]])
BTN_REVIEW_OK = kb([[btn("Запушить в GitHub", "push"), btn("Закрыть день", "done")]])
BTN_STATUS = kb([[btn("Обновить", "status"), btn("Граф проекта", "graph")]])

def tg(method, payload=None, timeout=30):
    req = urllib.request.Request(f"{TG_API}/{method}", data=json.dumps(payload or {}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def tg_send(chat_id, text, parse_mode=None, reply_markup=None):
    for chunk in [text[i:i+3800] for i in range(0, len(text), 3800)] or [""]:
        payload = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            tg("sendMessage", payload)
        except Exception as e:
            print("tg_send:", e, flush=True)

def tg_html(chat_id, text, reply_markup=None):
    tg_send(chat_id, text, parse_mode="HTML", reply_markup=reply_markup)

def tg_send_msg(chat_id, text):
    """Отправить сообщение и вернуть его message_id (для draft-правок)."""
    try:
        r = tg("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})
        return (r.get("result") or {}).get("message_id")
    except Exception as e:
        print("tg_send_msg:", e, flush=True)
        return None

def tg_draft(chat_id, draft_id, text):
    """sendMessageDraft: эфемерный поток сообщения (Bot API 10.x)."""
    try:
        tg("sendMessageDraft", {"chat_id": chat_id, "draft_id": draft_id,
                                "text": (text or "")[:4096]})
        return True
    except Exception as e:
        print("sendMessageDraft:", e, flush=True)
        return False

# если sendMessageDraft недоступен — фолбэк на обычное сообщение + правки
DRAFTS = {}

def start_draft(chat_id):
    did = (int(time.time() * 1000) % 1_000_000_000) or 1
    if tg_draft(chat_id, did, ""):
        DRAFTS[did] = None
    else:
        DRAFTS[did] = tg_send_msg(chat_id, "Ревью...")
    return did

def emit_draft(chat_id, draft_id, text):
    ph = DRAFTS.get(draft_id, "absent")
    if ph == "absent":
        tg_draft(chat_id, draft_id, text)
    elif ph:
        tg_edit(chat_id, ph, text[:4000])
    else:
        tg_draft(chat_id, draft_id, text)

def finish_draft(draft_id):
    ph = DRAFTS.pop(draft_id, None)
    return ph

def tg_edit(chat_id, message_id, text, html=False, reply_markup=None):
    if not message_id:
        return
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text[:4090],
               "disable_web_page_preview": True}
    if html:
        payload["parse_mode"] = "HTML"
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        tg("editMessageText", payload)
    except Exception as e:
        print("tg_edit:", e, flush=True)

def tg_html_msg(chat_id, text, reply_markup=None, reply_to_message_id=None):
    """Отправить HTML-сообщение; вернуть (message_id последнего куска, его текст)."""
    chunks = [text[i:i + 3800] for i in range(0, len(text), 3800)] or [""]
    last_id = None
    for n, chunk in enumerate(chunks):
        payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if reply_to_message_id and n == 0:
            payload["reply_to_message_id"] = reply_to_message_id
        if reply_markup and n == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        try:
            r = tg("sendMessage", payload)
            last_id = (r.get("result") or {}).get("message_id")
        except Exception as e:
            print("tg_html_msg:", e, flush=True)
            return last_id, ""
    return last_id, chunks[-1]

_PUSH_LOCK = threading.Lock()

def background_push(chat_id, message_id, base_text="", markup=None):
    """Пуш в отдельном потоке; результат вписывается в уже отправленное сообщение."""
    def worker():
        prefix = (base_text or "").rstrip()
        if not _PUSH_LOCK.acquire(blocking=False):
            text = (prefix + "\n\n<b>Пуш уже выполняется…</b>").strip()
            tg_edit(chat_id, message_id, text, html=True)
            return
        try:
            e = day_entry(plan_day())
            message = f"noxc: {e[1] if e else 'update'}"
            try:
                commit, err = push_pending(message)
            except Exception as ex:
                commit, err = None, str(ex)
            if commit:
                send_banner(chat_id, "commit")
                sha = str(commit.get("sha") or "")[:8] or "—"
                text = (prefix + "\n\n<b>Коммит:</b> <code>" + esc(sha) + "</code>").strip()
                markup2 = kb([[btn("Закрыть день", "done")]])
            else:
                text = (prefix + "\n\n<b>Пуш не удался:</b> " + esc(err or "")).strip()
                markup2 = None
            tg_edit(chat_id, message_id, text, html=True, reply_markup=markup2)
        except Exception:
            traceback.print_exc()
        finally:
            _PUSH_LOCK.release()
    threading.Thread(target=worker, daemon=True).start()

def tg_document(chat_id, path, content, caption=None):
    data = content.encode("utf-8")
    boundary = "----noxcbot" + str(int(time.time() * 1000))
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{os.path.basename(path)}\"\r\n"
             f"Content-Type: text/plain\r\n\r\n").encode() + data + b"\r\n"
    if caption:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{TG_API}/sendDocument", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
    with urllib.request.urlopen(req, timeout=40) as r:
        json.loads(r.read().decode())

def tg_photo_bytes(chat_id, data, caption=None, parse_mode=None, reply_markup=None):
    """sendPhoto multipart/form-data; возвращает message_id отправленной картинки."""
    boundary = "----kelvbanner" + str(int(time.time() * 1000))
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"banner.png\"\r\n"
             f"Content-Type: image/png\r\n\r\n").encode() + data + b"\r\n"
    if caption:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n").encode()
    if parse_mode:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"parse_mode\"\r\n\r\n{parse_mode}\r\n").encode()
    if reply_markup:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"reply_markup\"\r\n\r\n"
                 f"{json.dumps(reply_markup)}\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{TG_API}/sendPhoto", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=40) as r:
        res = json.loads(r.read().decode())
        return (res.get("result") or {}).get("message_id")

def _banner(key, values=None):
    if not banner_bytes:
        return None
    try:
        return banner_bytes(key, values)
    except Exception as e:
        print("banner_bytes:", key, e, flush=True)
        return None

def send_banner(chat_id, key, **values):
    """Отдельная картинка (когда прикрепить текст к ней нельзя)."""
    data = _banner(key, values)
    if not data:
        return False
    try:
        tg_photo_bytes(chat_id, data)
        return True
    except Exception as e:
        print("send_banner:", key, e, flush=True)
        return False

def _caption_text(text):
    """Плоский текст для caption: без HTML-тегов и лишних отступов."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    plain = re.sub(r"[ \t]+\n", "\n", plain)
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    return plain.strip()

def send_with_banner(chat_id, key, text, reply_markup=None, values=None, force_reply=False):
    """Баннер и текст — ОДНО сообщение (фото с caption). Длинный текст — reply.

    Возвращает (message_id текстового сообщения, последний кусок текста).
    """
    data = _banner(key, values)
    caption = _caption_text(text)
    if data and not force_reply and 0 < len(caption) <= 1020:
        try:
            mid = tg_photo_bytes(chat_id, data, caption=caption, reply_markup=reply_markup)
            return mid, caption
        except Exception as e:
            print("send_with_banner(caption):", key, e, flush=True)
    photo_id = None
    if data:
        try:
            photo_id = tg_photo_bytes(chat_id, data)
        except Exception as e:
            print("send_with_banner(photo):", key, e, flush=True)
    return tg_html_msg(chat_id, text, reply_markup=reply_markup, reply_to_message_id=photo_id)

def tg_download(file_id, max_bytes=2_000_000):
    j = tg("getFile", {"file_id": file_id})
    fp = j["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{fp}"
    with urllib.request.urlopen(url, timeout=40) as r:
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        return None
    return data

def broadcast(text):
    for cid in owner_chats():
        tg_send(cid, text)

# ---------------- GitHub (REST, git-бинарник не нужен) ----------------
def gh(method, path, body=None, auth=False, timeout=30):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "kelv",
               "X-GitHub-Api-Version": "2022-11-28"}
    if auth:
        if not GITHUB_TOKEN:
            raise RuntimeError("GITHUB_TOKEN не задан — пуш невозможен")
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    data = json.dumps(body).encode() if body is not None else None
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"https://api.github.com{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def clone_repo():
    """Простой клон через API: файлы в REPO_DIR, базовые версии в snapshots."""
    os.makedirs(REPO_DIR, exist_ok=True)
    with db() as c:
        have = c.execute("SELECT COUNT(*) AS n FROM snapshots").fetchone()["n"]
    if have:
        return
    tree = gh("GET", f"/repos/{FULL_REPO}/git/trees/{BRANCH}?recursive=1")
    commit = gh("GET", f"/repos/{FULL_REPO}/commits/{BRANCH}")
    for item in tree["tree"]:
        if item.get("type") != "blob":
            continue
        path = item["path"]
        if path.startswith(".git/"):
            continue
        size = int(item.get("size") or 0)
        if size > 500_000:
            continue
        blob = gh("GET", f"/repos/{FULL_REPO}/git/blobs/{item['sha']}")
        try:
            content = base64.b64decode(blob["content"]).decode("utf-8")
        except Exception:
            continue
        full = os.path.join(REPO_DIR, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(content)
        with db() as c:
            c.execute("INSERT OR REPLACE INTO snapshots(path,sha,content) VALUES(?,?,?)", (path, item["sha"], content))
    set_setting("head_sha", commit["sha"])
    set_setting("head_tree", commit["commit"]["tree"]["sha"])
    log_event("clone", f"{FULL_REPO}@{commit['sha'][:8]}")

def remote_file(repo_full, tree_sha, path):
    """Содержимое файла на удалённой ветке (или '' если его там нет)."""
    try:
        tree = gh("GET", f"/repos/{repo_full}/git/trees/{tree_sha}?recursive=1")
        item = next((i for i in tree.get("tree", []) if i.get("path") == path), None)
        if not item:
            return ""
        blob = gh("GET", f"/repos/{repo_full}/git/blobs/{item['sha']}")
        return base64.b64decode(blob["content"]).decode("utf-8", errors="replace")
    except Exception as e:
        log_event("remote_file_error", f"{path}: {e}")
        return ""

SYSTEM_MERGER = (
    "Ты — помощник по слиянию конфликтов git в Rust-проекте noxc. Тебе даны три версии файла: "
    "BASE (общий предок), REMOTE (текущая ветка на GitHub), LOCAL (изменения ученика). "
    "Собери корректную версию, сохранив И изменения ученика, И чужие правки из REMOTE. "
    "Не выдумывай новую функциональность и не переписывай код ради стиля. "
    "Ответь ТОЛЬКО блоками точного вида (без пояснений и без markdown):\n"
    "FILE: <точный путь>\n<полное содержимое файла>\n===END===\n"
    "Для каждого перечисленного файла выведи ровно один блок."
)

def llm_merge(paths, remote_sha, remote_tree):
    """3-way merge через дешёвую модель. Возвращает dict path -> content."""
    parts = []
    with db() as c:
        for path in paths:
            row = c.execute("SELECT content FROM snapshots WHERE path=?", (path,)).fetchone()
            base = row["content"] if row else ""
            remote = remote_file(FULL_REPO, remote_tree, path)
            rowp = c.execute("SELECT content FROM pending WHERE path=?", (path,)).fetchone()
            local = rowp["content"] if rowp else ""
            parts.append(f"===== FILE {path} =====\n--- BASE ---\n{base}\n--- REMOTE ---\n{remote}\n--- LOCAL ---\n{local}\n===== END FILE =====")
    prompt = "\n\n".join(parts)
    text, err = polza([{"role": "system", "content": SYSTEM_MERGER},
                       {"role": "user", "content": prompt}], "merge", max_tokens=4000)
    if err:
        raise RuntimeError(f"LLM merge error: {err}")
    merged = {}
    for m in re.finditer(r"FILE:\s*([^\n]+)\n(.*?)===END===", text or "", re.S):
        merged[m.group(1).strip()] = m.group(2).strip("\n") + "\n"
    missing = [p for p in paths if p not in merged]
    if missing:
        raise RuntimeError("LLM merge: не получены файлы " + ", ".join(missing))
    log_event("merge", remote_sha[:8] + " " + ", ".join(paths))
    return merged

def push_pending(message):
    with db() as c:
        rows = c.execute("SELECT path,content FROM pending WHERE status='ok'").fetchall()
    if not rows:
        return None, "нет одобренных изменений"
    local = {r["path"]: r["content"] for r in rows}
    for attempt in range(3):
        base_tree = get_setting("head_tree")
        parent = get_setting("head_sha")
        payload = dict(local)
        blobs = []
        for path, content in payload.items():
            b = gh("POST", f"/repos/{FULL_REPO}/git/blobs",
                   {"content": base64.b64encode(content.encode()).decode(), "encoding": "base64"}, auth=True)
            blobs.append({"path": path, "mode": "100644", "type": "blob", "sha": b["sha"]})
        tree = gh("POST", f"/repos/{FULL_REPO}/git/trees",
                  {"base_tree": base_tree, "tree": blobs}, auth=True)
        commit = gh("POST", f"/repos/{FULL_REPO}/git/commits",
                    {"message": message or "noxc: update", "tree": tree["sha"], "parents": [parent]}, auth=True)
        try:
            gh("PATCH", f"/repos/{FULL_REPO}/git/refs/heads/{BRANCH}",
               {"sha": commit["sha"], "force": False}, auth=True)
        except urllib.error.HTTPError as e:
            if e.code not in (409, 422):
                raise
            # ветка уехала: LLM склеивает REMOTE и LOCAL
            remote = gh("GET", f"/repos/{FULL_REPO}/commits/{BRANCH}")
            remote_sha = remote["sha"]
            remote_tree = remote["commit"]["tree"]["sha"]
            local = llm_merge(list(payload.keys()), remote_sha, remote_tree)
            set_setting("head_sha", remote_sha)
            set_setting("head_tree", remote_tree)
            log_event("push_conflict", f"attempt {attempt}: {remote_sha[:8]}")
            continue
        set_setting("head_sha", commit["sha"])
        set_setting("head_tree", tree["sha"])
        with db() as c:
            for r in rows:
                sha = next(b["sha"] for b in blobs if b["path"] == r["path"])
                c.execute("INSERT OR REPLACE INTO snapshots(path,sha,content) VALUES(?,?,?)",
                          (r["path"], sha, local[r["path"]]))
            c.execute("DELETE FROM pending WHERE status='ok'")
        log_event("push", commit["sha"][:8])
        return commit, None
    return None, "конфликт ветки не удалось разрешить за 3 попытки"


def build_graph():
    """Читает файлы репо, строит граф: mod-декларации + use crate:: + символы."""
    graph = {}
    if not os.path.isdir(REPO_DIR):
        return graph
    for root, _dirs, files in os.walk(REPO_DIR):
        if ".git" in root.split(os.sep):
            continue
        for fn in files:
            if not fn.endswith(".rs"):
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, REPO_DIR).replace(os.sep, "/")
            try:
                text = open(full, encoding="utf-8").read()
            except Exception:
                continue
            mods = re.findall(r"^\s*(?:pub\s+)?mod\s+([A-Za-z0-9_]+)\s*;", text, re.M)
            uses = re.findall(r"^\s*use\s+crate::([A-Za-z0-9_:]+)", text, re.M)
            symbols = re.findall(r"^\s*pub\s+(?:fn|struct|enum|trait|const)\s+([A-Za-z0-9_]+)", text, re.M)
            graph[rel] = {"mods": mods, "uses": uses, "symbols": symbols,
                          "lines": text.count("\n") + 1}
    return graph

def graph_brief():
    """Компактное описание графа для планировщика (без полного кода)."""
    out = []
    for path, info in sorted(build_graph().items()):
        syms = ", ".join(info["symbols"][:14]) or "—"
        edges = ", ".join(info["mods"] + info["uses"])[:140] or "—"
        out.append(f"{path} ({info['lines']} стр.) | pub: {syms} | связи: {edges}")
    return "\n".join(out)

def plan_spec(n, force=False, draft_chat_id=None):
    """Спецификация фичи дня: генерится дешёвой моделью по гайду, кэшируется в SQLite.
    При генерации текст транслируется в sendMessageDraft."""
    e = ensure_day_entry(n, draft_chat_id)
    with db() as c:
        row = c.execute("SELECT text FROM specs WHERE day=?", (n,)).fetchone()
    if row and not force:
        return row["text"]
    files = files_for_day(n, build_graph())
    static = (f"Цель дня: {e[1]}.\nЗадача: {e[2]}\n"
              f"Файлы: {', '.join(files) or '—'}\n~60 мин (выходные ~120).")
    if budget_exhausted():
        return static + "\n(План от модели недоступен: бюджет исчерпан.)"
    repo_ctx = ask_repo_files(f"Тема: {e[1]}. Задача: {e[2]}", "plan")
    prompt = (f"День {n}. План не ограничен 30 днями — он продолжается вехами.\n"
              f"Бриф проекта (главный источник истины):\n{project_brief()}\n\n"
              f"Тема шага: {e[1]}.\nЗаготовка задачи: {e[2]}\n"
              f"Разрешённые файлы (только они): {', '.join(files) or '—'}\n\n"
              f"Граф проекта и публичные символы:\n{graph_brief()}\n\n"
              + (f"Дерево репо:\n{repo_tree()}\n\nСодержимое запрошенных тобой файлов:\n{repo_ctx}\n\n"
                 if repo_ctx else "")
              + "Составь план по гайду. Не копируй Bitcoin: PoW/Merkle/CLI запрещены, если их нет в брифе. "
                "Никаких тел функций и готового кода.")
    did = start_draft(draft_chat_id) if draft_chat_id else None
    final, last_edit = None, 0.0
    for chunk, err, done in polza_stream([{"role": "system", "content": SYSTEM_PLANNER},
                                          {"role": "user", "content": prompt}], "plan", max_tokens=900):
        if err:
            break
        if not chunk:
            continue
        if done:
            final = chunk
        elif did and time.time() - last_edit > 0.7:
            emit_draft(draft_chat_id, did, strip_emoji(chunk)[:4000])
            last_edit = time.time()
    if did:
        finish_draft(did)
    if not final:
        fallback, ferr = polza([{"role": "system", "content": SYSTEM_PLANNER},
                                {"role": "user", "content": prompt}], "plan", max_tokens=900)
        if ferr:
            return static + f"\n(План от модели не удалось получить: {ferr})"
        final = fallback or static
    final = final.strip()[:7000] or static
    with db() as c:
        c.execute("INSERT OR REPLACE INTO specs(day,text,ts) VALUES(?,?,?)",
                  (n, final, now_local().isoformat(timespec="seconds")))
    return final

def related_files(feature_files, graph):
    """Замыкание по графу (1-hop): только реально связанные модули."""
    out = set(feature_files)
    for f in feature_files:
        g = graph.get(f, {})
        for m in g.get("mods", []):
            for cand in (f"src/{m}.rs", f"src/{m}/mod.rs"):
                if cand in graph:
                    out.add(cand)
        for u in g.get("uses", []):
            mod = u.split("::")[0]
            for cand in (f"src/{mod}.rs", f"src/{mod}/mod.rs"):
                if cand in graph:
                    out.add(cand)
    return sorted(out)

def read_file(path):
    full = os.path.join(REPO_DIR, path)
    if not os.path.isfile(full):
        return None
    with open(full, encoding="utf-8", errors="replace") as f:
        return f.read()

# ---------------- модель сама смотрит репо ----------------
REPO_SYSTEM = (
    "У тебя есть доступ к репозиторию noxc. Дерево файлов уже показано. "
    "Если для ответа нужно содержимое файлов, ответь ТОЛЬКО строками READ: <путь> "
    "(до пяти путей, каждый с новой строки). Если дерева достаточно — NO_READ. "
    "Никаких пояснений в этом ответе."
)

def repo_tree(limit=150):
    paths = set()
    if os.path.isdir(REPO_DIR):
        for root, dirs, files in os.walk(REPO_DIR):
            dirs[:] = [d for d in dirs if d not in (".git", "target")]
            for fn in files:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, REPO_DIR).replace(os.sep, "/")
                try:
                    paths.add(f"{rel} ({os.path.getsize(full)} б)")
                except OSError:
                    paths.add(rel)
    with db() as c:
        for r in c.execute("SELECT path FROM snapshots"):
            paths.add(r["path"])
    return "\n".join(sorted(paths)[:limit]) or "—"

def repo_files_text(paths, max_files=5, max_chars=5000):
    out = []
    for raw in paths[:max_files]:
        p = os.path.normpath(str(raw).strip()).replace("\\", "/")
        if p.startswith("/") or ".." in p.split("/"):
            continue
        content = read_file(p)
        if content is None:
            continue
        out.append(f"===== {p} =====\n{content[:max_chars]}")
    return "\n\n".join(out)

def ask_repo_files(question, kind="plan"):
    """Модель сама решает, какие файлы репо прочитать, и получает их содержимое."""
    if budget_exhausted():
        return ""
    tree = repo_tree()
    if tree == "—":
        return ""
    prompt = (f"Дерево репо noxc:\n{tree}\n\nЗадача/вопрос: {question}\n\n"
              "Нужно ли прочитать файлы? READ: <путь> (до 5) или NO_READ.")
    text, err = polza([{"role": "system", "content": REPO_SYSTEM},
                       {"role": "user", "content": prompt}], kind, max_tokens=160)
    if err or not text or re.search(r"\bNO_READ\b", text, re.I):
        return ""
    paths = re.findall(r"READ:\s*([\w./-]+)", text, re.I)
    return repo_files_text(paths)

def files_for_day(n, graph):
    e = day_entry(n)
    if not e:
        return []
    wanted = list(e[3])
    if "README.md" not in graph and "README.md" in wanted:
        wanted.remove("README.md")
    with db() as c:
        have = set(r["path"] for r in c.execute("SELECT path FROM snapshots"))
    files = [f for f in wanted if f in have or os.path.isfile(os.path.join(REPO_DIR, f))]
    # чисто кодом: если в задаче явно название модуля/символа — граф добавляет
    # только реально связанный файл, остальное НЕ присылаем
    task = e[2].lower()
    extra = set()
    for f in list(files):
        for ref in graph.get(f, {}).get("mods", []) + graph.get(f, {}).get("uses", []):
            mod = ref.split("::")[0].lower()
            if not re.search(r"\b" + re.escape(mod) + r"\b", task):
                continue
            for cand in (f"src/{mod}.rs", f"src/{mod}/mod.rs"):
                if cand in graph and cand not in files:
                    extra.add(cand)
    return sorted(set(files) | extra)[:4]

def cmd_graph():
    g = build_graph()
    if not g:
        return "Граф пуст — репо ещё не склонирован."
    lines = [" Граф проекта noxc (строится кодом, без LLM):"]
    for path, info in sorted(g.items()):
        edges = info["mods"] + info["uses"]
        lines.append(f"· {path} ({info['lines']} стр.)" + (f" → {', '.join(edges)}" if edges else ""))
    return "\n".join(lines)

# ---------------- гайд планировщика ----------------
PLAN_GUIDE = """Гайд планировщика noxc.
1 день = 1 небольшая фича на ~60 мин (выходные ~120), 1-3 функции, не больше 3 файлов. Одна функция допустима, но НЕ однострочная: тело от 5 строк с циклом/условием/проверкой. Однострочные геттеры/заглушки запрещены: задача не должна решаться за минуту, как is_empty().
Порядок: чистые функции -> модель/состояние -> логика/инварианты -> I/O -> CLI -> тесты.
На каждую функцию: имя, сигнатура (только объявление `fn name(arg: &T) -> R`), ответственность одним предложением,
вход/выход, 2 крайних случая, 1-2 сценария теста. Обязательно заполняй строки `Крайние случаи:` и `Тест:` для каждой функции. Опирайся на существующие символы и файлы из списка.
Запрещено: писать тела функций/готовый код/patch, print-only фичи, менять больше 3 файлов, предлагать NixOS, дублировать существующее.
Формат:  Цель дня /  Функции на сегодня (нумерованный список с сигнатурами) /  Файлы /  Критерий приёма /  Оценка.
Ответ на русском, кратко, без воды и без кода.
"""
try:
    _guide_path = os.path.join(BASE_DIR, "PLAN_GUIDE.md")
    if os.path.isfile(_guide_path):
        with open(_guide_path, encoding="utf-8") as _gf:
            PLAN_GUIDE = _gf.read()
except Exception:
    pass

SYSTEM_PLANNER = (
    "Ты — планировщик разработки учебного Rust-проекта noxc. "
    "Твоя задача — составить план фичи на один день: КАКИЕ ФУНКЦИИ добавить ученику, но НЕ писать их реализацию. "
    "Ученик сам пишет код и присылает боту diff; бот ревьюит только delta. "
    "Следуй гайду ниже буквально.\n\n" + PLAN_GUIDE + "\n\n"
    "Тебе пришлют: тему дня, заготовку задачи, список разрешённых файлов (их выбрал код-граф) и публичные символы проекта. "
    "Не предлагай файлы вне списка. Не пиши тела функций и готовые тесты — только названия сценариев."
)

# ---------------- Polza ----------------
SYSTEM_MENTOR = (
    "Ты — наставник по Rust в проекте noxc (маленький учебный блокчейн). Отвечай по-русски, кратко и по делу. "
    "Не пиши за ученика готовый код и готовые файлы: объясняй причину ошибки, давай наводящие вопросы и ссылки на docs.rust-lang.org. "
    "У тебя есть ТОЛЬКО компактный diff присланного файла — суди по нему, не выдумывай код, которого не видел."
)

SYSTEM_REVIEWER = (
    "Ты — ревьюер delta ученика по Rust (проект noxc). Тебе дают ТОЛЬКО unified diff одного файла. "
    "Проверь именно изменения: владение, типы, обработку ошибок, инварианты цепи/балансов, идиоматичность, clippy. "
    "НЕ пиши исправленный код и не переписывай файл. "
    "Важно: наличие НОВОЙ ФИЧИ или нового метода — это не замечание и не ошибка. Если код корректен, "
    "в блоке «Замечания» пиши только «нет» и НЕ задавай наводящие вопросы ради наводящих вопросов. "
    "Отвечай строго в четырёх блоках и без эмодзи, без markdown-разметки:\n"
    "Статус: ok | denied | comp_errs\n"
    "Вердикт: Одобрено | Нужны правки\n"
    "Фича: <что именно добавлено новой фичи, одна фраза>\n"
    "Замечания: <только реальные проблемы со ссылкой на строку; если их нет — нет>\n"
    "Статус `comp_errs` — ошибка компиляции/типа/заимствования по diff. `denied` — проблемы логики, но компилируется. "
    "`ok` — серьёзных проблем нет; тогда и вердикт «Одобрено», и «Замечания: нет»."
)

def polza(messages, kind="chat", max_tokens=MAX_REPLY_TOKENS):
    if budget_exhausted():
        return None, "бюджет исчерпан"
    body = {"model": POLZA_MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": 0.4}
    req = urllib.request.Request(POLZA_URL, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {POLZA_API}"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        err = e.read().decode(errors="ignore")[:300]
        log_event("polza_error", f"HTTP {e.code}: {err}")
        return None, f"Polza HTTP {e.code}: {err}"
    except Exception as e:
        log_event("polza_error", str(e))
        return None, f"Polza error: {e}"
    try:
        text = data["choices"][0]["message"]["content"].strip()
    except Exception:
        return None, f"непонятный ответ Polza: {json.dumps(data)[:200]}"
    usage = data.get("usage") or {}
    pt = int(usage.get("prompt_tokens", 0)); ct = int(usage.get("completion_tokens", 0))
    try:
        cost = float(usage.get("cost_rub") or usage.get("cost") or 0)
    except Exception:
        cost = 0.0
    if cost <= 0:
        cost = (pt * PRICE_IN + ct * PRICE_OUT) / 1_000_000.0
    record_usage(kind, pt, ct, cost)
    return text, None

def record_completion(data, kind="review"):
    usage = data.get("usage") or {}
    pt = int(usage.get("prompt_tokens", 0)); ct = int(usage.get("completion_tokens", 0))
    try:
        cost = float(usage.get("cost_rub") or usage.get("cost") or 0)
    except Exception:
        cost = 0.0
    if cost <= 0:
        cost = (pt * PRICE_IN + ct * PRICE_OUT) / 1_000_000.0
    record_usage(kind, pt, ct, cost)

def polza_stream(messages, kind="review", max_tokens=900):
    """SSE-поток Polza. Возвращает (финальный текст, err)."""
    if budget_exhausted():
        yield None, "бюджет исчерпан", True
        return
    body = {"model": POLZA_MODEL, "messages": messages, "max_tokens": max_tokens,
            "temperature": 0.4, "stream": True, "stream_options": {"include_usage": True}}
    req = urllib.request.Request(POLZA_URL, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {POLZA_API}"})
    acc, last_usage = [], None
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            for raw in resp:
                line = raw.decode(errors="ignore").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except Exception:
                    continue
                if chunk.get("usage"):
                    last_usage = chunk
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content") or ""
                if piece:
                    acc.append(piece)
                    yield "".join(acc), None, False  # (текст, err, done)
        text = "".join(acc).strip()
        if last_usage:
            record_completion(last_usage, kind)
        yield text, None, True
        return
    except urllib.error.HTTPError as e:
        err = e.read().decode(errors="ignore")[:200]
        log_event("polza_error", f"stream HTTP {e.code}: {err}")
        yield None, f"Polza HTTP {e.code}: {err}", True
    except Exception as e:
        log_event("polza_error", "stream: " + str(e))
        yield None, f"Polza stream: {e}", True

def mentor_answer(chat_id, question):
    if budget_exhausted():
        tg_html(chat_id, "Бюджет исчерпан, нейронка на паузе. Напоминания и очередь изменений работают.")
        return
    history_append(chat_id, "user", question)
    msgs = [{"role": "system", "content": SYSTEM_MENTOR + " Не используй эмодзи. "
             + mentor_context(chat_id)}] + history_load(chat_id)
    repo_ctx = ask_repo_files(question, "chat")
    if repo_ctx:
        msgs.append({"role": "user", "content": "Содержимое файлов репо, которые ты запросил:\n" + repo_ctx})
    did = start_draft(chat_id)
    final, last_edit = None, 0.0
    for chunk, err, done in polza_stream(msgs, "chat", MAX_REPLY_TOKENS):
        if err:
            finish_draft(did)
            tg_html(chat_id, esc(err))
            return
        if not chunk:
            continue
        if done:
            final = chunk
        elif time.time() - last_edit > 0.7:
            emit_draft(chat_id, did, strip_emoji(chunk)[:4000])
            last_edit = time.time()
    finish_draft(did)
    if not final:
        fallback, ferr = polza(msgs, "chat", MAX_REPLY_TOKENS)
        if ferr:
            tg_html(chat_id, esc(ferr))
            return
        final = fallback
    history_append(chat_id, "assistant", final)
    tg_html(chat_id, clean_html(final))

def make_delta(path, new_content):
    with db() as c:
        row = c.execute("SELECT content FROM snapshots WHERE path=?", (path,)).fetchone()
    base = row["content"] if row else ""
    diff = "\n".join(difflib.unified_diff(base.splitlines(), new_content.splitlines(),
                                          fromfile=f"a/{path}", tofile=f"b/{path}", n=3, lineterm=""))
    if len(diff) > MAX_REVIEW_CHARS:
        diff = diff[:MAX_REVIEW_CHARS] + "\n…[diff обрезан]"
    return diff

def parse_status(review):
    text = review or ""
    m = re.search(r"\*{0,2}(?:Статус|Status)\*{0,2}\s*:?\s*\*{0,2}\s*(ok|denied|comp_errs)", text, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    if re.search(r"Вердикт\s*:?\*{0,2}\s*Одобрено|Verdict\s*:?\*{0,2}\s*Approved", text, re.IGNORECASE):
        return "ok"
    if re.search(r"(compile|compil|error\[E|borrow checker|cannot borrow|mismatched types|unresolved import)", text, re.IGNORECASE):
        return "comp_errs"
    return "denied"

def strip_rust_noise(line):
    """Убирает строки/комментарии для проверки баланса скобок."""
    out, i, n = [], 0, len(line)
    while i < n:
        c = line[i]
        if c == "/" and i + 1 < n and line[i+1] == "/":
            break
        if c == '"':
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2; continue
                if line[i] == '"':
                    i += 1; break
                i += 1
            continue
        if c == "'" and i + 2 < n and line[i+2] == "'":
            i += 3; continue
        out.append(c); i += 1
    return "".join(out)

def called_methods(exclude_path):
    names = set()
    with db() as c:
        rows = c.execute("SELECT path, content FROM snapshots WHERE path<>?", (exclude_path,)).fetchall()
    for r in rows:
        text = read_file(r["path"]) or r["content"]
        names |= set(re.findall(r"\.([A-Za-z_]\w*)\s*\(", text))
    return names

_STMT_START = re.compile(r"(?:use |let |return |self\.|\w+\.|println!|eprintln!|vec!|format!)")

def _bracket_delta(line):
    """Баланс скобок в строке без учёта строковых literals и //-комментариев."""
    code = strip_rust_noise(line)
    return (code.count("(") + code.count("[") + code.count("{")
            - code.count(")") - code.count("]") - code.count("}"))

def logical_statements(lines):
    """(строка_начала, индекс_конца, текст) для каждого логического оператора.

    Если строка начинается с проверяемого паттерна и в ней не закрылись
    скобки, приклеиваем продолжение: многострочный вызов/return не считается
    пропущенной `;`.
    """
    out = []
    i = 0
    while i < len(lines):
        t = lines[i].strip()
        if not t or t.startswith("//"):
            i += 1
            continue
        start, last = i + 1, i
        parts = [t]
        depth = _bracket_delta(lines[i])
        if depth > 0 and _STMT_START.match(t):
            while depth > 0 and i + 1 < len(lines):
                i += 1
                parts.append(lines[i].strip())
                depth += _bracket_delta(lines[i])
                last = i
        out.append((start, last, " ".join(p for p in parts if p)))
        i += 1
    return out

def _is_tail_expression(lines, end_index):
    """Последнее выражение блока не обязано заканчиваться `;`."""
    for nxt in lines[end_index + 1:]:
        s = nxt.strip()
        if not s or s.startswith("//"):
            continue
        return s[0] in "}),;"
    return True  # конец файла

def syntax_check(path, content):
    """Простая статическая проверка Rust без компиляции. Возвращает список строк-проблем."""
    issues = []
    lines = content.splitlines()
    stack = []
    block_comment = False
    for i, raw in enumerate(lines, 1):
        t = strip_rust_noise(raw)
        # баланс скобок с учётом блочных комментариев
        j = 0
        while j < len(t):
            if block_comment:
                k = t.find("*/", j)
                if k == -1: break
                block_comment = False; j = k + 2; continue
            if t.startswith("/*", j):
                block_comment = True; j += 2; continue
            ch = t[j]
            if ch in "({[":
                stack.append((ch, i))
            elif ch in ")}]":
                want = {")": "(", "}": "{", "]": "["}[ch]
                if not stack or stack[-1][0] != want:
                    issues.append(f"строка {i}: незакрытая/лишняя скобка `{ch}`")
                else:
                    stack.pop()
            j += 1
    if stack:
        ch, i = stack[-1]
        issues.append(f"строка {i}: незакрытая скобка `{ch}`")
    if block_comment:
        issues.append("незакрытый блочный комментарий /*")

    # Проверяем ЛОГИЧЕСКИЕ операторы, а не отдельные строки: многострочный
    # println!/return заканчивается `;` на другой строке и не является ошибкой.
    for i, end, t in logical_statements(lines):
        tail = _is_tail_expression(lines, end)
        if t.startswith("use ") and not t.endswith(";"):
            issues.append(f"строка {i}: после `use` пропущена `;`")
        elif t.startswith("let ") and not t.endswith((";", "{", ",")):
            issues.append(f"строка {i}: после `let` пропущена `;`")
        elif t.startswith("return ") and not t.endswith((";", ",")) and not tail:
            issues.append(f"строка {i}: после `return` пропущена `;`")
        elif (re.search(r"\)\s*$", t) and not tail
              and re.match(r"(self\.|\w+\.|println!|eprintln!|vec!|format!)", t)):
            issues.append(f"строка {i}: похоже, пропущена `;` после вызова: `{t[:80]}`")

    called = called_methods(path)
    for i, raw in enumerate(lines, 1):
        t = raw.strip()
        m = re.match(r"(pub(?:\([^)]*\))?\s+)?fn\s+([A-Za-z_]\w*)", t)
        if m and not m.group(1) and m.group(2) in called:
            issues.append(f"строка {i}: `{m.group(2)}()` объявлен без `pub`, но вызывается в другом файле — метод недоступен")
    return issues

def review_one(chat_id, path, content, draft_id=None):
    """Ревью только diff + живая трансляция ответа в draft. ПУШ НЕ ВЫПОЛНЯЕТСЯ."""
    if not content.strip():
        return "denied", f"<b>Файл:</b> <code>{esc(path)}</code>\nПустое содержимое — ревью нечего.", None
    diff = make_delta(path, content)
    if not diff.strip():
        return "unchanged", f"<b>Файл:</b> <code>{esc(path)}</code>\nИзменений относительно закоммиченной версии нет.", None
    issues = syntax_check(path, content)
    if issues:
        with db() as c:
            c.execute("INSERT OR REPLACE INTO pending(path,content,ts,approved,status) VALUES(?,?,?,?,?)",
                      (path, content, now_local().isoformat(timespec="seconds"), 0, "comp_errs"))
        lines = "\n".join(f"· {esc(x)}" for x in issues[:12])
        return "comp_errs", (f"<b>Проверка синтаксиса:</b> <code>{esc(path)}</code>\n{lines}\n\n"
                             "<b>Причина:</b> static-check без компиляции; синтаксис/видимость нужно исправить до ревью."), None
    e = day_entry(plan_day())
    prompt = (f"Файл: {path}\nФича дня: {e[1] if e else 'свободный день'}\n\n"
              f"DELTA (только изменения):\n```diff\n{diff}\n```\n\nПроведи ревью по формату из инструкции.")
    review, err = None, None
    last_edit = 0.0
    for text, serr, done in polza_stream([{"role": "system", "content": SYSTEM_REVIEWER},
                                          {"role": "user", "content": prompt}], "review", max_tokens=900):
        if serr:
            err = serr
            break
        if not text:
            continue
        if done:
            review = text
        elif draft_id and time.time() - last_edit > 0.7:
            emit_draft(chat_id, draft_id, strip_emoji(text)[:4000])
            last_edit = time.time()
            tg("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    if err and not review:
        fallback, ferr = polza([{"role": "system", "content": SYSTEM_REVIEWER},
                                {"role": "user", "content": prompt}], "review", max_tokens=900)
        review, err = fallback, ferr
    if err:
        return "denied", f"<b>Файл:</b> <code>{esc(path)}</code>\nРевью не удалось: {esc(err)}", err
    review = review or "(пустой ответ модели)"
    status = parse_status(review)
    with db() as c:
        c.execute("INSERT OR REPLACE INTO pending(path,content,ts,approved,status) VALUES(?,?,?,?,?)",
                  (path, content, now_local().isoformat(timespec="seconds"), 1 if status == "ok" else 0, status))
    clean_review = "\n".join(l for l in review.splitlines()
                             if "следующий шаг" not in l.lower() and "next step" not in l.lower())
    return status, f"<b>Файл:</b> <code>{esc(path)}</code>\n{clean_html(clean_review)}", None

def close_day(chat_id):
    """Бот сам закрывает день, когда ревью прошло. Возвращает текст или None."""
    n = plan_day()
    with db() as c:
        row = c.execute("SELECT done FROM progress WHERE day=?", (n,)).fetchone()
    if row and row["done"]:
        # День уже закрыт, но task_day мог залипнуть после старого /skip.
        # Чистим carry, НЕ трогая серию и не переякоривая offset.
        if get_setting("task_day"):
            del_setting("task_day")
            log_event("carry_clear", f"день {n} уже закрыт, task_day сброшен")
        return None
    with db() as c:
        c.execute("INSERT OR REPLACE INTO progress(day,done,done_at) VALUES(?,1,?)",
                  (n, now_local().isoformat(timespec="seconds")))
    # Закрыли отложенную задачу — смещаем якорь, чтобы завтра пошёл следующий день
    set_setting("day_offset", str(n - base_day()))
    del_setting("task_day")
    set_setting("streak", str(streak_now() + 1))
    bonus = ""
    if get_setting("freeze_pending") == "1":
        set_setting("freezes", str(freezes_now() + 1))
        set_setting("freeze_pending", "0")
        bonus = " +1 заморозка ❄"
        log_event("freeze_earned", f"day {n}")
    log_event("auto_close", f"day {n}")
    return f"<b>День {n} закрыт.</b> Серия: 🔥 {streak_now()}{bonus}."

def mentor_context(chat_id):
    """Факты о последнем ревью — чтобы наставник не выдумывал ошибки."""
    raw = get_setting(f"review:{chat_id}", "")
    if not raw:
        return ("Факты: ревью в этой сессии ещё не было. Не утверждай, что в коде есть ошибки, "
                "если нет их текста. Отвечай по существу и задавай вопросы только по делу.")
    try:
        ctx = json.loads(raw)
    except Exception:
        return ""
    return (f"Факты последнего ревью (день {ctx.get('day')}): "
            f"статусы файлов {ctx.get('files')}, день закрыт: {'да' if ctx.get('closed') else 'нет'}. "
            "Если статусы ok/unchanged — ошибок НЕТ, не выдумывай их и не проси 'исправить ошибки'. "
            "Если день закрыт — ответь, что делать дальше, а не 'до завтра'.")

def send_review_result(chat_id, results, draft_id=None):
    """Отчёт по файлам; коммит/пуш — в фоне, результат дописывается в то же сообщение."""
    if draft_id:
        finish_draft(draft_id)
    body = "\n\n".join(r[1] for r in results)
    statuses = [r[0] for r in results]
    bad = [s for s in statuses if s not in ("ok", "unchanged")]
    good = [s for s in statuses if s == "ok"]
    all_ok = bool(good) and not bad
    closed = close_day(chat_id) if all_ok else None
    files = []
    for r in results:
        m = re.search(r"<code>([^<]+)</code>", r[1])
        files.append(f"{m.group(1) if m else '?'}: {r[0]}")
    set_setting(f"review:{chat_id}", json.dumps(
        {"day": plan_day(), "files": files, "closed": bool(closed)}, ensure_ascii=False))
    markup = kb([[btn("Закрыть день", "done")]]) if all_ok else None
    if bad:
        footer = "<b>Следующий шаг:</b> внеси правки и пришли файл повторно."
    elif not good:
        footer = "<b>Изменений нет</b> — пришли файл с правками, чтобы закрыть день."
    else:
        footer = closed or ""
    text = (body + ("\n\n" + footer if footer else "")).strip()
    # ревью-баннер прикрепляем картинкой, текст всегда отдельным (он редактируется)
    message_id, last_chunk = send_with_banner(chat_id, "review", text,
                                              reply_markup=markup, force_reply=True)
    if all_ok:
        background_push(chat_id, message_id, last_chunk, markup=markup)

def cmd_today(chat_id=None):
    n = plan_day()
    e = ensure_day_entry(n, chat_id)
    mins = 60 if today_local().weekday() < 5 else 120
    with db() as c:
        done = c.execute("SELECT done FROM progress WHERE day=?", (n,)).fetchone()
    title = f"<b>День {n} — {esc(e[1])}</b> (~{mins} мин)"
    if get_setting("task_day"):
        title += " <i>(перенесено, задача не потеряна)</i>"
    if done and done["done"]:
        title += " | закрыт"
    spec = clean_html(plan_spec(n, draft_chat_id=chat_id))
    return title + "\n\n" + spec

def cmd_plan():
    with db() as c:
        done = set(r["day"] for r in c.execute("SELECT day FROM progress WHERE done=1"))
    cur = plan_day()
    last = max(len(PLAN), cur + 3)
    lines = [f"<b>План noxc</b> (старт <code>{PLAN_START}</code>, без потолка):"]
    for n in range(1, last + 1):
        e = PLAN[n - 1] if n <= len(PLAN) else day_entry(n)
        mark = "[x]" if n in done else ("->" if n == cur else "·")
        lines.append(f"{mark} Д{n:>2} {esc(e[1])} — <code>{esc(', '.join(e[3]))}</code>")
    lines.append("Дальше план продолжается по вехам из /ft.")
    return "\n".join(lines)

def cmd_status():
    spent, calls = spent_rub()
    n = plan_day()
    with db() as c:
        done = c.execute("SELECT COUNT(*) AS n FROM progress WHERE done=1").fetchone()["n"]
        pend = c.execute("SELECT path, status FROM pending ORDER BY path").fetchall()
    files = "\n".join(f"  <code>{esc(r['path'])}</code> — {esc(r['status'])}" for r in pend) or "  нет"
    return (
        f"<b>Проект:</b> noxc (День {n}, выполнено: {done})\n"
        f"<b>Репозиторий:</b> <code>{esc(FULL_REPO)}</code> @ <code>{esc(str(get_setting('head_sha', '—'))[:8])}</code>\n"
        f"<b>Модель:</b> <code>{esc(POLZA_MODEL)}</code>\n"
        f"<b>Бюджет:</b> {spent:.2f} ₽ / {BUDGET_RUB:.0f} ₽ "
        f"(осталось {budget_left():.2f} ₽, запросов: {calls})\n"
        f"<b>Серия:</b> 🔥 {streak_now()}\n"
        f"<b>Заморозки:</b> ❄ {freezes_now()}\n"
        f"<b>Пропуски:</b> {skips_used()} / {SKIPS_LIMIT} (осталось {max(0, SKIPS_LIMIT - skips_used())})\n"
        f"<b>Файлы:</b>\n{files}"
    )

def send_today_banner(chat_id, text, reply_markup=None):
    return send_with_banner(chat_id, "today", text, reply_markup=reply_markup,
                            values={"day": plan_day(), "streak": streak_now()})

def send_status_banner(chat_id, text, reply_markup=None):
    return send_with_banner(chat_id, "status", text, reply_markup=reply_markup,
                            values={"streak": streak_now(), "frosts": freezes_now(),
                                    "budget": f"{budget_left():.0f}"})

def cmd_help():
    return (
        "<b>kelv</b> — планировщик и ревью diff (только @itz_rival)\n"
        "<code>/today</code> — ТЗ дня без файлов\n"
        "<code>/files</code> — прислать нужные файлы\n"
        "<code>/spec</code> — пересобрать ТЗ\n"
        "<code>/plan</code> — план (без потолка в 30 дней)\n"
        "<code>/ft</code> — дополнить бриф (добавляется апдейтом с датой)\n"
        "<code>/change</code> — одна конкретная правка проекта\n"
        "<code>/cancel</code> — отменить /ft или /change\n"
        "<code>/stop</code> — поставить бота на паузу\n"
        "<code>/resume</code> — снять паузу\n"
        "<code>/graph</code> — граф зависимостей\n"
        "<code>/status</code> — прогресс и бюджет\n"
        "<code>/push</code> — запушить одобренные изменения\n"
        "<code>/done</code> — закрыть день (серия +1)\n"
        "<code>/skip</code> — перейти к следующему дню заочно (тратит 1 скип, серия держится)\n"
        "<code>/help</code> — эта справка\n\n"
        "Изменённый файл: document с именем <code>blockchain.rs</code> (путь не писать), "
        "несколько файлов — ZIP-архивом или альбомом. Любой текст — вопрос по проекту."
    )

def send_day_files(chat_id, n=None):
    n = n or plan_day()
    files = files_for_day(n, build_graph())
    if not files:
        send_with_banner(chat_id, "files", "Для этой фичи файлов в репо не нашлось. Напиши, что нужно.")
        return
    send_with_banner(chat_id, "files",
                     f"<b>Файлы дня {n}:</b> {len(files)}\n"
                     "Пришли изменённый документ: достаточно имени файла, путь определяю сам. "
                     "Несколько файлов — ZIP-архив или альбом.")
    for f in files:
        content = read_file(f)
        if content is not None:
            try:
                tg_document(chat_id, f, content, caption=f)
            except Exception as e:
                tg_html(chat_id, f"Не удалось отправить <code>{esc(f)}</code>: {esc(e)}")

def handle_text(chat_id, username, first_name, text):
    if not is_authorized(chat_id, username):
        return
    register(chat_id, username, first_name)
    t = text.strip()
    if is_paused():
        if t.startswith("/resume"):
            set_setting("bot:paused", "0")
            tg_html(chat_id, "<b>Бот запущен.</b> Обычный режим включён.")
        return  # всё остальное во время паузы игнорируется молча
    if t.startswith("/stop"):
        set_setting("bot:paused", "1")
        tg_html(chat_id, "<b>Бот остановлен.</b> Напоминания, ревью и вопросы на паузе. "
                "Вернуть: /resume.")
        return
    if t.startswith("/resume"):
        set_setting("bot:paused", "0")
        tg_html(chat_id, "<b>Бот уже был запущен.</b>")
        return
    if t.startswith("/cancel"):
        cancel_flow(chat_id); return
    if t.startswith("/change"):
        change_start(chat_id); return
    if t.startswith("/ft"):
        ft_start(chat_id); return
    if chat_id in FT_STATE and not t.startswith("/"):
        flow_answer(chat_id, t); return
    if t.startswith("/start"):
        n = plan_day()
        send_with_banner(chat_id, "start",
                         "<b>kelv</b>\nБесконечный план по вехам, ревью только diff и пуш одобренных изменений.",
                         reply_markup=kb([[btn(f"Начать День {n}", "start_day")]]))
        return
    if t.startswith("/today"):
        send_today_banner(chat_id, cmd_today(chat_id), reply_markup=BTN_TODAY); return
    if t.startswith("/files"):
        send_day_files(chat_id); return
    if t.startswith("/spec"):
        tg_html(chat_id, clean_html(plan_spec(plan_day(), force=True, draft_chat_id=chat_id)), reply_markup=BTN_TODAY); return
    if t.startswith("/plan"):
        tg_html(chat_id, cmd_plan()); return
    if t.startswith("/graph"):
        tg_html(chat_id, cmd_graph()); return
    if t.startswith("/status") or t.startswith("/budget"):
        send_status_banner(chat_id, cmd_status(), reply_markup=BTN_STATUS); return
    if t.startswith("/skip"):
        n2 = advance_day()
        tg_html(chat_id, f"<b>Заочный переход.</b> День {n2} перенесён на завтра — та же задача, ничего не теряем. Закроешь — получишь +1 заморозку ❄.\n\n" + cmd_today(chat_id),
                reply_markup=BTN_TODAY)
        return
    if t.startswith("/done"):
        msg = close_day(chat_id) or f"День {plan_day()} уже закрыт."
        tg_html(chat_id, msg + " Напомню завтра в "
                f"<code>{WEEKDAY_REMINDER if (today_local() + timedelta(days=1)).weekday() < 5 else WEEKEND_REMINDER}</code>.")
        return
    if t.startswith("/push"):
        do_push(chat_id); return
    if t.startswith("/help"):
        tg_html(chat_id, cmd_help()); return
    m = re.match(r"^(src/[\w/.-]+\.rs|README\.md|Cargo\.toml|\.github/[\w/.-]+)\s*\n([\s\S]+)$", t)
    if m:
        draft_id = start_draft(chat_id)
        status, report, _err = review_one(chat_id, m.group(1), m.group(2), draft_id)
        send_review_result(chat_id, [(status, report, _err)], draft_id)
        return
    mentor_answer(chat_id, t)

PENDING_DOCS = {}
DOC_QUIET_SEC = float(os.environ.get("DOC_QUIET_SEC", "2.5"))

def all_repo_paths():
    with db() as c:
        paths = set(r["path"] for r in c.execute("SELECT path FROM snapshots"))
    return sorted(paths)

def resolve_path(chat_id, name, caption=None):
    """Имя файла -> путь в репо. caption — только запасной вариант."""
    paths = all_repo_paths()
    if caption and caption in paths:
        return caption
    picked = get_setting(f"pick:{chat_id}")
    if picked and os.path.basename(picked) == name:
        return picked
    cands = [p for p in paths if os.path.basename(p) == name]
    if not cands:
        tg_html(chat_id, f"Не нашёл <code>{esc(name)}</code> в репо. Пришли файл с путём в caption.")
        return None
    if len(cands) == 1:
        return cands[0]
    day = set(files_for_day(plan_day(), build_graph()))
    cands.sort(key=lambda p: (p not in day, len(p)))
    tg_html(chat_id, f"<b>Неоднозначное имя:</b> <code>{esc(name)}</code>. Выбери путь:",
            kb([[btn(p, f"pick:{p}")] for p in cands[:6]]))
    return None

def save_and_review(chat_id, path, content, draft_id=None):
    full = os.path.join(REPO_DIR, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as f:
        f.write(content)
    return review_one(chat_id, path, content, draft_id)

def review_batch(chat_id, items):
    draft_id = start_draft(chat_id)
    results = []
    for path, content in items:
        results.append(save_and_review(chat_id, path, content, draft_id))
    send_review_result(chat_id, results, draft_id)

def process_zip(chat_id, data):
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:
        tg_html(chat_id, f"Не удалось открыть ZIP: {esc(e)}")
        return
    draft_id = start_draft(chat_id)
    results = []
    paths = set(all_repo_paths())
    for name in zf.namelist():
        if name.endswith("/"):
            continue
        base = os.path.basename(name)
        path = name if name in paths else resolve_path(chat_id, base, None)
        if not path:
            continue
        try:
            content = zf.read(name).decode("utf-8")
        except UnicodeDecodeError:
            tg_html(chat_id, f"Пропущен бинарный файл <code>{esc(name)}</code>.")
            continue
        results.append(save_and_review(chat_id, path, content, draft_id))
    if results:
        send_review_result(chat_id, results, draft_id)
    elif draft_id:
        finish_draft(draft_id)
        tg_html(chat_id, "В архиве не нашлось файлов проекта.")

def handle_document(chat_id, username, first_name, doc):
    """Файлы не ревьюим сразу: ждём, пока ученик допришлёт остальные."""
    if not is_authorized(chat_id, username):
        return
    register(chat_id, username, first_name)
    if is_paused():
        return
    data = tg_download(doc["file_id"])
    if data is None:
        tg_html(chat_id, "Файл слишком большой (лимит 2MB).")
        return
    name = doc.get("file_name") or "file"
    bucket = PENDING_DOCS.setdefault(chat_id, {"ts": 0.0, "items": []})
    bucket["ts"] = time.time()
    bucket["items"].append({"name": name,
                            "caption": (doc.get("caption") or "").strip(),
                            "data": data})

def flush_pending_docs():
    """Стартуем генерацию только после паузы в потоке файлов: всё пришло одной пачкой."""
    now = time.time()
    for chat_id, bucket in list(PENDING_DOCS.items()):
        if now - bucket["ts"] < DOC_QUIET_SEC:
            continue
        PENDING_DOCS.pop(chat_id, None)
        items = []
        paths = set(all_repo_paths())
        for entry in bucket["items"]:
            name = entry["name"]
            if name.lower().endswith(".zip"):
                try:
                    zf = zipfile.ZipFile(io.BytesIO(entry["data"]))
                except Exception as e:
                    tg_html(chat_id, f"Не удалось открыть ZIP: {esc(e)}")
                    continue
                for zn in zf.namelist():
                    if zn.endswith("/"):
                        continue
                    base = os.path.basename(zn)
                    path = zn if zn in paths else resolve_path(chat_id, base, None)
                    if not path:
                        continue
                    try:
                        items.append((path, zf.read(zn).decode("utf-8")))
                    except UnicodeDecodeError:
                        tg_html(chat_id, f"Пропущен бинарный файл <code>{esc(zn)}</code>.")
                continue
            try:
                content = entry["data"].decode("utf-8")
            except UnicodeDecodeError:
                tg_html(chat_id, "Нужен текстовый файл в UTF-8.")
                continue
            path = resolve_path(chat_id, name, entry["caption"] or None)
            if path:
                items.append((path, content))
        if not items:
            continue
        draft_id = start_draft(chat_id)
        results = [save_and_review(chat_id, path, content, draft_id) for path, content in items]
        send_review_result(chat_id, results, draft_id)

def is_authorized(chat_id, username):
    uname = (username or "").lower().lstrip("@")
    if uname and uname == ALLOWED_USERNAME:
        return True
    return False

def register(chat_id, username, first_name):
    with db() as c:
        c.execute("INSERT INTO chats(chat_id,username,first_name) VALUES(?,?,?) "
                  "ON CONFLICT(chat_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
                  (chat_id, username or "", first_name or ""))

def do_push(chat_id):
    with db() as c:
        rows = c.execute("SELECT path, status FROM pending").fetchall()
    if not rows:
        tg_html(chat_id, "Одобренных изменений нет. Пришли файл — бот ревьюит diff.")
        return
    bad = [r for r in rows if r["status"] != "ok"]
    if bad:
        lst = "\n".join(f"  <code>{esc(r['path'])}</code> — {esc(r['status'])}" for r in bad)
        tg_html(chat_id, "<b>Пуш заблокирован:</b> не все файлы приняты.\n" + lst +
                "\nПришли исправленные версии — статусы обновятся.")
        return
    # Отвечаем сразу, пуш делаем в фоне и дописываем результат в это же сообщение
    message_id, _last = tg_html_msg(chat_id, "<b>Пуш в фоне…</b>")
    background_push(chat_id, message_id)

def handle_callback(cb):
    tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    frm = cb.get("from") or {}
    if chat_id is None or not is_authorized(chat_id, frm.get("username")):
        return
    register(chat_id, frm.get("username"), frm.get("first_name"))
    if is_paused():
        return
    data = (cb.get("data") or "").strip()
    if data == "start_day":
        send_today_banner(chat_id, cmd_today(chat_id), reply_markup=BTN_TODAY)
    elif data == "files":
        send_day_files(chat_id)
    elif data == "spec":
        tg_html(chat_id, clean_html(plan_spec(plan_day(), force=True, draft_chat_id=chat_id)), reply_markup=BTN_TODAY)
    elif data == "ask":
        tg_html(chat_id, "Напиши вопрос по noxc — отвечу по проекту.")
    elif data == "push":
        do_push(chat_id)
    elif data == "skip_day":
        n2 = advance_day()
        tg_html(chat_id, f"<b>Заочный переход.</b> День {n2} перенесён на завтра — та же задача, ничего не теряем. Закроешь — получишь +1 заморозку ❄.\n\n" + cmd_today(chat_id),
                reply_markup=BTN_TODAY)
    elif data == "done":
        tg_html(chat_id, close_day(chat_id) or f"День {plan_day()} уже закрыт.")
    elif data == "status":
        send_status_banner(chat_id, cmd_status(), reply_markup=BTN_STATUS)
    elif data == "graph":
        tg_html(chat_id, cmd_graph())
    elif data.startswith("pick:"):
        path = data[5:]
        with db() as c:
            c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (f"pick:{chat_id}", path))
        tg_html(chat_id, f"Путь выбран: <code>{esc(path)}</code>. Пришли файл.")
    elif data == "close":
        try:
            tg("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg.get("message_id"),
                                          "reply_markup": {"inline_keyboard": []}})
        except Exception:
            pass

def setup_identity():
    """Имя и описание бота в Telegram."""
    for method, payload in (
        ("setMyName", {"name": "kelv", "language_code": "ru"}),
        ("setMyShortDescription", {"short_description": "План фич, ревью diff и коммиты в noxc.", "language_code": "ru"}),
        ("setMyDescription", {"description": "kelv — ежедневный планировщик разработки noxc: ТЗ фичи, проверка синтаксиса, ревью только diff, автоматические коммиты, серия и заморозки.", "language_code": "ru"}),
    ):
        try:
            tg(method, payload)
        except Exception as e:
            print(method + ":", e, flush=True)

def setup_commands():
    commands = [
        {"command": "today", "description": "ТЗ дня"},
        {"command": "files", "description": "Скачать файлы фичи"},
        {"command": "spec", "description": "Пересобрать ТЗ"},
        {"command": "plan", "description": "План без потолка"},
        {"command": "ft", "description": "Добавить апдейт брифа"},
        {"command": "change", "description": "Одна правка в проект"},
        {"command": "cancel", "description": "Отменить опрос"},
        {"command": "stop", "description": "Пауза бота"},
        {"command": "resume", "description": "Снять паузу"},
        {"command": "graph", "description": "Граф проекта"},
        {"command": "status", "description": "Прогресс и бюджет"},
        {"command": "push", "description": "Запушить одобренные изменения"},
        {"command": "done", "description": "Закрыть день (серия +1)"},
        {"command": "skip", "description": "Перенести задачу на завтра (не терять)"},
        {"command": "help", "description": "Справка"},
    ]
    try:
        tg("setMyCommands", {"commands": commands, "language_code": "ru"})
    except Exception as e:
        print("setMyCommands:", e, flush=True)

# ---------------- планировщик ----------------
def check_schedule():
    now = now_local()
    hhmm = WEEKEND_REMINDER if now.weekday() >= 5 else WEEKDAY_REMINDER
    try:
        hh, mm = map(int, hhmm.split(":"))
    except Exception:
        return
    slot = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if now < slot or (now - slot) > timedelta(minutes=90):
        return
    key = f"reminder:{now.date().isoformat()}"
    if get_setting(key):
        return
    set_setting(key, "1")
    for cid in owner_chats():
        send_today_banner(cid, "<b>Время noxc.</b>\n\n" + cmd_today(cid), reply_markup=BTN_TODAY)

def main():
    if not BOT_TOKEN or not POLZA_API:
        print("Нужны BOT_TOKEN и POLZA_API в .env", file=sys.stderr)
        sys.exit(1)
    init_db()
    try:
        clone_repo()
    except Exception as e:
        log_event("clone_error", str(e))
        print("clone error:", e, flush=True)
    setup_identity()
    setup_commands()
    print(f"kelv старт: {FULL_REPO}, модель {POLZA_MODEL}, бюджет ₽{BUDGET_RUB}", flush=True)
    offset = int(get_setting("tg_offset", "0"))
    while True:
        try:
            resp = tg("getUpdates", {"offset": offset + 1, "timeout": 25,
                                     "allowed_updates": ["message", "callback_query"]}, timeout=35)
            updates = resp.get("result", [])
            # защита от устаревшего offset (например, после смены токена):
            # Telegram может вернуть апдейты старше сохранённого offset — сбрасываемся
            if updates:
                mids = [u.get("update_id", 0) for u in updates]
                if offset and min(mids) < offset - 1000:
                    offset = min(mids) - 1
                    set_setting("tg_offset", str(offset))
                    log_event("offset_reset", f"{offset} -> {min(mids)}")
                    continue
            for upd in updates:
                offset = max(offset, upd.get("update_id", 0))
                if upd.get("callback_query"):
                    try:
                        handle_callback(upd["callback_query"])
                    except Exception:
                        traceback.print_exc()
                    continue
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                frm = msg.get("from") or {}
                try:
                    if msg.get("document"):
                        handle_document(chat.get("id"), frm.get("username"), frm.get("first_name"), msg["document"])
                    else:
                        text = (msg.get("text") or "").strip()
                        if text:
                            handle_text(chat.get("id"), frm.get("username"), frm.get("first_name"), text)
                except Exception:
                    traceback.print_exc()
                    try: tg_send(chat.get("id"), "Внутренняя ошибка — посмотри bot.log")
                    except Exception: pass
            set_setting("tg_offset", str(offset))
            if not is_paused():
                flush_pending_docs()
                rollover_check()
                check_schedule()
        except KeyboardInterrupt:
            break
        except Exception as e:
            print("loop:", e, flush=True)
            time.sleep(5)

if __name__ == "__main__":
    main()
