"""Search relevance: junk results should not cost a page fetch."""

from app.search import Hit, relevant


def hit(title, url="https://example.com/x", snippet=""):
    return Hit(title=title, url=url, snippet=snippet)


def test_a_recipe_page_for_the_query_is_relevant():
    assert relevant(hit("15 Dairy-Free Dinners Under 30 Minutes"), "dairy free dinner recipes")


def test_a_login_page_is_not_relevant():
    assert not relevant(hit("QuickBooks Australia: Online Login"), "one pan dairy free dinner")
    assert not relevant(hit("Turn Restricted Mode on or off"), "one pan dairy free dinner")


def test_a_query_of_only_filler_words_keeps_everything():
    assert relevant(hit("anything at all"), "easy recipes")


def test_the_url_counts_as_evidence():
    assert relevant(
        hit("Some title", url="https://www.simplyrecipes.com/one-pan-dairy-free"),
        "one pan dairy free",
    )
