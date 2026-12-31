"""Letters, emails, reports and essays in the chat.

The chat is brief by default. When the person asks for one of these four long pieces of text, the server adds
format rules for it and allows a longer answer. Pure Python (no network, no framework), so it is unit-tested.
"""
import re
from typing import List, Optional

# A letter or report needs more room than a chat answer (the limit includes the model's thinking tokens).
MAX_TOKENS = 3500

_ASKS_FOR_WRITING = re.compile(
    r"(?i)\b(write|draft|compose|make|prepare|create|generate|give|need|want|send|"
    r"likh\w*|bana\w*|chahiye|chahie|dedo|de\s+do)\b"
)
# "how to write a report" or "what is an essay" ask about the thing, they do not ask for one.
_QUESTION_START = re.compile(r"(?i)^\s*(how|what|why|when|which|who|explain|tell me about|difference)\b")
_FOLLOW_UP = re.compile(
    r"(?i)\b(shorter|longer|more|add|remove|change|rewrite|again|improve|simpler|simple|expand|formal|polite|"
    r"short|long|make it|chhota|bada|badal)\b"
)

_KINDS = {
    "email": re.compile(r"(?i)\b(e-?mails?|mail)\b"),
    "letter": re.compile(
        r"(?i)\b(letters?|patra|arzi|resignation|"
        r"(?:leave|job|loan|bank|school|college|transfer|scholarship|bonafide)\s+application)\b"
    ),
    "report": re.compile(r"(?i)\b(reports?)\b"),
    "essay": re.compile(r"(?i)\b(essays?|nibandh)\b"),
}

_COMMON = (
    "This request is for a longer piece of writing, so ignore the usual 'be brief' rule for this answer. "
    "Reply in the language the person writes in (Hinglish stays Hinglish). "
    "Plain text only: no markdown, no # headings, no ** bold, no tables. Use blank lines between parts and '- ' for bullet points. "
    "Reply with only the finished text, with no comment before or after it. "
    "If a detail is missing (a name, a date, an address), write a [placeholder] in square brackets instead of asking. "
    "Ask one short question first only when you cannot tell what the text should be about. "
)

_RULES = {
    "letter": (
        "Write a complete letter. Layout: an optional date line, then the person it is addressed to, then a line "
        "'Subject: ...' for formal letters, then the greeting ('Dear ...,' or 'Respected Sir/Madam,'), then the body "
        "in short paragraphs (what it is about, the reason or details, what is being asked), then a polite closing "
        "('Yours sincerely,' or 'Yours faithfully,') and the sender's name as [Your Name]. Keep the tone polite and "
        "correct for the situation. Usual length: 120 to 220 words. "
    ),
    "email": (
        "Write a complete email. Layout: first line 'Subject: ...', a blank line, the greeting, the body in short "
        "paragraphs, a short closing ('Regards,' or 'Thanks,') and the sender's name as [Your Name]. "
        "Usual length: 80 to 180 words. "
    ),
    "report": (
        "Write a clear report. Layout: a title line; then 'Summary' with 2 to 3 lines; then numbered sections "
        "('1. Introduction', '2. ...') each with a short heading and a few lines or '- ' bullet points with facts; "
        "then 'Conclusion' with 2 to 3 lines. Do not invent exact numbers, dates or sources; if a figure is needed "
        "and you are not sure, say it is approximate or leave a [placeholder]. Usual length: 300 to 500 words. "
    ),
    "essay": (
        "Write a clear essay. Layout: a title line; an introduction paragraph; two to four body paragraphs, each "
        "with one main idea; and a conclusion paragraph. Usual length: 300 to 450 words. "
    ),
}


def kind_of(text: str) -> Optional[str]:
    """'letter', 'email', 'report', 'essay', or None when the text does not ask for one of them."""
    if not text or _QUESTION_START.search(text) or not _ASKS_FOR_WRITING.search(text):
        return None
    best, best_at = None, None
    for kind, pattern in _KINDS.items():
        found = pattern.search(text)
        if found and (best_at is None or found.start() < best_at):          # the first one named wins
            best, best_at = kind, found.start()
    return best


def kind_for_chat(user_messages: List[str]) -> Optional[str]:
    """Kind for the newest user message. A short follow-up ('make it shorter') keeps the kind of the one before."""
    if not user_messages:
        return None
    last = user_messages[-1]
    kind = kind_of(last)
    if kind or len(user_messages) < 2:
        return kind
    if len(last) <= 80 and _FOLLOW_UP.search(last) and not _QUESTION_START.search(last):
        return kind_of(user_messages[-2])
    return None


def rules_for(kind: str) -> str:
    return _COMMON + _RULES[kind]
