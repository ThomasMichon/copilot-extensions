"""One choke point for attaching a client to, or replacing the history of, a resident session.

While a retained Host's inherited history is retired for attached readers
(``EventLog.source_refreshing``), only the serialized maintenance refresh may
install its replacement. An attached client would make that refresh skip the
session indefinitely, and a replacement log would number past the inherited
IDs, so either one would leave writes refused forever.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .acp_client import AcpClient
    from .db import Database
    from .events import EventLog


class RefreshFence:
    """Refuse, retryably, every client attach and history replacement while the history refreshes.

    Detaching (``client = None``) stays allowed; the refresh install path uses
    :meth:`install_event_log` because it is what clears the refresh.
    """

    session_id: str
    awaiting_maintenance_refresh: bool
    subscriber_count: int
    _retained_recovery_owner: Any
    _client: AcpClient | None = None
    _event_log: EventLog | None = None

    @property
    def client(self) -> AcpClient | None:
        return self._client

    @client.setter
    def client(self, value: AcpClient | None) -> None:
        if value is not None and value is not self._client:
            self.refuse_while_refreshing()
        self._client = value

    @property
    def event_log(self) -> EventLog | None:
        return self._event_log

    @event_log.setter
    def event_log(self, value: EventLog | None) -> None:
        if value is not self._event_log:
            self.refuse_while_refreshing()
        self._event_log = value

    def install_event_log(self, value: EventLog) -> None:
        """Install authoritative durable history; only rehydration may bypass the fence."""
        self._event_log = value

    def history_pending(self, db: Database) -> bool:
        """Whether an attach now would pin a retired or not-yet-refreshed inherited history.

        A plain merge skips an inherited snapshot that readers hold, so its log
        stays the stale startup copy until the maintenance refresh installs it.
        A retained-recovery hold keeps that refresh from installing, so a held
        session is not deferred on its stale snapshot: only its release could
        clear the deferral, and the recovery holding it needs this attach.
        """
        log_ = self._event_log
        return (log_ is not None and log_.source_refreshing is True) or (
            self.awaiting_maintenance_refresh and self.subscriber_count > 0
            and self._retained_recovery_owner is None
            and not db.retained_recovery_held(self.session_id)
        )

    def refuse_while_history_pending(self, db: Database) -> None:
        if self.history_pending(db):
            from .passive_maintenance import HistoryRefreshPending

            raise HistoryRefreshPending(self.session_id)

    def refuse_while_refreshing(self) -> None:
        log_ = self._event_log
        if log_ is not None and log_.source_refreshing is True:
            from .passive_maintenance import HistoryRefreshPending

            raise HistoryRefreshPending(self.session_id)
