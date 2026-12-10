"""AI-чат з пам'яттю розмови (LangGraph) і безпечними tools — спільний для web-адмінки й Telegram-бота.

Одне повідомлення:
    React / бот → ask(message, thread_id) → граф LangGraph:
        START → agent (Gemini: відповісти чи спершу викликати tool?) ⇄ tools (SELECT у Neon) → END
    → відповідь українською → React / бот

Пам'ять (short-term memory): checkpointer LangGraph (InMemorySaver) зберігає повідомлення кожної
розмови за thread_id в оперативній пам'яті процесу. Наступне повідомлення з тим самим thread_id
продовжує розмову: модель бачить попередні питання й відповіді, тому розуміє «а тепер покажи тільки
ризики». Після перезапуску API чи бота пам'ять порожня — розмова починається заново
(постійна пам'ять у базі, PostgresSaver, — у docs/ideas.md).

Межі:
- tools читають (app/chat_tools.py); action tools (app/ai_actions.py) лише пропонують нову витрату
  чи зміну витрати — чернетку, яку виконує backend після кнопки «Підтвердити» (decide_action);
- модель бачить лише MAX_TURNS останніх обмінів — токени не ростуть без кінця;
- одна розмова — один запит за раз (409); не більше RATE_LIMIT повідомлень за хвилину (429);
- у логи — tools, параметри, thread_id, модель і токени, але не текст повідомлень.

Ключ GEMINI_API_KEY читається лише зі змінної середовища, як в app/ai.py.
"""

import asyncio
import json
import logging
import os
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field

import aiohttp
import httpx
from google.genai import errors as genai_errors
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, RemoveMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from pydantic import BaseModel, Field

from app import ai, ai_actions, crud, db, prompts
from app.ai_actions import ACTION_TOOLS, PROPOSE_TOOL_NAMES, ActionView
from app.chat_tools import TOOLS as READ_TOOLS
from app.errors import (
    AiBadResponseError,
    AiBusyError,
    AiQuotaError,
    AiUnavailableError,
    NotFoundError,
    RateLimitError,
    ValidationError,
)
from app.rules import kyiv_today

logger = logging.getLogger(__name__)

# Повідомлення користувача — до стількох символів
MAX_MESSAGE_CHARS = 1000
# Пам'ять для моделі: стільки останніх обмінів (питання + відповідь) вона бачить разом з новим питанням
MAX_TURNS = 6
# Скільки разів за одну відповідь модель може звернутися до tools; далі — відповідає з тим, що має.
# 4: для зміни операції буває потрібно list_cars → find_transactions → propose_update_transaction
MAX_TOOL_ROUNDS = 4
# Довжина відповіді: звичайна — 100–300 токенів
MAX_OUTPUT_TOKENS = 800
MAX_ANSWER_CHARS = 3500  # з запасом до ліміту Telegram (4096)
# Не більше RATE_LIMIT повідомлень за RATE_WINDOW_S секунд від одного клієнта (адмінка чи користувач бота)
RATE_LIMIT = 10
RATE_WINDOW_S = 60
# Розмову, у якій давно не писали, забуваємо; і розмов у пам'яті — не більше MAX_THREADS
THREAD_TTL_S = 6 * 60 * 60
MAX_THREADS = 200
# Кроки графа за одне повідомлення: agent і tools по черзі + запас
RECURSION_LIMIT = 2 * MAX_TOOL_ROUNDS + 4

# Мережеві збої (таймаут, обрив з'єднання) — пробуємо наступну модель
NETWORK_ERRORS = (TimeoutError, httpx.HTTPError, aiohttp.ClientError)

# Усе, що доступно моделі: читання + пропозиції дій (без видалення, продажу й масових змін)
TOOLS = [*READ_TOOLS, *ACTION_TOOLS]


class ChatReply(BaseModel):
    answer: str = Field(description="Відповідь AI українською")
    thread_id: str = Field(description="Розмова: надсилайте його з наступним повідомленням")
    new_thread: bool = Field(
        description=(
            "true — почато нову розмову. Якщо клієнт надіслав thread_id, а отримав true, — "
            "пам'ять попередньої розмови втрачено (API перезапускався)"
        )
    )
    model: str = Field(description="Модель Gemini, яка відповіла (основна чи запасна)")
    actions: list[ActionView] = Field(
        default_factory=list,
        description=(
            "Запропоновані дії (чернетки) — по картці з кнопками «Підтвердити» / «Скасувати» на кожну. "
            "Кілька — коли витрату пропонують на кожне з кількох авто"
        ),
    )


