"""textkit: small text helpers (with three deliberate bugs for the nightshift demo)."""
import re


def slugify(text):
    """'Hello, World!' -> 'hello-world'"""
    text = text.strip()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def word_count(text):
    """Number of words in the text."""
    return len(text.split(" "))


def truncate(text, limit):
    """Shorten text to at most `limit` characters, ending with '...' when cut."""
    if len(text) <= limit:
        return text
    return text[:limit] + "..."
