"""Auto-publish without pre-moderation: rule, pipeline, service, cards, report."""

from __future__ import annotations

import random
from datetime import UTC, date, datetime, timedelta

import pytest

from news_monitor.ai.schema import AIAssessment
from news_monitor.config.runtime_store import (
    AUTO_PUBLISH_ENABLED_KEY,
    AUTO_PUBLISH_THRESHOLD_KEY,
    RuntimeSettingsError,
    RuntimeSettingsStore,
)
from news_monitor.config.settings import Settings
from news_monitor.pipeline import (
    NewsPipeline,
    auto_publish_applies,
    effective_auto_publish_threshold,
)
from news_monitor.reports import build_daily_report
from news_monitor.sources.flagman import FlagmanHomepageAdapter
from news_monitor.storage.models import (
    AUTO_ACTOR_ID,
    EVENT_APPROVE,
    EVENT_AUTO_APPROVE,
    EVENT_CANCEL,
    NewsStatus,
    as_utc,
)
from news_monitor.telegram.access import AccessControl
from news_monitor.telegram.bot import (
    _decision_status_line,
    auto_publish_item,
    refresh_item_cards,
    return_auto_items_to_moderation,
)
from news_monitor.telegram.card import (
    ACTION_CANCEL_SCHEDULE,
    ACTION_REJECT,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    render_admin_card,
)
from news_monitor.telegram.moderation import ActionOutcome, ModerationService
from news_monitor.telegram.publisher import ChannelPublisher
from news_monitor.telegram.sender import AdminCardSender
from news_monitor.timeutil import format_local_time
from tests.conftest import ADMIN_ID, CHANNEL_ID, FakeAssessor, FakeHtmlFetcher, fixture_html

NOW = datetime(2026, 10, 21, 7, 15, tzinfo=UTC)
#: "Now" for pipeline runs: the flagman fixtures are recent relative to it.
PIPELINE_NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
ARTICLE_1 = "https://flagman.bg/statia/307722-nov-zakon-za-chuzhdentsite-vliza-v-sila"


class Clock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


async def _awaiting(repository, n: int = 1, importance: int = 90):
    item, _ = await repository.register_discovered(
        source_id="flagman",
        source_name="Flagman",
        url=f"https://flagman.bg/statia/{n}-novina",
        title=f"Новина {n}",
    )
    await repository.mark_fetched(item.id, title=f"Новина {n}", body_hash=f"{n:064d}")
    await repository.mark_candidate(
        item.id,
        importance=importance,
        ai_reason="Важно",
        title_ru=f"Заголовок {n}",
        draft_ru="Русский черновик новости.",
    )
    return await repository.mark_awaiting_approval(
        item.id, chat_id=ADMIN_ID, message_id=500 + n
    )


def _service(repository, fake_bot, settings, clock=None, seed=1) -> ModerationService:
    return ModerationService(
        repository=repository,
        publisher=ChannelPublisher(fake_bot, CHANNEL_ID, dry_run=settings.dry_run),
        settings=settings,
        clock=clock or Clock(),
        rng=random.Random(seed),
    )


def _pipeline(repository, settings, source, fake_bot, assessment, service, admin_ids=None):
    fetcher = FakeHtmlFetcher(
        {
            "https://www.flagman.bg/": fixture_html("flagman_homepage.html"),
            ARTICLE_1: fixture_html("flagman_article.html"),
            "https://flagman.bg/statia/307801-burgas-nova-bolnica-otvarya-vrati": fixture_html(
                "flagman_article_second.html"
            ),
            "https://flagman.bg/statia/307815-danaci-imoti-2026": fixture_html(
                "flagman_article_short.html"
            ),
        }
    )
    ids = settings.admin_ids if admin_ids is None else admin_ids

    async def publisher(item_id: int) -> bool:
        return await auto_publish_item(service, None, item_id)

    return NewsPipeline(
        source=source,
        adapter=FlagmanHomepageAdapter(),
        fetcher=fetcher,
        repository=repository,
        assessor=FakeAssessor(assessment),
        card_sender=AdminCardSender(fake_bot, repository, ids),
        settings=settings,
        auto_publisher=publisher,
    )