# ---------- Запит до Gemini ----------


def _llm(model: str, timeout_s: float, with_tools: bool):
    llm = ChatGoogleGenerativeAI(
        model=model,
        api_key=os.environ["GEMINI_API_KEY"],
        max_output_tokens=MAX_OUTPUT_TOKENS,
        timeout=timeout_s,
        max_retries=1,  # одна спроба: якщо модель не відповіла — наступна модель ланцюга
        # «Роздуми» — як в AI-аналізі (ai.thinking_config): lite-моделям нічого, іншим — LOW
        **({} if "lite" in model else {"thinking_level": "low"}),
    )
    # Ліміт звернень вичерпано — опис tools лишається (у розмові вже є їхні виклики),
    # але режим «none»: Gemini не може викликати жоден, лише відповісти.
    # (Просто прибрати tools не досить: перевірено — модель однаково «викликала» tool з історії.)
    return llm.bind_tools(TOOLS, tool_choice="auto" if with_tools else "none")


def _error_code(error: BaseException) -> int | None:
    """HTTP-код помилки Gemini. LangChain загортає помилки google-genai у свої класи — шукаємо й причину."""
    for item in (error, error.__cause__):
        if isinstance(item, genai_errors.APIError):
            return item.code
    return None


def _log_usage(model: str, reply: AIMessage) -> None:
    usage = reply.usage_metadata or {}
    reasoning = (usage.get("output_token_details") or {}).get("reasoning", 0)
    logger.info(
        "AI-чат Gemini %s: токени — запит %s, відповідь %s, роздуми %s",
        model, usage.get("input_tokens"), usage.get("output_tokens"), reasoning,
    )


async def _call_model(messages: list[AnyMessage], with_tools: bool, deadline: float) -> tuple[AIMessage, str]:
    """Основна модель, а якщо вона недоступна — запасні по черзі; за потреби ще один круг (як в app/ai.py)."""
    chain = ai.models_to_try()
    codes: list[int] = []
    for round_no in range(ai.ROUNDS):
        if round_no:
            # Усі моделі «не знайдено» (404) — повтор не допоможе, справа в назвах моделей
            if codes and all(code == 404 for code in codes):
                break
            if deadline - time.monotonic() < ai.RETRY_PAUSE_S + 5:
                break
            logger.info("AI-чат: усі моделі Gemini зайняті — повторна спроба за %s с", ai.RETRY_PAUSE_S)
            await asyncio.sleep(ai.RETRY_PAUSE_S)
        for position, model in enumerate(chain):
            remaining = deadline - time.monotonic()
            if remaining < 5:
                break
            timeout_s = min(ai.PRIMARY_TIMEOUT_S if position == 0 else ai.FALLBACK_TIMEOUT_S, remaining)
            try:
                reply = await _llm(model, timeout_s, with_tools).ainvoke(messages)
            except NETWORK_ERRORS as error:
                logger.warning("AI-чат: Gemini %s не відповів (%s)", model, type(error).__name__)
                continue
            except Exception as error:
                code = _error_code(error)
                if code is None:
                    raise
                logger.warning("AI-чат: Gemini %s відповів помилкою %s", model, code)
                if code in (401, 403) or (code == 400 and "API key" in str(error)):
                    raise AiUnavailableError("Gemini не прийняв ключ. Перевірте GEMINI_API_KEY у файлі .env.") from error
                if code == 400:
                    raise AiBadResponseError(
                        "Gemini не зміг обробити цю розмову. Почніть нову розмову й спробуйте ще раз."
                    ) from error
                codes.append(code)  # 429, 404, 5xx — пробуємо наступну модель
                continue
            _log_usage(model, reply)
            return reply, model

    if codes and all(code == 404 for code in codes):
        raise AiUnavailableError(
            f"Моделі Gemini не знайдено ({', '.join(chain)}). Перевірте GEMINI_MODEL і "
            "GEMINI_FALLBACK_MODELS у файлі .env — доступні моделі покаже app.check_llm."
        )
    if codes and codes[-1] == 429:
        raise AiQuotaError(
            "Вичерпано ліміт безкоштовних запитів до Gemini. Спробуйте за хвилину "
            "(якщо вичерпано денний ліміт — завтра)."
        )
    raise AiUnavailableError("Моделі Gemini зараз перевантажені й не відповіли. Спробуйте ще раз за хвилину.")


# ---------- Пам'ять: що з розмови бачить модель ----------


