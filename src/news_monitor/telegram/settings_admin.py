"""The «Настройки» screen of the Telegram administration panel.

Exactly one value is shown and editable here: the importance threshold used by
the pipeline to decide whether a news item deserves an administrator card.

Nothing else from the environment is read, rendered or written: tokens, keys,
chat identifiers and model names never reach this screen. The new value is
validated, applied to the running process and saved by
:class:`~news_monitor.config.runtime_store.RuntimeSettingsStore`, which owns a
single non-secret file and never touches ``.env``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from news_monitor.config.runtime_store import (
    MAX_IMPORTANCE_THRESHOLD,
    MAX_PUBLISH_DELAY_MINUTES,
    MIN_IMPORTANCE_THRESHOLD,
    MIN_PUBLISH_DELAY_MINUTES,
    RuntimeSettingsError,
    RuntimeSettingsStore,
    parse_importance_threshold,
)
from news_monitor.config.settings import Settings
from news_monitor.telegram.admin_ui import (
    CANCELLED_MESSAGE,
    DENIED_MESSAGE,
    MAX_INPUT_LENGTH,
    MODERATORS_OPEN_ACTION,
    MODERATORS_PREFIX,
    NOTICE_LIMIT,
    SETTINGS_OPEN_ACTION,
    SETTINGS_PREFIX,
    TOO_LONG_MESSAGE,
    AdminReply,
    PendingInputFilter,
    PendingInputStore,
    apply_callback_reply,
    button,
    cancel_button,
    decode_callback,
    denied_reply,
    encode_callback,
    invalid_button_reply,
    keyboard_of,
    menu_button,
    send_reply,
)
from news_monitor.telegram.filters import AdminOnly

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = SETTINGS_PREFIX

ACTION_OPEN = SETTINGS_OPEN_ACTION
ACTION_THRESHOLD = "th"
ACTION_THRESHOLD_INPUT = "thin"
ACTION_DELAY = "dl"
ACTION_DELAY_INPUT = "dlin"
ACTION_CANCEL = "cxl"
ACTION_CHECK = "chk"

#: Global pause between two manual checks of all sources, in seconds.
CHECK_COOLDOWN_SECONDS = 120.0

NO_SOURCES_MESSAGE = (
    "Нет включённых источников: проверять нечего. Включите хотя бы один в «Источники»."
)

#: Kinds of step-by-step input owned by this panel.
INPUT_THRESHOLD = "threshold"
INPUT_DELAY = "delay"
SETTINGS_INPUT_KINDS: frozenset[str] = frozenset({INPUT_THRESHOLD, INPUT_DELAY})

#: Offsets offered as buttons around the current threshold.
THRESHOLD_STEPS: tuple[int, ...] = (-10, -5, 5, 10)

#: Offsets, in minutes, offered as buttons around the current maximum delay.
DELAY_STEPS: tuple[int, ...] = (-30, -10, 10, 30)

COMMANDS: tuple[str, ...] = ("settings",)
CHECK_COMMANDS: tuple[str, ...] = ("check",)

SAVED_MESSAGE = "Сохранено и применено."


def build_callback_data(action: str, *parts: object) -> str:
    """Build a callback payload of this panel, refusing an oversized one."""
    return encode_callback(CALLBACK_PREFIX, action, *parts)


def parse_callback_payload(data: str | None) -> tuple[str, tuple[str, ...]] | None:
    """Parse our callback payload, returning None when it is not ours."""
    return decode_callback(CALLBACK_PREFIX, data)


def _button(text: str, action: str, *parts: object) -> InlineKeyboardButton | None:
    return button(CALLBACK_PREFIX, text, action, *parts)


def render_settings(threshold: int, delay_max: int) -> str:
    """Render the settings screen with the threshold and the publication delay."""
    return "\n".join(
        [
            "⚙️ <b>Настройки</b>",
            "",
            f"🎯 <b>Порог важности: {threshold}</b> "
            f"(можно от {MIN_IMPORTANCE_THRESHOLD} до {MAX_IMPORTANCE_THRESHOLD})",
            "ИИ оценивает каждую новость от 0 до 100. Карточка приходит на "
            "модерацию, только если оценка не ниже порога.",
            "• Порог выше — карточек меньше, зато только самые важные.",
            "• Порог ниже — карточек больше, среди них больше мелочей.",
            "",
            f"⏱ <b>Задержка публикации: от {MIN_PUBLISH_DELAY_MINUTES} "
            f"до {delay_max} мин</b>",
            "После «Одобрить» новость выходит в канал в случайный момент "
            "внутри этого окна. «Сразу» публикует без ожидания.",
            "• Максимум больше — публикации растянуты по времени.",
            "• Максимум меньше — новости выходят быстрее.",
            "",
            "Нажмите на кнопку со значением, чтобы применить его сразу.",
        ]
    )


def render_delay_prompt(delay_max: int) -> str:
    """Render the step-by-step question about the maximum publication delay."""
    return "\n".join(
        [
            "⚙️ <b>Настройки</b>",
            "",
            f"⏱ Сейчас новость выходит через случайное время от "
            f"{MIN_PUBLISH_DELAY_MINUTES} до <b>{delay_max}</b> мин после «Одобрить».",
            f"Отправьте новый максимум в минутах — число от "
            f"{MIN_PUBLISH_DELAY_MINUTES} до {MAX_PUBLISH_DELAY_MINUTES} "
            "одним сообщением. Например: 30",
        ]
    )


def render_threshold_prompt(threshold: int) -> str:
    """Render the step-by-step question about the importance threshold."""
    return "\n".join(
        [
            "⚙️ <b>Настройки</b>",
            "",
            f"🎯 Сейчас порог важности: <b>{threshold}</b>. Чем выше число, "
            "тем меньше карточек приходит.",
            f"Отправьте новый порог — число от {MIN_IMPORTANCE_THRESHOLD} до "
            f"{MAX_IMPORTANCE_THRESHOLD} одним сообщением. Например: 60",
        ]
    )


def settings_keyboard(threshold: int, delay_max: int) -> InlineKeyboardMarkup:
    """Buttons that change the threshold and the delay without typing anything."""
    lower: list[InlineKeyboardButton | None] = []
    higher: list[InlineKeyboardButton | None] = []
    for offset in THRESHOLD_STEPS:
        target = min(MAX_IMPORTANCE_THRESHOLD, max(MIN_IMPORTANCE_THRESHOLD, threshold + offset))
        if target == threshold:
            continue
        if offset < 0:
            lower.append(_button(f"🎯 Порог {target} · больше новостей", ACTION_THRESHOLD, target))
        else:
            higher.append(_button(f"🎯 Порог {target} · строже", ACTION_THRESHOLD, target))
    delay_lower: list[InlineKeyboardButton | None] = []
    delay_higher: list[InlineKeyboardButton | None] = []
    for offset in DELAY_STEPS:
        target = min(
            MAX_PUBLISH_DELAY_MINUTES,
            max(MIN_PUBLISH_DELAY_MINUTES, delay_max + offset),
        )
        if target == delay_max:
            continue
        item = _button(f"⏱ До {target} мин", ACTION_DELAY, target)
        (delay_lower if offset < 0 else delay_higher).append(item)
    # One button per row for the long threshold labels keeps them readable on a phone.
    return keyboard_of(
        [_button("🔄 Проверить новости сейчас", ACTION_CHECK)],
        *([item] for item in lower),
        *([item] for item in higher),
        [_button("✏️ Ввести порог вручную", ACTION_THRESHOLD_INPUT)],
        delay_lower,
        delay_higher,
        [_button("✏️ Ввести задержку вручную", ACTION_DELAY_INPUT)],
        [button(MODERATORS_PREFIX, "👥 Модераторы", MODERATORS_OPEN_ACTION)],
        [
            menu_button(),
            _button("\U0001f504 Обновить", ACTION_OPEN),
        ],
    )


def cancel_keyboard() -> InlineKeyboardMarkup:
    """The single button that abandons the step-by-step input."""
    return keyboard_of([cancel_button(CALLBACK_PREFIX, ACTION_CANCEL)])


class SettingsAdminService:
    """Shows and changes the runtime settings an administrator may edit."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: RuntimeSettingsStore,
        pending: PendingInputStore | None = None,
        checker: Callable[[], int] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._store = store
        self._pending = pending if pending is not None else PendingInputStore()
        self._checker = checker
        self._clock = clock
        self._last_check: float | None = None

    @property
    def pending_inputs(self) -> PendingInputStore:
        """The shared slot of awaited step-by-step answers."""
        return self._pending

    # --------------------------------------------------------- authorization

    def is_authorized(self, user_id: int | None) -> bool:
        """Only configured numeric administrator ids may see these settings."""
        return self._settings.is_admin(user_id)

    # --------------------------------------------------------- entry points

    def execute_command(self, *, user_id: int | None) -> AdminReply:
        """Handle ``/settings``."""
        if not self.is_authorized(user_id):
            logger.warning("unauthorized settings command ignored")
            return denied_reply()
        self._pending.clear(user_id)
        return self.show_settings()

    def execute_check_command(self, *, user_id: int | None) -> AdminReply:
        """Handle ``/check``: start an immediate check of all sources."""
        if not self.is_authorized(user_id):
            logger.warning("unauthorized check command ignored")
            return denied_reply()
        self._pending.clear(user_id)
        return AdminReply(text=self.trigger_check())

    def trigger_check(self) -> str:
        """Make all sources due now, at most once per cooldown; return the notice."""
        now = self._clock()
        if self._last_check is not None:
            remaining = CHECK_COOLDOWN_SECONDS - (now - self._last_check)
            if remaining > 0:
                seconds = max(1, int(remaining + 0.999))
                return f"Проверка уже запускалась недавно, попробуйте через {seconds} с."
        count = self._checker() if self._checker is not None else 0
        if count <= 0:
            return NO_SOURCES_MESSAGE
        self._last_check = now
        logger.info("manual check started for %s sources", count)
        return (
            f"Проверка запущена по {count} источникам. Если найдётся что-то важное, "
            "карточки придут сюда через несколько минут; если ничего нового нет, "
            "сообщений не будет."
        )

    def execute_callback(self, *, data: str | None, user_id: int | None) -> AdminReply:
        """Handle one settings button press."""
        if not self.is_authorized(user_id):
            logger.warning("unauthorized settings callback ignored")
            return denied_reply(view_only=True)
        parsed = parse_callback_payload(data)
        if parsed is None:
            return invalid_button_reply()
        action, parts = parsed
        if action not in {ACTION_THRESHOLD_INPUT, ACTION_DELAY_INPUT}:
            self._pending.clear(user_id)
        try:
            return self._run_callback(action, parts, user_id)
        except RuntimeSettingsError as error:
            message = str(error)[:NOTICE_LIMIT]
            return AdminReply(notice=message, alert=True)

    def _run_callback(
        self, action: str, parts: tuple[str, ...], user_id: int | None
    ) -> AdminReply:
        if action == ACTION_OPEN:
            return self.show_settings()
        if action == ACTION_CHECK:
            reply = self.show_settings()
            return AdminReply(
                text=reply.text, keyboard=reply.keyboard, notice=self.trigger_check()
            )
        if action == ACTION_CANCEL:
            reply = self.show_settings()
            return AdminReply(
                text=reply.text, keyboard=reply.keyboard, notice=CANCELLED_MESSAGE
            )
        if action == ACTION_THRESHOLD_INPUT:
            self._pending.start(user_id, INPUT_THRESHOLD)
            return AdminReply(
                text=render_threshold_prompt(self.threshold),
                keyboard=cancel_keyboard(),
                notice="Жду число: отправьте его сообщением.",
            )
        if action == ACTION_DELAY_INPUT:
            self._pending.start(user_id, INPUT_DELAY)
            return AdminReply(
                text=render_delay_prompt(self.delay_max),
                keyboard=cancel_keyboard(),
                notice="Жду число: отправьте его сообщением.",
            )
        if action == ACTION_THRESHOLD and parts:
            return self.set_threshold(parts[0])
        if action == ACTION_DELAY and parts:
            return self.set_delay(parts[0])
        return invalid_button_reply()

    def execute_input(self, *, text: str, user_id: int | None) -> AdminReply:
        """Handle the message answering the threshold prompt."""
        if not self.is_authorized(user_id):
            logger.warning("unauthorized settings input ignored")
            self._pending.clear(user_id)
            return denied_reply()
        pending = self._pending.get(user_id)
        if pending is None or pending.kind not in SETTINGS_INPUT_KINDS:
            return AdminReply()

        value = " ".join(str(text or "").split())
        if len(value) > MAX_INPUT_LENGTH:
            return self._prompt_again(TOO_LONG_MESSAGE, pending.kind)
        try:
            if pending.kind == INPUT_DELAY:
                reply = self.set_delay(value)
            else:
                reply = self.set_threshold(value)
        except RuntimeSettingsError as error:
            return self._prompt_again(str(error)[:NOTICE_LIMIT], pending.kind)
        self._pending.clear(user_id)
        return reply

    def has_pending_input(self, user_id: int | None) -> bool:
        """True while this panel is waiting for a value from ``user_id``."""
        pending = self._pending.get(user_id)
        return pending is not None and pending.kind in SETTINGS_INPUT_KINDS

    # -------------------------------------------------------------- actions

    @property
    def threshold(self) -> int:
        """The importance threshold used by the running pipeline right now."""
        return int(self._settings.importance_threshold)

    @property
    def delay_max(self) -> int:
        """The longest publication delay used by the running process, in minutes."""
        return int(self._settings.publish_delay_max_minutes)

    def show_settings(self) -> AdminReply:
        """Show the settings screen."""
        current = self.threshold
        delay = self.delay_max
        return AdminReply(
            text=render_settings(current, delay),
            keyboard=settings_keyboard(current, delay),
        )

    def set_threshold(self, value: str | int) -> AdminReply:
        """Validate, save and apply a new importance threshold.

        The value is saved first: a stored value that the process then failed to
        apply is recoverable by a restart, while the opposite is silently lost.
        """
        number = parse_importance_threshold(value)
        saved = self._store.save_importance_threshold(number)
        self._settings.importance_threshold = saved
        logger.info("importance threshold changed to %s", saved)
        delay = self.delay_max
        change = f"Порог важности теперь {saved}: карточки приходят при оценке {saved} и выше."
        text = f"{render_settings(saved, delay)}\n\n✅ {change}\n{SAVED_MESSAGE}"
        return AdminReply(
            text=text,
            keyboard=settings_keyboard(saved, delay),
            notice=change,
        )

    def set_delay(self, value: str | int) -> AdminReply:
        """Validate, save and apply a new maximum publication delay."""
        saved = self._store.save_publish_delay_max(value)
        self._settings.publish_delay_max_minutes = saved
        logger.info("publication delay maximum changed to %s minutes", saved)
        threshold = self.threshold
        change = (
            f"Теперь одобренная новость выходит через случайное время "
            f"от {MIN_PUBLISH_DELAY_MINUTES} до {saved} мин."
        )
        text = f"{render_settings(threshold, saved)}\n\n✅ {change}\n{SAVED_MESSAGE}"
        return AdminReply(
            text=text,
            keyboard=settings_keyboard(threshold, saved),
            notice=change,
        )

    # -------------------------------------------------------------- private

    def _prompt_again(self, problem: str, kind: str = INPUT_THRESHOLD) -> AdminReply:
        if kind == INPUT_DELAY:
            low, high, unit = MIN_PUBLISH_DELAY_MINUTES, MAX_PUBLISH_DELAY_MINUTES, " минут"
            example = "30"
        else:
            low, high, unit = MIN_IMPORTANCE_THRESHOLD, MAX_IMPORTANCE_THRESHOLD, ""
            example = "60"
        text = "\n".join(
            [
                "⚙️ <b>Настройки</b>",
                "",
                f"⚠️ {problem}",
                "",
                f"Отправьте одно число от {low} до {high}{unit}. "
                f"Например: {example}.",
            ]
        )
        return AdminReply(
            text=text, keyboard=cancel_keyboard(), notice=problem, alert=True
        )


