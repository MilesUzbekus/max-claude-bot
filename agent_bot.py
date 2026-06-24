"""Max agent bot — v1 (Stage 1): OpenAI brain + owner role-assignment.

- Single long-poll consumer of max-tdbot /updates (Authorization header auth).
- Layer 1 allowlist gate from enrollment.json (sender.user_id -> role), reloaded
  each poll cycle so /role edits take effect live.
    * KNOWN owner -> owner commands (/role, /list, /help); else LLM answer.
    * KNOWN other -> LLM answer (read-only assistant, role-aware).
    * IGNORED (role "ignore") -> silently dropped.
    * UNKNOWN -> record, polite reply, notify owner ONCE for enrollment.
- Brain: OpenAI Chat Completions via the office proxy (RU geo-block bypass).
  Read-only: no system/tool access. Per-user in-memory conversation history.

Env: MAXTOK (Max token), OPENAI_API_KEY, optional LLM_MODEL, HTTP_PROXY_URL.
Tokens never printed.
"""

import asyncio
import json
import os
import sys
import time

import aiohttp

API = "https://botapi.max.ru"
OPENAI_URL = "https://api.openai.com/v1/chat/completions"
MODEL = os.environ.get("LLM_MODEL", "gpt-4o-mini")
PROXY = os.environ.get("HTTP_PROXY_URL", "http://proxy.local:8118")

BASE = os.path.dirname(os.path.abspath(__file__))
ALLOWLIST_PATH = os.path.join(BASE, "enrollment.json")
UNKNOWN_PATH = os.path.join(BASE, "unknown_users.json")
VALID_ROLES = {"owner", "accountant", "installer", "ignore"}

HISTORY = {}          # chat_id -> [{"role","content"}, ...]
MAX_TURNS = 12        # keep last N messages per user

# Stage-2 governed sysadmin agent on max-ops (.82), invoked by owner via /ops
MAXOPS_HOST = os.environ.get("MAXOPS_HOST", "MAXOPS_HOST_PLACEHOLDER")
MAXOPS_KEY = os.environ.get("MAXOPS_KEY", "/etc/max-agent/maxops_id")
MAXOPS_USER = os.environ.get("MAXOPS_USER", "mxagent")


async def run_ops_agent(role: str, task: str) -> str:
    """Route an owner task to the governed Claude sysadmin agent on max-ops via a
    forced-command SSH transport. The agent runs restricted (opstools only + hook
    backstop). Kill-switch lives in /etc/max-agent/agent_role.json on max-ops."""
    task = (task or "").strip()[:3500]
    if not task:
        return "Пустое сообщение."
    payload = f"{(role or 'installer').strip()}\n{task}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-i", MAXOPS_KEY, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=15",
            f"{MAXOPS_USER}@{MAXOPS_HOST}",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
    except Exception as e:  # noqa: BLE001
        return f"Не удалось запустить агента: {type(e).__name__}"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(payload.encode("utf-8")), timeout=190)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return "Агент не ответил вовремя (таймаут)."
    txt = out.decode("utf-8", "replace").strip()
    noise = ("Pseudo-terminal", "Permanently added", "Warning: ")
    txt = "\n".join(l for l in txt.splitlines() if not any(n in l for n in noise)).strip()
    return txt or "(агент вернул пустой ответ)"


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def derive(data):
    users = data.get("users", [])
    allow = {u["user_id"]: u for u in users if u.get("role") != "ignore"}
    ignored = {u["user_id"] for u in users if u.get("role") == "ignore"}
    owner_chat = None
    for u in users:
        if u.get("role") == "owner" and u.get("dialog_chat_id"):
            owner_chat = u["dialog_chat_id"]
            break
    bot_id = (data.get("bot") or {}).get("user_id")
    return allow, ignored, owner_chat, bot_id


def now_date():
    return time.strftime("%Y-%m-%d")


def now_ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


async def send_message(session, tok, chat_id, text):
    if not chat_id:
        return 0, {}
    async with session.post(
        f"{API}/messages",
        headers={"Authorization": tok},
        params={"chat_id": str(chat_id)},
        json={"text": text},
    ) as r:
        try:
            body = await r.json()
        except Exception:
            body = {}
        return r.status, body


