"""A bot player for the web server (or anything else that holds a python-chess board).

Synchronous use::

    bot = Bot("medium")
    move = bot.choose_move(board)          # chess.Move
    board.push(move)

From an asyncio server (keeps the event loop free; the search runs in a
separate process because it is CPU bound and Python threads share one core)::

    move = await choose_move_async(board, level="hard")
"""
import asyncio
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
import random
import threading
from typing import Optional, Sequence

import chess

from .search import SearchResult, Searcher


@dataclass(frozen=True)
class Level:
    max_depth: int
    time_limit: float  # seconds per move
    blunder_chance: float = 0.0  # chance of playing a random legal move instead


LEVELS = {
    "easy": Level(max_depth=2, time_limit=0.5, blunder_chance=0.2),
    "medium": Level(max_depth=4, time_limit=1.5),
    "hard": Level(max_depth=64, time_limit=4.0),
}


class Bot:
    """Chess bot. Keep one per game (or per worker) so the hash table is reused."""

    def __init__(self, level="medium", *, max_depth: Optional[int] = None,
                 time_limit: Optional[float] = None, seed: Optional[int] = None):
        base = LEVELS[level] if isinstance(level, str) else level
        self.level = Level(max_depth if max_depth is not None else base.max_depth,
                           time_limit if time_limit is not None else base.time_limit,
                           base.blunder_chance)
        self.searcher = Searcher()
        self.rng = random.Random(seed)

    def analyse(self, board: chess.Board, stop_event: Optional[threading.Event] = None) -> SearchResult:
        return self.searcher.search(board, max_depth=self.level.max_depth,
                                    time_limit=self.level.time_limit, stop_event=stop_event)

    def choose_move(self, board: chess.Board, stop_event: Optional[threading.Event] = None) -> chess.Move:
        """Return a legal move for the side to move. Raises ValueError if the game is over."""
        legal = list(board.legal_moves)
        if not legal:
            raise ValueError("no legal moves: the game is over")
        result = self.analyse(board, stop_event)
        move = result.move or legal[0]
        if (self.level.blunder_chance and self.rng.random() < self.level.blunder_chance
                and result.mate_in is None):
            move = self.rng.choice(legal)
        return move


# ---------------------------------------------------------------- async helper
_executor: Optional[ProcessPoolExecutor] = None
_worker_bots = {}


def _worker_choose(root_fen: str, moves: Sequence[str], level: str) -> str:
    """Runs inside a worker process. Takes and returns plain strings so it pickles."""
    bot = _worker_bots.get(level)
    if bot is None:
        bot = _worker_bots[level] = Bot(level)
    board = chess.Board(root_fen)
    for uci in moves:
        board.push_uci(uci)
    return bot.choose_move(board).uci()


def get_executor(max_workers: Optional[int] = None) -> ProcessPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ProcessPoolExecutor(max_workers=max_workers)
    return _executor


def shutdown_executor():
    global _executor
    if _executor is not None:
        _executor.shutdown(cancel_futures=True)
        _executor = None


async def choose_move_async(board: chess.Board, level: str = "medium",
                            executor: Optional[ProcessPoolExecutor] = None) -> chess.Move:
    """Pick a move without blocking the event loop.

    The full move history is sent so the bot can see repetitions. The board
    passed in is not modified.
    """
    loop = asyncio.get_running_loop()
    root_fen = board.root().fen()
    moves = [m.uci() for m in board.move_stack]
    uci = await loop.run_in_executor(executor or get_executor(), _worker_choose,
                                     root_fen, moves, level)
    return chess.Move.from_uci(uci)
