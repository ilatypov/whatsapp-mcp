import wa_watcher_common as w


def test_og_tags_unescaped():
    html = ('<meta property="og:title" content="Kenmore &amp; Co dryer" />'
            '<meta property="og:description" content="Works fine" />')
    assert w._og_tags(html) == {"og:title": "Kenmore & Co dryer",
                                "og:description": "Works fine"}


def test_note_lists_each_link_once():
    calls = []

    def fake(url):
        calls.append(url)
        return {"title": "Dryer", "description": "Electric",
                "url": "https://www.facebook.com/marketplace/item/1/",
                "image": "/tmp/x.jpg"}

    note = w.link_preview_note(
        "look https://fb.com/share/A/. and https://fb.com/share/A/", fetch=fake,
        fetch_page=lambda u: "", lens=lambda u, i: None)
    assert calls == ["https://fb.com/share/A/"]
    assert "leads to https://www.facebook.com/marketplace/item/1/" in note
    assert "'Dryer'" in note and "/tmp/x.jpg" in note


def test_no_links_or_no_card_gives_nothing():
    assert w.link_preview_note("no links here", fetch=lambda u: 1 / 0) == ""
    assert w.link_preview_note("https://a.example/", fetch=lambda u: None) == ""
    assert w.link_preview_note("https://a.example/", fetch=lambda u: 1 / 0) == ""


def test_fb_listing_text_keeps_the_listing_and_the_seller():
    html = ("<script>x</script><div>Kenmore Dryer</div><div>\U000f2001</div>"
            "<div>CA$40</div><div>Listed 8 hours ago in Cambridge, ON</div>"
            "<div>Send seller a message</div><div>Description</div>"
            "<div>Works well.</div><div>... See more</div>"
            "<div>Seller information</div><div>Seller details</div><div>Chanh</div>"
            "<div>Joined Facebook in 2012</div>"
            "<div>Similar items near you</div><div>CA$350</div>")
    assert w._fb_listing_text(html) == (
        "Kenmore Dryer CA$40 Listed 8 hours ago in Cambridge, ON Works well. "
        "Seller: Chanh Joined Facebook in 2012")


def test_note_adds_the_page_text_and_skips_non_facebook_hosts():
    card = {"title": "Dryer", "description": "", "url": "", "image": ""}
    note = w.link_preview_note("https://www.facebook.com/share/x/",
                               fetch=lambda u: card,
                               fetch_page=lambda u: "Dryer CA$40")
    assert "reads: 'Dryer CA$40'" in note
    assert w.fetch_fb_page("https://example.com/item") == ""


def test_listing_gets_the_lens_check_and_other_links_do_not():
    listing = {"title": "Dryer", "description": "", "image": "",
               "url": "https://www.facebook.com/marketplace/item/123/",
               "image_url": "https://cdn.example/a.jpg"}
    calls = []

    def lens(url, img):
        calls.append((url, img))
        return [{"title": "Dryer", "source": "Kijiji", "link": "https://k/1",
                 "date": "2 years ago"}]
    note = w.link_preview_note("https://fb.com/share/X/", fetch=lambda u: listing,
                               fetch_page=lambda u: "", lens=lens)
    assert calls == [(listing["url"], listing["image_url"])]
    assert "same photo elsewhere" in note and "2 years ago" in note
    note = w.link_preview_note("https://fb.com/share/X/", fetch=lambda u: listing,
                               fetch_page=lambda u: "", lens=lambda u, i: [])
    assert "nowhere else online" in note
    other = dict(listing, url="https://news.example/story")
    w.link_preview_note("https://news.example/story", fetch=lambda u: other,
                        fetch_page=lambda u: "", lens=lambda u, i: 1 / 0)


def test_lens_failure_adds_nothing():
    assert w._lens_note(None) == ""


SEARCH_HTML = ("<div>Search results for \"Kenmore\" near Toronto</div>"
               "<div>Distance</div><div>CA$40</div><div>Kenmore 70 Series E</div>"
               "<div>...</div><div>Cambridge, ON</div><div>CA$100</div>"
               "<div>Kenmore Dryer</div><div>Belleville, ON</div>"
               "<div>Related searches</div>")


def test_fb_search_results_reads_price_title_place():
    assert w._fb_search_results(SEARCH_HTML) == [
        ("CA$40", "Kenmore 70 Series E", "Cambridge, ON"),
        ("CA$100", "Kenmore Dryer", "Belleville, ON")]


def test_market_search_runs_once_per_listing_near_its_city(tmp_path, monkeypatch):
    monkeypatch.setattr(w, "PREVIEW_DIR", tmp_path)
    urls = []

    def dump(url):
        urls.append(url)
        return SEARCH_HTML
    r = w.fb_market_search("https://fb/item/1/", "Kenmore Dryer", "Cambridge, ON", dump=dump)
    assert r[1] == ("CA$100", "Kenmore Dryer", "Belleville, ON")
    assert urls == ["https://www.facebook.com/marketplace/cambridge/search/?query=Kenmore%20Dryer"]
    w.fb_market_search("https://fb/item/1/", "Kenmore Dryer", "Cambridge, ON", dump=dump)
    assert len(urls) == 1
    assert w.fb_market_search("https://fb/item/2/", "x", "Cambridge, ON",
                              dump=lambda u: "Log into Facebook") is None


def test_listing_note_carries_the_market_search():
    listing = {"title": "Dryer", "description": "", "image": "", "image_url": "",
               "url": "https://www.facebook.com/marketplace/item/9/"}
    calls = []

    def market(url, title, place):
        calls.append((url, title, place))
        return [("CA$40", "Dryer", "Cambridge, ON"), ("CA$90", "Dryer", "Brampton, ON")]
    note = w.link_preview_note(
        "https://fb.com/share/Y/", fetch=lambda u: listing,
        fetch_page=lambda u: "Dryer CA$40 Listed 2 hours ago in Cambridge, ON",
        lens=lambda u, i: None, market=market)
    assert calls == [(listing["url"], "Dryer", "Cambridge, ON")]
    assert "Dryer CA$90 in Brampton, ON" in note and "another city" in note
