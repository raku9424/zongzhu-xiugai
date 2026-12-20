"""Gateway: a sentence from the board goes to the first skill that takes it, else to the current AI.

Config (`gateway` in .config.yaml, optional):

    gateway:
      skills: [local_music]   # tried in this order; [] = none
      agent: grok_bot         # the AI that gets the rest; empty = upstream chat model
      call_names:             # optional: replaces a module's own call names
        grok_bot: [硬件]

Calling an AI by name at the start ("嗨 硬件，帮我……") hands the rest straight to it and makes
it this board's AI from then on (kept in data/agent_sessions.json); the name alone gets "我在。".

Without the section the order is the one before the gateway: local music, then the Bot.
A connection can narrow the skills with `conn.gateway_skills` (a list of names): the Xiaomi speaker
sets [] so its sentences only go to the AI, and music (played on this Mac) never starts for it.
Skills are in core/gateway/skills/ (see skill.py), AIs in core/gateway/agents/ (see agent.py).
"""
import json
import re
import time
import uuid

from core.gateway import agent_store, builtin, status, waiting
from core.gateway.agent import Agent, hand_over
from core.gateway.skill import Skill

TAG = "gateway"
DEFAULT_SKILLS = ["local_music"]
DEFAULT_AGENT = "grok_bot"
MODE_DSH = "dsh"
MODE_XIAOZHI = "xiaozhi"
MODE_LABELS = {MODE_DSH: "DSH", MODE_XIAOZHI: "小智"}

SKILLS: dict = {}
AGENTS: dict = {}


def register_skill(skill: Skill):
    SKILLS[skill.name] = skill


def register_agent(agent: Agent):
    AGENTS[agent.name] = agent


for _skill in builtin.SKILLS:
    register_skill(_skill)
for _agent in builtin.AGENTS:
    register_agent(_agent)


def _settings(config):
    gateway = config.get("gateway") or {}
    skills = gateway.get("skills", DEFAULT_SKILLS)
    agent = gateway.get("agent", DEFAULT_AGENT)
    return list(skills or []), agent or None


def mode():
    """The live conversation mode, saved by the gateway page / voice command.

    DSH is the existing route (skills, call names, then the configured AI). 小智 bypasses
    the gateway's AI layers and lets the upstream xiaozhi chat pipeline answer with its LLM.
    """
    from core.gateway import settings

    value = settings.get("mode")
    return value if value in MODE_LABELS else MODE_DSH


def _xiaozhi_llm(config):
    name = (config.get("selected_module") or {}).get("LLM") or ""
    details = (config.get("LLM") or {}).get(name) or {}
    key = str(details.get("api_key") or "")
    ready = bool(details) and details.get("type") != "bot_only" and bool(key) and "你的" not in key
    return {"llm": name, "model": details.get("model_name") or name, "ready": ready}


def mode_info(config):
    """What the gateway page needs to draw the 小智 / DSH switch."""
    value = mode()
    name = _settings(config)[1]
    agent = AGENTS.get(name)
    return {"value": value, "label": MODE_LABELS[value],
            "dsh": {"label": agent.label(config) if agent is not None and agent.enabled(config) else "DSH"},
            "xiaozhi": _xiaozhi_llm(config)}


def active_skills(config):
    """The skills in the configured order that are switched on; unknown names are left out."""
    skills = (SKILLS.get(name) for name in _settings(config)[0])
    return [skill for skill in skills if skill is not None and skill.enabled(config)]


def _skill_names(conn):
    names = getattr(conn, "gateway_skills", None)
    return _settings(conn.config)[0] if names is None else list(names)


def connection_skills(conn):
    """The skills this connection uses (see the module doc), in order."""
    skills = (SKILLS.get(name) for name in _skill_names(conn))
    return [skill for skill in skills if skill is not None and skill.enabled(conn.config)]


def agent_call_names(config) -> dict:
    """{AI module name: [call names]} for the AIs that are switched on. Names set on the gateway page
    (data/gateway_settings.json) come first, then `gateway.call_names` in the config, then the module's own."""
    from core.gateway import settings

    custom = (config.get("gateway") or {}).get("call_names")
    custom = dict(custom) if isinstance(custom, dict) else {}
    saved = settings.get("call_names")
    custom.update(saved if isinstance(saved, dict) else {})
    return {name: custom.get(name, agent.names(config)) for name, agent in AGENTS.items() if agent.enabled(config)}


