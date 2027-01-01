"""Turn one web page into a structured recipe, in code where possible.

Recipe pages overwhelmingly publish schema.org/Recipe JSON-LD. Reading that
is exact, instant and free, and it is why the synthesis step never has to see
raw prose. The LLM path exists only for pages that publish nothing structured,
and its result is validated like any other.

This is why the loop can afford to fetch eight pages: the expensive part
(model calls) usually runs zero times per page.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from app.llm import LLM, LLMError
from app.recipe_schema import Ingredient, Recipe, Step

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Longest sensible ingredient line. Anything longer is prose, not an
# ingredient, and is kept whole rather than mangled.
_MAX_INGREDIENT_CHARS = 200

_UNITS = {
    "cup", "cups", "c", "tbsp", "tablespoon", "tablespoons", "tbs",
    "tsp", "teaspoon", "teaspoons", "oz", "ounce", "ounces",
    "g", "gram", "grams", "kg", "kilogram", "kilograms",
    "lb", "lbs", "pound", "pounds", "ml", "millilitre", "milliliter",
    "millilitres", "milliliters", "l", "litre", "liter", "litres", "liters",
    "clove", "cloves", "can", "cans", "pinch", "pinches", "bunch", "bunches",
    "slice", "slices", "package", "packages", "pkg", "stick", "sticks",
    "quart", "quarts", "pint", "pints", "dash", "dashes", "sprig", "sprigs",
    "head", "heads", "piece", "pieces", "sheet", "sheets",
}

# Unicode fractions become the ASCII fraction a cook reads, not a decimal:
# "1/8 tsp" is a measurement, "0.12 tsp" is a rounding artefact.
_FRACTIONS = {
    "½": "1/2", "⅓": "1/3", "⅔": "2/3", "¼": "1/4", "¾": "3/4",
    "⅕": "1/5", "⅖": "2/5", "⅗": "3/5", "⅘": "4/5", "⅙": "1/6", "⅚": "5/6",
    "⅛": "1/8", "⅜": "3/8", "⅝": "5/8", "⅞": "7/8",
}

_QUANTITY_RE = re.compile(
    r"^\s*(?P<qty>"
    r"(?:\d+\s+\d+/\d+|\d+/\d+|\d+(?:\.\d+)?|[½⅓⅔¼¾⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞])"
    r"(?:\s*[-–]\s*(?:\d+(?:\.\d+)?|[½⅓⅔¼¾⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞]))?"  # ranges: "2-3"
    r")"
)


def _number(token: str) -> str:
    """Keep the source's own wording: fractions stay fractions."""
    token = token.strip()
    if token in _FRACTIONS:
        return _FRACTIONS[token]
    if "/" in token:
        # "1 1/2" and "1/2" are already what a recipe card should say.
        return " ".join(token.split())
    return token


def parse_ingredient_line(line: str) -> Ingredient:
    """Best-effort split of one ingredient string into fields.

    Deliberately shallow: a quantity, an optional unit from a known
    vocabulary, and the rest as the name. Anything it cannot parse stays in
    the name rather than becoming a wrong number. This is normalisation of a
    published line, never invention.
    """
    raw = " ".join(str(line).split())
    if len(raw) > _MAX_INGREDIENT_CHARS:
        return Ingredient(name=raw)

    match = _QUANTITY_RE.match(raw)
    quantity: str | None = None
    rest = raw
    if match:
        qty_text = " ".join(match.group("qty").split())
        # A range keeps its own words ("2-3"); a single number is normalised.
        quantity = qty_text if ("-" in qty_text or "–" in qty_text) else _number(qty_text)
        rest = raw[match.end() :].strip()

    unit: str | None = None
    name = rest
    if quantity is not None and rest:
        head, _, tail = rest.partition(" ")
        head_clean = head.strip(".,").lower()
        if head_clean in _UNITS:
            unit = head.strip(".,")
            name = tail.strip()

    prep: str | None = None
    # A trailing parenthetical is prep: "chicken thighs (boneless, skinless)",
    # and these sites also publish a malformed "(, boneless, skinless)".
    paren = re.search(r"\s*\(([^()]*)\)\s*$", name)
    if paren:
        inner = paren.group(1).strip().lstrip(",;").strip()
        name = name[: paren.start()].strip()
        prep = inner or None
    # Otherwise a comma outside parentheses is prep: "salt, to taste".
    if prep is None:
        depth = 0
        for index, char in enumerate(name):
            if char == "(":
                depth += 1
            elif char == ")":
                depth = max(0, depth - 1)
            elif char == "," and depth == 0:
                name, prep = name[:index].strip(), name[index + 1 :].strip() or None
                break
    # Never leave an unclosed group dangling in the name.
    if name.count("(") > name.count(")"):
        name = name[: name.rfind("(")].strip()

    return Ingredient(
        name=name.strip() or raw,
        quantity=quantity,
        unit=unit,
        prep=prep,
    )


