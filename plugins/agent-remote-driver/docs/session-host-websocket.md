# ACP WebSocket access

The headless Driver application accepts `--ws-port 0` alongside its existing
TCP broker options. Its private Host state publishes `websocket` with
`contract: "acp.v1"`, the loopback `/acp` URL, a `host_control_url` and a
per-launch `nonce`. Both URLs upgrade directly into the existing Host owner:
neither opens a second Host socket. `--support-json` declares `acp.v1` and
`websocket_host_control: [1]` only when the executing artifact has the support.

Ordinary ACP launches always authenticate the TCP listener too. If no nonce
is supplied, the Host generates one and publishes it only in its private state.
The WS adapter uses that same launch token; enabling WS never leaves an
unauthenticated parallel TCP route. Only explicit legacy execution retains
the old optional-authentication contract. The upgrade is not an alternative
entrypoint to a Host using v2 authentication or private attachment custody.

Connect with WebSocket subprotocols `acp.v1` and `bearer.<nonce>`. The server
selects only `acp.v1`, never the credential. Like Bridge's public ACP WS
surface, each text message is one UTF-8 JSON-RPC object, without a driver
envelope. A normal ACP client initializes and uses `session/new`, `session/load`,
`session/prompt`, cancellation and permission responses. The endpoint exposes
the existing process: connecting never creates another Copilot or conversation.
The URL is not Bridge's agent registry or session-routing API.

This local endpoint rejects Origin-bearing requests and unexpected authorities;
it is not a browser-facing or remotely bound service. Credentials remain in the
private state record, not argv or diagnostics. A concurrent TCP/WS controller
is refused rather than displaced. Closing WS releases control without stopping
Copilot. There is no ACP text stop method.

WS closure is observed independently of RPC writes. A backpressured write
cannot keep its controller attached after disconnect. Shutdown bounds the drain
and releases the controller without retrying an uncertain inbound RPC.
Initial HELLO and replay writes use the same controller cleanup scope, so a
disconnect during startup output cannot reserve an abandoned controller.

Ordinary ACP WS has no resumable application receipt. The adapter acknowledges
Host output after handing it to WebSocket, not after the remote application
consumes it. A network failure can leave delivery uncertain; the adapter never
replays an inbound RPC or prompt. This implements the existing custom `acp.v1`
convention, not conformance to a pending ACP transport proposal.

Host-aware clients select `acp.v1` explicitly with `connect_receiving_host`,
using the exact receiver's support document and private state. `/acp/host`
carries one binary message per WebSocket message (type byte and payload, no TCP
length prefix). It preserves child-frame sequence numbers, application ACKs,
detach/reattach, a separate read-only inspection exchange, and explicit stop
with terminal liveness after final output. On opt-in headless Hosts, a full
replay window applies child-output backpressure rather than discarding unacked
frames. ACKs release that window. Observed child exit or explicit termination
gives final output a bounded drain. If it cannot complete, the client receives
an incomplete-drain error rather than a successful terminal marker. No output
is implicitly ACKed. The Host decides output completeness before sending
terminal liveness. If that separate transport write stalls, it closes with
delivery unconfirmed rather than following a possibly delivered terminal with
a contradictory incomplete-drain message.
DETACH requests a bounded disconnect and returns `input-unconfirmed`.
Queued input might have reached the child pipe or been cancelled when the
controller disconnected. No close code or terminal message confirms that
input, and it is never replayed automatically.
The same Host's TCP controller drains preceding writes in order before
settling a graceful detach. ACK and explicit stop remain readable while
stdin is blocked, even during that bounded detach wait. If the preceding
writes don't settle, the Host does not mark the disconnect graceful.
The opt-in replay
controller checks for exact child exit independently of stdout EOF; an open
stdout pipe can consume the bounded drain interval but cannot report a clean
terminal result. This check adds no process or connection. Clients may select
`tcp-frame` explicitly for older receivers; a refused or malformed upgrade
never triggers fallback.

The default compact zipapp remains a dependency-free TCP receiving export.
`build_session_host_bundle(websocket=True)` is an opt-in receiver containing the
pure-Python `websockets` package and its license from the ordinary dependency;
the copied artifact works without target site-packages. It does not change
Bridge's default remote launch, headed launch, or driver service relay. SSE,
v2 upgrades and legacy retirement are not part of this path.