def agent_name(conn):
    """This board's AI: the one it last called by name, else the configured one (None: upstream chat)."""
    if mode() == MODE_XIAOZHI:
        return None
    chosen = getattr(conn, "gateway_agent", None)
    if chosen is None:
        device = getattr(conn, "device_id", None)
        chosen = conn.gateway_agent = (agent_store.get(device) if device else "") or ""
    agent = AGENTS.get(chosen)
    if agent is not None and agent.enabled(conn.config):
        return chosen
    return _settings(conn.config)[1]


def active_agent(conn):
    """This board's AI when it is known and switched on, else None."""
    agent = AGENTS.get(agent_name(conn))
    return agent if agent is not None and agent.enabled(conn.config) else None


def hotwords(config) -> list:
    names = ([] if mode() == MODE_XIAOZHI else
             [word for value in agent_call_names(config).values()
              for word in ([value] if isinstance(value, str) else value or ())])
    return names + [word for skill in active_skills(config) for word in skill.hotwords(config)]


def warm(conn):
    """A board connected: synthesize the fixed replies (AI first), then let each module start up."""
    import asyncio

    from core.handle import grokBotPhrases

    agent = active_agent(conn)
    modules = ([agent] if agent else []) + connection_skills(conn)
    texts = [text for module in modules for text in module.phrases(conn.config)]
    if texts:
        asyncio.create_task(grokBotPhrases.warm(conn, list(dict.fromkeys(texts))))
    for module in modules:
        module.warm(conn)
    if agent and agent.answers_later:
        waiting.start(conn, agent)


def on_listen(conn):
    waiting.resume_input(conn)
    agent = active_agent(conn)
    for module in ([agent] if agent else []) + connection_skills(conn):
        module.on_listen(conn)


def _warn(conn, message):
    logger = getattr(conn, "logger", None)
    if logger is not None:
        logger.bind(tag=TAG).warning(message)


# G19c (2026-11-02 实测，"对"被交给了 Bot): a sentence that is only one of these is not sent anywhere.
# A confirmation still goes to the AI when its last answer, within CONFIRM_SECONDS, asked a question.
FILLERS = {"嗯", "嗯嗯", "啊", "哦", "噢", "呃", "额", "唉", "哎", "诶"}
CONFIRMATIONS = {"对", "对对", "对的", "是", "是的", "好", "好的", "行", "可以"}
CONFIRM_SECONDS = 120


def _asked_a_question(conn):
    said = getattr(conn, "gateway_last_said", None)
    if not said or time.time() - said[0] > CONFIRM_SECONDS:
        return False
    end = said[1].rstrip("。！!…~～ \n")
    return "？" in end[-40:] or "?" in end[-40:] or end.endswith(("吗", "呢"))


def is_filler(conn, text):
    plain = re.sub(r"[\W_]", "", text or "")
    return plain in FILLERS or (plain in CONFIRMATIONS and not _asked_a_question(conn))


async def dispatch(conn, text) -> bool:
    """True when a skill or the AI took the sentence; False leaves it to the upstream chat flow."""
    record = status.begin(conn, text)
    if is_filler(conn, text):
        # Nothing is said either: the device keeps listening for the real sentence
        conn.logger.bind(tag=TAG).info(f"只有语气词，不提交: {text}")
        status.finish(record, "filter", "语气词，不提交")
        return True
    mode_command = _mode_command(conn, text)
    if mode_command:
        action, value = mode_command
        if action == "set":
            await set_mode(value, conn.config, speak_to=conn, user_text=text)
            target = "模式切换"
        else:
            message = _mode_query_message(conn.config)
            await _announce_mode(conn, message, user_text=text)
            target = "查询模式"
        status.finish(record, "skill", target)
        return True
    kind = status.classify(conn, text)
    conn.gateway_not_sent = None
    call = None if kind else _call_name(conn, text)
    if call:
        layer, target, handled = await _answer_call(conn, text, *call)
    else:
        layer, target, handled = await _route(conn, text)
    if handled and layer == "agent" and getattr(conn, "bot_ui_waiting", False):
        conn.gateway_wait_since = time.time()
    if kind == "wake":
        # Upstream greets with a stand-in sentence ("嘿，你好呀"); show the word the board heard
        record["text"] = getattr(conn, "device_wake_word", None) or text
    if kind:
        layer, target = kind, {"wake": "唤醒问候", "filter": "不提交"}[kind]
    elif layer == "agent" and conn.gateway_not_sent:
        # The AI took the sentence but did not send it (a repeat within 30s, missing config...)
        layer, target = "filter", status.not_sent_reason(conn.gateway_not_sent)
    status.finish(record, layer, target)
    return handled


