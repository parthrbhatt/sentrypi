"""The block page for plain-HTTP requests. It explains the block and has no unblock button."""

from html import escape

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Blocked by SentryPi</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 34rem; margin: 4rem auto; padding: 0 1rem; line-height: 1.5; color: #222; }}
h1 {{ font-size: 1.4rem; }}
code {{ background: #f2f2f2; padding: 0.1rem 0.3rem; border-radius: 3px; word-break: break-all; }}
p.small {{ color: #666; font-size: 0.9rem; }}
</style>
</head>
<body>
<h1>This site is blocked on this network</h1>
<p><code>{domain}</code></p>
<p><strong>Why:</strong> {reason}</p>
<p>If this looks like a mistake, ask whoever looks after SentryPi to add <code>{domain}</code> to the {allow_list}.</p>
<p class="small">SentryPi decides by the site's name only. It never reads what you send or receive.</p>
</body>
</html>
"""

LIST_REASON = "It's on one of the blocklists: your own, or the public list of ad, tracker and malware sites."
UNKNOWN_REASON = "SentryPi's AI check decided to block it."
IP_REASON = ("It was visited by its IP address instead of a name, so SentryPi can't check it. "
             "Visits by bare IP address are blocked unless the address is on the IP allow list.")


def render(domain: str, reason: str, allow_list: str = "allow list") -> str:
    return _PAGE.format(domain=escape(domain[:253]), reason=escape(reason), allow_list=escape(allow_list))
