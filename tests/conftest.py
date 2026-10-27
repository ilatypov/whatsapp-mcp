import pytest


@pytest.fixture(autouse=True)
def _no_link_previews(monkeypatch, request):
    """Keep the friend prompt from fetching real web pages for links in
    test messages; test_link_preview exercises the fetcher itself."""
    if request.module.__name__.endswith("test_link_preview"):
        return
    try:
        import friend_ai_watcher
    except Exception:
        return
    monkeypatch.setattr(friend_ai_watcher, "link_preview_note", lambda content: "")