def _assessment(valid_assessment: AIAssessment, importance: int) -> AIAssessment:
    return valid_assessment.model_copy(update={"importance": importance})


# --- the rule ----------------------------------------------------------------


def test_rule_disabled_never_applies(settings) -> None:
    settings.auto_publish_enabled = False
    settings.auto_publish_threshold = 0
    assert not auto_publish_applies(settings, 100)


def test_rule_uses_the_higher_of_the_two_thresholds(settings) -> None:
    settings.auto_publish_enabled = True
    settings.importance_threshold = 70
    settings.auto_publish_threshold = 85
    assert effective_auto_publish_threshold(settings) == 85
    assert not auto_publish_applies(settings, 84)
    assert auto_publish_applies(settings, 85)

    settings.auto_publish_threshold = 50  # lower than the normal one
    assert effective_auto_publish_threshold(settings) == 70
    assert not auto_publish_applies(settings, 69)
    assert auto_publish_applies(settings, 70)


def test_defaults_are_off_and_85() -> None:
    fresh = Settings(_env_file=None)
    assert fresh.auto_publish_enabled is False
    assert fresh.auto_publish_threshold == 85
    with pytest.raises(ValueError):
        Settings(_env_file=None, auto_publish_threshold=101)


# --- runtime store -----------------------------------------------------------


def test_runtime_store_round_trip_and_live_apply(settings, tmp_path) -> None:
    store = RuntimeSettingsStore(tmp_path / "runtime.yaml")
    assert store.save_auto_publish_enabled(True) is True
    assert store.save_auto_publish_threshold("90") == 90
    assert store.load()[AUTO_PUBLISH_ENABLED_KEY] is True
    assert store.load()[AUTO_PUBLISH_THRESHOLD_KEY] == 90

    store.apply_to(settings)
    assert settings.auto_publish_enabled is True
    assert settings.auto_publish_threshold == 90

    # An unrelated save keeps the new keys.
    store.save_importance_threshold(75)
    assert store.load()[AUTO_PUBLISH_THRESHOLD_KEY] == 90
    assert store.save_auto_publish_enabled("off") is False


@pytest.mark.parametrize("bad", ["abc", "", "-1", "101", "5.5", True])
def test_invalid_threshold_is_rejected(tmp_path, bad) -> None:
    store = RuntimeSettingsStore(tmp_path / "runtime.yaml")
    with pytest.raises(RuntimeSettingsError):
        store.save_auto_publish_threshold(bad)


def test_invalid_switch_is_rejected(tmp_path) -> None:
    store = RuntimeSettingsStore(tmp_path / "runtime.yaml")
    with pytest.raises(RuntimeSettingsError):
        store.save_auto_publish_enabled("maybe")


def test_invalid_stored_values_are_ignored(settings, tmp_path) -> None:
    path = tmp_path / "runtime.yaml"
    path.write_text(
        "auto_publish_enabled: maybe\nauto_publish_threshold: 500\nimportance_threshold: 60\n",
        encoding="utf-8",
    )
    store = RuntimeSettingsStore(path)
    assert store.load() == {"importance_threshold": 60}
    store.apply_to(settings)
    assert settings.auto_publish_enabled is False
    assert settings.auto_publish_threshold == 85


# --- service -----------------------------------------------------------------


async def test_auto_schedule_sets_scheduled_with_delay_and_event(
    repository, fake_bot, settings
) -> None:
    item = await _awaiting(repository)
    service = _service(repository, fake_bot, settings)

    result = await service.auto_schedule(item.id)

    assert result.outcome is ActionOutcome.SCHEDULED
    stored = await repository.get(item.id)
    assert stored.status_enum is NewsStatus.SCHEDULED
    assert stored.decided_by == AUTO_ACTOR_ID
    delta = as_utc(stored.scheduled_at) - NOW
    assert timedelta(minutes=5) <= delta <= timedelta(minutes=settings.publish_delay_max_minutes)
    event = await repository.latest_event(item.id)
    assert event.action == EVENT_AUTO_APPROVE
    assert event.user_id == 0
    assert event.user_name == "Автопубликация"