def _turns(messages: list[AnyMessage]) -> list[list[AnyMessage]]:
    """Повідомлення по обмінах: питання людини + усе після нього (виклики tools, відповідь)."""
    turns: list[list[AnyMessage]] = []
    for message in messages:
        if isinstance(message, HumanMessage) or not turns:
            turns.append([message])
        else:
            turns[-1].append(message)
    return turns


def _answered(turn: list[AnyMessage]) -> bool:
    """Обмін завершено відповіддю моделі, а не обірвано помилкою посередині."""
    last = turn[-1]
    return isinstance(last, AIMessage) and not last.tool_calls


def _window(messages: list[AnyMessage]) -> list[AnyMessage]:
    """MAX_TURNS останніх завершених обмінів + поточне питання з його викликами tools.

    Незавершені обміни (збій посеред відповіді) пропускаємо: у них може бути виклик tool
    без результату, а Gemini такого не приймає.
    """
    *previous, current = _turns(messages)
    done = [turn for turn in previous if _answered(turn)][-MAX_TURNS:]
    return [message for turn in done for message in turn] + current


# ---------- Граф LangGraph ----------


async def _agent(state: MessagesState, config: RunnableConfig) -> dict:
    """Вузол «agent»: Gemini бачить інструкцію, пам'ять розмови й опис tools — і або відповідає,
    або просить викликати tools (тоді граф іде у вузол «tools» і повертається сюди з результатом)."""
    conf = config["configurable"]
    window = _window(state["messages"])
    # Скільки разів у цьому обміні модель уже зверталася до tools
    rounds = sum(1 for message in _turns(window)[-1] if isinstance(message, AIMessage) and message.tool_calls)
    context = prompts.build_chat_context(
        kyiv_today(), conf["car_title"], conf["car_id"], all_users=conf["owner_id"] is None
    )
    system = SystemMessage(f"{prompts.CHAT_SYSTEM_INSTRUCTION}\n\n{context}")
    # Ліміт звернень до tools вичерпано — модель відповідає з тим, що вже отримала
    reply, model = await _call_model([system, *window], rounds < MAX_TOOL_ROUNDS, conf["deadline"])
    reply.response_metadata["chat_model"] = model
    if reply.tool_calls:
        return {"messages": [reply]}
    # Відповідь готова. Зі стану прибираємо те, чого модель уже не побачить, — пам'ять не росте
    keep = {message.id for message in window}
    outdated = [RemoveMessage(id=message.id) for message in state["messages"] if message.id not in keep]
    return {"messages": [*outdated, reply]}


def _build_graph():
    builder = StateGraph(MessagesState)
    builder.add_node("agent", _agent)
    builder.add_node("tools", ToolNode(TOOLS))
    builder.add_edge(START, "agent")
    # Модель попросила tools → вузол «tools», інакше — кінець (відповідь готова)
    builder.add_conditional_edges("agent", tools_condition)
    builder.add_edge("tools", "agent")
    return builder.compile(checkpointer=_memory)


# Короткострокова пам'ять: розмови за thread_id — в оперативній пам'яті цього процесу
_memory = InMemorySaver()
_graph = _build_graph()


# ---------- Розмови, черга й ліміт ----------


@dataclass
class _Thread:
    """Розмова: чиї авто й яке авто (задає backend), коли писали востаннє."""

    owner_id: int | None
    car_id: int | None
    last_used: float
    # Рішення людини щодо пропозицій AI (підтвердила / скасувала) — модель побачить їх
    # на початку наступного повідомлення
    notes: list[str] = field(default_factory=list)


_threads: dict[str, _Thread] = {}
# Чати, які зараз чекають відповіді: (клієнт, owner_id, car_id)
_busy: set[tuple] = set()
# Час останніх повідомлень кожного клієнта — для ліміту за хвилину
_recent: dict[str, deque] = defaultdict(deque)


def _check_rate(client: str) -> None:
    now = time.monotonic()
    times = _recent[client]
    while times and now - times[0] >= RATE_WINDOW_S:
        times.popleft()
    if len(times) >= RATE_LIMIT:
        wait = int(RATE_WINDOW_S - (now - times[0])) + 1
        raise RateLimitError(
            f"Забагато повідомлень: не більше {RATE_LIMIT} за хвилину. Спробуйте через {wait} с."
        )
    times.append(now)


async def _drop(thread_id: str) -> None:
    _threads.pop(thread_id, None)
    await _memory.adelete_thread(thread_id)


