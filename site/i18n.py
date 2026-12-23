"""Language context for the HANSET static builder. English stays the default."""

LANG = "en"


def set_lang(lang):
    global LANG
    LANG = "ko" if lang == "ko" else "en"


def is_ko():
    return LANG == "ko"


def prefix():
    return "/ko" if is_ko() else ""


def href(path):
    """Prefix an internal site path for the active language."""
    if not path:
        return prefix() + "/"
    if path.startswith(("http://", "https://", "mailto:", "#")):
        return path
    if path.startswith("/ko/") or path == "/ko":
        return path if is_ko() else (path[3:] or "/")
    if path == "/404.html":
        return "/404.html"
    if path.startswith("/assets/") or path.startswith("/favicon") or path.endswith(".ics"):
        return path
    if not path.startswith("/"):
        path = "/" + path
    if path == "/":
        return prefix() + "/"
    return prefix() + path


def counterpart(path, target):
    """Map a page path to the same page in the other language."""
    raw = path
    if raw.startswith("/ko/"):
        raw = raw[3:] or "/"
    elif raw == "/ko":
        raw = "/"
    if raw == "/404.html":
        return "/ko/" if target == "ko" else "/"
    if target == "ko":
        return "/ko/" if raw == "/" else "/ko" + raw
    return raw


def html_lang():
    return "ko" if is_ko() else "en"


def og_locale():
    return "ko_KR" if is_ko() else "en_US"


def brand():
    return "한셋" if is_ko() else "HANSET"