async def test_auto_schedule_loses_to_an_earlier_rejection(
    repository, fake_bot, settings
) -> None:
    item = await _awaiting(repository)
    service = _service(repository, fake_bot, settings)
    await service.handle_action(
        action=ACTION_REJECT, item_id=item.id, user_id=ADMIN_ID, user_name="Влад"
    )

    result = await service.auto_schedule(item.id)

    assert result.outcome is ActionOutcome.ALREADY_HANDLED
    assert (await repository.get(item.id)).status_enum is NewsStatus.REJECTED_BY_ADMIN
    assert await auto_publish_item(service, None, item.id) is False


async def test_cancel_returns_an_auto_scheduled_item_to_moderation(
    repository, fake_bot, settings
) -> None:
    item = await _awaiting(repository)
    service = _service(repository, fake_bot, settings)
    await service.auto_schedule(item.id)

    result = await service.handle_action(
        action=ACTION_CANCEL_SCHEDULE, item_id=item.id, user_id=ADMIN_ID, user_name="Влад"
    )

    assert result.outcome is ActionOutcome.UNSCHEDULED
    stored = await repository.get(item.id)
    assert stored.status_enum is NewsStatus.AWAITING_APPROVAL
    assert stored.decided_by is None
    assert stored.scheduled_at is None


async def test_due_auto_scheduled_item_is_published(
    repository, fake_bot, settings
) -> None:
    settings.auto_publish_enabled = True
    clock = Clock()
    item = await _awaiting(repository)
    service = _service(repository, fake_bot, settings, clock=clock)
    await service.auto_schedule(item.id)

    clock.value = NOW + timedelta(minutes=settings.publish_delay_max_minutes + 1)
    results = await service.publish_due()

    assert [r.outcome for r in results] == [ActionOutcome.PUBLISHED]
    assert (await repository.get(item.id)).status_enum is NewsStatus.PUBLISHED
    assert fake_bot.messages_to(CHANNEL_ID)


async def test_publish_due_with_switch_off_returns_auto_items_but_publishes_manual(
    repository, fake_bot, settings
) -> None:
    from news_monitor.telegram.card import ACTION_APPROVE

    settings.auto_publish_enabled = True
    clock = Clock()
    auto_item = await _awaiting(repository, 1)
    manual_item = await _awaiting(repository, 2)
    service = _service(repository, fake_bot, settings, clock=clock)
    await service.auto_schedule(auto_item.id)
    await service.handle_action(
        action=ACTION_APPROVE, item_id=manual_item.id, user_id=ADMIN_ID, user_name="Влад"
    )

    settings.auto_publish_enabled = False
    clock.value = NOW + timedelta(minutes=settings.publish_delay_max_minutes + 1)
    results = await service.publish_due()

    outcomes = {r.item.id: r.outcome for r in results}
    assert outcomes == {
        auto_item.id: ActionOutcome.UNSCHEDULED,
        manual_item.id: ActionOutcome.PUBLISHED,
    }
    returned = await repository.get(auto_item.id)
    assert returned.status_enum is NewsStatus.AWAITING_APPROVAL
    assert returned.scheduled_at is None
    assert (await repository.get(manual_item.id)).status_enum is NewsStatus.PUBLISHED
    assert len(fake_bot.messages_to(CHANNEL_ID)) == 1


async def test_return_auto_scheduled_skips_manual_items_and_counts(
    repository, fake_bot, settings
) -> None:
    from news_monitor.telegram.card import ACTION_APPROVE

    auto_a = await _awaiting(repository, 1)
    auto_b = await _awaiting(repository, 2)
    manual = await _awaiting(repository, 3)
    service = _service(repository, fake_bot, settings)
    await service.auto_schedule(auto_a.id)
    await service.auto_schedule(auto_b.id)
    await service.handle_action(
        action=ACTION_APPROVE, item_id=manual.id, user_id=ADMIN_ID, user_name="Влад"
    )

    results = await service.return_auto_scheduled(user_id=ADMIN_ID, user_name="Влад")

    assert len(results) == 2
    for item_id in (auto_a.id, auto_b.id):
        assert (await repository.get(item_id)).status_enum is NewsStatus.AWAITING_APPROVAL
        event = await repository.latest_event(item_id)
        assert event.action == EVENT_CANCEL
        assert event.user_id == ADMIN_ID
    assert (await repository.get(manual.id)).status_enum is NewsStatus.SCHEDULED


