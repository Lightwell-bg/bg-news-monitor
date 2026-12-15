"""The score scale of the settings screen and the "waits for you" card line."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from news_monitor.storage.models import AUTO_ACTOR_ID, NewsItem, NewsStatus
from news_monitor.telegram.card import (
    TELEGRAM_MESSAGE_LIMIT,
    _visible_length,
    render_admin_card,
    render_wait_line,
)
from news_monitor.telegram.settings_admin import (
    render_auto_publish_confirm,
    render_score_scale,
    render_settings,
)


def _scale(threshold: int, auto_threshold: int, *, on: bool) -> str:
    return "\n".join(
        render_score_scale(
            threshold=threshold, auto_enabled=on, auto_threshold=auto_threshold
        )
    )


def test_scale_with_auto_on_has_three_bands() -> None:
    text = _scale(70, 85, on=True)

    assert "• 0–69 — отбрасывается, вы её не видите" in text
    assert "• 70–84 — приходит карточка и ждёт вашего «Одобрить»" in text
    assert "• 85–100 — уходит в канал сама 🤖" in text


def test_scale_with_auto_off_has_no_auto_band() -> None:
    text = _scale(70, 85, on=False)

    assert "• 0–69 — отбрасывается" in text
    assert "• 70–100 — приходит карточка и ждёт вашего «Одобрить» (автопубликация выключена)" in text
    assert "сама" not in text


def test_scale_with_equal_thresholds_has_no_middle_band() -> None:
    text = _scale(70, 70, on=True)

    assert "• 70–100 — уходит в канал сама 🤖" in text
    assert "ждёт вашего" not in text
    assert "Средней зоны нет" in text


def test_scale_with_lower_auto_threshold_uses_the_normal_one() -> None:
    text = _scale(70, 50, on=True)

    assert "• 70–100 — уходит в канал сама 🤖" in text


def test_scale_with_zero_threshold_has_no_discard_line() -> None:
    text = _scale(0, 85, on=True)

    assert "отбрасывается" not in text
    assert "• 0–84 — приходит карточка" in text


def test_scale_with_threshold_100_uses_single_numbers() -> None:
    text = _scale(99, 100, on=True)

    assert "• 99 — приходит карточка" in text
    assert "• 100 — уходит в канал сама 🤖" in text


def test_settings_screen_starts_with_the_scale() -> None:
    text = render_settings(70, 60, auto_enabled=True, auto_threshold=85)

    assert text.index("📊") < text.index("Порог важности")
    assert "нажимать ничего не нужно" in text.lower() or "Нажимать ничего не нужно" in text


def test_confirm_screen_names_the_middle_band() -> None:
    text = render_auto_publish_confirm(threshold=70, delay_max=60, auto_threshold=85)

    assert "Новости с оценкой 70–84 по-прежнему будут ждать «Одобрить»" in text


def _settings(*, on: bool, threshold: int = 70, auto: int = 85) -> SimpleNamespace:
    return SimpleNamespace(
        auto_publish_enabled=on,
        auto_publish_threshold=auto,
        importance_threshold=threshold,
    )


def _item(status: NewsStatus, *, importance: int = 78, draft: str = "Текст.") -> NewsItem:
    return NewsItem(
        id=7,
        source_id="bg24",
        source_name="BG24",
        url="https://bg-24.com/news/1",
        original_title="Оригинал",
        title_ru="Заголовок",
        draft_ru=draft,
        importance=importance,
        ai_reason="Важно",
        status=status.value,
        published_at=datetime(2026, 9, 10, 5, 30, tzinfo=UTC),
        scheduled_at=datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
        if status is NewsStatus.SCHEDULED
        else None,
        decided_by=AUTO_ACTOR_ID if status is NewsStatus.SCHEDULED else None,
    )


def test_wait_line_shown_for_pending_item_with_auto_on() -> None:
    line = render_wait_line(_item(NewsStatus.AWAITING_APPROVAL), _settings(on=True))

    assert line == "⏳ Ждёт вашего решения: оценка 78, для автопубликации нужна 85+"


def test_wait_line_uses_the_effective_threshold() -> None:
    line = render_wait_line(
        _item(NewsStatus.CANDIDATE), _settings(on=True, threshold=90, auto=50)
    )

    assert "нужна 90+" in line


def test_wait_line_absent_when_auto_off_or_no_settings() -> None:
    item = _item(NewsStatus.AWAITING_APPROVAL)

    assert render_wait_line(item, _settings(on=False)) == ""
    assert render_wait_line(item, None) == ""


def test_wait_line_absent_for_auto_scheduled_and_decided_items() -> None:
    settings = _settings(on=True)

    assert render_wait_line(_item(NewsStatus.SCHEDULED), settings) == ""
    assert render_wait_line(_item(NewsStatus.REJECTED_BY_ADMIN), settings) == ""
    assert render_wait_line(_item(NewsStatus.PUBLISHED), settings) == ""


def test_wait_line_absent_when_score_reaches_the_threshold() -> None:
    item = _item(NewsStatus.AWAITING_APPROVAL, importance=85)

    assert render_wait_line(item, _settings(on=True)) == ""


def test_card_contains_the_line_only_when_given() -> None:
    item = _item(NewsStatus.AWAITING_APPROVAL)
    line = render_wait_line(item, _settings(on=True))

    assert line in render_admin_card(item, wait_line=line)
    assert "Ждёт вашего решения" not in render_admin_card(item)


def test_card_with_the_line_and_status_line_fits_the_limit() -> None:
    item = _item(NewsStatus.AWAITING_APPROVAL, draft="Очень длинный текст. " * 600)
    line = render_wait_line(item, _settings(on=True))
    status_line = "✅ Одобрил(а): " + "И" * 250

    for role in ("admin", "moderator", None):
        card = render_admin_card(
            item, role=role, delay_max_minutes=60, wait_line=line, reserve=300
        )
        assert line in card
        assert _visible_length(f"{card}\n\n{status_line}") <= TELEGRAM_MESSAGE_LIMIT
