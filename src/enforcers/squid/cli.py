"""The `sentrypi-squid-enforcer` command, which Squid starts as an external ACL helper.

Squid drives it over stdin and stdout, so it never prompts or prints anything to stdout
but protocol lines. Logs go to stderr, which Squid writes to cache.log.
"""

import logging
import sys

import click

from sentrypi_squid_enforcer import __version__


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--service", default="http://127.0.0.1:8080", show_default=True,
    help="The decision engine's address.",
)
@click.option(
    "--timeout", type=float, default=1.5, show_default=True,
    help="Seconds to wait for the decision engine before answering ERR (allow).",
)
@click.option(
    "--test-delay", type=float, default=0.0, metavar="SECONDS",
    help="Sleep this long before each answer. Only for the queue overflow test.",
)
@click.version_option(__version__, prog_name="sentrypi-squid-enforcer")
def main(service: str, timeout: float, test_delay: float) -> None:
    """Squid external ACL helper for SentryPi.

    Reads "<channel> <domain>" lines from Squid, asks the decision engine about each
    domain and answers OK (block) or ERR (allow). Anything that goes wrong is answered
    ERR, so a site is allowed rather than broken. In squid.conf:

    \b
    external_acl_type ai_gate concurrency=64 ... %>rd \\
        /opt/sentrypi/.venv/bin/sentrypi-squid-enforcer --service http://127.0.0.1:8080
    """
    from sentrypi_squid_enforcer import helper

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    helper.main(service, timeout, test_delay)
