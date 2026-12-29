"""Bounded SDK-time ordering of root tool starts and completions."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ProducerTools:
    open: dict[str, float] = field(default_factory=dict)
    completed: dict[str, float] = field(default_factory=dict)
    discarded_completion_through: float = 0
    incomplete: bool = False

    def copy(self) -> ProducerTools:
        return ProducerTools(
            self.open.copy(),
            self.completed.copy(),
            self.discarded_completion_through,
            self.incomplete,
        )

    def start(self, identity: str, stamp: float, *, cap: int) -> bool:
        """Return false when an exact completion already covers this start."""
        if self.completed.get(identity, 0) >= stamp:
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

    def merge(self, other: ProducerTools, *, cap: int) -> ProducerTools:
        out = self.copy()
        out.incomplete |= other.incomplete or self.open != other.open
        out.discarded_completion_through = max(
            self.discarded_completion_through,
            other.discarded_completion_through,
        )
        for identity, stamp in other.completed.items():
            out.settle(identity, stamp, cap=cap)
        for identity, stamp in other.open.items():
            out.start(identity, stamp, cap=cap)
        return out
