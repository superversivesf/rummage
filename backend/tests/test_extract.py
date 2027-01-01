"""Ingredient parsing and JSON-LD extraction: the code path that does most of
the work, and therefore the one worth testing hardest."""

from app.extract import parse_ingredient_line, recipe_from_ld


def test_parses_amount_unit_and_name():
    item = parse_ingredient_line("2 cups all-purpose flour")
    assert item.quantity == "2"
    assert item.unit == "cups"
    assert item.name == "all-purpose flour"


def test_parses_unicode_fraction_and_prep():
    item = parse_ingredient_line("½ tsp fine salt, divided")
    assert item.quantity == "1/2"
    assert item.unit == "tsp"
    assert item.name == "fine salt"
    assert item.prep == "divided"


def test_parses_mixed_fraction():
    item = parse_ingredient_line("1 1/2 lb chicken thighs")
    assert item.quantity == "1 1/2"
    assert item.unit == "lb"
    assert item.name == "chicken thighs"


def test_no_amount_stays_in_the_name():
    item = parse_ingredient_line("salt to taste")
    assert item.quantity is None
    assert item.name == "salt to taste"


def test_unknown_unit_is_kept_in_the_name():
    item = parse_ingredient_line("3 eggs")
    assert item.quantity == "3"
    assert item.unit is None
    assert item.name == "eggs"


def test_range_keeps_its_own_wording():
    item = parse_ingredient_line("2-3 cloves garlic")
    assert item.quantity == "2-3"
    assert item.unit == "cloves"
    assert item.name == "garlic"


SAMPLE_LD = {
    "@context": "https://schema.org",
    "@type": "Recipe",
    "name": "Slow Cooker Ginger Chicken",
    "recipeIngredient": [
        "8 chicken thighs",
        "1/3 cup soy sauce",
        "2 tbsp honey",
        "1 thumb ginger, grated",
    ],
    "recipeInstructions": [
        {"@type": "HowToStep", "text": "Mix the sauce."},
        {"@type": "HowToStep", "text": "Cook on low for six hours."},
    ],
    "recipeYield": "4 servings",
    "totalTime": "PT6H15M",
}


def test_json_ld_becomes_a_recipe():
    recipe = recipe_from_ld(SAMPLE_LD, "https://example.com/ginger-chicken", "Ginger Chicken")
    assert recipe is not None
    assert recipe.title == "Slow Cooker Ginger Chicken"
    assert recipe.mode == "found"
    assert recipe.source_url == "https://example.com/ginger-chicken"
    assert recipe.servings == 4
    assert recipe.time_note == "6 hr 15 min"
    assert len(recipe.ingredients) == 4
    assert recipe.ingredients[1].quantity == "1/3"
    assert [s.text for s in recipe.steps][0] == "Mix the sauce."


def test_graph_nested_recipe_is_found_by_the_parser():
    import json

    from app.extract import _first_recipe_ld

    block = json.dumps({"@graph": [{"@type": "WebPage"}, SAMPLE_LD]})
    node = _first_recipe_ld([block])
    assert node is not None
    assert node["name"] == "Slow Cooker Ginger Chicken"


def test_page_without_ingredients_is_not_a_recipe():
    assert recipe_from_ld({"@type": "Recipe", "name": "Nothing"}, "https://x.test", "") is None


def test_private_hosts_are_refused():
    from app.extract import fetch_page

    for url in ("http://localhost/x", "http://192.168.1.10/r", "http://169.254.169.254/"):
        try:
            fetch_page(url, timeout=0.1)
        except ValueError as exc:
            assert "private host" in str(exc)
        else:
            raise AssertionError(f"{url} should have been refused")


def test_trailing_parenthetical_is_prep_not_name():
    item = parse_ingredient_line("2 pounds chicken thighs (boneless, skinless)")
    assert item.quantity == "2"
    assert item.unit == "pounds"
    assert item.name == "chicken thighs"
    assert item.prep == "boneless, skinless"


def test_malformed_paren_comma_from_real_pages():
    # dinnerthendessert.com publishes exactly this shape.
    item = parse_ingredient_line("2 large eggs (, beaten)")
    assert item.name == "large eggs"
    assert item.prep == "beaten"


def test_comma_inside_parentheses_does_not_split_the_name():
    item = parse_ingredient_line("1 can tomatoes (whole, peeled)")
    assert item.name == "tomatoes"
    assert item.prep == "whole, peeled"


def test_unicode_fraction_stays_a_fraction():
    item = parse_ingredient_line("⅛ tsp fine salt")
    assert item.quantity == "1/8"


def test_mixed_fraction_stays_readable():
    item = parse_ingredient_line("1 1/2 lb chicken thighs")
    assert item.quantity == "1 1/2"


def test_near_duplicate_queries_are_dropped():
    from app.loop import dedupe_queries

    queries = [
        "asian slow cooker chicken thighs",
        "slow cooker asian chicken thigh recipes",
        "sticky asian chicken thighs slow cooker",
        "chocolate protein ice cream ninja creami",
    ]
    kept = dedupe_queries(queries)
    assert len(kept) < len(queries)
    assert kept[-1] == "chocolate protein ice cream ninja creami"
