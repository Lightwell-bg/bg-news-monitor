"""Auto-publish controls in the settings panel and the main menu."""

from __future__ import annotations

from pathlib import Path

import pytest

from news_monitor.config.runtime_store import RUNTIME_FILE_NAME, RuntimeSettingsStore
from news_monitor.config.settings import Settings
from news_monitor.telegram.admin_ui import DENIED_MESSAGE, PendingInputStore
from news_monitor.telegram.main_menu import MainMenuService, render_help
from news_monitor.telegram.settings_admin import (
    ACTION_AUTO_ASK,
    ACTION_AUTO_OFF,
    ACTION_AUTO_ON,
    ACTION_AUTO_THRESHOLD,
    ACTION_AUTO_THRESHOLD_INPUT,
    ACTION_THRESHOLD,
    SettingsAdminService,
    build_callback_data,
)
from tests.conftest import ADMIN_ID, STRANGER_ID


@pytest.fixture
def runtime_file(tmp_path: Path) -> Path:
    return tmp_path / RUNTIME_FILE_NAME


class WallClock:
    """Injectable unix-seconds clock."""

    def __init__(self, value: float = 1_800_000_000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def wall() -> WallClock:
    return WallClock()


@pytest.fixture
def panel(settings: Settings, runtime_file: Path, wall: WallClock) -> SettingsAdminService:
    return SettingsAdminService(
        settings=settings,
        store=RuntimeSettingsStore(runtime_file),
        pending=PendingInputStore(),
        wall_clock=wall,
    )


def _confirm_data(reply) -> str:
    return _buttons(reply.keyboard)[0][1]


def _press(panel: SettingsAdminService, action: str, *parts: object, user_id: int = ADMIN_ID):
    return panel.execute_callback(data=build_callback_data(action, *parts), user_id=user_id)


def _buttons(markup) -> list[tuple[str, str]]:
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]


def test_settings_view_when_off(panel) -> None:
    reply = panel.show_settings()

    assert "Автопубликация без модерации" in reply.text
    assert "<b>выключена</b>" in reply.text
    assert "Авто-порог: <b>85</b>" in reply.text
    assert "⚠️" not in reply.text
    labels = [text for text, _ in _buttons(reply.keyboard)]
    assert "🤖 Включить автопубликацию" in labels
    assert "⏸ Выключить автопубликацию" not in labels
    assert "🤖 Авто-порог 90 · больше ждёт вас" in labels
    assert "🤖 Авто-порог 80 · больше уходит само" in labels
    assert "✏️ Ввести авто-порог вручную" in labels


def test_settings_view_when_on(panel, settings) -> None:
    settings.auto_publish_enabled = True
    reply = panel.show_settings()

    assert "<b>включена</b>" in reply.text
    labels = [text for text, _ in _buttons(reply.keyboard)]
    assert "⏸ Выключить автопубликацию" in labels
    assert "🤖 Включить автопубликацию" not in labels


def test_settings_view_warns_when_auto_threshold_is_below_normal(panel, settings) -> None:
    settings.auto_publish_threshold = 60

    text = panel.show_settings().text

    assert "⚠️" in text
    assert "действует обычный" in text
    assert "оценкой 70 и выше" in text


def test_all_callbacks_fit_the_telegram_limit(panel) -> None:
    for _, data in _buttons(panel.show_settings().keyboard):
        assert len(data.encode()) <= 64


def test_enabling_requires_confirmation(panel, settings, runtime_file) -> None:
    reply = _press(panel, ACTION_AUTO_ASK)

    assert settings.auto_publish_enabled is False
    assert not runtime_file.exists()
    assert "Включить автопубликацию?" in reply.text
    assert "оценкой <b>85</b> и выше" in reply.text
    assert "от 5 до 60 мин" in reply.text
    labels = [text for text, _ in _buttons(reply.keyboard)]
    assert labels == ["✅ Да, включить", "✖️ Отмена"]

    confirmed = panel.execute_callback(data=_confirm_data(reply), user_id=ADMIN_ID)

    assert settings.auto_publish_enabled is True
    assert "Автопубликация включена" in confirmed.notice
    assert "<b>включена</b>" in confirmed.text
    assert runtime_file.exists()


