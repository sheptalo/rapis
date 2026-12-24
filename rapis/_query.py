from urllib.parse import unquote


def parse_query(qs: str, /) -> dict[str, str]:
    # Replace literal pluses before decoding so %2B stays a plus.
    if "+" in qs:
        qs = qs.replace("+", " ")
    if "%" in qs:
        return _parse_escaped(qs)
    out: dict[str, str] = {}
    for pair in qs.split("&"):
        if pair:
            key, _, value = pair.partition("=")
            out[key] = value
    return out


def _parse_escaped(qs: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in qs.split("&"):
        if pair:
            key, _, value = pair.partition("=")
            if "%" in key:
                key = unquote(key)
            if "%" in value:
                value = unquote(value)
            out[key] = value
    return out