async def test_return_to_moderation_helper_counts_and_refreshes_cards(
    repository, fake_bot, settings
) -> None:
    item = await _awaiting(repository)
    await repository.add_card_message(item.id, ADMIN_ID, 777)
    service = _service(repository, fake_bot, settings)
    await service.auto_schedule(item.id)
    bot = _EditBot()

    count = await return_auto_items_to_moderation(
        service, bot, admin_id=ADMIN_ID, admin_name="Влад"
    )

    assert count == 1
    assert bot.edits
    assert all("🤖 Автопубликация: выйдет" not in edit["text"] for edit in bot.edits)


async def test_publish_now_works_on_an_auto_scheduled_item(
    repository, fake_bot, settings
) -> None:
    from news_monitor.telegram.card import ACTION_PUBLISH_NOW

    item = await _awaiting(repository)
    service = _service(repository, fake_bot, settings)
    await service.auto_schedule(item.id)

    result = await service.handle_action(
        action=ACTION_PUBLISH_NOW, item_id=item.id, user_id=ADMIN_ID
    )

    assert result.outcome is ActionOutcome.PUBLISHED


# --- pipeline ----------------------------------------------------------------


async def test_pipeline_disabled_keeps_cards_for_moderation(
    repository, fake_bot, settings, source, valid_assessment
) -> None:
    settings.auto_publish_enabled = False
    service = _service(repository, fake_bot, settings)
    pipeline = _pipeline(repository, settings, source, fake_bot, valid_assessment, service)

    report = await pipeline.run_once(now=PIPELINE_NOW)

    assert report.cards_sent >= 1
    assert report.auto_scheduled == 0
    stored = await repository.get_by_normalized_url(ARTICLE_1)
    assert stored.status_enum is NewsStatus.AWAITING_APPROVAL


async def test_pipeline_below_auto_threshold_stays_awaiting(
    repository, fake_bot, settings, source, valid_assessment
) -> None:
    settings.auto_publish_enabled = True
    settings.auto_publish_threshold = 90
    service = _service(repository, fake_bot, settings)
    pipeline = _pipeline(
        repository, settings, source, fake_bot, _assessment(valid_assessment, 89), service
    )

    report = await pipeline.run_once(now=PIPELINE_NOW)

    assert report.cards_sent >= 1
    assert report.auto_scheduled == 0
    stored = await repository.get_by_normalized_url(ARTICLE_1)
    assert stored.status_enum is NewsStatus.AWAITING_APPROVAL


async def test_pipeline_at_threshold_auto_schedules(
    repository, fake_bot, settings, source, valid_assessment
) -> None:
    settings.auto_publish_enabled = True
    settings.auto_publish_threshold = 90
    service = _service(repository, fake_bot, settings)
    pipeline = _pipeline(
        repository, settings, source, fake_bot, _assessment(valid_assessment, 90), service
    )

    report = await pipeline.run_once(now=PIPELINE_NOW)

    assert report.cards_sent >= 1
    assert report.auto_scheduled == report.cards_sent
    stored = await repository.get_by_normalized_url(ARTICLE_1)
    assert stored.status_enum is NewsStatus.SCHEDULED
    assert (await repository.latest_event(stored.id)).action == EVENT_AUTO_APPROVE
    assert fake_bot.messages_to(CHANNEL_ID) == []  # nothing goes out before the delay


async def test_pipeline_lower_auto_threshold_defers_to_the_normal_one(
    repository, fake_bot, settings, source, valid_assessment
) -> None:
    settings.importance_threshold = 80
    settings.auto_publish_enabled = True
    settings.auto_publish_threshold = 50
    service = _service(repository, fake_bot, settings)
    # 80 passes the normal threshold and equals the effective one.
    pipeline = _pipeline(
        repository, settings, source, fake_bot, _assessment(valid_assessment, 80), service
    )
    report = await pipeline.run_once(now=PIPELINE_NOW)
    assert report.auto_scheduled == report.cards_sent >= 1


