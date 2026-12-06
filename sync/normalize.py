"""Clean-up rules that make two spellings of the same thing compare equal."""
import re

STREET_WORDS = {
    "street": "st", "avenue": "ave", "road": "rd", "drive": "dr", "lane": "ln",
    "boulevard": "blvd", "pike": "pk", "court": "ct", "place": "pl",
    "parkway": "pkwy", "highway": "hwy",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northwest": "nw", "northeast": "ne", "southwest": "sw", "southeast": "se",
}

NAME_WORDS = {"rehab": "rehabilitation", "centre": "center"}

# Words too common in facility names to count as a sign of the same facility.
GENERIC_NAME_WORDS = {
    "bellhaven", "of", "at", "the", "and", "senior", "living", "care", "center",
    "health", "healthcare", "nursing", "rehabilitation", "manor", "village",
    "gardens", "commons", "estates", "place", "campus", "home", "community",
}


def street_key(street: str) -> str:
    """'1250 Northwest Franklin Street' and '1250 NW Franklin St' give the same key."""
    words = re.findall(r"[a-z0-9]+", street.lower())
    return " ".join(STREET_WORDS.get(word, word) for word in words)


def name_key(name: str) -> str:
    """Names that differ only in spelling or punctuation give the same key."""
    text = name.lower().replace("&", " and ").replace("health care", "healthcare")
    words = [NAME_WORDS.get(word, word) for word in re.findall(r"[a-z0-9]+", text)]
    return " ".join(word for word in words if word != "the")


def distinctive_words(name: str) -> set[str]:
    return set(name_key(name).split()) - GENERIC_NAME_WORDS


def phone_key(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def place_key(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def is_po_box(street: str) -> bool:
    return bool(re.match(r"\s*p\.?\s*o\.?\s*box\b", street or "", re.IGNORECASE))
