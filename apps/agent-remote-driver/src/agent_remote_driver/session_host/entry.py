"""Route a Session Host command line before importing the full launcher.

The far-side bridge runs the registration subcommands and ``--launch-v2``
through one SSH exec each. They need only the standard library and
``host_registration``, so they are dispatched here instead of paying for
``launcher``'s module-level imports. Everything else goes to ``launcher``,
marked as entered through this front door so that ``--support-json`` may
advertise v2 (see ``support.v2_front_door``).
"""

from __future__ import annotations

import sys

_REGISTRATION_COMMANDS = frozenset({
    "--prepare-launch", "--list-registrations", "--fence-launch", "--identity",
})


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if sys.platform != "win32" and args[:1] and args[0] in _REGISTRATION_COMMANDS:
        from .host_registration import main as registration_main

        return registration_main(args)
    if sys.platform != "win32" and args[:1] == ["--launch-v2"]:
        from .launch_v2 import main as launch_main

        return launch_main(args[1:])
    from .launcher import main as launcher_main
    from .support import v2_front_door

    with v2_front_door():
        return launcher_main(args)
