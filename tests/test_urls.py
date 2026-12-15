from xpdigest.urls import normalize_url


def test_strips_tracking_fragment_and_trailing_slash():
    assert (
        normalize_url("https://WWW.Dezeen.com/2026/12/foo/?utm_source=rss&utm_medium=x#comments")
        == "https://www.dezeen.com/2026/12/foo"
    )


def test_keeps_meaningful_query():
    assert normalize_url("https://example.com/a?id=5&fbclid=zz") == "https://example.com/a?id=5"


def test_variants_match():
    a = normalize_url("https://www.designboom.com/art/x/")
    b = normalize_url("https://www.designboom.com/art/x?utm_campaign=feed")
    assert a == b