async def _cleanup() -> None:
    """Забути розмови, у яких давно не писали, і найдавніші, якщо їх забагато."""
    now = time.monotonic()
    old = {tid for tid, thread in _threads.items() if now - thread.last_used > THREAD_TTL_S}
    extra = len(_threads) - len(old) - MAX_THREADS + 1
    if extra > 0:
        rest = sorted((thread.last_used, tid) for tid, thread in _threads.items() if tid not in old)
        old.update(tid for _, tid in rest[:extra])
    for tid in old:
        await _drop(tid)
    if old:
        logger.info("AI-чат: забуто %s неактивних розмов", len(old))


async def forget(thread_id: str | None, owner_id: int | None = None) -> None:
    """Забути розмову (бот: «Нова розмова», «Завершити чат»). Лише свою — owner_id має збігатися."""
    thread = _threads.get(thread_id) if thread_id else None
    if thread is not None and thread.owner_id == owner_id:
        await _drop(thread_id)


async def _car_title(car_id: int | None, owner_id: int | None) -> str | None:
    """Назва авто чату (і перевірка, що воно є й належить owner_id). None — чат про всі авто."""
    if car_id is None:
        return None
    async with db.session_factory() as session:
        car = await crud.get_car(session, car_id, owner_id)
    if car is None:
        raise NotFoundError("Авто не знайдено — можливо, його вже видалено.")
    return f"{car.brand} {car.model} {car.year}"


def _answer_text(reply: AnyMessage) -> str:
    text = reply.text.strip() if isinstance(reply, AIMessage) else ""
    if not text:
        return "Не вдалося сформулювати відповідь. Спробуйте поставити питання інакше."
    if reply.response_metadata.get("finish_reason") == "MAX_TOKENS":
        text += "…"
    return text if len(text) <= MAX_ANSWER_CHARS else text[: MAX_ANSWER_CHARS - 1] + "…"


async def ask(
    message: str,
    thread_id: str | None = None,
    *,
    car_id: int | None = None,
    owner_id: int | None = None,
    client: str = "web",
) -> ChatReply:
    """Повідомлення в AI-чат → відповідь.

    thread_id — розмова; None або невідомий (пам'ять втрачено після перезапуску) — нова розмова.
    car_id — чат про одне авто; None — про всі авто. owner_id — бот: лише авто цього користувача;
    None — адмінка: усі авто. client — хто пише («web» чи «tg:<id>») — для ліміту повідомлень.
    """
    text = (message or "").strip()
    if not text:
        raise ValidationError("Напишіть питання.")
    if len(text) > MAX_MESSAGE_CHARS:
        raise ValidationError(f"Повідомлення задовге — до {MAX_MESSAGE_CHARS} символів.")
    if not os.getenv("GEMINI_API_KEY"):
        raise AiUnavailableError("AI-чат не налаштовано: додайте GEMINI_API_KEY у файл .env і перезапустіть.")

    busy_key = (client, owner_id, car_id)
    if busy_key in _busy:
        raise AiBusyError("AI ще відповідає на попереднє повідомлення — зачекайте.")
    _check_rate(client)
    _busy.add(busy_key)
    try:
        car_title = await _car_title(car_id, owner_id)
        await _cleanup()
        thread = _threads.get(thread_id) if thread_id else None
        new_thread = thread is None or (thread.owner_id, thread.car_id) != (owner_id, car_id)
        if new_thread:
            thread_id = str(uuid.uuid4())
            _threads[thread_id] = _Thread(owner_id, car_id, time.monotonic())

        # Що людина вирішила щодо пропозицій AI після попередньої відповіді — на початок повідомлення
        thread = _threads[thread_id]
        content = "\n".join([*thread.notes, text])
        thread.notes.clear()

        started = time.monotonic()
        config = {
            # thread_id — ключ пам'яті LangGraph; решту читають вузол agent і tools (межі розмови)
            "configurable": {
                "thread_id": thread_id,
                "owner_id": owner_id,
                "car_id": car_id,
                "car_title": car_title,
                "client": client,  # хто пише — для журналу дій AI (web чи bot)
                "deadline": started + ai.TOTAL_TIMEOUT_S,
            },
            "recursion_limit": RECURSION_LIMIT,
        }
        try:
            state = await asyncio.wait_for(
                # durability="exit": стан розмови зберігається раз за повідомлення, а не після кожного кроку
                _graph.ainvoke({"messages": [HumanMessage(content)]}, config, durability="exit"),
                timeout=ai.TOTAL_TIMEOUT_S + 15,
            )
        except TimeoutError as error:
            raise AiUnavailableError("AI не відповів вчасно. Спробуйте ще раз.") from error
        except GraphRecursionError as error:
            raise AiBadResponseError(
                "AI не зміг відповісти за кілька кроків. Спробуйте поставити питання простіше."
            ) from error
        finally:
            if thread_id in _threads:
                _threads[thread_id].last_used = time.monotonic()
    finally:
        _busy.discard(busy_key)

    reply = state["messages"][-1]
    answer = _answer_text(reply)
    model = reply.response_metadata.get("chat_model", "?")
    turn = _turns(state["messages"])[-1]
    tools_used = [m.name for m in turn if isinstance(m, ToolMessage)]
    # Які чернетки AI створив у цій відповіді — їхні номери повертають action tools
    action_ids = [_action_id(m) for m in turn if isinstance(m, ToolMessage) and m.name in PROPOSE_TOOL_NAMES]
    action_ids = [action_id for action_id in action_ids if action_id is not None]
    actions: list[ActionView] = []
    if action_ids:
        # Нові пропозиції замінюють чернетки попередніх відповідей цієї розмови
        await ai_actions.replace_older(thread_id, action_ids)
        actions = await ai_actions.pending_views(action_ids)
    # Без тексту питання й відповіді — лише довжини
    logger.info(
        "AI-чат %s thread=%s car_id=%s: відповідь за %.1f с, модель %s, prompt %s, tools: %s; "
        "питання %s симв., відповідь %s симв.%s",
        client, thread_id, car_id, time.monotonic() - started, model, prompts.CHAT_PROMPT_VERSION,
        ", ".join(tools_used) or "—", len(text), len(answer),
        f" Запропоновано дії: {', '.join(f'#{a.action_id}' for a in actions)}." if actions else "",
    )
    return ChatReply(answer=answer, thread_id=thread_id, new_thread=new_thread, model=model, actions=actions)


