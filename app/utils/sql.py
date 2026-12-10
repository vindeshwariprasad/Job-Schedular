"""Small SQL helpers."""

LIKE_ESCAPE_CHAR = "\\"


def escape_like(value: str) -> str:
    """Escape LIKE/ILIKE wildcards so user input matches literally.

    Without this, a search for "50%" or "a_b" would be treated as a pattern
    ("%" = any run of characters, "_" = any single character). Use together
    with ``escape=LIKE_ESCAPE_CHAR`` on the ``.ilike()`` call.
    """
    return (
        value.replace(LIKE_ESCAPE_CHAR, LIKE_ESCAPE_CHAR * 2)
        .replace("%", LIKE_ESCAPE_CHAR + "%")
        .replace("_", LIKE_ESCAPE_CHAR + "_")
    )
