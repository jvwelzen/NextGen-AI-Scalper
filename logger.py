import datetime


MOJIBAKE_REPLACEMENTS = {
    "\u00e2\u20ac\u201d": "-",
    "\u00e2\u20ac\u201c": "-",
    "\u00e2\u20ac\u00a6": "...",
    "\u00e2\u2020\u2019": "->",
    "\u00e2\u0161\u00a0": "WARNING",
    "\u00e2\u0153\u201c": "OK",
    "\u00e2\u0153\u2022": "X",
    "\u00c3\u2014": "x",
    "\u00e2\u2022\u0090": "=",
    "\u00e2\u201d\u20ac": "-",
    "\u00e2\u201d\u201a": "|",
    "\u00e2": "",
    "\u00c3": "",
    "\ufffd": "",
}


def clean_log_text(value) -> str:
    text = str(value)
    for bad, good in MOJIBAKE_REPLACEMENTS.items():
        text = text.replace(bad, good)
    return text


def log(msg: str):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg = clean_log_text(msg)
    line = f"[{ts}] {msg}"
    print(line)
    with open("bot.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")
