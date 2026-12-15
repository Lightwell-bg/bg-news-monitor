"""The main menu and the help screen of the Telegram administration panel.

The menu is the entry point for a non-technical administrator: a short
explanation of how the bot works, buttons to every panel and a glossary of the
words used on the other screens. Nothing here changes any setting; the only
side effect is that opening a screen forgets a forgotten «enter a value» prompt.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from news_monitor.config.settings import Settings
from news_monitor.telegram.admin_ui import (
    DENIED_MESSAGE,
    MENU_HELP_ACTION,
    MENU_OPEN_ACTION,
    MENU_PREFIX,
    MODERATORS_OPEN_ACTION,
    MODERATORS_PREFIX,
    SETTINGS_OPEN_ACTION,
    SETTINGS_PREFIX,
    SOURCES_LIST_ACTION,
    SOURCES_PREFIX,
    AdminReply,
    PendingInputStore,
    apply_callback_reply,
    button,
    decode_callback,
    denied_reply,
    invalid_button_reply,
    keyboard_of,
    menu_button,
    send_reply,
)
from news_monitor.telegram.filters import AdminOnly

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = MENU_PREFIX

ACTION_OPEN = MENU_OPEN_ACTION
ACTION_HELP = MENU_HELP_ACTION
#: «Check the news now» pressed on the menu (shares the cooldown of /check).
ACTION_CHECK = "chk"

MENU_COMMANDS: tuple[str, ...] = ("menu",)
HELP_COMMANDS: tuple[str, ...] = ("help",)

MENU_TITLE = "🏠 <b>Главное меню</b>"

HOW_IT_WORKS = "\n".join(
    [
        "<b>Как это работает</b>",
        "1. Бот регулярно заходит на сайты-источники и ищет новые статьи.",
        "2. ИИ оценивает каждую статью от 0 до 100 — насколько она важна для "
        "русскоязычных жителей Болгарии — и пишет короткий пересказ по-русски.",
        "3. Если оценка не ниже порога, карточка с пересказом приходит "
        "администраторам и модераторам.",
        "4. «Одобрить» — новость выйдет в канал через случайное время (от 5 минут "
        "до заданного максимума). «Сразу» (только у администратора) публикует "
        "немедленно. «Отклонить» — не публиковать. Если включена автопубликация, "
        "самые важные новости выходят в канал сами, без «Одобрить».",
    ]
)

MENU_FOOTER = "Нажмите кнопку ниже. Если что-то непонятно — «❓ Помощь»."


def _plural_sources(count: int) -> str:
    return f"источников включено: {count}"


def render_status_line(
    *,
    sources: int | None,
    threshold: int,
    delay_max: int,
    auto_enabled: bool = False,
    auto_threshold: int = 85,
) -> str:
    """One line with the current numbers; the source count is optional."""
    parts = []
    if sources is not None:
        parts.append(_plural_sources(sources))
    parts.append(f"порог важности: {threshold}")
    parts.append(f"задержка публикации: 5–{delay_max} мин")
    if auto_enabled:
        parts.append(f"автопубликация: вкл (от {max(threshold, auto_threshold)})")
    else:
        parts.append("автопубликация: выкл")
    return "Сейчас — " + " · ".join(parts) + "."


def render_main_menu(status_line: str = "") -> str:
    """The main menu text; ``status_line`` is already HTML-safe plain text."""
    lines = [MENU_TITLE, "", HOW_IT_WORKS]
    if status_line:
        lines.extend(["", html.escape(status_line, quote=False)])
    lines.extend(["", MENU_FOOTER])
    return "\n".join(lines)


def main_menu_keyboard() -> InlineKeyboardMarkup:
    """Buttons leading to every panel, the immediate check and the help."""
    return keyboard_of(
        [
            button(SOURCES_PREFIX, "📰 Источники", SOURCES_LIST_ACTION),
            button(SETTINGS_PREFIX, "⚙️ Настройки", SETTINGS_OPEN_ACTION),
        ],
        [
            button(MODERATORS_PREFIX, "👥 Модераторы", MODERATORS_OPEN_ACTION),
            button(CALLBACK_PREFIX, "🔄 Проверить новости сейчас", ACTION_CHECK),
        ],
        [button(CALLBACK_PREFIX, "❓ Помощь", ACTION_HELP)],
    )


def render_help(report_time: str = "09:00") -> str:
    """The glossary and the list of commands, in plain words."""
    return "\n".join(
        [
            "❓ <b>Помощь</b>",
            "",
            "<b>Что значат слова</b>",
            "• <b>Источник</b> — новостной сайт, за которым следит бот. "
            "Источник можно включить или выключить.",
            "• <b>Интервал опроса</b> — как часто бот заходит на сайт источника "
            "(в минутах). Чем меньше, тем быстрее новости, но больше запросов к сайту.",
            "• <b>Разделы</b> — конкретные страницы сайта (например, «Новости»), "
            "которые бот просматривает у источника.",
            "• <b>Интересные и нежелательные темы</b> — подсказки для ИИ, "
            "а не жёсткий фильтр: ИИ учитывает их при оценке, но может "
            "прислать и новость вне списка.",
            "• <b>Порог важности</b> — минимальная оценка (0–100), с которой "
            "карточка приходит на модерацию. Выше порог — меньше карточек, "
            "но только самые важные. Ниже — больше новостей. У автопубликации "
            "есть свой, отдельный порог.",
            "• <b>Автопубликация</b> — два порога. Оценка ниже порога важности: "
            "новость отбрасывается. Между порогом важности и авто-порогом: "
            "карточка приходит и ждёт вашего «Одобрить». Не ниже авто-порога: "
            "новость выходит в канал сама, через случайное время. Карточка с "
            "пометкой 🤖 всё равно приходит, нажимать ничего не нужно — «Отменить» "
            "только останавливает публикацию. Включается в «⚙️ Настройки».",
            "• <b>Задержка публикации</b> — после «Одобрить» новость выходит в "
            "случайное время от 5 минут до заданного максимума, чтобы посты "
            "не шли разом. Запланированную публикацию можно отменить кнопкой "
            "«Отменить» на карточке.",
            "• <b>Модератор</b> — человек, который получает карточки и может "
            "только «Одобрить» или «Отклонить». Он не видит настройки, не может "
            "публиковать «Сразу» и не может перегенерировать текст.",
            "• <b>Перегенерировать</b> — кнопка на карточке (только у администратора): "
            "ИИ заново пишет заголовок и пересказ, если текст не понравился.",
            "• <b>Отчёт модерации</b> — сообщение с итогами вчерашнего дня: кто "
            "сколько одобрил и отклонил, какие новости и сколько карточек "
            f"ещё ждут решения. Приходит каждый день в {html.escape(report_time)} "
            "по времени Софии тем администраторам, которых вы выбрали "
            "в разделе «👥 Модераторы» (кнопка «📊 Отчёт о модерации»).",
            "",
            "<b>Команды</b>",
            "/menu — главное меню",
            "/help — эта справка",
            "/sources — источники новостей: включить, выключить, частота проверки",
            "/settings — порог важности, задержка публикации, автопубликация",
            "/moderators — кто ещё может одобрять новости, отчёт модерации",
            "/check — проверить сайты прямо сейчас",
            "/start — показать ваш Telegram ID и меню",
        ]
    )


def help_keyboard() -> InlineKeyboardMarkup:
    """Only the way back to the menu."""
    return keyboard_of([menu_button()])


class MainMenuService:
    """Builds the menu and help views and forgets a forgotten input prompt."""

    def __init__(
        self,
        *,
        settings: Settings,
        pending: PendingInputStore | None = None,
        sources_store: Any | None = None,
        check_now: Callable[[], str] | None = None,
    ) -> None:
        self._settings = settings
        self._pending = pending if pending is not None else PendingInputStore()
        self._sources_store = sources_store
        self._check_now = check_now

    # --------------------------------------------------------- authorization

    def is_authorized(self, user_id: int | None) -> bool:
        """Only configured numeric administrator ids may use the menu."""
        return self._settings.is_admin(user_id)

    # ------------------------------------------------------------------ views

    def _enabled_sources(self) -> int | None:
        if self._sources_store is None:
            return None
        try:
            return sum(1 for source in self._sources_store.load() if source.enabled)
        except Exception as exc:  # noqa: BLE001 - the menu must open without the count
            logger.debug("cannot count sources: %s", type(exc).__name__)
            return None

    def menu_reply(self, *, notice: str = "") -> AdminReply:
        """The main menu with the current numbers."""
        status = render_status_line(
            sources=self._enabled_sources(),
            threshold=int(self._settings.importance_threshold),
            delay_max=int(self._settings.publish_delay_max_minutes),
            auto_enabled=bool(self._settings.auto_publish_enabled),
            auto_threshold=int(self._settings.auto_publish_threshold),
        )
        return AdminReply(
            text=render_main_menu(status), keyboard=main_menu_keyboard(), notice=notice
        )

    def help_reply(self) -> AdminReply:
        """The glossary and the list of commands."""
        return AdminReply(
            text=render_help(self._settings.daily_report_time),
            keyboard=help_keyboard(),
        )

    # ------------------------------------------------------------ entry points

    def execute_command(self, *, user_id: int | None, help_view: bool = False) -> AdminReply:
        """Handle ``/menu`` (or ``/help`` with ``help_view``)."""
        if not self.is_authorized(user_id):
            logger.warning("unauthorized menu command ignored")
            return denied_reply()
        self._pending.clear(user_id)
        return self.help_reply() if help_view else self.menu_reply()

    def execute_callback(self, *, data: str | None, user_id: int | None) -> AdminReply:
        """Handle one button press of the menu."""
        if not self.is_authorized(user_id):
            logger.warning("unauthorized menu callback ignored")
            return denied_reply(view_only=True)
        parsed = decode_callback(CALLBACK_PREFIX, data)
        if parsed is None:
            return invalid_button_reply()
        action, _parts = parsed
        if action == ACTION_OPEN:
            self._pending.clear(user_id)
            return self.menu_reply()
        if action == ACTION_HELP:
            self._pending.clear(user_id)
            return self.help_reply()
        if action == ACTION_CHECK:
            self._pending.clear(user_id)
            notice = self._check_now() if self._check_now is not None else ""
            return self.menu_reply(notice=notice)
        return invalid_button_reply()


# ------------------------------------------------------------------ handlers


async def handle_menu_command(message: Message, service: MainMenuService) -> None:
    """Handle ``/menu`` from an administrator."""
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    await send_reply(message, service.execute_command(user_id=user_id))


async def handle_help_command(message: Message, service: MainMenuService) -> None:
    """Handle ``/help`` from an administrator."""
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    await send_reply(message, service.execute_command(user_id=user_id, help_view=True))


async def handle_menu_callback(callback: CallbackQuery, service: MainMenuService) -> None:
    """Handle one menu button press."""
    user_id = getattr(getattr(callback, "from_user", None), "id", None)
    reply = service.execute_callback(data=callback.data, user_id=user_id)
    await apply_callback_reply(callback, reply)


def build_menu_router(service: MainMenuService, settings: Settings) -> Router:
    """Create the router with /menu, /help and the menu buttons.

    It must be included before the panel routers: the moderators panel accepts
    any message while it waits for a person, and /menu and /help must still work.
    """
    router = Router(name="main-menu")
    admin_only = AdminOnly(settings)
    ours = F.data.startswith(f"{CALLBACK_PREFIX}:")

    @router.message(Command(*MENU_COMMANDS), admin_only)
    async def _on_menu(message: Message) -> None:
        await handle_menu_command(message, service)

    @router.message(Command(*HELP_COMMANDS), admin_only)
    async def _on_help(message: Message) -> None:
        await handle_help_command(message, service)

    @router.message(Command(*MENU_COMMANDS, *HELP_COMMANDS))
    async def _on_unauthorized_command(message: Message) -> None:
        logger.warning("unauthorized menu command ignored")
        await message.answer(DENIED_MESSAGE)

    @router.callback_query(ours, admin_only)
    async def _on_callback(callback: CallbackQuery) -> None:
        await handle_menu_callback(callback, service)

    @router.callback_query(ours)
    async def _on_unauthorized_callback(callback: CallbackQuery) -> None:
        logger.warning("unauthorized menu callback ignored")
        await callback.answer(DENIED_MESSAGE, show_alert=True)

    return router


__all__ = [
    "ACTION_CHECK",
    "ACTION_HELP",
    "ACTION_OPEN",
    "MainMenuService",
    "build_menu_router",
    "help_keyboard",
    "main_menu_keyboard",
    "render_help",
    "render_main_menu",
    "render_status_line",
]
