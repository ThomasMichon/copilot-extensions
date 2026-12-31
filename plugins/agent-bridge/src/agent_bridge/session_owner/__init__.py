"""One owner per session: the task that runs every operation on one session.

Design: ``efforts/active/installation-independent-sessions/session-owner.md``.
Each live session gets a :class:`~agent_bridge.session_owner.owner.SessionOwner`,
an asyncio task that takes the session's commands and effect events from one
FIFO inbox and runs them one step at a time. The
:class:`~agent_bridge.session_owner.registry.OwnerRegistry` creates owners
lazily and routes callers to them.

Modules:

- ``context``: the mark that names the owner step the running code belongs to;
- ``messages``: command and event kinds, generations and the errors callers
  see;
- ``inbox``: sequenced envelopes, their reply futures, and the FIFO with its
  sweep;
- ``effects``: the registry of an owner's effect tasks;
- ``owner``: the owner task and its step loop;
- ``registry``: get-or-create, calls, posts and orderly shutdown;
- ``write_check``: the session-state write check that admits only an owner's
  step and effects.

The package itself imports none of them, so the low-level
``session_launch_lock`` can import ``context`` without an import cycle.
"""