async def test_pipeline_does_not_auto_publish_an_undelivered_card(
    repository, fake_bot, settings, source, valid_assessment
) -> None:
    settings.auto_publish_enabled = True
    settings.auto_publish_threshold = 0
    service = _service(repository, fake_bot, settings)
    pipeline = _pipeline(
        repository, settings, source, fake_bot, valid_assessment, service, admin_ids=()
    )

    report = await pipeline.run_once(now=PIPELINE_NOW)

    assert report.cards_sent == 0
    assert report.auto_scheduled == 0
    assert await repository.list_by_status(NewsStatus.SCHEDULED) == []


async def test_pipeline_does_not_auto_publish_when_only_a_moderator_got_the_card(
    repository, fake_bot, settings, source, valid_assessment
) -> None:
    settings.auto_publish_enabled = True
    settings.auto_publish_threshold = 0
    service = _service(repository, fake_bot, settings)
    pipeline = _pipeline(repository, settings, source, fake_bot, valid_assessment, service)
    moderator_id = 700100200
    access = AccessControl(settings, repository)
    access._moderators.add(moderator_id)

    class _AdminsDownBot:
        async def send_message(self, chat_id, text, **kwargs):
            if chat_id in settings.admin_ids:
                raise RuntimeError("admin chat unreachable")
            return await fake_bot.send_message(chat_id, text, **kwargs)

    pipeline._card_sender = AdminCardSender(
        _AdminsDownBot(), repository, settings.admin_ids, settings, access=access
    )

    report = await pipeline.run_once(now=PIPELINE_NOW)

    assert report.cards_sent >= 1  # the moderator did get the card
    assert report.auto_scheduled == 0
    assert await repository.list_by_status(NewsStatus.SCHEDULED) == []
    stored = await repository.get_by_normalized_url(ARTICLE_1)
    assert stored.status_enum is NewsStatus.AWAITING_APPROVAL


async def test_deliver_card_reports_admin_reach(repository, fake_bot, settings) -> None:
    created, _ = await repository.register_discovered(
        source_id="flagman",
        source_name="Flagman",
        url="https://flagman.bg/statia/9-novina",
        title="Новина 9",
    )
    await repository.mark_fetched(created.id, title="Новина 9", body_hash=f"{9:064d}")
    item = await repository.mark_candidate(
        created.id,
        importance=90,
        ai_reason="Важно",
        title_ru="Заголовок 9",
        draft_ru="Русский черновик новости.",
    )
    sender = AdminCardSender(fake_bot, repository, settings.admin_ids, settings)

    delivery = await sender.deliver_card(item)

    assert delivery.item is not None
    assert delivery.admin_reached is True


# --- cards and report --------------------------------------------------------


async def test_cards_show_the_auto_publication_state(
    repository, fake_bot, settings
) -> None:
    item = await _awaiting(repository)
    service = _service(repository, fake_bot, settings)
    await service.auto_schedule(item.id)
    stored = await repository.get(item.id)
    local = format_local_time(as_utc(stored.scheduled_at))

    admin_text = render_admin_card(stored, role=ROLE_ADMIN, delay_max_minutes=60)
    assert f"🤖 Автопубликация: выйдет в канал в {local} (София)" in admin_text
    assert "возвращается на модерацию" in admin_text
    assert "⏰" not in admin_text

    moderator_text = render_admin_card(stored, role=ROLE_MODERATOR, delay_max_minutes=60)
    assert "Что значат кнопки" not in moderator_text
    assert "🤖 Автопубликация" in moderator_text

    line = _decision_status_line(stored, await repository.latest_event(item.id))
    assert line == f"🤖 Автопубликация: выйдет в {local}"


async def test_manual_approval_card_is_unchanged(repository, fake_bot, settings) -> None:
    from news_monitor.telegram.card import ACTION_APPROVE

    item = await _awaiting(repository)
    service = _service(repository, fake_bot, settings)
    await service.handle_action(
        action=ACTION_APPROVE, item_id=item.id, user_id=ADMIN_ID, user_name="Влад"
    )
    stored = await repository.get(item.id)

    text = render_admin_card(stored, role=ROLE_ADMIN, delay_max_minutes=60)
    assert "⏰ Публикация в" in text
    assert "🤖" not in text
    line = _decision_status_line(stored, await repository.latest_event(item.id))
    assert line.startswith("✅ Одобрил(а): Влад")


