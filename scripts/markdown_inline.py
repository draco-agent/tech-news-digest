"""Small shared, escaping-first inline renderer for digest email and PDF.

Link destinations follow validate-digest's balanced-parenthesis / quoted-title
syntax. Generated HTML is never parsed again as Markdown.
"""
import html
import re
from urllib.parse import urlparse

TOKENS = re.compile(r'`(?P<code>[^`]+)`|\*\*(?P<bold>.+?)\*\*|\[(?P<label>[^\]\n]*)\]\(|<(?P<angle>https?://[^<>\n]+)>')


def link_destination(text, start):
    """Return (URL, end) after a '[label](' prefix, or None if unclosed."""
    pos, depth, quote = start, 1, None
    while pos < len(text) and depth:
        char = text[pos]
        if char == '\\':
            pos += 2
            continue
        if quote:
            if char == quote:
                quote = None
        elif char in ('"', "'") and pos > start and text[pos - 1].isspace():
            quote = char
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
        pos += 1
    if depth:
        return None
    target = text[start:pos - 1].strip()
    target = re.sub(r'\s+(?:"[^"\n]*"|\'[^\'\n]*\')$', '', target)
    if target.startswith('<') and target.endswith('>'):
        target = target[1:-1]
    return html.unescape(target), pos


def render_inline(text, is_safe_url, code_attrs='', link_attrs=''):
    parts, position = [], 0
    for match in TOKENS.finditer(text):
        if match.start() < position:
            continue
        end = match.end()
        if match.group('label') is not None:
            destination = link_destination(text, end)
            if destination is None:
                continue
            url, end = destination
            label = match.group('label')
        elif match.group('angle') is not None:
            url = html.unescape(match.group('angle'))
            label = urlparse(url).netloc or url
        else:
            url = label = None
        parts.append(html.escape(text[position:match.start()], quote=True))
        if match.group('code') is not None:
            parts.append('<code' + code_attrs + '>' + html.escape(match.group('code'), quote=True) + '</code>')
        elif match.group('bold') is not None:
            parts.append('<strong>' + render_inline(match.group('bold'), is_safe_url, code_attrs, link_attrs) + '</strong>')
        elif is_safe_url(url):
            # Render bold/code inside the label, but never nested links (<a> in <a>).
            label_html = render_inline(label, lambda _url: False, code_attrs, link_attrs)
            parts.append('<a href="' + html.escape(url, quote=True) + '"' + link_attrs + '>' + label_html + '</a>')
        else:
            parts.append(html.escape(label, quote=True))
        position = end
    parts.append(html.escape(text[position:], quote=True))
    return ''.join(parts)
