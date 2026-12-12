"""The `sentrypi-decision-engine` command."""

import logging
import sys

import click

from sentrypi_common.config import DEFAULT_CONFIG_PATH
from sentrypi_decision_engine import __version__

CONTEXT = {"help_option_names": ["-h", "--help"]}


@click.group(context_settings=CONTEXT)
@click.version_option(__version__, prog_name="sentrypi-decision-engine")
def main() -> None:
    """SentryPi's decision engine.

    Decides whether a domain should be blocked. Squid checks your allow list, your
    blocklist and the ad and tracker feed first; the engine sees only the domains no list
    covers, and asks Jev about each one it hasn't seen recently.
    """
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")


@main.command()
@click.option(
    "--config", "config_path", default=DEFAULT_CONFIG_PATH, show_default=True,
    type=click.Path(dir_okay=False), help="The config file.",
)
def serve(config_path: str) -> None:
    """Run the decision engine's HTTP API.

    Listens on [listen] api (127.0.0.1:8080 by default) for GET /v1/decide?domain=,
    and on [listen] block_page, if set, for the block pages. The Jev API key is read
    from the environment variable named by the active provider's key_env.
    """
    from sentrypi_common import config
    from sentrypi_decision_engine import service

    try:
        cfg = config.load(config_path)
    except config.ConfigError as e:
        raise click.ClickException(str(e)) from e
    service.main(cfg)
