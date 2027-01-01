"""The completeness gate: the one rule that decides whether a page counts."""

from app.recipe_schema import Ingredient, Recipe, Step, completeness


def recipe(**overrides):
    base = dict(
        title="Ginger Chicken",
        source_url="https://example.com/r",
        ingredients=[Ingredient(name="chicken"), Ingredient(name="soy"), Ingredient(name="honey")],
        steps=[Step(text="Mix."), Step(text="Cook.")],
        gaps=[],
    )
    base.update(overrides)
    return Recipe(**base)


def test_a_full_recipe_passes():
    marks = completeness(recipe())
    assert marks["complete"] is True
    assert marks["missing_quantities"] == ["chicken", "soy", "honey"]


def test_two_ingredients_is_not_enough():
    marks = completeness(recipe(ingredients=[Ingredient(name="a"), Ingredient(name="b")]))
    assert marks["complete"] is False


def test_one_step_is_not_enough():
    assert completeness(recipe(steps=[Step(text="Do it.")]))["complete"] is False


def test_no_source_is_not_enough():
    assert completeness(recipe(source_url=None))["complete"] is False


def test_empty_title_is_not_enough():
    assert completeness(recipe(title="  "))["complete"] is False


def test_model_numbers_are_coerced_not_rejected():
    item = Ingredient(name="eggs", quantity=2)
    assert item.quantity == "2"


def test_unknown_mode_falls_back_to_found():
    assert recipe(mode="made up").mode == "found"
