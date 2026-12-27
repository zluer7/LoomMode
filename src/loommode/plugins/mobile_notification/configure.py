"""Set private receivers interactively without putting them on a command line."""
import argparse
from getpass import GetPassWarning, getpass
from pathlib import Path
import warnings

from loommode.host.web_profiles import Profile

from .settings import Store
from .transport import MODES


def main(argv=None):
    parser = argparse.ArgumentParser(description="Configure local LoomMode notification receivers")
    parser.add_argument("--profile", required=True, type=Path, help="Known SETUP.json or canonical binding")
    parser.add_argument("--mode", required=True, choices=MODES)
    args = parser.parse_args(argv)
    try:
        profile = Profile(1, args.profile)
        binding = profile.checked_binding()
        store = Store(binding["project"], binding["workspace"])
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            receivers = {provider: getpass(f"{provider} private receiver: ")
                         for provider in MODES[args.mode]}
        store.configure_receivers(args.mode, receivers)
    except (GetPassWarning, EOFError, KeyboardInterrupt, KeyError, OSError, ValueError):
        parser.exit(2, "Receiver setup failed. Check the approved profile and use an interactive terminal.\n")
    print("Receivers saved locally. Confirm the channel and save in the web console before sending.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
