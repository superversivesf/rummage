"""Hardware notes: small, specific, and only where being wrong is expensive."""

from app.equipment import NOTES, notes_for


def test_creami_is_matched_from_any_context():
    assert "24 hours" in notes_for("my Ninja Creami")
    # The constraint the planner derives from the message is enough on its own.
    assert "24 hours" in notes_for("", "made in a Ninja Creami", "")
    assert "max-fill" in notes_for("I have a creami")


def test_the_machine_name_is_what_matches_not_the_dish():
    assert notes_for("", "chocolate protein ice cream", "") == ""


def test_slow_cooker_is_matched():
    assert "6-8 hours" in notes_for("slow cooker")


def test_unrelated_kitchens_get_nothing():
    assert notes_for("air fryer, oven", "dinner for four") == ""


def test_notes_are_short_enough_to_ride_every_prompt():
    for key, note in NOTES.items():
        assert len(note) < 400, key


def test_the_machine_named_in_the_turn_is_recognised():
    from app.equipment import find_appliance

    assert find_appliance("made in a Ninja Creami") == "ninja creami"
    assert find_appliance("something for the slushi") == "slushi"
    assert find_appliance("dinner for four, no dairy") is None


def test_appliance_mismatch_is_caught_in_code():
    from app.loop import _mentions
    from app.recipe_schema import Ingredient, Recipe, Step

    blender_recipe = Recipe(
        title="Frozen Strawberry Daiquiri",
        ingredients=[Ingredient(name="strawberries"), Ingredient(name="rum"),
                      Ingredient(name="ice")],
        steps=[Step(text="Blend with ice."), Step(text="Serve.")],
        gaps=[],
    )
    assert _mentions(blender_recipe, "ninja slushi") is False

    creami_recipe = Recipe(
        title="Chocolate Protein Ice Cream",
        equipment=["Ninja Creami"],
        ingredients=[Ingredient(name="milk"), Ingredient(name="whey"),
                      Ingredient(name="cocoa")],
        steps=[Step(text="Freeze the pint for 24 hours."), Step(text="Spin on Lite.")],
        gaps=[],
    )
    assert _mentions(creami_recipe, "creami") is True
