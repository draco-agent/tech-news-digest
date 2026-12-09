#!/usr/bin/env python3
"""
Send HTML email with optional PDF attachment via msmtp or sendmail.

Properly constructs MIME multipart message so HTML body renders correctly
even when attachments are included.

Usage:
    python3 send-email.py --to user@example.com --subject "Daily Digest" \
        --html /tmp/td-email.html [--attach /tmp/td-digest.pdf] [--from "Bot <bot@example.com>"]
"""

import argparse
import subprocess
import sys
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import re
from email.mime.application import MIMEApplication
from email.utils import formatdate
from pathlib import Path


from html.parser import HTMLParser
from urllib.parse import urlparse


class _PlainTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.href = None

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            href = dict(attrs).get('href', '')
            self.href = href if urlparse(href).scheme in ('http', 'https') else None
        elif tag == 'br':
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag == 'a' and self.href:
            self.parts.append(' <' + self.href + '>')
            self.href = None
        elif tag in ('p', 'div', 'li', 'ul', 'ol', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self.parts.append('\n')

    def handle_data(self, data):
        self.parts.append(data)


def _html_to_plain_text(html_content: str) -> str:
    """Plain-text alternative retaining source labels and HTTP(S) targets."""
    parser = _PlainTextParser()
    parser.feed(html_content)
    parser.close()
    text = ''.join(parser.parts)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() or "HTML email body attached."


def build_message(subject: str, from_addr: str, to_addrs: list,
                  html_path: Path, attach_path: Path = None) -> str:
    """Build a standards-compliant MIME message.

    Structure:
      multipart/mixed
        multipart/alternative
          text/plain
          text/html
        application/pdf (optional)

    Nesting text/html inside multipart/alternative avoids clients treating the
    HTML body as a raw attachment or displaying markup as plain text when a PDF
    attachment is also present.
    """
    html_content = html_path.read_text(encoding='utf-8')
    plain_content = _html_to_plain_text(html_content)

    msg = MIMEMultipart('mixed')
    alt = MIMEMultipart('alternative')
    alt.attach(MIMEText(plain_content, 'plain', 'utf-8'))
    alt.attach(MIMEText(html_content, 'html', 'utf-8'))
    msg.attach(alt)

    if attach_path:
        # An explicitly requested attachment is read unconditionally: a missing
        # file must fail the send rather than silently drop the PDF.
        pdf_data = attach_path.read_bytes()
        pdf_part = MIMEApplication(pdf_data, _subtype='pdf')
        pdf_part.add_header('Content-Disposition', 'attachment',
                           filename=attach_path.name)
        msg.attach(pdf_part)

    msg['Subject'] = subject
    msg['From'] = from_addr
    msg['To'] = ', '.join(to_addrs)
    msg['Date'] = formatdate(localtime=True)
    msg['X-Mailer'] = 'tech-news-digest send-email.py'

    return msg.as_string()


# Transport outcomes. UNAVAILABLE (not installed) and REJECTED (synchronous
# non-zero exit: nothing accepted) are safe to fall back from. UNKNOWN (timeout
# or crash) is not: the message may already be accepted, and retrying elsewhere
# would send a duplicate.
SENT, UNAVAILABLE, REJECTED, UNKNOWN = "sent", "unavailable", "rejected", "unknown"


def _run_transport(cmd: list, message: str) -> str:
    try:
        result = subprocess.run(cmd, input=message.encode('utf-8'), capture_output=True, timeout=30)
    except FileNotFoundError:
        logging.debug(f"{cmd[0]} not found")
        return UNAVAILABLE
    except subprocess.TimeoutExpired:
        logging.error(f"{cmd[0]} timed out; delivery state unknown, check the mail log before retrying")
        return UNKNOWN
    except Exception as e:
        logging.error(f"{cmd[0]} error: {e}; delivery state unknown")
        return UNKNOWN
    if result.returncode == 0:
        return SENT
    if result.returncode < 0:
        logging.error(f"{cmd[0]} killed by signal {-result.returncode}; delivery state unknown")
        return UNKNOWN
    logging.error(f"{cmd[0]} failed (exit {result.returncode}): {result.stderr.decode(errors='replace')}")
    return REJECTED


def send_via_msmtp(message: str, to_addrs: list) -> str:
    """Send via msmtp (preferred)."""
    return _run_transport(['msmtp', '--read-envelope-from', '--'] + to_addrs, message)


def send_via_sendmail(message: str, to_addrs: list) -> str:
    """Send via the first installed sendmail binary (fallback)."""
    for cmd in ['sendmail', '/usr/sbin/sendmail']:
        outcome = _run_transport([cmd, '-oi', '--'] + to_addrs, message)
        if outcome != UNAVAILABLE:
            return outcome
    return UNAVAILABLE


def validate_headers(subject: str, from_addr: str, to_addrs: list) -> list:
    """Return problems that would allow header or argument injection."""
    problems = []
    for label, value in [("subject", subject), ("from", from_addr)] + [("to", a) for a in to_addrs]:
        if "\r" in value or "\n" in value:
            problems.append(f"{label} contains a line break")
    problems += [f"recipient {a!r} starts with '-'" for a in to_addrs if a.startswith("-")]
    if not to_addrs:
        problems.append("no recipients")
    return problems


def main():
    parser = argparse.ArgumentParser(
        description="Send HTML email with optional PDF attachment",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
    python3 send-email.py --to user@example.com --subject "Daily Digest" --html /tmp/td-email.html
    python3 send-email.py --to a@x.com --to b@y.com --subject "Weekly" --html body.html --attach digest.pdf
    python3 send-email.py --to user@x.com --subject "Test" --html body.html --from "Bot <bot@x.com>"
"""
    )
    parser.add_argument('--to', action='append', required=True, help='Recipient email (repeatable)')
    parser.add_argument('--subject', '-s', required=True, help='Email subject')
    parser.add_argument('--html', required=True, type=Path, help='HTML body file')
    parser.add_argument('--attach', type=Path, default=None, help='PDF attachment file')
    parser.add_argument('--from', dest='from_addr', default=None, help='From address')
    parser.add_argument('--verbose', '-v', action='store_true')
    args = parser.parse_args()
    
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s"
    )
    
    if not args.html.exists():
        logging.error(f"HTML file not found: {args.html}")
        sys.exit(1)
    
    # Expand comma-separated addresses
    to_addrs = []
    for addr in args.to:
        to_addrs.extend([a.strip() for a in addr.split(',') if a.strip()])
    
    from_addr = args.from_addr or 'noreply@localhost'

    problems = validate_headers(args.subject, from_addr, to_addrs)
    if problems:
        logging.error("Refusing to send: " + "; ".join(problems))
        return 2

    logging.info(f"Building email: {args.subject} → {', '.join(to_addrs)}")
    if args.attach:
        if not args.attach.is_file():
            # An explicitly requested attachment must not silently disappear.
            logging.error(f"Attachment not found: {args.attach}")
            return 1
        logging.info(f"Attachment: {args.attach}")

    try:
        message = build_message(args.subject, from_addr, to_addrs, args.html, args.attach)
    except OSError as e:
        logging.error(f"Could not build message: {e}")
        return 1

    # Try msmtp first, then sendmail; never fall back after an ambiguous outcome.
    rejected = False
    for name, send in (("msmtp", send_via_msmtp), ("sendmail", send_via_sendmail)):
        outcome = send(message, to_addrs)
        if outcome == SENT:
            logging.info(f"✅ Sent via {name}")
            return 0
        if outcome == UNKNOWN:
            logging.error(f"❌ {name} outcome unknown; not retrying to avoid a duplicate send")
            return 3
        rejected = rejected or outcome == REJECTED

    logging.error("❌ All send methods failed" if rejected else "❌ No mail transport available (msmtp/sendmail not installed)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
