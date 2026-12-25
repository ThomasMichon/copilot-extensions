"""agent-ssh ``setup`` entrypoint for compatibility alias ``topology``."""

from __future__ import annotations

from pathlib import Path

from fleet_manager.gateway_ssh.topology import main

raise SystemExit(main("setup", module_dir=Path(__file__).resolve().parent))