class _Page(HTMLParser):
    """One pass: ``<title>``, visible text, and ``application/ld+json`` bodies."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_chunks: list[str] = []
        self.text_chunks: list[str] = []
        self.ld_blocks: list[str] = []
        self._skip_depth = 0
        self._in_title = False
        self._capture_ld = False
        self._ld_chunks: list[str] = []

    @staticmethod
    def _is_ld_json(attrs: list[tuple[str, str | None]]) -> bool:
        types = {
            (value or "").split(";")[0].strip().lower()
            for name, value in attrs
            if name == "type" and value is not None
        }
        return "application/ld+json" in types

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            if self._is_ld_json(attrs):
                self._capture_ld = True
            else:
                self._skip_depth += 1
        elif tag == "style":
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "script":
            if self._capture_ld:
                self.ld_blocks.append("".join(self._ld_chunks))
                self._ld_chunks = []
                self._capture_ld = False
            elif self._skip_depth:
                self._skip_depth -= 1
        elif tag == "style" and self._skip_depth:
            self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._capture_ld:
            self._ld_chunks.append(data)
        elif self._in_title:
            self.title_chunks.append(data)
        elif self._skip_depth == 0:
            self.text_chunks.append(data)


def _collapse(chunks: list[str]) -> str:
    return " ".join("".join(chunks).split())


@dataclass
class Page:
    url: str
    title: str
    text: str
    ld: dict[str, Any] | None


def _is_private_host(host: str | None) -> bool:
    """Refuse LAN, loopback and metadata hosts: the loop fetches URLs that
    came out of a search engine, and this server sits on a home network."""
    if not host:
        return True
    h = host.lower().strip(".")
    if h in ("localhost", "host.docker.internal") or h.endswith(".docker.internal"):
        return True
    import ipaddress

    try:
        ip = ipaddress.ip_address(h)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
    except ValueError:
        pass
    return False


def fetch_page(url: str, timeout: float = 20.0, text_cap: int = 12000) -> Page:
    host = urlparse(url).hostname
    if _is_private_host(host):
        raise ValueError(f"refusing to fetch private host: {host}")
    response = httpx.get(
        url,
        headers={"User-Agent": _USER_AGENT},
        timeout=timeout,
        follow_redirects=True,
    )
    response.raise_for_status()
    parser = _Page()
    parser.feed(response.text)
    parser.close()
    return Page(
        url=url,
        title=_collapse(parser.title_chunks),
        text=_collapse(parser.text_chunks)[:text_cap],
        ld=_first_recipe_ld(parser.ld_blocks),
    )


def _type_has_recipe(node: dict[str, Any]) -> bool:
    types = node.get("@type")
    if isinstance(types, str):
        return types == "Recipe"
    if isinstance(types, list):
        return "Recipe" in [str(item) for item in types]
    return False


def _candidates(data: Any) -> list[dict[str, Any]]:
    items = data if isinstance(data, list) else [data]
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        out.append(item)
        graph = item.get("@graph")
        if isinstance(graph, list):
            out.extend(node for node in graph if isinstance(node, dict))
    return out


def _first_recipe_ld(blocks: list[str]) -> dict[str, Any] | None:
    for block in blocks:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for node in _candidates(data):
            if _type_has_recipe(node):
                return node
    return None


def _text_of(value: Any) -> str:
    """schema.org fields are prose, objects, or lists of either."""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, dict):
        return _text_of(value.get("text") or value.get("name") or "")
    if isinstance(value, list):
        return " ".join(_text_of(item) for item in value if _text_of(item))
    return ""


def _iso_duration(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(
        r"P(?:\d+D)?T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value.strip()
    )
    if not match:
        return None
    hours, minutes, seconds = (int(g) if g else 0 for g in match.groups())
    parts = []
    if hours:
        parts.append(f"{hours} hr")
    if minutes:
        parts.append(f"{minutes} min")
    if seconds and not parts:
        parts.append(f"{seconds} s")
    return " ".join(parts) or None


def _steps_of(value: Any) -> list[Step]:
    """Instruction nodes are strings, HowToStep objects, or HowToSections
    that nest a step list one level deeper."""
    out: list[Step] = []
    if isinstance(value, str):
        for chunk in re.split(r"\r?\n+", value):
            if chunk.strip():
                out.append(Step(text=" ".join(chunk.split())))
        return out
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("itemListElement"), list):
                out.extend(_steps_of(item["itemListElement"]))
            else:
                out.extend(_steps_of(item))
        return out
    if isinstance(value, dict):
        text = _text_of(value.get("text") or value.get("name"))
        if text:
            out.append(Step(text=text))
    return out


def recipe_from_ld(node: dict[str, Any], url: str, page_title: str) -> Recipe | None:
    """A schema.org/Recipe node as our Recipe, or None if it is not usable."""
    title = _text_of(node.get("name")) or page_title
    raw_ingredients = node.get("recipeIngredient") or node.get("ingredients") or []
    if isinstance(raw_ingredients, str):
        raw_ingredients = [raw_ingredients]
    ingredients = [parse_ingredient_line(str(line)) for line in raw_ingredients if str(line).strip()]
    steps = _steps_of(node.get("recipeInstructions"))
    if not title or not ingredients:
        return None

    equipment = [
        _text_of(item.get("name") if isinstance(item, dict) else item)
        for item in (node.get("tool") or [])
    ]
    yield_value = node.get("recipeYield")
    servings: float | None = None
    if isinstance(yield_value, (int, float)):
        servings = float(yield_value)
    elif isinstance(yield_value, str):
        match = re.search(r"\d+(?:\.\d+)?", yield_value)
        if match:
            servings = float(match.group(0))

    time_note = _iso_duration(node.get("totalTime") or node.get("cookTime"))

    return Recipe(
        title=title,
        mode="found",
        source_url=url,
        source_title=page_title or title,
        ingredients=ingredients,
        steps=[s for s in steps if s.text.strip()],
        gaps=[],  # generated by the caller from the completeness check
        equipment=[e for e in equipment if e],
        servings=servings,
        time_note=time_note,
    )


_EXTRACT_SYSTEM = """You extract one recipe from a single web page's text.
Use only what the page states. Never guess a quantity or an ingredient that is
not on the page. If the page is not a recipe, answer {"recipe": null}.
If a listed ingredient has no stated amount, include it with quantity null.
Answer with strict JSON:
{"recipe": {"title": str, "servings": number|null, "time_note": str|null,
 "equipment": [str],
 "ingredients": [{"name": str, "quantity": str|null, "unit": str|null, "prep": str|null}],
 "steps": [{"text": str}]} | null}"""


_STEP_MARKERS = (
    "preheat", "stir", "whisk", "mix", "bake", "cook", "simmer", "serve",
    "heat", "fold", "season",
)


def looks_like_recipe(text: str) -> bool:
    """Cheap pre-filter for the model fallback.

    A listicle of twenty recipes, a shopping page and a 404 page all fetch
    fine and all cost a model call to discover there is nothing there. The
    word "ingredient" plus one method verb is enough to separate the pages
    worth reading from the ones worth skipping.
    """
    lowered = text.lower()
    return "ingredient" in lowered and any(marker in lowered for marker in _STEP_MARKERS)


def recipe_from_text(page: Page, llm: LLM, timeout: float = 25.0) -> Recipe | None:
    """The fallback path, for pages with no structured data."""
    user = f"PAGE TITLE:\n{page.title}\n\nPAGE TEXT:\n{page.text}"
    try:
        payload = llm.chat_json(_EXTRACT_SYSTEM, user, timeout=timeout)
    except LLMError:
        return None
    node = payload.get("recipe")
    if not isinstance(node, dict):
        return None
    try:
        return Recipe(
            title=str(node.get("title") or page.title or "").strip(),
            mode="found",
            source_url=page.url,
            source_title=page.title or str(node.get("title") or ""),
            ingredients=node.get("ingredients") or [],
            steps=node.get("steps") or [],
            gaps=[],
            equipment=node.get("equipment") or [],
            servings=node.get("servings") if isinstance(node.get("servings"), (int, float)) else None,
            time_note=node.get("time_note") if isinstance(node.get("time_note"), str) else None,
        )
    except Exception:
        return None


def extract_recipe(
    page: Page,
    llm: LLM,
    *,
    allow_model: bool = True,
    model_timeout: float = 25.0,
) -> Recipe | None:
    """Structured data first, model second, nothing invented."""
    if page.ld is not None:
        recipe = recipe_from_ld(page.ld, page.url, page.title)
        if recipe is not None:
            return recipe
    if not allow_model or not looks_like_recipe(page.text):
        return None
    return recipe_from_text(page, llm, timeout=model_timeout)