def _call_name(conn, text):
    """(AI module name, rest) when the sentence starts by calling an AI, else None."""
    from core.gateway.call_names import match_call_name
    from core.handle.grokBotHandle import extract_command, strip_wake_phrase, wake_options

    if mode() == MODE_XIAOZHI:
        return None
    command = extract_command(text)
    if not command:
        return None
    had_wake, rest = strip_wake_phrase(command, **wake_options(conn))
    return match_call_name(rest if had_wake else command, agent_call_names(conn.config))


def use_agent(conn, name):
    """This board's AI from now on (called by name); kept across reconnects (agent_store)."""
    agent = AGENTS[name]
    if getattr(conn, "gateway_agent", None) != name:
        conn.gateway_agent = name
        if getattr(conn, "device_id", None):
            agent_store.put(conn.device_id, name)
        conn.logger.bind(tag=TAG).info(f"呼名：这块板子改用 {agent.label(conn.config)}")
        if agent.answers_later:
            waiting.start(conn, agent)
    return agent


def call_words(config) -> dict:
    """{call name: AI module name}: the Xiaomi speaker also wakes on these (core/gateway/xiaoai/)."""
    if mode() == MODE_XIAOZHI:
        return {}
    return {word: name for name, words in agent_call_names(config).items()
            for word in ([words] if isinstance(words, str) else words or ()) if str(word).strip()}


_MODE_VERB = (r"(?:切换?|换回|换成|换|改回|改成|改为|改用|改|回到|回|用回|用|转回|转到|转成|"
              r"打开|开启|启用|使用|进入|调到|调整到|调成|变成|变|到|成)")
_MODE_POLITE = (r"(?:(?:请|帮我|麻烦你?|谢谢|给我)(?:帮我)?|(?:我)?(?:想|要|想要|需要))?"
                r"(?:现在|马上|立刻|直接)?(?:先)?(?:把(?:模式|它)?|(?:对话)?模式)?")
_MODE_TAIL = r"(?:模式)?(?:吧|一下|啊|呀)?"
_XIAOZHI_MODE_RE = re.compile(
    rf"{_MODE_POLITE}(?:小智模式|{_MODE_VERB}(?:到|成|回)?小智(?:模式)?|"
    rf"小智(?:模式)?{_MODE_VERB}(?:打开|开启|启用)?){_MODE_TAIL}")
_DSH_NAMES = r"(?:dsh|deepseek|深度求索)"
_DSH_MODE_RE = re.compile(
    rf"{_MODE_POLITE}(?:{_DSH_NAMES}(?:模式)?|{_MODE_VERB}(?:到|成|回)?{_DSH_NAMES}(?:模式)?|"
    rf"{_DSH_NAMES}(?:模式)?{_MODE_VERB}(?:打开|开启|启用)?){_MODE_TAIL}")
_MODE_QUERY = {"什么模式", "查询模式", "查看模式", "当前模式", "用的什么模式", "用的哪个模式"}


def _mode_command(conn, text):
    """("set", mode) for a spoken 小智 / DSH mode command, ("query", None), or None."""
    from core.handle.grokBotHandle import extract_command, strip_wake_phrase, wake_options

    command = extract_command(text) or ""
    _, rest = strip_wake_phrase(command, **wake_options(conn))
    plain = re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", rest.lower())
    if not plain:
        return None
    if ("什么模式" in plain or plain in _MODE_QUERY
            or plain.endswith(("模式是什么", "模式是啥", "模式叫什么"))):
        return "query", None
    if _XIAOZHI_MODE_RE.fullmatch(plain):
        return "set", MODE_XIAOZHI
    if _DSH_MODE_RE.fullmatch(plain):
        return "set", MODE_DSH
    return None