def test_confirm_button_carries_the_issue_time_and_fits_the_limit(panel, wall) -> None:
    data = _confirm_data(_press(panel, ACTION_AUTO_ASK))

    assert data.endswith(f":{int(wall.value)}")
    assert len(data.encode()) <= 64


def test_stale_confirm_does_not_enable(panel, settings, wall, runtime_file) -> None:
    data = _confirm_data(_press(panel, ACTION_AUTO_ASK))
    wall.value += 601

    reply = panel.execute_callback(data=data, user_id=ADMIN_ID)

    assert settings.auto_publish_enabled is False
    assert not runtime_file.exists()
    assert "Включить автопубликацию?" in reply.text


def test_confirm_just_inside_the_window_enables(panel, settings, wall) -> None:
    data = _confirm_data(_press(panel, ACTION_AUTO_ASK))
    wall.value += 600

    panel.execute_callback(data=data, user_id=ADMIN_ID)

    assert settings.auto_publish_enabled is True


def test_old_format_confirm_does_not_enable(panel, settings, runtime_file) -> None:
    reply = _press(panel, ACTION_AUTO_ON)

    assert settings.auto_publish_enabled is False
    assert not runtime_file.exists()
    assert "Включить автопубликацию?" in reply.text
    # the screen is re-issued with a fresh, working button
    assert ":auy:" in _confirm_data(reply)


@pytest.mark.parametrize("bad", ["abc", "-5", "99999999999"])
def test_garbage_or_future_confirm_does_not_enable(panel, settings, bad) -> None:
    reply = _press(panel, ACTION_AUTO_ON, bad)

    assert settings.auto_publish_enabled is False
    assert "Включить автопубликацию?" in reply.text


async def test_disabling_returns_auto_items_and_reports_the_count(
    settings, runtime_file, wall
) -> None:
    calls: list[tuple[int | None, str]] = []

    async def returner(user_id, user_name):
        calls.append((user_id, user_name))
        return 3

    panel = SettingsAdminService(
        settings=settings,
        store=RuntimeSettingsStore(runtime_file),
        pending=PendingInputStore(),
        wall_clock=wall,
        auto_returner=returner,
    )
    settings.auto_publish_enabled = True

    reply = await panel.execute_callback_async(
        data=build_callback_data(ACTION_AUTO_OFF), user_id=ADMIN_ID, user_name="Влад"
    )

    assert settings.auto_publish_enabled is False
    assert calls == [(ADMIN_ID, "Влад")]
    assert "Автопубликация выключена. Возвращено на модерацию: 3." in reply.notice
    # switching off again (already off) must not call the returner a second time
    await panel.execute_callback_async(
        data=build_callback_data(ACTION_AUTO_OFF), user_id=ADMIN_ID
    )
    assert len(calls) == 1


def test_confirmation_shows_the_effective_threshold(panel, settings) -> None:
    settings.auto_publish_threshold = 50

    assert "оценкой <b>70</b> и выше" in _press(panel, ACTION_AUTO_ASK).text


def test_cancel_in_confirmation_changes_nothing(panel, settings) -> None:
    cancel_data = _buttons(_press(panel, ACTION_AUTO_ASK).keyboard)[1][1]

    reply = panel.execute_callback(data=cancel_data, user_id=ADMIN_ID)

    assert settings.auto_publish_enabled is False
    assert "<b>выключена</b>" in reply.text


def test_stale_confirm_when_already_enabled_is_idempotent(panel, settings) -> None:
    data = _confirm_data(_press(panel, ACTION_AUTO_ASK))
    panel.execute_callback(data=data, user_id=ADMIN_ID)
    reply = panel.execute_callback(data=data, user_id=ADMIN_ID)

    assert settings.auto_publish_enabled is True
    assert "<b>включена</b>" in reply.text
    assert not reply.alert
    # asking again while enabled just shows the current state
    assert "Включить автопубликацию?" not in _press(panel, ACTION_AUTO_ASK).text