class _EditBot:
    def __init__(self) -> None:
        self.edits: list[dict] = []

    async def edit_message_text(self, **kwargs) -> None:
        self.edits.append(kwargs)


async def test_auto_publish_item_refreshes_the_delivered_cards(
    repository, fake_bot, settings
) -> None:
    item = await _awaiting(repository)
    await repository.add_card_message(item.id, ADMIN_ID, 777)
    service = _service(repository, fake_bot, settings)
    bot = _EditBot()

    assert await auto_publish_item(service, bot, item.id) is True

    assert 777 in {edit["message_id"] for edit in bot.edits}
    for edit in bot.edits:
        assert "🤖 Автопубликация" in edit["text"]
        assert edit["reply_markup"] is not None  # admin keeps cancel/publish-now


async def test_auto_publish_item_refreshes_from_fresh_state(
    repository, fake_bot, settings
) -> None:
    """A human cancel that lands between scheduling and refresh is not overwritten."""
    item = await _awaiting(repository)
    await repository.add_card_message(item.id, ADMIN_ID, 777)
    service = _service(repository, fake_bot, settings)
    original = service.auto_schedule

    async def schedule_then_human_cancels(item_id):
        result = await original(item_id)
        await service.handle_action(
            action=ACTION_CANCEL_SCHEDULE, item_id=item_id, user_id=ADMIN_ID, user_name="Влад"
        )
        return result

    service.auto_schedule = schedule_then_human_cancels
    bot = _EditBot()

    assert await auto_publish_item(service, bot, item.id) is True

    assert bot.edits
    for edit in bot.edits:
        assert "🤖 Автопубликация: выйдет" not in edit["text"]
        assert "отменил" in edit["text"]


async def test_daily_report_counts_auto_approved_and_returned(repository) -> None:
    first = await _awaiting(repository, 1)
    second = await _awaiting(repository, 2)
    await repository.record_event(first.id, 0, "Автопубликация", EVENT_AUTO_APPROVE, NOW)
    await repository.record_event(second.id, 0, "Автопубликация", EVENT_AUTO_APPROVE, NOW)
    await repository.record_event(
        first.id, ADMIN_ID, "Влад", EVENT_CANCEL, NOW + timedelta(minutes=1)
    )
    # a cancel of a manually approved item is not an auto return
    manual = await _awaiting(repository, 3)
    await repository.record_event(manual.id, 10, "Анна", EVENT_APPROVE, NOW)
    await repository.record_event(
        manual.id, 10, "Анна", EVENT_CANCEL, NOW + timedelta(minutes=2)
    )

    lines = (await build_daily_report(repository, date(2026, 10, 21))).splitlines()

    assert "🤖 Одобрено автоматически: 2, из них возвращено на модерацию: 1" in lines
    assert not any(line.startswith("🤖 Автопубликация:") for line in lines)


async def test_daily_report_has_a_separate_auto_publish_line(repository) -> None:
    first = await _awaiting(repository, 1)
    second = await _awaiting(repository, 2)
    await repository.record_event(first.id, 0, "Автопубликация", EVENT_AUTO_APPROVE, NOW)
    await repository.record_event(second.id, 10, "Анна", EVENT_APPROVE, NOW)

    text = await build_daily_report(repository, date(2026, 10, 21))
    lines = text.splitlines()

    assert "🤖 Одобрено автоматически: 1" in lines
    assert "Анна — одобрено 1, отклонено 0" in lines
    assert not any(line.startswith("Автопубликация —") or line.startswith("ID 0") for line in lines)
    assert any(line.startswith("🤖 10:15") and line.endswith("— Автопубликация") for line in lines)


async def test_daily_report_with_only_auto_events(repository) -> None:
    item = await _awaiting(repository, 1)
    await repository.record_event(item.id, 0, "Автопубликация", EVENT_AUTO_APPROVE, NOW)

    text = await build_daily_report(repository, date(2026, 10, 21))

    assert "🤖 Одобрено автоматически: 1" in text.splitlines()
