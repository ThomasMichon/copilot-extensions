"""agent-ssh ``status`` entrypoint for ``fleet-manager:gateway-ssh``."""

from __future__ import annotations

from pathlib import Path

from fleet_manager.gateway_ssh.topology import main

raise SystemExit(main("status", module_dir=Path(__file__).resolve().parent, packaged_members=True))
