# WebRTC ICE, STUN, TURN & Multi-Replica Routing Architecture

## 1. Environment Configuration

Aster configures ICE servers fail-safely at FastAPI startup (`backend/observability.py:parse_ice_servers_from_env`) and propagates them both to `SmallWebRTCRequestHandler(ice_servers=...)` and to authenticated browser clients via `GET /api/rtc-config`:

| Variable | Purpose | Example |
| --- | --- | --- |
| `ASTER_ICE_SERVERS_JSON` | Full JSON array overriding individual STUN/TURN vars | `[{"urls":["stun:stun.l.google.com:19302"]}]` |
| `ASTER_STUN_URLS` | Comma-separated STUN endpoints | `stun:stun.l.google.com:19302` |
| `ASTER_TURN_URL` | TURN relay URI (`turn:` or `turns:...:443?transport=tcp`) | `turns:turn.example.org:443?transport=tcp` |
| `ASTER_TURN_USERNAME` | Ephemeral/coturn username | `aster-turn` |
| `ASTER_TURN_CREDENTIAL` | Ephemeral HMAC/TURN credential (env-only, never committed) | *(secret)* |

Local loopback and Docker Compose evaluation keep `ice_servers=[]` (host ICE candidates only) without external STUN/TURN dependencies.

## 2. Multi-Replica WebRTC Sticky Ownership

Because `aiortc` peer connections and RTP/SCTP pipelines live inside the FastAPI worker process memory (`SessionRegistry` + `SmallWebRTCRequestHandler`):

1. `POST /api/offer` creates the peer connection on whichever replica receives it (e.g., `aster-1`) and returns response header `X-Aster-Replica: aster-1`.
2. Subsequent `PATCH /api/offer` trickle-ICE candidate batches and `POST /api/offer` `restart_pc=true` renegotiations **must** route to the owning replica (`X-Aster-Target: <replica>` mapped in `deploy/nginx.conf`).
3. If an ICE patch hits a non-owning replica (`aster-2`), `aster-2` rejects it fail-closed (`404 Call ended`), preventing silent split-brain state.
4. Meanwhile, authoritative appointment mutations, journal ordering (`004_commit_ordered_events.sql`), and `/api/events` SSE streams remain **stateless across replicas** via PostgreSQL 16.