def system_prompt(role, name):
    return (
        "Ты — внутренний ассистент компании (группа Цитадель / ТДБ / Естественный Интеллект) "
        "в мессенджере Max. "
        f"Собеседник: {name}, его роль в системе: {role}. "
        "Отвечай по-русски, кратко и по делу, дружелюбно. "
        "У тебя НЕТ доступа к серверам, 1С, Odoo, файлам или интернету — ты помогаешь только текстом: "
        "отвечаешь на вопросы, объясняешь, помогаешь формулировать. "
        "Если просят выполнить что-то в системах (создать заявку, посмотреть/изменить данные) — "
        "честно скажи, что пока этого не умеешь, эта возможность появится позже. "
        "Не выдумывай факты о компании, которых не знаешь."
    )


async def ask_llm(session, chat_id, role, name, user_text):
    key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    if not key:
        return f"[echo, мозг не настроен] {user_text}"
    hist = HISTORY.setdefault(chat_id, [])
    hist.append({"role": "user", "content": user_text})
    del hist[:-MAX_TURNS]
    messages = [{"role": "system", "content": system_prompt(role, name)}] + hist
    payload = {"model": MODEL, "messages": messages, "max_tokens": 800, "temperature": 0.3}
    headers = {"Authorization": f"Bearer {key}", "content-type": "application/json"}
    try:
        async with session.post(
            OPENAI_URL, headers=headers, json=payload, proxy=PROXY,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as r:
            st = r.status
            d = await r.json()
        if st == 200:
            ans = (d["choices"][0]["message"]["content"] or "").strip()
            hist.append({"role": "assistant", "content": ans})
            del hist[:-MAX_TURNS]
            usage = d.get("usage", {})
            print(f"LLM_OK chat={chat_id} tokens={usage.get('total_tokens')}")
            return ans or "(пустой ответ)"
        print("LLM_ERR", st, json.dumps(d, ensure_ascii=False)[:200])
        return "Извини, не получилось получить ответ от модели. Попробуй ещё раз чуть позже."
    except Exception as e:  # noqa: BLE001
        print("LLM_EXC", type(e).__name__)
        return "Извини, сейчас нет связи с моделью. Попробуй позже."


def parse_cmd(text):
    t = (text or "").strip()
    if not t.startswith("/"):
        return None
    parts = t.split()
    return parts[0].lower(), parts[1:]


async def handle_owner_cmd(session, tok, data, unknowns, cmd, args):
    if cmd in ("/role", "/enroll"):
        if len(args) < 2:
            return ("Использование: /role <user_id> <owner|accountant|installer|ignore>", False)
        try:
            uid = int(args[0])
        except ValueError:
            return (f"user_id должен быть числом, получено: {args[0]!r}", False)
        role = args[1].lower()
        if role not in VALID_ROLES:
            return (f"Неизвестная роль {role!r}. Допустимо: owner, accountant, installer, ignore.", False)
        u = unknowns.get(str(uid), {})
        users = data.setdefault("users", [])
        existing = next((x for x in users if x.get("user_id") == uid), None)
        if existing:
            existing["role"] = role
            if u.get("name") and not existing.get("name"):
                existing["name"] = u.get("name")
            if u.get("chat_id") and not existing.get("dialog_chat_id"):
                existing["dialog_chat_id"] = u.get("chat_id")
            who = existing.get("name") or uid
        else:
            users.append({"user_id": uid, "name": u.get("name"), "username": u.get("username"),
                          "role": role, "dialog_chat_id": u.get("chat_id"), "captured": now_date()})
            who = u.get("name") or uid
        unknowns.pop(str(uid), None)
        save_json(ALLOWLIST_PATH, data)
        save_json(UNKNOWN_PATH, unknowns)
        dchat = u.get("chat_id") or (existing.get("dialog_chat_id") if existing else None)
        if dchat and role != "ignore":
            await send_message(session, tok, dchat, f"Тебе назначена роль: {role}. Доступ открыт — пиши.")
        return (f"Готово: {who} → роль {role}. Allowlist обновлён.", True)

    if cmd in ("/list", "/who"):
        lines = ["Доступ (allowlist):"]
        for x in data.get("users", []):
            lines.append(f"  {x.get('user_id')} {x.get('name')} — {x.get('role')}")
        if unknowns:
            lines.append("Ожидают роль:")
            for v in unknowns.values():
                un = f"@{v.get('username')}" if v.get("username") else "(без username)"
                lines.append(f"  {v.get('user_id')} {v.get('name')} {un}")
        return ("\n".join(lines), False)

    if cmd == "/help":
        return ("Команды владельца:\n"
                "/role <user_id> <owner|accountant|installer|ignore> — назначить роль\n"
                "/list — список доступа и ожидающих\n"
                "Любое обычное сообщение — задача Claude-агенту (статусы серверов, логи, диск, вопросы).", False)
    return None


async def main() -> None:
    tok = (os.environ.get("MAXTOK") or "").strip()
    if not tok:
        tok = sys.stdin.readline().strip()
    if not tok:
        print("NO_TOKEN")
        return

    data = load_json(ALLOWLIST_PATH, {})
    allow, ignored, owner_chat, bot_id = derive(data)
    brain = "Claude (max-ops .82)"
    print(f"AGENT_UP allow_ids={list(allow)} owner_chat={owner_chat} bot_id={bot_id} brain={brain} proxy={PROXY}")
    sys.stdout.flush()

    marker = None
    async with aiohttp.ClientSession() as s:
        if owner_chat:
            st, _ = await send_message(
                s, tok, owner_chat,
                f"[v2] Агент на Claude запущен ({brain}). Пиши обычным языком — пойму. Команды владельца: /help",
            )
            print(f"STARTUP_PING owner_chat={owner_chat} status={st}")
            sys.stdout.flush()

        while True:
            params = {"timeout": "25"}
            if marker is not None:
                params["marker"] = str(marker)
            try:
                async with s.get(
                    f"{API}/updates", headers={"Authorization": tok}, params=params,
                    timeout=aiohttp.ClientTimeout(total=35),
                ) as r:
                    d = await r.json()
            except Exception as e:  # noqa: BLE001
                print("POLL_ERR", type(e).__name__)
                sys.stdout.flush()
                await asyncio.sleep(2)
                continue

            if not isinstance(d, dict):
                continue
            marker = d.get("marker") or marker

            data = load_json(ALLOWLIST_PATH, data)
            unknowns = load_json(UNKNOWN_PATH, {})
            allow, ignored, owner_chat, bot_id = derive(data)

            for u in d.get("updates", []) or []:
                if u.get("update_type") != "message_created":
                    continue
                msg = u.get("message") or {}
                sender = msg.get("sender") or {}
                recip = msg.get("recipient") or {}
                body = msg.get("body") or {}
                uid = sender.get("user_id")
                if uid is None or uid == bot_id:
                    continue
                chat_id = recip.get("chat_id")
                text = body.get("text") or ""
                name = sender.get("name")
                uname = sender.get("username")

                if uid in allow:
                    role = allow[uid].get("role")
                    if role == "owner":
                        parsed = parse_cmd(text)
                        if parsed:
                            res = await handle_owner_cmd(s, tok, data, unknowns, parsed[0], parsed[1])
                            if res is not None:
                                reply, changed = res
                                await send_message(s, tok, chat_id, reply)
                                if changed:
                                    allow, ignored, owner_chat, bot_id = derive(data)
                                print(f"OWNER_CMD {parsed[0]} changed={changed}")
                                sys.stdout.flush()
                                continue
                    answer = await run_ops_agent(role, text)
                    st, _ = await send_message(s, tok, chat_id, answer)
                    print(f"ANSWER uid={uid} role={role} status={st}")
                elif uid in ignored:
                    print(f"IGNORED uid={uid}")
                else:
                    key = str(uid)
                    first = key not in unknowns
                    prev = unknowns.get(key, {})
                    unknowns[key] = {
                        "user_id": uid, "name": name, "username": uname, "chat_id": chat_id,
                        "last_text": text, "first_seen": prev.get("first_seen") or now_ts(),
                        "last_seen": now_ts(),
                    }
                    save_json(UNKNOWN_PATH, unknowns)
                    await send_message(s, tok, chat_id,
                                       "Привет! Тебя пока нет в списке доступа — заявка отправлена администратору.")
                    if first and owner_chat:
                        link = f"@{uname}" if uname else f"(без username; id {uid})"
                        await send_message(s, tok, owner_chat,
                                           "Новый пользователь написал боту:\n"
                                           f"Имя: {name}\nID: {uid}\nАккаунт: {link}\nНаписал: {text!r}\n\n"
                                           f"Назначь роль: /role {uid} <owner|accountant|installer|ignore>")
                    print(f"UNKNOWN uid={uid} notified_owner={first}")
                sys.stdout.flush()


if __name__ == "__main__":
    asyncio.run(main())
