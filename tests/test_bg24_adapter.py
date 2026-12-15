"""BG24 adapter parsing, driven only by local HTML fixtures."""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlsplit

from news_monitor.sources.bg24 import Bg24HomepageAdapter
from news_monitor.sources.links import is_listing_path, looks_like_article_path
from news_monitor.sources.registry import available_adapters, get_adapter
from tests.conftest import fixture_html

HOMEPAGE_URL = "https://bg-24.com/"
ARTICLE_URL = "https://bg-24.com/bolgary-tratyat-na-edu-menshe-vseh-v-evrosoyuze/"

# Listing URLs are normalized: the trailing slash is removed.
EXPECTED_TITLES = {
    "https://bg-24.com/transportnym-kompaniyam-v-bolgarii-vydelili-finpomosch": (
        "Транспортным компаниям в Болгарии выделили финпомощь..."
    ),
    "https://bg-24.com/tramvay-v-sofii-sbil-peshehoda-na-perekrestke": (
        "Трамвай в Софии сбил пешехода на перекрестке"
    ),
    ARTICLE_URL.rstrip("/"): "Болгары тратят на еду меньше всех в ЕвроСоюзе",
    "https://bg-24.com/na-rozhdestvo-v-bolgarii-ozhidayutsya-livni": (
        "На Рождество в Болгарии ожидаются ливни"
    ),
    "https://bg-24.com/14-dekabrya-2026-goda-na-dorogah-v-bolgarii-pogib-v-dtp-1-chelovek": (
        "14 декабря 2026 года на дорогах в Болгарии погиб в ДТП 1 человек"
    ),
}


def adapter() -> Bg24HomepageAdapter:
    return Bg24HomepageAdapter()


def _listing() -> list:
    return adapter().parse_listing(fixture_html("bg24_homepage.html"), HOMEPAGE_URL)


def _listing_urls() -> list[str]:
    return [item.url for item in _listing()]


def test_adapter_is_registered() -> None:
    assert "bg24_homepage" in available_adapters()
    assert isinstance(get_adapter("bg24_homepage"), Bg24HomepageAdapter)


def test_listing_returns_exactly_the_article_links_in_order() -> None:
    assert _listing_urls() == list(EXPECTED_TITLES)


def test_listing_fills_titles_from_the_title_link() -> None:
    # The image link (empty text) comes first; the title link fills the title.
    titles = {item.url: item.title for item in _listing()}

    assert titles == EXPECTED_TITLES
    assert all(item.title for item in _listing())


def test_listing_drops_categories_including_the_weather_category() -> None:
    urls = _listing_urls()

    assert "https://bg-24.com/novosti/bolgariya/" not in urls
    assert "https://bg-24.com/novosti/pogoda-v-bolgarii/" not in urls
    assert not any("/novosti/" in url for url in urls)
    assert not any("/turistu-na-zametku/" in url for url in urls)


def test_listing_keeps_only_single_segment_slugs() -> None:
    for url in _listing_urls():
        assert "/" not in urlsplit(url).path.strip("/")


def test_listing_drops_authors_archives_tags_and_pagination() -> None:
    urls = _listing_urls()

    assert not any("/author/" in url for url in urls)
    assert not any("/tag/" in url for url in urls)
    assert not any("/page/" in url for url in urls)
    assert "https://bg-24.com/2026/12/" not in urls


def test_listing_drops_foreign_hosts_assets_and_anchors() -> None:
    urls = _listing_urls()

    assert not any("example.com" in url for url in urls)
    assert not any(url.endswith(".jpg") for url in urls)
    assert not any("#" in url for url in urls)


def test_listing_deduplicates_and_strips_tracking_parameters() -> None:
    urls = _listing_urls()

    assert len(urls) == len(set(urls))
    assert not any("utm_" in url for url in urls)


def test_listing_of_an_empty_document_is_empty() -> None:
    assert adapter().parse_listing("", HOMEPAGE_URL) == []
    assert adapter().parse_listing("<html><body></body></html>", HOMEPAGE_URL) == []


def test_article_extraction() -> None:
    article = adapter().parse_article(fixture_html("bg24_article.html"), ARTICLE_URL)

    assert article is not None
    assert article.url == ARTICLE_URL
    assert article.title == "Болгары тратят на еду меньше всех в ЕвроСоюзе"
    assert article.published_at == datetime(2026, 12, 15, 10, 47, tzinfo=UTC)
    assert "четвертое место среди 33 европейских государств" in article.body
    assert "pageCounter" not in article.body
    assert len(article.body) > 400
    assert article.section == "Болгария"


def test_incomplete_article_is_unusable() -> None:
    assert (
        adapter().parse_article(
            fixture_html("bg24_article_incomplete.html"),
            "https://bg-24.com/v-podgotovke-material/",
        )
        is None
    )


def test_article_without_a_title_is_unusable() -> None:
    assert (
        adapter().parse_article(
            fixture_html("bg24_article_no_title.html"),
            "https://bg-24.com/bez-zagolovka-material/",
        )
        is None
    )


def test_article_of_an_empty_document_is_unusable() -> None:
    assert adapter().parse_article("", ARTICLE_URL) is None


def test_link_heuristics() -> None:
    assert looks_like_article_path("/bolgary-tratyat-na-edu-menshe-vseh/")
    assert looks_like_article_path("/2026/09/10/burgas-nova-liniya-dnes")
    assert not looks_like_article_path("/")
    assert not looks_like_article_path("/kontakti")
    assert is_listing_path("/kategoriya/biznes-i-ikonomika/")
    assert is_listing_path("/page/2/")
    assert is_listing_path("/2026/12/")
    assert not is_listing_path("/bolgary-tratyat-na-edu-menshe-vseh/")
