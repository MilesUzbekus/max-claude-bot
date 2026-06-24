"""agent_bot_patch.py -- Stage-2 owner->max-ops routing for agent_bot.py (.77).

Apply as 5 surgical edits to agent_bot.py. Copy the constants and the helpers
(run_owner_agent / _ssh / _sign) into agent_bot.py, then replace the owner branch
as shown in EDIT 4. Nothing here weakens the existing non-owner OpenAI path.

Identity fixes (review-critical): a message reaches the agent ONLY if
  role == 'owner' AND recipient.chat_id == OWNER_CHAT AND the body is NOT a
  bridge forward (starts with the bridge prefix). max-ops re-verifies
  uid+chat+nonce+task-hash, so a forged user_id alone is insufficient.
"""

import asyncio, hashlib, hmac, json, os, time

# ---- EDIT 1: constants (after PROXY = ...) ----
OWNER_AGENT_ENABLED = os.environ.get("OWNER_AGENT", "0") == "1"   # kill-switch, default OFF
MAXOPS_SSH_HOST = os.environ.get("MAXOPS_HOST", "MAXOPS_HOST_PLACEHOLDER")
MAXOPS_SSH_USER = "maxrunner"
MAXOPS_SSH_KEY = "/etc/max-agent/maxops_id"
MAXOPS_KNOWN_HOSTS = "/etc/max-agent/known_hosts"
HMAC_KEY_FILE = "/etc/max-agent/transport_hmac.key"
OWNER_UID = int(os.environ.get("OWNER_UID", "0"))
OWNER_CHAT = int(os.environ.get("OWNER_CHAT", "0"))   # owner private dialog chat id (second identity factor)
BRIDGE_PREFIX = "[TG "               # forwarded TG messages: never dispatch as a task
AGENT_TIMEOUT = 180
AGENT_SEM = asyncio.Semaphore(1)
_RATE = {"win": 0, "n": 0}
RATE_MAX_PER_MIN = 6


def _rate_ok():
    w = int(time.time() // 60)
    if w != _RATE["win"]:
        _RATE["win"] = w; _RATE["n"] = 0
    _RATE["n"] += 1
    return _RATE["n"] <= RATE_MAX_PER_MIN


# ---- EDIT 2: signing helpers + governed-agent runner ----
def _hmac_key():
    with open(HMAC_KEY_FILE, "rb") as f:
        return f.read().strip()


def _sign(role, uid, chat, nonce, ts, task_hash):
    msg = f"{role}:{uid}:{chat}:{nonce}:{ts}:{task_hash}".encode()
    return hmac.new(_hmac_key(), msg, hashlib.sha256).hexdigest()


async def _ssh(argv, stdin_bytes=None, timeout=20):
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill(); await proc.wait()
        return 124, b"", b"timeout"
    return proc.returncode, out, err


def _ssh_base():
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={MAXOPS_KNOWN_HOSTS}",
            "-i", MAXOPS_SSH_KEY, f"{MAXOPS_SSH_USER}@{MAXOPS_SSH_HOST}"]


async def run_owner_agent(task_text: str) -> str:
    if not _rate_ok():
        return "Слишком много задач подряд. Подожди минуту."
    async with AGENT_SEM:
        rc, out, err = await _ssh(_ssh_base() + ["maxops-agent nonce"], timeout=12)
        if rc != 0 or not out.strip():
            return "Мозг недоступен (не выдан nonce). Проверь брокер/связь с max-ops."
        nonce = out.decode("utf-8", "replace").strip()
        ts = int(time.time())
        thash = hashlib.sha256(task_text.encode("utf-8")).hexdigest()
        sig = _sign("owner", OWNER_UID, OWNER_CHAT, nonce, ts, thash)
        remote = f"maxops-agent owner {OWNER_UID} {OWNER_CHAT} {nonce} {ts} {sig}"
        rc, out, err = await _ssh(_ssh_base() + [remote],
                                  stdin_bytes=task_text.encode("utf-8"), timeout=AGENT_TIMEOUT)
    if rc == 124:
        return "Задача выполнялась слишком долго — прервал. Проверь аудит на max-ops."
    if rc == 90:
        return "Мозг недоступен (брокер/ключ). Это инфраструктура, не блок-лист — проверь max-ops."
    if rc != 0:
        e = (err[:200] if err else b"").decode("utf-8", "replace")
        print("AGENT_DENY rc=", rc, e)
        return ("Сервер отклонил задачу (граница безопасности или идентичность). "
                "Если операция в блок-листе — её можно сделать только с твоей рабочей станции.")
    try:
        payload = json.loads(out.decode("utf-8", "replace"))
        if payload.get("is_error"):
            return "Агент вернул ошибку выполнения. Подробности — в аудите на max-ops."
        return (payload.get("result") or "(пустой ответ агента)").strip()
    except Exception:
        return out.decode("utf-8", "replace").strip() or "(пустой ответ агента)"


# ---- EDIT 3: REMOVE in-band /role|/enroll from handle_owner_cmd ----
#   Delete the `if cmd in ("/role", "/enroll")` block entirely. enrollment.json is
#   now root:claude 0640; the bot only READS it. Keep /list and /help. Roles are
#   NEVER mutated over Max -- only from the workstation.


# ---- EDIT 4: owner branch (replace the role=="owner" body in main()) ----
#   parsed = parse_cmd(text)
#   if parsed:
#       res = await handle_owner_cmd(s, tok, data, unknowns, parsed[0], parsed[1])
#       if res is not None:
#           reply, _ = res
#           await send_message(s, tok, chat_id, reply)
#           continue
#   is_forward = (text or "").lstrip().startswith(BRIDGE_PREFIX)
#   if OWNER_AGENT_ENABLED and chat_id == OWNER_CHAT and not is_forward:
#       await send_message(s, tok, chat_id, "Принял, выполняю на сервере…")
#       answer = await run_owner_agent(text)
#   else:
#       if is_forward:
#           print("OWNER_FORWARD_SKIP: bridged message not dispatched to agent")
#       answer = await ask_llm(s, chat_id, role, name, text)
#   st, _ = await send_message(s, tok, chat_id, answer)
#   print(f"OWNER uid={uid} agent={OWNER_AGENT_ENABLED and chat_id==OWNER_CHAT and not is_forward} status={st}")
#   continue


# ---- EDIT 5: non-owner roles unchanged -> ask_llm only; no SSH path reachable.
