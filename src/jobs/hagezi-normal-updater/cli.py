"""The `sentrypi-hagezi-normal-updater` command, run daily by a systemd timer."""

import logging
import sys

import click

from sentrypi_common.config import DEFAULT_CONFIG_PATH
from sentrypi_hagezi_normal_updater import __version__


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--config", "config_path", default=DEFAULT_CONFIG_PATH, show_default=True,
    type=click.Path(dir_okay=False), help="The config file; this job reads its [lists] section.",
)
@click.option("--offline", is_flag=True, help="Use the last good copy of the feed; don't download.")
@click.option("--no-reload", is_flag=True, help="Write the lists but don't run Squid.")
@click.version_option(__version__, prog_name="sentrypi-hagezi-normal-updater")
def main(config_path: str, offline: bool, no_reload: bool) -> None:
    """Build Squid's lists for SentryPi, then reload Squid.

    Downloads HaGeZi Normal, and reads your own allow.txt, block.txt and allow-ip.txt
    from [lists] source_dir (/etc/sentrypi/lists). It writes allow.squid, block.squid,
    feed.squid, allow-ip.squid and bare-ip-block.squid (from [lists] bare_ip) to [lists]
    output_dir (/etc/squid/sentrypi), checks them with `squid -k parse` and reloads
    Squid. If Squid rejects them, the old files go back. Run it as root after editing
    your lists or bare_ip.
    """
    from sentrypi_common import config
    from sentrypi_hagezi_normal_updater import builder

    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")
    try:
        cfg = config.load(config_path)
    except config.ConfigError as e:
        raise click.ClickException(str(e)) from e
    rc = builder.Builder(cfg.lists).build(download=not offline, reload=not no_reload)
    sys.exit(rc)