def _mode_query_message(config):
    if mode() == MODE_DSH:
        return "现在是 DSH 模式。"
    llm = _xiaozhi_llm(config)
    text = "现在是小智模式"
    if llm["ready"]:
        text += f"，使用{llm['model']}。"
    else:
        text += "，不过大模型还没有配置好。"
    return text


async def _announce_mode(conn, text, user_text=None):
    """Say a short mode message without sending it to an AI.  user_text == None:
    the switch came from the gateway page, so replace any waiting screen first."""
    from core.handle.intentHandler import speak_txt
    from core.handle.sendAudioHandle import send_stt_message, send_tts_message

    conn.bot_ui_waiting = False
    conn.bot_input_until = 0
    conn.client_abort = False
    conn.sentence_id = uuid.uuid4().hex
    conn.last_activity_time = time.time() * 1000
    if user_text is not None:
        await send_stt_message(conn, user_text)
    else:
        if getattr(conn, "features", {}).get("bot_ui"):
            await conn.websocket.send(json.dumps({
                "type": "bot_wait", "state": "reply", "text": text, "session_id": conn.session_id,
            }, ensure_ascii=False))
        await send_tts_message(conn, "start")
        conn.client_is_speaking = True
    speak_txt(conn, text)


async def set_mode(value, config, speak_to=None, user_text=None):
    """Switch the global 小智 / DSH mode, save it, and notify live connections.

    A voice switch gets a short spoken confirmation.  A page switch only sends a
    visible/readable message to boards that were waiting for a DSH reply, so the
    old waiting screen is cleared; idle boards just start using the new mode.
    """
    if value not in MODE_LABELS:
        raise ValueError("unknown gateway mode")
    from core.gateway import settings

    previous = mode()
    changed = previous != value
    if changed:
        settings.put("mode", value)
    message = (f"已切换到{MODE_LABELS[value]}模式。" if changed
               else f"已经是{MODE_LABELS[value]}模式了。")
    if value == MODE_XIAOZHI and not _xiaozhi_llm(config)["ready"]:
        message += "不过小智的大模型还没有配置好。"

    for conn in list(status._conns.values()):
        was_waiting = bool(getattr(conn, "bot_ui_waiting", False))
        if changed:
            conn.bot_ui_waiting = False
            conn.bot_input_until = 0
            conn.gateway_resume = None
            if value == MODE_DSH:
                warm(conn)
        if conn is speak_to:
            await _announce_mode(conn, message, user_text=user_text)
        elif changed and was_waiting:
            await _announce_mode(conn, message)
    return message


async def _answer_call(conn, heard, name, rest):
    agent = use_agent(conn, name)
    if rest:
        if await hand_over(conn, agent, rest):
            return "agent", agent.label(conn.config), True
        return "upstream", "上游对话", False
    # Only the name: answer at once, send nothing to the AI
    from core.handle import grokBotPhrases as phrases
    from core.handle.intentHandler import speak_txt
    from core.handle.sendAudioHandle import send_stt_message

    conn.client_abort = False
    conn.sentence_id = uuid.uuid4().hex
    # The question comes next: a device that goes quiet after speaking listens again (the Xiaomi
    # speaker, 2026-11-02: after "嗨硬件" → "我在。" the question was never heard)
    conn.gateway_listen_again = True
    await send_stt_message(conn, heard)
    if not await phrases.speak(conn, phrases.HERE):
        speak_txt(conn, phrases.HERE)
    return "call", agent.label(conn.config), True


async def _route(conn, text):
    skill_names = _skill_names(conn)
    current = agent_name(conn)
    for name in skill_names:
        skill = SKILLS.get(name)
        if skill is None:
            _warn(conn, f"未知技能，已跳过: {name}")
        elif await skill.handle(conn, text):
            return "skill", getattr(skill, "title", "") or name, True
    if current is None:
        return "upstream", "上游对话", False
    agent = AGENTS.get(current)
    if agent is None:
        _warn(conn, f"未知 AI，交给上游对话: {current}")
        return "upstream", "上游对话", False
    if await hand_over(conn, agent, text):
        return "agent", agent.label(conn.config), True
    return "upstream", "上游对话", False
