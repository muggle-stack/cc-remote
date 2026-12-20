"""Match the Host's accepted official-plugin card to its original answer."""
import json
import re

ACTION = "enable_official_plugin"
_OPEN = re.compile(r"^( {0,3})((?:[-+*]|[0-9]{1,9}[.)]) {1,4})?(`{3,}|~{3,})(.*)$")
_CARD = re.compile(r"action-card(?![\w-])", re.ASCII | re.IGNORECASE)


# Even the list marker before a fenced block may arrive in a separate token.
_PARTIAL = re.compile(r"^ {0,3}(?:(?:[-+*]|[0-9]{1,9}[.)]) {0,4})?(?:`{1,2}|~{1,2})?$|^ {0,3}[0-9]{1,9}$")


def stream_text(pending, index, text, prior=""):
    # A code-fence header can span many tokens. Delay a possible card until the
    # durable message arrives: its replacement restores unrecognized Markdown.
    if index in pending and pending[index] is None:
        return ""
    prefix = pending.pop(index, "")
    start = len(prior) - len(prefix)
    line_start = start <= 0 or prior[start - 1] in "\r\n"
    text = prefix + text
    if not line_start and "\r" not in text and "\n" not in text:
        return text
    offset = 0
    for line in text.splitlines(keepends=True):
        if not line_start:
            line_start = True
            offset += len(line)
            continue
        stripped = line.rstrip("\r\n")
        match = _OPEN.match(stripped)
        if match and _CARD.match(match[4].strip()):
            pending[index] = None
            return text[:offset]
        if line == stripped and ((match and "action-card".startswith(match[4].strip().lower()))
                                 or _PARTIAL.fullmatch(stripped)):
            pending[index] = line
            return text[:offset]
        offset += len(line)
    return text


def _cards(text):
    # Respect outer code fences (including examples containing card syntax).
    lines = text.splitlines(keepends=True)
    index = 0
    while index < len(lines):
        start = index
        match = _OPEN.match(lines[index].rstrip("\r\n"))
        index += 1
        if not match:
            continue
        spaces, item, marker, info = match.groups()
        if marker.startswith("`") and "`" in info:
            continue
        indent = len(spaces) + len(item) if item else 0
        closing = re.compile(rf" {{0,{indent + 3}}}{marker[0]}{{{len(marker)},}}[ \t]*")
        while index < len(lines) and not closing.fullmatch(lines[index].rstrip("\r\n")):
            index += 1
        end = min(len(lines), index + 1)
        if _CARD.match(info.strip()):
            try:
                fields = json.loads("".join(lines[start + 1:index]))
            except (ValueError, RecursionError):
                fields = None
            if (isinstance(fields, dict) and isinstance(fields.get("details"), dict)
                    and all(isinstance(fields.get(k), str) and fields[k].strip() for k in ("action", "title", "brief"))):
                yield fields, ("".join(lines[:start]) + "".join(lines[end:])).rstrip()
        index = end


def card_answer(data, proposals):
    """Return the display blocks only for a card admitted on this exact message."""
    message = data.get("message", {})
    key = message.get("id")
    proposal = proposals.get(key) if isinstance(key, str) else None
    if (not proposal or proposal.get("action") != ACTION or proposal.get("cardId") != key
            or data.get("interrupted") or proposal.get("turn") != data.get("turn")):
        return None
    blocks = message.get("content", [])
    for index, block in enumerate(blocks):
        if block.get("type") != "text":
            continue
        for fields, cleaned in _cards(block["text"]):
            # Native admission stops at the first valid block, even if a
            # different plugin handles that kind. Never hide later examples.
            if (fields["action"] != ACTION or fields["details"] != proposal.get("details")
                    or not isinstance(fields["details"].get("name"), str) or not fields["details"]["name"].strip()
                    or fields["title"].strip() != proposal.get("title")
                    or fields["brief"].strip() != proposal.get("brief")):
                return None
            return [*blocks[:index], {**block, "text": cleaned}, *blocks[index + 1:]]
    return None
