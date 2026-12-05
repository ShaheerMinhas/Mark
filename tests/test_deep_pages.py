"""Follow-up pages stop once a search shows they come back empty."""


def test_follow_up_pages_stop_once_they_keep_coming_back_empty():
    from backend.services.discovery.queries import QuerySpec
    from backend.services.discovery.runner import DEEP_PAGE_PROBES, DeepPages

    pages = DeepPages()
    page2 = QuerySpec(text='site:linkedin.com/in "Career Coach" "Berlin"', dimension="title", page=2)
    assert pages.worth_it()
    for _ in range(DEEP_PAGE_PROBES):
        pages.record(page2, 0)
    assert not pages.worth_it()

    lively = DeepPages()
    for i in range(DEEP_PAGE_PROBES * 2):
        lively.record(page2, 10 if i % 3 == 0 else 0)
    assert lively.worth_it()
    # First pages never count against follow-ups.
    fresh = DeepPages()
    for _ in range(20):
        fresh.record(QuerySpec(text="q", dimension="title", page=1), 0)
    assert fresh.worth_it()
