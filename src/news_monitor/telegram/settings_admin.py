"""The «Настройки» screen of the Telegram administration panel.

Shown and editable here: the importance threshold used by the pipeline to decide
whether a news item deserves an administrator card, the publication delay and
the auto-publish switch with its own threshold.

Nothing else from the environment is read, rendered or written: tokens, keys,
chat identifiers and model names never reach this screen. The new value is
validated, applied to the running process and saved by
:class:`~news_monitor.config.runtime_store.RuntimeSettingsStore`, which owns a
single non-secret file and never touches ``.env``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable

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
#: Auto-publish: ask for confirmation, confirm, switch off, set/ask the threshold.
ACTION_AUTO_ASK = "aua"
ACTION_AUTO_ON = "auy"
ACTION_AUTO_OFF = "auo"
ACTION_AUTO_THRESHOLD = "aut"
ACTION_AUTO_THRESHOLD_INPUT = "autin"

#: How long the "enable auto-publish" confirmation button stays valid, in seconds.
AUTO_CONFIRM_TTL_SECONDS = 600

#: Global pause between two manual checks of all sources, in seconds.
CHECK_COOLDOWN_SECONDS = 120.0

NO_SOURCES_MESSAGE = (
    "Нет включённых источников: проверять нечего. Включите хотя бы один в «Источники»."
)

#: Kinds of step-by-step input owned by this panel.
INPUT_THRESHOLD = "threshold"
INPUT_DELAY = "delay"
INPUT_AUTO_THRESHOLD = "auto_threshold"
SETTINGS_INPUT_KINDS: frozenset[str] = frozenset(
    {INPUT_THRESHOLD, INPUT_DELAY, INPUT_AUTO_THRESHOLD}
)
#: Callback actions that keep an awaited input alive (they start one).
_INPUT_ACTIONS = frozenset(
    {ACTION_THRESHOLD_INPUT, ACTION_DELAY_INPUT, ACTION_AUTO_THRESHOLD_INPUT}
)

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


def _effective_auto(threshold: int, auto_threshold: int) -> int:
    """The score an auto-published news needs: never below the card threshold."""
    return max(threshold, auto_threshold)


def _score_range(low: int, high: int) -> str:
    """«70–84», or a single number when the band has one value."""
    return str(low) if low == high else f"{low}–{high}"


def render_score_scale(
    *, threshold: int, auto_enabled: bool, auto_threshold: int
) -> list[str]:
    """Plain-language "what happens with a news item by its score" lines (HTML)."""
    top = MAX_IMPORTANCE_THRESHOLD
    effective = _effective_auto(threshold, auto_threshold)
    lines = ["📊 <b>Что происходит с новостью по оценке ИИ (0–100):</b>"]
    if threshold > 0:
        lines.append(
            f"• {_score_range(0, threshold - 1)} — отбрасывается, вы её не видите"
        )
    if not auto_enabled:
        lines.append(
            f"• {_score_range(threshold, top)} — приходит карточка и ждёт вашего "
            "«Одобрить» (автопубликация выключена)"
        )
        return lines
    if effective > threshold:
        lines.append(
            f"• {_score_range(threshold, effective - 1)} — приходит карточка и "
            "ждёт вашего «Одобрить»"
        )
    lines.append(f"• {_score_range(effective, top)} — уходит в канал сама 🤖")
    if effective == threshold:
        lines.append(
            "Средней зоны нет: каждая новость, которой пришла бы карточка, "
            "уходит в канал сама."
        )
    return lines


def render_auto_publish_section(
    *, threshold: int, delay_max: int, auto_enabled: bool, auto_threshold: int
) -> list[str]:
    """The «Автопубликация» block of the settings screen, as lines of HTML."""
    effective = _effective_auto(threshold, auto_threshold)
    state = "включена" if auto_enabled else "выключена"
    lines = [
        "🤖 <b>Автопубликация без модерации</b>",
        f"Сейчас: <b>{state}</b>. Авто-порог: <b>{auto_threshold}</b> "
        f"(можно от {MIN_IMPORTANCE_THRESHOLD} до {MAX_IMPORTANCE_THRESHOLD}).",
        "Новость, ушедшая сама, выходит в канал через случайное время от "
        f"{MIN_PUBLISH_DELAY_MINUTES} до {delay_max} мин. Нажимать ничего не нужно: "
        "карточка с пометкой 🤖 приходит только для информации, «Отменить» "
        "нужна лишь чтобы остановить публикацию.",
    ]
    if auto_threshold < threshold:
        lines.append(
            f"⚠️ Авто-порог ({auto_threshold}) ниже обычного порога важности "
            f"({threshold}), поэтому действует обычный: сама выходит новость "
            f"с оценкой {effective} и выше."
        )
    return lines


def render_auto_publish_confirm(
    *, threshold: int, delay_max: int, auto_threshold: int
) -> str:
    """The screen asking the administrator to confirm switching auto-publish on."""
    effective = _effective_auto(threshold, auto_threshold)
    if effective > threshold:
        band = (
            f"Новости с оценкой {_score_range(threshold, effective - 1)} "
            "по-прежнему будут ждать «Одобрить»."
        )
    else:
        band = "Средней зоны не будет: каждая новость с карточкой уйдёт сама."
    return "\n".join(
        [
            "🤖 <b>Включить автопубликацию?</b>",
            "",
            f"После включения новости с оценкой <b>{effective}</b> и выше будут "
            "выходить в канал сами, без вашего «Одобрить», через случайное время "
            f"от {MIN_PUBLISH_DELAY_MINUTES} до {delay_max} мин.",
            "Карточка по-прежнему придёт администраторам и модераторам: до "
            "публикации её можно остановить кнопкой «Отменить».",
            band,
            "",
            "Выключить автопубликацию можно в любой момент в «⚙️ Настройки».",
        ]
    )


def render_auto_threshold_prompt(auto_threshold: int) -> str:
    """Render the step-by-step question about the auto-publish threshold."""
    return "\n".join(
        [
            "⚙️ <b>Настройки</b>",
            "",
            f"🤖 Сейчас авто-порог: <b>{auto_threshold}</b>. Чем он выше, тем "
            "меньше новостей выходит без модерации.",
            f"Отправьте новый авто-порог — число от {MIN_IMPORTANCE_THRESHOLD} до "
            f"{MAX_IMPORTANCE_THRESHOLD} одним сообщением. Например: 85",
        ]
    )


def auto_confirm_keyboard(issued_at: int | None = None) -> InlineKeyboardMarkup:
    """Yes / cancel buttons of the auto-publish confirmation.

    The "yes" button carries the issue time (unix seconds), so an old copy of
    the screen cannot switch auto-publish on later.
    """
    yes = (
        _button("✅ Да, включить", ACTION_AUTO_ON, issued_at)
        if issued_at is not None
        else _button("✅ Да, включить", ACTION_AUTO_ON)
    )
    return keyboard_of(
        [
            yes,
            _button("✖️ Отмена", ACTION_OPEN),
        ]
    )


def render_settings(
    threshold: int,
    delay_max: int,
    *,
    auto_enabled: bool = False,
    auto_threshold: int = 85,
) -> str:
    """Render the settings screen with the thresholds and the publication delay."""
    auto_lines = render_auto_publish_section(
        threshold=threshold,
        delay_max=delay_max,
        auto_enabled=auto_enabled,
        auto_threshold=auto_threshold,
    )
    scale = render_score_scale(
        threshold=threshold, auto_enabled=auto_enabled, auto_threshold=auto_threshold
    )
    return "\n".join(
        [
            "⚙️ <b>Настройки</b>",
            "",
            *scale,
            "",
            f"🎯 <b>Порог важности: {threshold}</b> "
            f"(можно от {MIN_IMPORTANCE_THRESHOLD} до {MAX_IMPORTANCE_THRESHOLD})",
            "Карточка приходит, только если оценка не ниже порога. "
            "Выше порог — карточек меньше, ниже — больше мелочей.",
            "",
            f"⏱ <b>Задержка публикации: от {MIN_PUBLISH_DELAY_MINUTES} "
            f"до {delay_max} мин</b>",
            "После «Одобрить» новость выходит в канал в случайный момент "
            "внутри этого окна. «Сразу» публикует без ожидания.",
            "",
            *auto_lines,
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


def settings_keyboard(
    threshold: int,
    delay_max: int,
    *,
    auto_enabled: bool = False,
    auto_threshold: int = 85,
) -> InlineKeyboardMarkup:
    """Buttons that change the thresholds and the delay without typing anything."""
    auto_toggle = (
        _button("⏸ Выключить автопубликацию", ACTION_AUTO_OFF)
        if auto_enabled
        else _button("🤖 Включить автопубликацию", ACTION_AUTO_ASK)
    )
    auto_lower: list[InlineKeyboardButton | None] = []
    auto_higher: list[InlineKeyboardButton | None] = []
    for offset in THRESHOLD_STEPS:
        target = min(
            MAX_IMPORTANCE_THRESHOLD,
            max(MIN_IMPORTANCE_THRESHOLD, auto_threshold + offset),
        )
        if target == auto_threshold:
            continue
        if offset < 0:
            auto_lower.append(
                _button(
                    f"🤖 Авто-порог {target} · больше уходит само",
                    ACTION_AUTO_THRESHOLD,
                    target,
                )
            )
        else:
            auto_higher.append(
                _button(f"🤖 Авто-порог {target} · больше ждёт вас",
                    ACTION_AUTO_THRESHOLD,
                    target,
                )
            )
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
        [auto_toggle],
        *([item] for item in auto_lower),
        *([item] for item in auto_higher),
        [_button("✏️ Ввести авто-порог вручную", ACTION_AUTO_THRESHOLD_INPUT)],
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
        wall_clock: Callable[[], float] = time.time,
        auto_returner: Callable[[int | None, str], Awaitable[int]] | None = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._pending = pending if pending is not None else PendingInputStore()
        self._checker = checker
        self._clock = clock
        self._wall_clock = wall_clock
        self._auto_returner = auto_returner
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
        if action not in _INPUT_ACTIONS:
            self._pending.clear(user_id)
        try:
            return self._run_callback(action, parts, user_id)
        except RuntimeSettingsError as error:
            message = str(error)[:NOTICE_LIMIT]
            return AdminReply(notice=message, alert=True)

    async def execute_callback_async(
        self, *, data: str | None, user_id: int | None, user_name: str = ""
    ) -> AdminReply:
        """Like ``execute_callback``, plus the async follow-up of switching off.

        When this press switched auto-publish off, every auto-scheduled item is
        returned to moderation and the reply says how many.
        """
        was_on = self.auto_enabled
        reply = self.execute_callback(data=data, user_id=user_id)
        if not was_on or self.auto_enabled or self._auto_returner is None:
            return reply
        try:
            count = await self._auto_returner(user_id, user_name)
        except Exception:  # noqa: BLE001 - the switch is saved; publish_due guards the rest
            logger.exception("cannot return auto-scheduled items to moderation")
            return reply
        if count <= 0:
            return reply
        return self._screen(
            f"Автопубликация выключена. Возвращено на модерацию: {count}."
        )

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
        if action == ACTION_AUTO_THRESHOLD_INPUT:
            self._pending.start(user_id, INPUT_AUTO_THRESHOLD)
            return AdminReply(
                text=render_auto_threshold_prompt(self.auto_threshold),
                keyboard=cancel_keyboard(),
                notice="Жду число: отправьте его сообщением.",
            )
        if action == ACTION_AUTO_ASK:
            return self.ask_auto_publish()
        if action == ACTION_AUTO_ON:
            return self.confirm_auto_publish(parts)
        if action == ACTION_AUTO_OFF:
            return self.set_auto_publish(False)
        if action == ACTION_AUTO_THRESHOLD and parts:
            return self.set_auto_threshold(parts[0])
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
            elif pending.kind == INPUT_AUTO_THRESHOLD:
                reply = self.set_auto_threshold(value)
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

    @property
    def auto_enabled(self) -> bool:
        """Whether the running process publishes without moderation right now."""
        return bool(self._settings.auto_publish_enabled)

    @property
    def auto_threshold(self) -> int:
        """The auto-publish threshold used by the running process right now."""
        return int(self._settings.auto_publish_threshold)

    def _view_kwargs(self) -> dict[str, object]:
        return {
            "auto_enabled": self.auto_enabled,
            "auto_threshold": self.auto_threshold,
        }

    def _screen(self, notice_text: str = "") -> AdminReply:
        """The settings screen, optionally followed by a confirmation line."""
        text = render_settings(self.threshold, self.delay_max, **self._view_kwargs())
        if notice_text:
            text = f"{text}\n\n✅ {notice_text}\n{SAVED_MESSAGE}"
        return AdminReply(
            text=text,
            keyboard=settings_keyboard(self.threshold, self.delay_max, **self._view_kwargs()),
            notice=notice_text,
        )

    def show_settings(self) -> AdminReply:
        """Show the settings screen."""
        return self._screen()

    def ask_auto_publish(self, notice: str = "") -> AdminReply:
        """Ask for confirmation before switching auto-publish on."""
        if self.auto_enabled:
            return self.show_settings()
        return AdminReply(
            text=render_auto_publish_confirm(
                threshold=self.threshold,
                delay_max=self.delay_max,
                auto_threshold=self.auto_threshold,
            ),
            keyboard=auto_confirm_keyboard(int(self._wall_clock())),
            notice=notice,
        )

    def confirm_auto_publish(self, parts: tuple[str, ...]) -> AdminReply:
        """Switch auto-publish on only for a fresh confirmation button.

        A button without an issue time (old format), from the future or older
        than ``AUTO_CONFIRM_TTL_SECONDS`` shows the confirmation screen again.
        """
        if self.auto_enabled:
            return self.show_settings()
        try:
            issued = int(parts[0]) if parts else None
        except ValueError:
            issued = None
        age = None if issued is None else self._wall_clock() - issued
        if age is None or age < 0 or age > AUTO_CONFIRM_TTL_SECONDS:
            return self.ask_auto_publish("Подтвердите заново: кнопка устарела.")
        return self.set_auto_publish(True)

    def set_auto_publish(self, enabled: bool) -> AdminReply:
        """Save and apply the auto-publish switch; repeating it changes nothing."""
        if enabled == self.auto_enabled:
            return self.show_settings()
        saved = self._store.save_auto_publish_enabled(enabled)
        self._settings.auto_publish_enabled = saved
        logger.info("auto-publish switched %s", "on" if saved else "off")
        if saved:
            effective = _effective_auto(self.threshold, self.auto_threshold)
            change = (
                f"Автопубликация включена: новости с оценкой {effective} и выше "
                "будут выходить в канал сами."
            )
        else:
            change = "Автопубликация выключена: новости снова ждут вашего решения."
        return self._screen(change)

    def set_auto_threshold(self, value: str | int) -> AdminReply:
        """Validate, save and apply a new auto-publish threshold."""
        saved = self._store.save_auto_publish_threshold(value)
        self._settings.auto_publish_threshold = saved
        logger.info("auto-publish threshold changed to %s", saved)
        effective = _effective_auto(self.threshold, saved)
        change = f"Авто-порог теперь {saved}."
        if saved < self.threshold:
            change += f" Действует обычный порог: {effective}."
        return self._screen(change)

    def set_threshold(self, value: str | int) -> AdminReply:
        """Validate, save and apply a new importance threshold.

        The value is saved first: a stored value that the process then failed to
        apply is recoverable by a restart, while the opposite is silently lost.
        """
        number = parse_importance_threshold(value)
        saved = self._store.save_importance_threshold(number)
        self._settings.importance_threshold = saved
        logger.info("importance threshold changed to %s", saved)
        change = f"Порог важности теперь {saved}: карточки приходят при оценке {saved} и выше."
        return self._screen(change)

    def set_delay(self, value: str | int) -> AdminReply:
        """Validate, save and apply a new maximum publication delay."""
        saved = self._store.save_publish_delay_max(value)
        self._settings.publish_delay_max_minutes = saved
        logger.info("publication delay maximum changed to %s minutes", saved)
        change = (
            f"Теперь одобренная новость выходит через случайное время "
            f"от {MIN_PUBLISH_DELAY_MINUTES} до {saved} мин."
        )
        return self._screen(change)

    # -------------------------------------------------------------- private

    def _prompt_again(self, problem: str, kind: str = INPUT_THRESHOLD) -> AdminReply:
        if kind == INPUT_DELAY:
            low, high, unit = MIN_PUBLISH_DELAY_MINUTES, MAX_PUBLISH_DELAY_MINUTES, " минут"
            example = "30"
        elif kind == INPUT_AUTO_THRESHOLD:
            low, high, unit = MIN_IMPORTANCE_THRESHOLD, MAX_IMPORTANCE_THRESHOLD, ""
            example = "85"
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
    user_name = getattr(getattr(callback, "from_user", None), "full_name", "") or ""
    reply = await service.execute_callback_async(
        data=callback.data, user_id=user_id, user_name=user_name
    )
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
    "ACTION_AUTO_ASK",
    "ACTION_AUTO_OFF",
    "ACTION_AUTO_ON",
    "ACTION_AUTO_THRESHOLD",
    "ACTION_AUTO_THRESHOLD_INPUT",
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
