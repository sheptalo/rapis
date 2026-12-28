"""Serialize response cookies and parse request Cookie headers."""

from collections.abc import Mapping
from http.cookies import CookieError, SimpleCookie
from typing import Literal

from rapis.exceptions import HTTPError


def cookie_header(
    key: str,
    value: str,
    max_age: int | None,
    path: str,
    domain: str | None,
    secure: bool,
    httponly: bool,
    samesite: Literal["lax", "strict", "none"],
    *,
    expires: str | None = None,
) -> str:
    _validate_cookie(key, value, max_age, path, domain, secure, samesite)
    cookies = SimpleCookie()
    try:
        cookies[key] = value
    except CookieError as exc:
        raise ValueError("Invalid cookie name") from exc
    cookie = cookies[key]
    cookie["path"] = path
    if domain is not None:
        cookie["domain"] = domain
    if max_age is not None:
        cookie["max-age"] = str(max_age)
    if expires is not None:
        cookie["expires"] = expires
    cookie["secure"] = secure
    cookie["httponly"] = httponly
    cookie["samesite"] = samesite.capitalize()
    return cookie.OutputString()


def _validate_cookie(
    key: str,
    value: str,
    max_age: int | None,
    path: str,
    domain: str | None,
    secure: bool,
    samesite: str,
) -> None:
    if samesite not in ("lax", "strict", "none"):
        raise ValueError("samesite must be lax, strict or none")
    if samesite == "none" and not secure:
        raise ValueError("SameSite=None requires Secure")
    prefix = key.lower()
    if prefix.startswith(("__secure-", "__host-")) and not secure:
        raise ValueError("Prefixed cookies require Secure")
    if prefix.startswith("__host-") and (path != "/" or domain is not None):
        raise ValueError("__Host- cookies require Path=/ and no Domain")
    if max_age is not None and type(max_age) is not int:
        raise TypeError("max_age must be an integer or None")
    if any(not (32 <= ord(ch) < 127) for ch in value):
        raise ValueError("Cookie value must contain printable ASCII")
    for attribute in (path, domain or ""):
        if any(not (32 <= ord(ch) < 127) or ch == ";" for ch in attribute):
            raise ValueError("Invalid cookie path or domain")


def parse_cookies(headers: Mapping[str, str]) -> dict[str, str]:
    get_all = getattr(headers, "get_all", None)
    values = (
        get_all("cookie")
        if get_all is not None
        else [
            value for key, value in headers.items() if key.lower() == "cookie"
        ]
    )
    cookies = SimpleCookie()
    try:
        for value in values:
            cookies.load(value)
    except CookieError as exc:
        raise HTTPError(400, "Malformed Cookie header") from exc
    return {key: morsel.value for key, morsel in cookies.items()}
