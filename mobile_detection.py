def is_phone_user_agent(user_agent: str) -> bool:
    """Return True for phones only; tablets keep the normal dashboard."""
    ua = (user_agent or "").lower()
    if not ua:
        return False

    tablet_tokens = ("ipad", "tablet", "kindle", "silk/", "playbook")
    if any(token in ua for token in tablet_tokens):
        return False

    if "android" in ua and "mobile" not in ua:
        return False

    phone_tokens = ("iphone", "ipod", "android", "mobile", "windows phone", "opera mini")
    return any(token in ua for token in phone_tokens)
