"""FastAPI websocket server for multiplayer chess.

Run it with:  uvicorn server.app:app --reload
Then open http://localhost:8000, start a game and send the link to a friend.

Protocol (JSON text frames on /ws/{room_id}):

  client -> server
    {"type": "join", "token": "<seat token or omitted>"}   must be the first message
    {"type": "move", "uci": "e2e4"}                       promotions as "e7e8q"
    {"type": "resign"}
    {"type": "offer_draw"} / {"type": "accept_draw"} / {"type": "decline_draw"}
    {"type": "claim_draw"}                                 threefold or 50-move rule
    {"type": "ping"}

  server -> client
    {"type": "joined", "color": "white"|"black"|null, "token": "..."}   null color = spectator
    {"type": "state", ...Room.state(), "connected": {"white": bool, "black": bool}}
    {"type": "error", "message": "..."}
    {"type": "pong"}

The server owns the game: every move is checked with python-chess and the new
position is broadcast to everyone in the room, players and spectators alike.
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import chess
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .rooms import COLORS, GameError, Room, RoomManager

log = logging.getLogger("chess.server")
STATIC = Path(__file__).parent / "static"
MAX_MESSAGE_BYTES = 2048
JOIN_TIMEOUT = 10  # seconds a socket may stay silent before sending "join"


class NewRoom(BaseModel):
    color: Literal["white", "black", "random"] = "white"
    opponent: Literal["human", "bot"] = "human"
    bot_level: Literal["easy", "medium", "hard"] = "medium"


class Hub:
    """Rooms plus the sockets connected to each of them."""

    def __init__(self, manager: RoomManager | None = None, bot_move=None):
        self.manager = manager or RoomManager()
        self.sockets: dict[str, dict[WebSocket, str | None]] = {}  # room -> socket -> color
        self.bot_move = bot_move or _default_bot_move
        self.tasks: set[asyncio.Task] = set()

    def connected(self, room_id: str) -> dict[str, bool]:
        colors = set(self.sockets.get(room_id, {}).values())
        return {c: c in colors for c in COLORS}

    async def broadcast(self, room: Room) -> None:
        conns = self.sockets.get(room.id, {})
        if not conns:
            return
        payload = {"type": "state", **room.state(), "connected": self.connected(room.id)}
        if room.bot:
            payload["connected"][room.bot["color"]] = True
        text = json.dumps(payload)
        dead = []
        for ws in list(conns):
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            conns.pop(ws, None)

    def maybe_start_bot(self, room: Room) -> None:
        bot = room.bot
        if not bot or room.result or room.bot_thinking or len(room.tokens) < 2:
            return
        if ("white" if room.board.turn == chess.WHITE else "black") != bot["color"]:
            return
        room.bot_thinking = True
        task = asyncio.create_task(self._play_bot(room))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _play_bot(self, room: Room) -> None:
        try:
            ply = len(room.board.move_stack)
            move = await self.bot_move(room.board.copy(), room.bot["level"])
            # The human may have resigned while the bot was thinking.
            if room.result or len(room.board.move_stack) != ply:
                return
            room.move(room.bot["color"], move.uci())
        except Exception:
            log.exception("bot failed in room %s", room.id)
        finally:
            room.bot_thinking = False
        await self.broadcast(room)


async def _default_bot_move(board: chess.Board, level: str) -> chess.Move:
    from chessai import choose_move_async
    return await choose_move_async(board, level)


async def _prune_loop(hub: Hub) -> None:
    while True:
        await asyncio.sleep(600)
        hub.manager.prune(keep={rid for rid, conns in hub.sockets.items() if conns})


@asynccontextmanager
async def lifespan(app: FastAPI):
    pruner = asyncio.create_task(_prune_loop(app.state.hub))
    yield
    pruner.cancel()
    try:
        from chessai import shutdown_executor
        shutdown_executor()
    except ImportError:
        pass


def create_app(hub: Hub | None = None) -> FastAPI:
    app = FastAPI(title="Chess multiplayer", lifespan=lifespan)
    app.state.hub = hub = hub or Hub()

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    async def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/play/{room_id}")
    async def play_page(room_id: str):
        return FileResponse(STATIC / "play.html")

    @app.post("/api/rooms")
    async def create_room(body: NewRoom, request: Request):
        room = None
        try:
            if body.opponent == "bot":
                import random
                color = body.color if body.color != "random" else random.choice(COLORS)
                room = hub.manager.create(bot_color="black" if color == "white" else "white",
                                          bot_level=body.bot_level)
            else:
                room = hub.manager.create()
        except GameError as e:
            raise HTTPException(503, str(e))
        color, token = room.claim_seat(prefer=body.color)
        base = str(request.base_url).rstrip("/")
        return {
            "room_id": room.id,
            "color": color,
            "token": token,
            "join_url": f"{base}/play/{room.id}",
        }

    @app.get("/api/rooms/{room_id}")
    async def get_room(room_id: str):
        room = hub.manager.get(room_id)
        if not room:
            raise HTTPException(404, "No such room.")
        return {**room.state(), "connected": hub.connected(room_id)}

    @app.websocket("/ws/{room_id}")
    async def room_socket(ws: WebSocket, room_id: str):
        await ws.accept()
        room = hub.manager.get(room_id)
        if not room:
            await ws.send_json({"type": "error", "message": "No such room. It may have expired."})
            await ws.close(code=4404)
            return
        try:
            first = await asyncio.wait_for(_receive(ws), JOIN_TIMEOUT)
        except (asyncio.TimeoutError, WebSocketDisconnect, GameError):
            await _close_quietly(ws, 4400)
            return
        if first.get("type") != "join":
            await ws.send_json({"type": "error", "message": "Send a join message first."})
            await _close_quietly(ws, 4400)
            return

        color, token = room.claim_seat(first.get("token"))
        conns = hub.sockets.setdefault(room_id, {})
        conns[ws] = color
        await ws.send_json({"type": "joined", "color": color, "token": token})
        await hub.broadcast(room)
        hub.maybe_start_bot(room)

        try:
            while True:
                try:
                    msg = await _receive(ws)
                    if msg.get("type") == "ping":
                        await ws.send_json({"type": "pong"})
                        continue
                    _apply(room, color, msg)
                except GameError as e:
                    await ws.send_json({"type": "error", "message": str(e)})
                    continue
                await hub.broadcast(room)
                hub.maybe_start_bot(room)
        except WebSocketDisconnect:
            pass
        finally:
            conns.pop(ws, None)
            if not conns:
                hub.sockets.pop(room_id, None)
            await hub.broadcast(room)  # tell the others this player left

    return app


def _apply(room: Room, color: str | None, msg: dict) -> None:
    kind = msg.get("type")
    if kind == "move":
        if room.bot_thinking:
            raise GameError("It's not your turn.")
        room.move(color, msg.get("uci", ""))
    elif kind == "resign":
        room.resign(color)
    elif kind == "offer_draw":
        room.offer_draw(color)
    elif kind == "accept_draw":
        room.accept_draw(color)
    elif kind == "decline_draw":
        room.decline_draw(color)
    elif kind == "claim_draw":
        room.claim_draw(color)
    else:
        raise GameError(f"Unknown message type: {kind!r}.")


async def _receive(ws: WebSocket) -> dict:
    text = await ws.receive_text()
    if len(text.encode()) > MAX_MESSAGE_BYTES:
        raise GameError("Message too large.")
    try:
        msg = json.loads(text)
    except json.JSONDecodeError:
        raise GameError("Messages must be JSON.") from None
    if not isinstance(msg, dict):
        raise GameError("Messages must be JSON objects.")
    return msg


async def _close_quietly(ws: WebSocket, code: int) -> None:
    try:
        await ws.close(code=code)
    except Exception:
        pass


app = create_app()
