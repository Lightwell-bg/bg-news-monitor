"""Main menu and help: views, admin-only access, pending-input reset, wiring."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from news_monitor.config.settings import Settings
from news_monitor.telegram.admin_ui import (
    DENIED_MESSAGE,
    TEXT_LIMIT,
    PendingInputStore,
    menu_button,
)
from news_monitor.telegram.main_menu import (
    ACTION_CHECK,
    ACTION_HELP,
    ACTION_OPEN,
    MainMenuService,
    build_menu_router,
    handle_help_command,
    handle_menu_callback,
    handle_menu_command,
    main_menu_keyboard,
    render_help,
)
from tests.conftest import ADMIN_ID, STRANGER_ID
from tests.test_bot_handlers import FakeCallbackQuery, FakeUser
from tests.test_moderators_admin import FakeAnswerMessage


class StubSource:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled


class StubSourcesStore:
    def load(self):
        return [StubSource(True), StubSource(False), StubSource(True)]


@pytest.fixture
def pending() -> PendingInputStore:
    return PendingInputStore()


@pytest.fixture
def checks() -> list[str]:
    return []


@pytest.fixture
def menu(settings: Settings, pending: PendingInputStore, checks: list[str]) -> MainMenuService:
    def check_now() -> str:
        checks.append("run")
        return "Проверка запущена по 2 источникам."

    return MainMenuService(
        settings=settings,
        pending=pending,
        sources_store=StubSourcesStore(),
        check_now=check_now,
    )


def _buttons(markup) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def _press(menu: MainMenuService, data: str, user_id: int = ADMIN_ID):
    return menu.execute_callback(data=data, user_id=user_id)


def test_menu_view_explains_the_flow_and_shows_status(menu, settings) -> None:
    reply = menu.execute_command(user_id=ADMIN_ID)

    assert "Главное меню" in reply.text
    assert "Как это работает" in reply.text
    assert "источников включено: 2" in reply.text
    assert f"порог важности: {settings.importance_threshold}" in reply.text
    assert len(reply.text) <= TEXT_LIMIT


def test_menu_buttons_cover_every_panel_and_use_known_callbacks(menu) -> None:
    buttons = dict(_buttons(main_menu_keyboard()))

    assert buttons["📰 Источники"] == "src:list"
    assert buttons["⚙️ Настройки"] == "cfg:open"
    assert buttons["👥 Модераторы"] == "mod:open"
    assert buttons["❓ Помощь"] == "menu:help"
    assert buttons["🔄 Проверить новости сейчас"] == f"menu:{ACTION_CHECK}"
    for _text, data in _buttons(main_menu_keyboard()):
        assert len(data.encode("utf-8")) <= 64


def test_help_lists_terms_and_commands_within_the_limit(menu) -> None:
    reply = menu.execute_command(user_id=ADMIN_ID, help_view=True)

    for term in ("Источник", "Интервал опроса", "Разделы", "Порог важности",
                 "Задержка публикации", "Модератор", "Перегенерировать", "Отчёт модерации"):
        assert term in reply.text
    for command in ("/menu", "/help", "/sources", "/settings", "/moderators", "/check"):
        assert command in reply.text
    assert len(reply.text) <= TEXT_LIMIT
    assert _buttons(reply.keyboard) == [("🏠 Меню", "menu:open")]


def test_help_shows_the_configured_report_time() -> None:
    assert "в 07:30" in render_help("07:30")


def test_menu_button_helper() -> None:
    button = menu_button()
    assert button.text == "🏠 Меню" and button.callback_data == "menu:open"


def test_callbacks_switch_between_menu_and_help(menu) -> None:
    assert "Помощь" in _press(menu, f"menu:{ACTION_HELP}").text
    assert "Главное меню" in _press(menu, f"menu:{ACTION_OPEN}").text


def test_check_button_runs_the_check_and_keeps_the_menu(menu, checks) -> None:
    reply = _press(menu, f"menu:{ACTION_CHECK}")

    assert checks == ["run"]
    assert "Главное меню" in reply.text
    assert "Проверка запущена" in reply.notice


def test_strangers_are_denied_everywhere(menu, checks) -> None:
    command = menu.execute_command(user_id=STRANGER_ID)
    callback = _press(menu, f"menu:{ACTION_CHECK}", user_id=STRANGER_ID)

    assert command.text == DENIED_MESSAGE
    assert callback.text == "" and callback.notice == DENIED_MESSAGE and callback.alert
    assert checks == []


@pytest.mark.parametrize("data", ["", None, "garbage", "menu", "menu:unknown", "cfg:open"])
def test_malformed_menu_callbacks_are_rejected(menu, data) -> None:
    reply = _press(menu, data)
    assert reply.alert and reply.text == ""


@pytest.mark.parametrize(
    "call",
    [
        lambda m: m.execute_command(user_id=ADMIN_ID),
        lambda m: m.execute_command(user_id=ADMIN_ID, help_view=True),
        lambda m: _press(m, f"menu:{ACTION_OPEN}"),
        lambda m: _press(m, f"menu:{ACTION_HELP}"),
        lambda m: _press(m, f"menu:{ACTION_CHECK}"),
    ],
)
def test_opening_a_menu_screen_clears_a_forgotten_prompt(menu, pending, call) -> None:
    pending.start(ADMIN_ID, "threshold")

    call(menu)

    assert pending.get(ADMIN_ID) is None


def test_a_stranger_cannot_clear_someone_elses_prompt(menu, pending) -> None:
    pending.start(ADMIN_ID, "threshold")

    menu.execute_command(user_id=STRANGER_ID)

    assert pending.get(ADMIN_ID) is not None


def test_menu_opens_without_the_source_count_when_the_store_fails(settings) -> None:
    class Broken:
        def load(self):
            raise RuntimeError("boom")

    service = MainMenuService(settings=settings, sources_store=Broken())
    reply = service.menu_reply()

    assert "Главное меню" in reply.text
    assert "источников включено" not in reply.text


# ------------------------------------------------------------------ handlers


async def test_command_handlers_send_new_messages(menu) -> None:
    message = FakeAnswerMessage(from_user=FakeUser(ADMIN_ID))

    await handle_menu_command(message, menu)
    await handle_help_command(message, menu)

    assert "Главное меню" in message.answers[0][0]
    assert message.answers[0][1]["reply_markup"] is not None
    assert "Помощь" in message.answers[1][0]


async def test_callback_handler_edits_the_message(menu) -> None:
    query = FakeCallbackQuery(data=f"menu:{ACTION_HELP}", from_user=FakeUser(ADMIN_ID))

    await handle_menu_callback(query, menu)

    assert "Помощь" in query.message.edits[0]


async def test_callback_handler_denies_a_stranger(menu) -> None:
    query = FakeCallbackQuery(data=f"menu:{ACTION_OPEN}", from_user=FakeUser(STRANGER_ID))

    await handle_menu_callback(query, menu)

    assert query.answers[0] == (DENIED_MESSAGE, True)
    assert query.message.edits == []


# -------------------------------------------------------------------- wiring


def test_menu_router_comes_before_every_panel_router(settings, menu) -> None:
    from news_monitor.telegram.bot import create_dispatcher

    class Stub:
        access = None

    dispatcher = create_dispatcher(Stub(), settings, None, None, None, None, menu)
    names = [router.name for router in dispatcher.sub_routers]

    assert names[0] == "main-menu"
    assert names.index("main-menu") < names.index("moderation")
    assert build_menu_router(menu, settings).name == "main-menu"


@dataclass
class _Start:
    text: str


async def test_start_for_an_admin_shows_the_menu_keyboard(settings, repository, tmp_path) -> None:
    from news_monitor.config.runtime_store import RuntimeSettingsStore
    from news_monitor.telegram.access import AccessControl
    from news_monitor.telegram.moderators_admin import ModeratorsAdminService, handle_start

    menu = MainMenuService(settings=settings, sources_store=StubSourcesStore())
    pending = PendingInputStore()
    service = ModeratorsAdminService(
        access=AccessControl(settings, repository),
        store=RuntimeSettingsStore(tmp_path / "runtime.yaml"),
        repository=repository,
        bot=None,
        settings=settings,
        pending=pending,
        menu_provider=menu.menu_reply,
    )
    pending.start(ADMIN_ID, "mod_add")
    message = FakeAnswerMessage(from_user=FakeUser(ADMIN_ID))

    await handle_start(message, service)

    text, kwargs = message.answers[0]
    assert f"<code>{ADMIN_ID}</code>" in text
    assert "Главное меню" in text
    assert "источников включено: 2" in text
    assert ("📰 Источники", "src:list") in _buttons(kwargs["reply_markup"])
    assert pending.get(ADMIN_ID) is None

    stranger = FakeAnswerMessage(from_user=FakeUser(STRANGER_ID))
    await handle_start(stranger, service)
    assert stranger.answers[0][1]["reply_markup"] is None
    assert "Главное меню" not in stranger.answers[0][0]