def test_disabling_is_immediate(panel, settings) -> None:
    settings.auto_publish_enabled = True

    reply = _press(panel, ACTION_AUTO_OFF)

    assert settings.auto_publish_enabled is False
    assert "Автопубликация выключена" in reply.notice
    assert "<b>выключена</b>" in reply.text


def test_threshold_button_applies_live_and_persists(panel, settings, runtime_file) -> None:
    reply = _press(panel, ACTION_AUTO_THRESHOLD, 90)

    assert settings.auto_publish_threshold == 90
    assert "Авто-порог теперь 90" in reply.notice
    assert runtime_file.exists()
    # a fresh store reads the saved value back
    assert RuntimeSettingsStore(runtime_file).load()["auto_publish_threshold"] == 90


def test_threshold_below_normal_explains_the_effective_value(panel, settings) -> None:
    reply = _press(panel, ACTION_AUTO_THRESHOLD, 50)

    assert settings.auto_publish_threshold == 50
    assert "Действует обычный порог: 70" in reply.notice
    assert "⚠️" in reply.text


def test_manual_input_flow_and_validation(panel, settings) -> None:
    prompt = _press(panel, ACTION_AUTO_THRESHOLD_INPUT)
    assert "Например: 85" in prompt.text
    assert panel.has_pending_input(ADMIN_ID)

    bad = panel.execute_input(text="сто", user_id=ADMIN_ID)
    assert bad.alert
    assert "Например: 85" in bad.text
    assert settings.auto_publish_threshold == 85
    assert panel.has_pending_input(ADMIN_ID)

    out_of_range = panel.execute_input(text="101", user_id=ADMIN_ID)
    assert out_of_range.alert
    assert settings.auto_publish_threshold == 85

    ok = panel.execute_input(text=" 92 ", user_id=ADMIN_ID)
    assert settings.auto_publish_threshold == 92
    assert "Авто-порог теперь 92" in ok.notice
    assert not panel.has_pending_input(ADMIN_ID)


def test_other_button_drops_the_pending_auto_input(panel) -> None:
    _press(panel, ACTION_AUTO_THRESHOLD_INPUT)
    _press(panel, ACTION_AUTO_ASK)

    assert not panel.has_pending_input(ADMIN_ID)


def test_normal_threshold_change_keeps_auto_state_on_screen(panel, settings) -> None:
    settings.auto_publish_enabled = True

    reply = _press(panel, ACTION_THRESHOLD, 90)

    assert "<b>включена</b>" in reply.text
    assert "⏸ Выключить автопубликацию" in [t for t, _ in _buttons(reply.keyboard)]


@pytest.mark.parametrize(
    "action,parts",
    [
        (ACTION_AUTO_ASK, ()),
        (ACTION_AUTO_ON, ()),
        (ACTION_AUTO_OFF, ()),
        (ACTION_AUTO_THRESHOLD, (90,)),
        (ACTION_AUTO_THRESHOLD_INPUT, ()),
    ],
)
def test_non_admin_is_denied_and_nothing_changes(
    panel, settings, runtime_file, action, parts
) -> None:
    settings.auto_publish_enabled = False
    reply = _press(panel, action, *parts, user_id=STRANGER_ID)

    assert DENIED_MESSAGE in (reply.text + reply.notice)
    assert settings.auto_publish_enabled is False
    assert settings.auto_publish_threshold == 85
    assert not runtime_file.exists()


def test_menu_status_line_and_help(settings) -> None:
    menu = MainMenuService(settings=settings)

    assert "автопубликация: выкл" in menu.menu_reply().text

    settings.auto_publish_enabled = True
    assert "автопубликация: вкл (от 85)" in menu.menu_reply().text

    settings.auto_publish_threshold = 40
    assert "автопубликация: вкл (от 70)" in menu.menu_reply().text
    assert "выходят в канал сами" in menu.menu_reply().text

    assert "Автопубликация</b>" in render_help()
