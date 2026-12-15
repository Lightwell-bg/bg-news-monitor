"""Language detection and the language-specific part of the user prompt."""

from __future__ import annotations

from news_monitor.ai.prompt import build_user_prompt, detect_language
from news_monitor.sources.base import ArticleContent

RU_TITLE = "Болгары тратят на еду меньше всех в ЕвроСоюзе"
RU_BODY = "Как сообщает издание, болгары тратят на еду меньше всех в Евросоюзе."
BG_TITLE = "Нова наредба за чужденците влиза в сила"
BG_BODY = "От 1 ноември 2026 година заявленията се подават само през електронния портал."


def _article(title: str, body: str) -> ArticleContent:
    return ArticleContent(url="https://bg-24.com/some-news-slug/", title=title, body=body)


def test_detect_language_russian_text() -> None:
    assert detect_language(f"{RU_TITLE} {RU_BODY}", "bg") == "ru"


def test_detect_language_counts_letters_across_the_whole_text() -> None:
    assert detect_language("ы и э", "bg") == "ru"
    assert detect_language("только одна ы", "bg") == "bg"


def test_detect_language_bulgarian_text_keeps_default() -> None:
    assert detect_language(f"{BG_TITLE} {BG_BODY}", "bg") == "bg"


def test_detect_language_empty_text_returns_default() -> None:
    assert detect_language("", "bg") == "bg"
    assert detect_language("   ", "ru") == "ru"


def test_prompt_for_russian_original_asks_to_retell(source) -> None:
    prompt = build_user_prompt(_article(RU_TITLE, RU_BODY), source)

    assert "Язык оригинала: русский" in prompt
    assert "не переиспользуй" in prompt
    assert "20 слов" in prompt
    assert "Переведи" not in prompt


def test_prompt_for_bulgarian_original_asks_to_translate(source) -> None:
    prompt = build_user_prompt(_article(BG_TITLE, BG_BODY), source)

    assert "Язык оригинала: болгарский" in prompt
    assert "Переведи оригинал на русский" in prompt
    assert "не переиспользуй" not in prompt


def test_prompt_detects_russian_even_for_a_bulgarian_configured_source(source) -> None:
    assert source.language == "bg"
    prompt = build_user_prompt(_article(RU_TITLE, RU_BODY), source)

    assert "Язык оригинала: русский" in prompt
