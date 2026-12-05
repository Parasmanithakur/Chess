"""Game rooms: the server-side source of truth for every multiplayer game.

Nothing in here touches the network. ``app.py`` turns websocket messages into
calls on :class:`Room` and broadcasts :meth:`Room.state` afterwards, so all the
rules can be unit-tested without a server.
"""
from __future__ import annotations

import random
import secrets
import time
from dataclasses import dataclass, field

import chess

COLORS = ("white", "black")


class GameError(Exception):
    """A request the rules or the room's state don't allow. Sent back to the client."""


def _other(color: str) -> str:
    return "black" if color == "white" else "white"


def _color_name(c: chess.Color) -> str:
    return "white" if c == chess.WHITE else "black"


@dataclass
class Room:
    id: str
    board: chess.Board = field(default_factory=chess.Board)
    tokens: dict[str, str] = field(default_factory=dict)  # color -> secret seat token
    draw_offer: str | None = None  # color that offered a draw, if any
    result: dict | None = None  # {"result": "1-0", "winner": "white", "reason": "checkmate"}
    bot: dict | None = None  # {"color": "black", "level": "medium"} when playing the AI
    bot_thinking: bool = False
    created_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)

    # ---- seats ---------------------------------------------------------------
    def color_for(self, token: str | None) -> str | None:
        if not token:
            return None
        for color, t in self.tokens.items():
            if secrets.compare_digest(t, token):
                return color
        return None

    def claim_seat(self, token: str | None = None, prefer: str | None = None) -> tuple[str | None, str | None]:
        """Return (color, token) for a joining client.

        A known token gets its seat back (reconnects, second tab). Otherwise the
        client takes a free seat, preferring ``prefer``; with both seats taken it
        is a spectator: (None, None).
        """
        self.touch()
        color = self.color_for(token)
        if color:
            return color, token
        free = [c for c in COLORS if c not in self.tokens]
        if not free:
            return None, None
        if prefer == "random":
            prefer = random.choice(COLORS)
        color = prefer if prefer in free else free[0]
        new_token = secrets.token_urlsafe(24)
        self.tokens[color] = new_token
        return color, new_token

    # ---- actions -------------------------------------------------------------
    def _require_playing(self, color: str | None) -> str:
        if color not in COLORS:
            raise GameError("Spectators can't do that.")
        if self.result:
            raise GameError("The game is over.")
        if len(self.tokens) < 2:
            raise GameError("Waiting for an opponent to join.")
        return color

    def move(self, color: str | None, uci: str) -> chess.Move:
        color = self._require_playing(color)
        if _color_name(self.board.turn) != color:
            raise GameError("It's not your turn.")
        try:
            move = chess.Move.from_uci(str(uci).strip().lower())
        except (ValueError, TypeError):
            raise GameError(f"Not a move: {uci!r}.") from None
        if move not in self.board.legal_moves:
            promo = chess.Move(move.from_square, move.to_square, promotion=chess.QUEEN)
            if move.promotion is None and promo in self.board.legal_moves:
                raise GameError("Choose a piece to promote to.")
            raise GameError(f"Illegal move: {uci}.")
        self.board.push(move)
        self.draw_offer = None  # a move answers any pending offer
        self.touch()
        outcome = self.board.outcome()  # checkmate, stalemate, insufficient material, 75-move, fivefold
        if outcome:
            self._finish(outcome.winner, outcome.termination.name.lower())
        return move

    def resign(self, color: str | None) -> None:
        color = self._require_playing(color)
        self._finish(chess.BLACK if color == "white" else chess.WHITE, "resignation")

    def offer_draw(self, color: str | None) -> None:
        color = self._require_playing(color)
        if self.bot:
            raise GameError("The bot doesn't accept draw offers.")
        if self.draw_offer == _other(color):
            # Both sides want a draw: treat a counter-offer as acceptance.
            self._finish(None, "agreement")
            return
        self.draw_offer = color
        self.touch()

    def accept_draw(self, color: str | None) -> None:
        color = self._require_playing(color)
        if self.draw_offer != _other(color):
            raise GameError("There is no draw offer to accept.")
        self._finish(None, "agreement")

    def decline_draw(self, color: str | None) -> None:
        color = self._require_playing(color)
        if self.draw_offer != _other(color):
            raise GameError("There is no draw offer to decline.")
        self.draw_offer = None
        self.touch()

    def claim_draw(self, color: str | None) -> None:
        """Threefold repetition or the 50-move rule, which a player must claim."""
        self._require_playing(color)
        if self.board.can_claim_threefold_repetition():
            self._finish(None, "threefold_repetition")
        elif self.board.can_claim_fifty_moves():
            self._finish(None, "fifty_moves")
        else:
            raise GameError("No draw can be claimed in this position.")

    def _finish(self, winner: chess.Color | None, reason: str) -> None:
        self.draw_offer = None
        self.touch()
        if winner is None:
            self.result = {"result": "1/2-1/2", "winner": None, "reason": reason}
        else:
            self.result = {
                "result": "1-0" if winner == chess.WHITE else "0-1",
                "winner": _color_name(winner),
                "reason": reason,
            }

    # ---- views ---------------------------------------------------------------
    def touch(self) -> None:
        self.last_activity = time.time()

    def history(self) -> list[dict]:
        replay = chess.Board()
        out = []
        for move in self.board.move_stack:
            out.append({"uci": move.uci(), "san": replay.san(move)})
            replay.push(move)
        return out

    def state(self) -> dict:
        b = self.board
        last = b.peek().uci() if b.move_stack else None
        return {
            "room_id": self.id,
            "fen": b.fen(),
            "turn": _color_name(b.turn),
            "moves": self.history(),
            "last_move": last,
            "check": b.is_check(),
            "legal_moves": [] if self.result else [m.uci() for m in b.legal_moves],
            "can_claim_draw": not self.result and b.can_claim_draw(),
            "seats": {c: c in self.tokens for c in COLORS},
            "draw_offer": self.draw_offer,
            "result": self.result,
            "bot": self.bot,
        }


class RoomManager:
    """In-memory room registry. Rooms vanish on restart or after sitting idle."""

    def __init__(self, max_rooms: int = 1000, idle_seconds: float = 6 * 3600):
        self.rooms: dict[str, Room] = {}
        self.max_rooms = max_rooms
        self.idle_seconds = idle_seconds

    def create(self, bot_color: str | None = None, bot_level: str = "medium") -> Room:
        self.prune()
        if len(self.rooms) >= self.max_rooms:
            raise GameError("The server is full. Try again later.")
        while True:
            room_id = secrets.token_urlsafe(6)
            if room_id not in self.rooms:
                break
        room = Room(id=room_id)
        if bot_color:
            # The bot's seat gets a token nobody is ever given.
            room.tokens[bot_color] = secrets.token_urlsafe(24)
            room.bot = {"color": bot_color, "level": bot_level}
        self.rooms[room_id] = room
        return room

    def get(self, room_id: str) -> Room | None:
        return self.rooms.get(room_id)

    def prune(self, now: float | None = None, keep: set[str] = frozenset()) -> int:
        now = now or time.time()
        stale = [rid for rid, r in self.rooms.items()
                 if rid not in keep and now - r.last_activity > self.idle_seconds]
        for rid in stale:
            del self.rooms[rid]
        return len(stale)
