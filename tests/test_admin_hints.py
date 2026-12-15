"""Plain-language hints: source screens, topic names and the moderation card legend."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from news_monitor.config.settings import Settings
from news_monitor.config.sources_store import SourcesStore
from news_monitor.storage.models import NewsItem, NewsStatus
from news_monitor.telegram.card import (
    ROLE_ADMIN,
    ROLE_MODERATOR,
    STATUS_LINE_RESERVE,
    TELEGRAM_MESSAGE_LIMIT,
    _visible_length,
    render_admin_card,
    render_channel_post,
)
from news_monitor.telegram.sources_admin import (
    ACTION_OPEN,
    ACTION_SECTION_ADD,
    ACTION_TOPIC_ADD,
    ACTION_TOPICS_EX,
    ACTION_TOPICS_IN,
    SourceAdminService,
    build_callback_data,
    topic_display,
)
from tests.conftest import ADMIN_ID

DEFAULT_TOPICS = {
    "Bulgaria and EU": "Болгария и ЕС",
    "migration and residency": "Миграция и вид на жительство",
    "legislation and administration": "Законы и государственные органы",
    "taxes business and real estate": "Налоги, бизнес и недвижимость",
    "Burgas region": "Бургасский регион",
    "prices healthcare and education": "Цены, медицина и образование",
    "events affecting foreigners": "События, важные для иностранцев",
    "crime without public significance": "Криминал без общественной значимости",
    "celebrities and gossip": "Знаменитости и сплетни",
    "sport": "Спорт",
    "advertising": "Реклама",
    "clickbait": "Кликбейт (громкие заголовки без сути)",
    "duplicate coverage without new facts": "Повторы без новых фактов",
}


@pytest.fixture
def service(sources_file: Path, settings: Settings) -> SourceAdminService:
    return SourceAdminService(store=SourcesStore(sources_file), settings=settings)


def _press(service: SourceAdminService, action: str, *parts: object):
    return service.execute_callback(
        data=build_callback_data(action, *parts), user_id=ADMIN_ID
    )


def _labels(reply) -> list[str]:
    return [b.text for row in reply.keyboard.inline_keyboard for b in row]


# ------------------------------------------------------------------- topics


@pytest.mark.parametrize(("stored", "shown"), list(DEFAULT_TOPICS.items()))
def test_default_topics_are_shown_in_russian(stored: str, shown: str) -> None:
    assert topic_display(stored) == shown


def test_unknown_and_russian_topics_are_shown_as_typed() -> None:
    assert topic_display("аренда жилья") == "аренда жилья"
    assert topic_display("Some new topic") == "Some new topic"


def test_the_stored_topic_stays_english(
    service: SourceAdminService, sources_file: Path
) -> None:
    before = SourcesStore(sources_file).get("flagman").inclusion_rules.topics[0]
    view = _press(service, ACTION_TOPICS_IN, "flagman")

    assert topic_display(before) in view.text
    assert SourcesStore(sources_file).get("flagman").inclusion_rules.topics[0] == before


def test_new_russian_topic_is_stored_as_typed(
    service: SourceAdminService, sources_file: Path
) -> None:
    _press(service, ACTION_TOPIC_ADD, "flagman", "in")
    service.execute_input(text="аренда жилья", user_id=ADMIN_ID)

    topics = SourcesStore(sources_file).get("flagman").inclusion_rules.topics
    assert "аренда жилья" in topics


# ------------------------------------------------------------ source screens


def test_the_list_explains_sources_and_icons(service: SourceAdminService) -> None:
    reply = service.list_sources()

    assert "Источник" in reply.text
    assert "🟢" in reply.text and "⚪" in reply.text
    assert "Нажмите на источник" in reply.text
    assert "🏠 Меню" in _labels(reply)


def test_the_source_card_explains_every_field(service: SourceAdminService) -> None:
    reply = _press(service, ACTION_OPEN, "flagman")

    for word in ("Состояние", "Интервал опроса", "Сайт", "Разделы"):
        assert word in reply.text
    assert "Интересные темы" in reply.text
    assert "Нежелательные темы" in reply.text
    assert "не жёсткий фильтр" in reply.text
    assert "как часто бот заходит на сайт" in reply.text
    labels = _labels(reply)
    assert "🏠 Меню" in labels
    assert "⬅ К списку" in labels
    assert any(label.startswith("🐇 Чаще: каждые") for label in labels)
    assert any(label.startswith("🐢 Реже: каждые") for label in labels)
    assert "✏️ Свой интервал" in labels
    assert "⚪ Выключить источник" in labels
    assert all(len(b.callback_data.encode()) <= 64 for row in reply.keyboard.inline_keyboard for b in row if b.callback_data)


def test_a_disabled_source_offers_to_enable_it(service: SourceAdminService) -> None:
    reply = _press(service, ACTION_OPEN, "bg24")

    assert "🟢 Включить источник" in _labels(reply)


def test_topic_screen_explains_delete_and_add(service: SourceAdminService) -> None:
    for action in (ACTION_TOPICS_IN, ACTION_TOPICS_EX):
        reply = _press(service, action, "flagman")
        assert "❌" in reply.text and "Добавить тему" in reply.text
        assert "🏠 Меню" in _labels(reply)


def test_prompts_have_russian_examples(service: SourceAdminService) -> None:
    topic = _press(service, ACTION_TOPIC_ADD, "flagman", "in")
    assert "Например: <code>аренда жилья</code>" in topic.text

    section = _press(service, ACTION_SECTION_ADD, "flagman")
    assert "Новости Бургаса | https://www.flagman.bg/" in section.text


def test_usage_text_points_to_buttons() -> None:
    from news_monitor.telegram.sources_admin import USAGE

    assert "кнопками" in USAGE
    assert "Для опытных" in USAGE
    assert "/source_set" in USAGE


def test_an_unsupported_source_error_says_what_to_do(
    service: SourceAdminService,
) -> None:
    reply = service.execute_command(
        command="source_set", args="legacy enabled on", user_id=ADMIN_ID
    )

    assert "нельзя включить" in reply.text
    assert "остаётся выключенным" in reply.text


def test_a_saved_description_is_html_escaped(service: SourceAdminService) -> None:
    _press(service, ACTION_TOPIC_ADD, "flagman", "in")
    reply = service.execute_input(text="<b>x</b>", user_id=ADMIN_ID)

    assert "<b>x</b>" not in reply.text
    assert "&lt;b&gt;x&lt;/b&gt;" in reply.text


# ------------------------------------------------------------ moderation card


def _item(status: NewsStatus, *, draft: str = "Короткий пересказ.") -> NewsItem:
    return NewsItem(
        id=7,
        source_id="bg24",
        source_name="BG24",
        url="https://bg-24.com/news/1",
        original_title="Оригинал",
        title_ru="Заголовок",
        draft_ru=draft,
        importance=72,
        ai_reason="Важно для жителей",
        status=status.value,
        published_at=datetime(2026, 9, 10, 5, 30, tzinfo=UTC),
        scheduled_at=datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
        if status is NewsStatus.SCHEDULED
        else None,
    )


def test_the_card_labels_its_parts() -> None:
    card = render_admin_card(_item(NewsStatus.AWAITING_APPROVAL))

    assert "Оценка важности: <b>72</b>/100" in card
    assert "важна для русскоязычных в Болгарии" in card
    assert "Почему такая оценка: Важно для жителей" in card
    assert "Заголовок для канала: <b>Заголовок</b>" in card
    assert "Оригинальный заголовок: <i>Оригинал</i>" in card
    assert "Текст поста:" in card


def test_the_admin_legend_names_every_button() -> None:
    card = render_admin_card(
        _item(NewsStatus.AWAITING_APPROVAL), role=ROLE_ADMIN, delay_max_minutes=30
    )

    for caption in ("Одобрить", "Сразу", "Отклонить", "Перегенерировать", "Открыть источник"):
        assert caption in card
    assert "от 5 до 30 минут" in card


def test_the_moderator_legend_has_only_its_buttons() -> None:
    card = render_admin_card(
        _item(NewsStatus.AWAITING_APPROVAL), role=ROLE_MODERATOR, delay_max_minutes=30
    )

    assert "Одобрить" in card and "Отклонить" in card and "Открыть источник" in card
    assert "Сразу" not in card
    assert "Перегенерировать" not in card


def test_the_scheduled_legend_explains_cancel() -> None:
    card = render_admin_card(_item(NewsStatus.SCHEDULED), role=ROLE_ADMIN)

    assert "Опубликовать сейчас" in card
    assert "Отменить" in card and "снова ждёт решения" in card


def test_no_legend_without_buttons() -> None:
    assert "Что значат кнопки" not in render_admin_card(_item(NewsStatus.AWAITING_APPROVAL))
    assert "Что значат кнопки" not in render_admin_card(
        _item(NewsStatus.SCHEDULED), role=ROLE_MODERATOR
    )
    assert "Что значат кнопки" not in render_admin_card(
        _item(NewsStatus.PUBLISHED), role=ROLE_ADMIN
    )


def test_a_long_draft_drops_the_legend_instead_of_truncating() -> None:
    draft = "слово " * 560  # about 3360 visible characters, the card itself still fits
    item = _item(NewsStatus.AWAITING_APPROVAL, draft=draft)

    card = render_admin_card(item, role=ROLE_ADMIN, delay_max_minutes=30)

    assert "Что значат кнопки" not in card
    assert draft.strip() in card.replace("&amp;", "&")
    assert _visible_length(card) <= TELEGRAM_MESSAGE_LIMIT


@pytest.mark.parametrize(
    ("status", "role"),
    [
        (NewsStatus.AWAITING_APPROVAL, ROLE_ADMIN),
        (NewsStatus.AWAITING_APPROVAL, ROLE_MODERATOR),
        (NewsStatus.SCHEDULED, ROLE_ADMIN),
    ],
)
def test_a_very_long_draft_is_shortened_in_the_card_only(
    status: NewsStatus, role: str
) -> None:
    draft = "слово & " * 900  # far above the Telegram limit
    item = _item(status, draft=draft)
    channel_before = render_channel_post(item)
    status_line = "Одобрил(а): " + "Очень Длинное Имя " * 10

    card = render_admin_card(item, role=role, delay_max_minutes=30)

    assert _visible_length(card) <= TELEGRAM_MESSAGE_LIMIT - STATUS_LINE_RESERVE
    assert _visible_length(f"{card}\n\n{status_line}") <= TELEGRAM_MESSAGE_LIMIT
    assert "…" in card
    assert "Что значат кнопки" not in card
    # The stored draft and the channel post are not affected by the card.
    assert item.draft_ru == draft
    assert render_channel_post(item) == channel_before


def test_the_card_makes_room_for_a_long_status_line() -> None:
    item = _item(NewsStatus.AWAITING_APPROVAL, draft="слово " * 900)
    status_line = "<b>Решение</b>: " + "я" * 900

    card = render_admin_card(
        item, role=ROLE_ADMIN, reserve=_visible_length(status_line) + 2
    )

    assert _visible_length(f"{card}\n\n{status_line}") <= TELEGRAM_MESSAGE_LIMIT


def test_the_note_is_absent_when_the_channel_post_is_shortened_too() -> None:
    item = _item(NewsStatus.AWAITING_APPROVAL, draft="слово " * 900)
    assert "сокращён в карточке" not in render_admin_card(item)

    item = _item(NewsStatus.AWAITING_APPROVAL, draft="слово " * 600)
    # Fits the channel post (3600 chars) but not the card with its extra lines.
    card = render_admin_card(item)
    assert "сокращён в карточке, в канал уйдёт полностью" in card


def test_a_short_draft_keeps_the_legend_within_the_limit() -> None:
    card = render_admin_card(
        _item(NewsStatus.AWAITING_APPROVAL), role=ROLE_ADMIN, delay_max_minutes=30
    )

    assert "Что значат кнопки" in card
    assert _visible_length(card) <= TELEGRAM_MESSAGE_LIMIT


def test_the_channel_post_has_no_moderation_labels() -> None:
    post = render_channel_post(_item(NewsStatus.AWAITING_APPROVAL))

    for label in ("Оценка важности", "Почему такая оценка", "Что значат кнопки", "Текст поста"):
        assert label not in post
    assert post.startswith("<b>Заголовок</b>\n\nКороткий пересказ.\n\n")
    assert "Источник: <a href=\"https://bg-24.com/news/1\">BG24</a>" in post