async def handle_settings_command(
    message: Message, service: SettingsAdminService
) -> None:
    """Handle ``/settings`` from an administrator."""
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    await send_reply(message, service.execute_command(user_id=user_id))


async def handle_check_command(
    message: Message, service: SettingsAdminService
) -> None:
    """Handle ``/check`` from an administrator."""
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    await send_reply(message, service.execute_check_command(user_id=user_id))


async def handle_settings_callback(
    callback: CallbackQuery, service: SettingsAdminService
) -> None:
    """Handle one settings button press."""
    user_id = getattr(getattr(callback, "from_user", None), "id", None)
    reply = service.execute_callback(data=callback.data, user_id=user_id)
    await apply_callback_reply(callback, reply)


async def handle_settings_input(
    message: Message, service: SettingsAdminService
) -> None:
    """Handle the message answering the threshold prompt."""
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    reply = service.execute_input(
        text=getattr(message, "text", "") or "", user_id=user_id
    )
    if not reply.text and not reply.notice:
        return
    await send_reply(message, reply)


def build_settings_router(service: SettingsAdminService, settings: Settings) -> Router:
    """Create the router carrying the settings screen handlers."""
    router = Router(name="settings-admin")
    admin_only = AdminOnly(settings)
    ours = F.data.startswith(f"{CALLBACK_PREFIX}:")
    waiting = PendingInputFilter(service.pending_inputs, SETTINGS_INPUT_KINDS)

    @router.message(Command(*COMMANDS), admin_only)
    async def _on_command(message: Message) -> None:
        await handle_settings_command(message, service)

    @router.message(Command(*CHECK_COMMANDS), admin_only)
    async def _on_check_command(message: Message) -> None:
        await handle_check_command(message, service)

    @router.message(Command(*CHECK_COMMANDS))
    async def _on_unauthorized_check(message: Message) -> None:
        logger.warning("unauthorized check command ignored")
        await message.answer(DENIED_MESSAGE)

    @router.message(Command(*COMMANDS))
    async def _on_unauthorized_command(message: Message) -> None:
        logger.warning("unauthorized settings command ignored")
        await message.answer(DENIED_MESSAGE)

    @router.message(F.text, ~F.text.startswith("/"), admin_only, waiting)
    async def _on_input(message: Message) -> None:
        await handle_settings_input(message, service)

    @router.callback_query(ours, admin_only)
    async def _on_callback(callback: CallbackQuery) -> None:
        await handle_settings_callback(callback, service)

    @router.callback_query(ours)
    async def _on_unauthorized_callback(callback: CallbackQuery) -> None:
        logger.warning("unauthorized settings callback ignored")
        await callback.answer(DENIED_MESSAGE, show_alert=True)

    return router


__all__ = [
    "ACTION_CANCEL",
    "ACTION_CHECK",
    "CHECK_COMMANDS",
    "CHECK_COOLDOWN_SECONDS",
    "ACTION_DELAY",
    "ACTION_DELAY_INPUT",
    "ACTION_OPEN",
    "ACTION_THRESHOLD",
    "ACTION_THRESHOLD_INPUT",
    "COMMANDS",
    "SETTINGS_INPUT_KINDS",
    "SettingsAdminService",
    "build_callback_data",
    "build_settings_router",
    "handle_settings_callback",
    "handle_settings_command",
    "handle_settings_input",
    "render_settings",
    "settings_keyboard",
]
