"""Hardware notes for the appliances where guessing does real damage.

The rule from the design: free text for the kitchen, typed notes only where
physics bites. A Creami pint that is overfilled or spun before it has frozen
through is a ruined dessert, and a model asked to invent a Creami recipe will
happily get both wrong. Everything else stays as the cook's own words.
"""

from __future__ import annotations

# Keys are matched case-insensitively against the kitchen profile, the turn's
# constraints and the message itself.
NOTES: dict[str, str] = {
    "creami": (
        "A Ninja Creami pint holds about 470 ml (16 oz) and has a max-fill "
        "line: the base must not go above it. The filled pint freezes flat for "
        "24 hours before spinning, and one or two respins are normal."
    ),
    "slow cooker": (
        "A slow cooker runs 6-8 hours on low for chicken-sized cuts. Liquid "
        "should come about two-thirds of the way up the solids, and the lid "
        "stays on: every lift adds roughly 20 minutes."
    ),
}


# Machines we can recognise by name. Naming one is not the same as knowing its
# specs, which is why this list is separate from NOTES.
APPLIANCES: tuple[str, ...] = (
    "ninja creami", "creami", "ninja slushi", "slushi", "slow cooker",
    "air fryer", "pressure cooker", "instant pot", "wok",
)


# Ways a recipe refers to a machine without naming it. "Freeze the pint, then
# respin" is a Creami recipe even though the word never appears.
SYNONYMS: dict[str, tuple[str, ...]] = {
    "ninja creami": ("creami", "pint", "respin"),
    "creami": ("creami", "pint", "respin"),
    "ninja slushi": ("slushi", "slush"),
    "slushi": ("slushi", "slush"),
    "slow cooker": ("slow cooker", "crockpot", "crock pot", "slow-cooker"),
    "air fryer": ("air fryer", "air-fryer", "airfryer"),
    "instant pot": ("instant pot", "pressure cooker"),
}


def mentions(text: str, appliance: str) -> bool:
    """Does this recipe text look like it is for this machine?"""
    lowered = text.lower()
    return any(word in lowered for word in SYNONYMS.get(appliance, (appliance,)))


def find_appliance(*texts: str) -> str | None:
    """The first known machine mentioned, or None."""
    haystack = " ".join(text.lower() for text in texts if text)
    for name in APPLIANCES:
        if name in haystack:
            return name
    return None


def notes_for(*texts: str) -> str:
    """The matching hardware notes, or an empty string."""
    haystack = " ".join(text.lower() for text in texts if text)
    matched = [note for key, note in NOTES.items() if key in haystack]
    return " ".join(matched)
