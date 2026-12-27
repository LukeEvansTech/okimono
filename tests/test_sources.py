"""A listing is opened only when its address belongs to the shop it came from. The product
names are made up; the addresses have the shape each shop's own listings have."""

import json
import logging
import re
from types import SimpleNamespace

import pytest
from fieldkit import collect
from okimono import sources

LISTINGS = {
    "FavorGK": "https://www.favorgk.com/product/turtle-statue/",
    "orzGK": "https://orzgk.com/product/turtle-statue/",
    "Kaioland": "https://www.kaioland.com/product/turtle-statue/",
    "FNC (FanaticAnimeStore)": "https://www.fanaticanimestore.com/turtle-statue/",
    "Tsume": "https://tsume-art.com/en/shop/turtle-statue-123",
    "Prime 1 Studio": "https://www.prime1studio.com/turtle-statue/TRTL-01.html",
}
RENDERED = [s.name for s in sources.SHOPS if s.kind == "page"]
SHOP = sources.Shop("S", "page", "https://www.shop.example/new?sort=newest")
REFUSED = [
    "http://www.shop.example/a",
    "ftp://www.shop.example/a",
    "//www.shop.example/a",
    "https:///a",
    "https://www.shop.example:8443/a",
    "https://www.shop.example:0/a",
    "https://www.shop.example:port/a",
    "https://name@www.shop.example/a",
    "https://www.shop.example@other.test/a",
    "https://www.shop.example\\@other.test/a",
    "https://www.shop.example.other.test/a",
    "https://othershop.example/a",
    "https://pictures.shop.example/a",
    "https://other.test/www.shop.example/a",
    "https://other.test/?u=https://www.shop.example/a",
    "https://www.shop.example../a",
    "https://www.sh\u00f6p.example/a",
    "https://www.xn--shp-sna.example/a",
    "https://www.shop\u200d.example/a",
    "https://\uff57\uff57\uff57.shop.example/a",
    "https://[www.shop.example/a",
    "",
]


def test_every_shop_has_a_listing_here():
    assert set(LISTINGS) == set(sources.BY_NAME)


@pytest.mark.parametrize("name", LISTINGS)
def test_a_shop_owns_its_listings_and_no_other_shops(name):
    shop = sources.BY_NAME[name]
    assert [n for n, url in LISTINGS.items() if sources.own_address(shop, url)] == [name]
    assert sources.own_address(shop, shop.url)
    assert re.search(shop.href_match, LISTINGS[name])  # one the sweep would take


@pytest.mark.parametrize(
    "url",
    [
        "https://www.shop.example/a?x=1#y",
        "https://shop.example/a",
        "HTTPS://WWW.Shop.Example/a",
        "https://www.shop.example./a",
        "https://www.shop.example:443/a",
    ],
)
def test_other_ways_to_write_the_shops_address_are_its_own(url):
    assert sources.own_address(SHOP, url)


@pytest.mark.parametrize("url", REFUSED)
def test_an_address_elsewhere_is_not_the_shops(url):
    assert not sources.own_address(SHOP, url)


def test_http_and_a_port_count_only_when_the_shop_is_defined_with_them():
    plain = sources.Shop("P", "page", "http://shop.example:8080/new")
    assert sources.own_address(plain, "http://shop.example:8080/a")
    assert not sources.own_address(plain, "http://shop.example/a")


def test_a_sweep_leaves_out_a_listing_that_is_elsewhere(monkeypatch, caplog):
    items = [
        collect.Item("1", "Turtle", "https://www.shop.example/a"),
        collect.Item("2", "Dragon", "https://user@other.test/omitted?query=value"),
        collect.Item("3", "Turtle 2", "https://www.shop.example/c"),
    ]
    monkeypatch.setattr(sources, "SHOPS", [SHOP])
    monkeypatch.setattr(sources.collect, "page", lambda *_: items)
    with caplog.at_level(logging.WARNING):
        got = collect.run(sources.jobs())[0]
    assert got.error is None
    assert [i.key for i in got.items or []] == ["1", "3"]
    assert len(caplog.records) == 1
    assert "1 of 3 listings skipped" in caplog.text
    assert all(part not in caplog.text for part in ("user@", "other.test", "omitted", "query"))


@pytest.fixture
def opened(monkeypatch):
    """The addresses given to the browser, which answers with an empty page."""
    calls = []

    def run(cmd, **_):
        calls.append(cmd[2])
        page = json.dumps({"images": [], "og": "", "text": "Scale 1/6"})
        return SimpleNamespace(stdout=json.dumps({"results": [{"eval": page}]}))

    monkeypatch.setattr(sources.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("name", RENDERED)
def test_a_listings_own_page_is_opened(opened, name):
    assert sources.detail(name, "k", LISTINGS[name])["text"] == "Scale 1/6"
    assert opened == [LISTINGS[name]]


@pytest.mark.parametrize("name", RENDERED)
def test_a_stored_listing_that_is_elsewhere_is_not_opened(opened, name):
    with pytest.raises(collect.CollectError):
        sources.detail(name, "k", "https://other.test/turtle-statue-123")
    assert not opened


def test_filtering_checks_each_link_without_comparing_it_to_the_other_links(monkeypatch):
    class Link(str):
        comparisons = 0

        def __eq__(self, other):
            Link.comparisons += 1
            return super().__eq__(other)

        __hash__ = str.__hash__

    items = [
        collect.Item(str(i), "Figure", Link(f"https://{host}/{i}"))
        for i, host in enumerate(["other.test", "shop.example"] * 20)
    ]
    monkeypatch.setattr(sources, "SHOPS", [SHOP])
    monkeypatch.setattr(sources.collect, "page", lambda *_: items)
    got = sources.jobs()[0][1]()
    assert [i.key for i in got] == [str(i) for i in range(1, 40, 2)]
    assert Link.comparisons <= len(items)