def _action_id(message: ToolMessage) -> int | None:
    """Номер чернетки з результату action tool ({"action_id": …}); помилка — None."""
    try:
        return json.loads(message.text).get("action_id")
    except (ValueError, AttributeError):
        return None


# ---------- Рішення людини щодо запропонованої дії ----------


def _decision_note(view: ActionView) -> str:
    """Примітка для моделі: чим закінчилась її пропозиція."""
    what = f"дію #{view.action_id} ({view.title})"
    if view.status == ai_actions.CONFIRMED:
        return f"[Службова примітка: користувач натиснув «Підтвердити» — {what} виконано, {view.result}.]"
    if view.status == ai_actions.CANCELLED:
        return f"[Службова примітка: користувач натиснув «Скасувати» — {what} скасовано, нічого не записано.]"
    return f"[Службова примітка: {what} не виконано — {view.error}]"


async def decide_action(
    action_id: int, confirm: bool, *, owner_id: int | None = None, client: str = "web"
) -> ActionView:
    """Людина натиснула «Підтвердити» чи «Скасувати». Виконує backend (app/ai_actions.py),
    а розмова (якщо вона ще в пам'яті) отримує примітку з результатом — модель побачить її
    на початку наступного повідомлення людини."""
    source = "bot" if client.startswith("tg:") else "web"
    decide = ai_actions.confirm if confirm else ai_actions.cancel
    view = await decide(action_id, owner_id=owner_id, source=source)
    _add_note(view.thread_id, _decision_note(view))
    return view


async def edit_action(action_id: int, *, owner_id: int | None = None, client: str = "web", **fields) -> ActionView:
    """Людина виправила чернетку у формі «Змінити» (сайт): нова чернетка замість старої.
    Модель дізнається про це з примітки — і на «а що там записано?» відповість з новими даними."""
    source = "bot" if client.startswith("tg:") else "web"
    view = await ai_actions.edit(action_id, owner_id=owner_id, source=source, **fields)
    card = "; ".join(f"{item.label}: {item.value}" for item in view.items)
    _add_note(
        view.thread_id,
        f"[Службова примітка: користувач вручну змінив чернетку #{action_id} — тепер це дія #{view.action_id} "
        f"({card}); вона чекає на «Підтвердити».]",
    )
    return view


def _add_note(thread_id: str, note: str) -> None:
    thread = _threads.get(thread_id)
    if thread is not None and note not in thread.notes:  # повторне «Скасувати» не дублює примітку
        thread.notes.append(note)
