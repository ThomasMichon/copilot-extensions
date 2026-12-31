"""Bounded SDK-time ordering of root tool starts and completions."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ProducerTools:
    open: dict[str, float] = field(default_factory=dict)
    completed: dict[str, float] = field(default_factory=dict)
    discarded_completion_through: float = 0
    terminal_settled_through: float = 0
    open_permissions: dict[str, float] = field(default_factory=dict)
    completed_permissions: dict[str, float] = field(default_factory=dict)
    discarded_permission_completion_through: float = 0
    permissions_settled_through: float = 0
    incomplete: bool = False

    def copy(self) -> ProducerTools:
        return ProducerTools(
            self.open.copy(),
            self.completed.copy(),
            self.discarded_completion_through,
            self.terminal_settled_through,
            self.open_permissions.copy(),
            self.completed_permissions.copy(),
            self.discarded_permission_completion_through,
            self.permissions_settled_through,
            self.incomplete,
        )

    def start(self, identity: str, stamp: float, *, cap: int) -> bool:
        """Return false when an exact completion or terminal boundary already covers this start."""
        if stamp <= self.terminal_settled_through or self.completed.get(identity, 0) >= stamp:
            return False
        if stamp <= self.discarded_completion_through:
            self.incomplete = True
            return True
        if identity not in self.open and len(self.open) >= cap:
            self.incomplete = True
            return True
        self.open[identity] = max(stamp, self.open.get(identity, 0))
        return True

    def settle(self, identity: str, stamp: float, *, cap: int) -> None:
        started = self.open.get(identity)
        if started is not None and stamp >= started:
            del self.open[identity]
        if stamp <= self.completed.get(identity, 0):
            return
        self.completed.pop(identity, None)
        self.completed[identity] = stamp
        if len(self.completed) > cap:
            evicted = self.completed.pop(next(iter(self.completed)))
            self.discarded_completion_through = max(self.discarded_completion_through, evicted)

    def start_permission(self, identity: str, stamp: float, *, cap: int) -> bool:
        """Track an open root permission prompt so intermediate turn-ends do not false-idle."""
        if (
            stamp <= self.terminal_settled_through
            or stamp <= self.permissions_settled_through
            or self.completed_permissions.get(identity, 0) >= stamp
        ):
            return False
        if stamp <= self.discarded_permission_completion_through:
            self.incomplete = True
            return True
        if identity not in self.open_permissions and len(self.open_permissions) >= cap:
            self.incomplete = True
            return True
        self.open_permissions[identity] = max(stamp, self.open_permissions.get(identity, 0))
        return True

    def settle_permission(self, identity: str, stamp: float, *, cap: int) -> bool:
        changed = False
        started = self.open_permissions.get(identity)
        if started is not None and stamp >= started:
            del self.open_permissions[identity]
            changed = True
        if stamp > self.completed_permissions.get(identity, 0):
            self.completed_permissions.pop(identity, None)
            self.completed_permissions[identity] = stamp
            changed = True
            if len(self.completed_permissions) > cap:
                evicted = self.completed_permissions.pop(next(iter(self.completed_permissions)))
                self.discarded_permission_completion_through = max(
                    self.discarded_permission_completion_through, evicted
                )
        return changed

    def settle_permissions_through(self, stamp: float, *, cap: int) -> bool:
        """Clear open permissions at or before an explicit idle or terminal boundary."""
        advanced = stamp > self.permissions_settled_through
        self.permissions_settled_through = max(self.permissions_settled_through, stamp)
        settled = [k for k, started in self.open_permissions.items() if started <= stamp]
        for identity in settled:
            self.settle_permission(identity, stamp, cap=cap)
        return advanced or bool(settled)

    def record_terminal_settlement(self, stamp: float, *, cap: int) -> bool:
        """Record an arrival-order-independent terminal cutoff for open tools and permissions."""
        advanced = stamp > self.terminal_settled_through
        self.terminal_settled_through = max(self.terminal_settled_through, stamp)
        tools_settled = [identity for identity, started in self.open.items() if started <= stamp]
        for identity in tools_settled:
            self.settle(identity, stamp, cap=cap)
        perms_settled = self.settle_permissions_through(stamp, cap=cap)
        return advanced or bool(tools_settled) or perms_settled

    def merge(self, other: ProducerTools, *, cap: int) -> ProducerTools:
        out = self.copy()
        out.incomplete |= other.incomplete
        out.discarded_completion_through = max(
            self.discarded_completion_through,
            other.discarded_completion_through,
        )
        out.discarded_permission_completion_through = max(
            self.discarded_permission_completion_through,
            other.discarded_permission_completion_through,
        )
        out.terminal_settled_through = max(
            self.terminal_settled_through,
            other.terminal_settled_through,
        )
        out.permissions_settled_through = max(
            self.permissions_settled_through,
            other.permissions_settled_through,
        )
        for identity, stamp in other.completed.items():
            out.settle(identity, stamp, cap=cap)
        for identity, stamp in other.open.items():
            out.start(identity, stamp, cap=cap)
        for identity, stamp in other.completed_permissions.items():
            out.settle_permission(identity, stamp, cap=cap)
        for identity, stamp in other.open_permissions.items():
            out.start_permission(identity, stamp, cap=cap)
        if out.terminal_settled_through > 0:
            out.record_terminal_settlement(out.terminal_settled_through, cap=cap)
        if out.permissions_settled_through > 0:
            out.settle_permissions_through(out.permissions_settled_through, cap=cap)
        return out
