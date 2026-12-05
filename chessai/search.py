"""Alpha-beta search on top of python-chess.

Features:
- iterative deepening with a time limit and/or depth limit
- principal variation search with a depth-aware transposition table; a fail-low
  never overwrites the best move already stored for a position
- quiescence search (captures and queen promotions, all evasions when in check)
- move ordering: TT move, MVV-LVA captures, promotions, killer moves, history
- mate scores relative to the root ply, so faster mates score higher and
  slower losses are preferred
- check extension, null-move pruning, late move reductions
- draw detection: fifty-move rule, repetition (game history + search path),
  insufficient material
"""
from dataclasses import dataclass, field
import threading
import time
from typing import Callable, Iterable, List, Optional

import chess

from .evaluation import PIECE_VALUE, evaluate

MATE = 100_000
MATE_BOUND = MATE - 1_000  # scores beyond this are forced mates
INF = MATE + 1
MAX_PLY = 128

EXACT, LOWER, UPPER = 0, 1, 2


class SearchTimeout(Exception):
    pass


@dataclass
class SearchResult:
    move: Optional[chess.Move]
    score: int  # centipawns from the side to move's point of view
    depth: int  # last fully completed depth
    nodes: int
    time: float
    pv: List[chess.Move] = field(default_factory=list)

    @property
    def mate_in(self) -> Optional[int]:
        """Moves to mate: positive if the side to move mates, negative if it is mated."""
        if self.score >= MATE_BOUND:
            return (MATE - self.score + 1) // 2
        if self.score <= -MATE_BOUND:
            return -((MATE + self.score) // 2)
        return None


def _to_tt(score: int, ply: int) -> int:
    if score >= MATE_BOUND:
        return score + ply
    if score <= -MATE_BOUND:
        return score - ply
    return score


def _from_tt(score: int, ply: int) -> int:
    if score >= MATE_BOUND:
        return score - ply
    if score <= -MATE_BOUND:
        return score + ply
    return score


class Searcher:
    """Reusable searcher. Keeps its transposition table between searches."""

    def __init__(self, tt_max_entries: int = 1_000_000):
        self.tt = {}
        self.tt_max_entries = tt_max_entries
        self.nodes = 0

    # ------------------------------------------------------------------ API
    def search(self, board: chess.Board, max_depth: int = 64,
               time_limit: Optional[float] = None,
               root_moves: Optional[Iterable[chess.Move]] = None,
               stop_event: Optional[threading.Event] = None,
               on_iteration: Optional[Callable[[SearchResult], None]] = None) -> SearchResult:
        """Find the best move for the side to move.

        ``board`` is not modified. Its move stack is used for repetition
        detection. ``time_limit`` is in seconds; depth 1 always completes.
        ``root_moves`` restricts which moves may be played.
        """
        start = time.monotonic()
        self.board = board.copy()
        self.nodes = 0
        self.stop_event = stop_event
        self.deadline = None
        self.can_stop = False
        self.killers = [[None, None] for _ in range(MAX_PLY + 1)]
        self.history = [[0] * 4096, [0] * 4096]
        if len(self.tt) > self.tt_max_entries:
            self.tt.clear()

        # Keys of every earlier position in the game, oldest first.
        self.keys = []
        replay = board.root()
        for move in board.move_stack:
            self.keys.append(replay._transposition_key())
            replay.push(move)

        legal = list(self.board.legal_moves)
        if root_moves is not None:
            allowed = set(root_moves)
            legal = [m for m in legal if m in allowed]
        self.root_moves = set(legal)
        if not legal:
            score = -MATE if self.board.is_check() else 0
            return SearchResult(None, score, 0, 0, time.monotonic() - start)
        if len(legal) == 1:
            return SearchResult(legal[0], 0, 0, 0, time.monotonic() - start, [legal[0]])

        result = SearchResult(legal[0], 0, 0, 0, 0.0, [legal[0]])
        for depth in range(1, max(1, max_depth) + 1):
            if depth == 2:
                self.can_stop = True
                if time_limit is not None:
                    self.deadline = start + time_limit
            self.root_best = None
            self.root_score = -INF
            try:
                score = self._negamax(depth, -INF, INF, 0, True)
            except SearchTimeout:
                # The first root move searched is the previous best, so any
                # move found in the unfinished iteration is at least as good.
                if self.root_best is not None:
                    result.move = self.root_best
                    result.score = self.root_score
                break
            result = SearchResult(self.root_best, score, depth, self.nodes,
                                  time.monotonic() - start, self._pv(depth))
            if on_iteration:
                on_iteration(result)
            if abs(score) >= MATE_BOUND and MATE - abs(score) <= depth:
                break  # the mate is fully seen; searching deeper cannot help
            if time_limit is not None and time.monotonic() - start > time_limit * 0.5:
                break  # the next iteration would very likely not finish
        result.nodes = self.nodes
        result.time = time.monotonic() - start
        return result

    # ------------------------------------------------------------ internals
    def _check_stop(self):
        if not self.can_stop:
            return  # depth 1 always completes so there is always a move
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise SearchTimeout
        if self.stop_event is not None and self.stop_event.is_set():
            raise SearchTimeout

    def _is_repetition(self, key) -> bool:
        board = self.board
        limit = min(board.halfmove_clock, len(self.keys))
        keys = self.keys
        for d in range(4, limit + 1, 2):
            if keys[-d] == key:
                return True
        return False

    def _has_non_pawn_material(self) -> bool:
        b = self.board
        return bool((b.knights | b.bishops | b.rooks | b.queens) & b.occupied_co[b.turn])

    def _capture_score(self, move: chess.Move) -> int:
        b = self.board
        victim = b.piece_type_at(move.to_square) or chess.PAWN  # en passant
        attacker = b.piece_type_at(move.from_square)
        return PIECE_VALUE[victim] * 10 - PIECE_VALUE[attacker] // 10

    def _ordered_moves(self, tt_move, ply):
        b = self.board
        killers = self.killers[ply]
        hist = self.history[b.turn]
        scored = []
        for move in b.generate_legal_moves():
            if ply == 0 and move not in self.root_moves:
                continue
            if move == tt_move:
                s = 10_000_000
            elif b.is_capture(move):
                s = 1_000_000 + self._capture_score(move)
            elif move.promotion:
                s = 900_000 + move.promotion
            elif move == killers[0]:
                s = 800_000
            elif move == killers[1]:
                s = 790_000
            else:
                s = hist[move.from_square * 64 + move.to_square]
            scored.append((s, move))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [m for _, m in scored]

    def _negamax(self, depth, alpha, beta, ply, allow_null):
        self.nodes += 1
        if self.nodes & 1023 == 0:
            self._check_stop()
        board = self.board
        pv_node = beta - alpha > 1
        key = board._transposition_key()

        if ply > 0:
            if board.halfmove_clock >= 100 or self._is_repetition(key) or board.is_insufficient_material():
                return 0
            # Mate distance pruning: no line can beat a mate already found nearer the root.
            alpha = max(alpha, -MATE + ply)
            beta = min(beta, MATE - ply - 1)
            if alpha >= beta:
                return alpha
            if ply >= MAX_PLY:
                return evaluate(board)

        in_check = board.is_check()
        if in_check:
            depth += 1
        if depth <= 0:
            return self._quiesce(alpha, beta, ply)

        entry = self.tt.get(key)
        tt_move = None
        if entry is not None:
            e_depth, e_flag, e_score, tt_move = entry
            if ply > 0 and not pv_node and e_depth >= depth:
                s = _from_tt(e_score, ply)
                if e_flag == EXACT:
                    return s
                if e_flag == LOWER and s >= beta:
                    return s
                if e_flag == UPPER and s <= alpha:
                    return s

        # Null-move pruning.
        if (allow_null and not pv_node and not in_check and ply > 0 and depth >= 3
                and abs(beta) < MATE_BOUND and self._has_non_pawn_material()
                and evaluate(board) >= beta):
            r = 3 if depth >= 6 else 2
            board.push(chess.Move.null())
            self.keys.append(key)
            score = -self._negamax(depth - 1 - r, -beta, -beta + 1, ply + 1, False)
            self.keys.pop()
            board.pop()
            if score >= beta:
                return beta

        moves = self._ordered_moves(tt_move, ply)
        if not moves:
            return -MATE + ply if in_check else 0

        orig_alpha = alpha
        best_score = -INF
        best_move = None
        killers = self.killers[ply]
        self.keys.append(key)
        for i, move in enumerate(moves):
            quiet = not board.is_capture(move) and move.promotion is None
            board.push(move)
            if i == 0:
                score = -self._negamax(depth - 1, -beta, -alpha, ply + 1, True)
            else:
                reduction = 0
                if (depth >= 3 and i >= 3 and quiet and not in_check
                        and move != killers[0] and move != killers[1] and not board.is_check()):
                    reduction = 2 if (i >= 8 and depth >= 6) else 1
                score = -self._negamax(depth - 1 - reduction, -alpha - 1, -alpha, ply + 1, True)
                if score > alpha and (reduction or score < beta):
                    score = -self._negamax(depth - 1, -beta, -alpha, ply + 1, True)
            board.pop()

            if score > best_score:
                best_score = score
                best_move = move
                if ply == 0:
                    self.root_best = move
                    self.root_score = score
            if score > alpha:
                alpha = score
            if alpha >= beta:
                if quiet:
                    if killers[0] != move:
                        killers[1] = killers[0]
                        killers[0] = move
                    self.history[board.turn][move.from_square * 64 + move.to_square] += depth * depth
                break
        self.keys.pop()

        if best_score <= orig_alpha:
            flag = UPPER
            # A fail-low tells us nothing about which move is best: keep the old one.
            store_move = tt_move
        elif best_score >= beta:
            flag = LOWER
            store_move = best_move
        else:
            flag = EXACT
            store_move = best_move
        if entry is None or depth >= entry[0] or flag == EXACT:
            self.tt[key] = (depth, flag, _to_tt(best_score, ply), store_move)
        return best_score

    def _quiesce(self, alpha, beta, ply):
        self.nodes += 1
        if self.nodes & 1023 == 0:
            self._check_stop()
        board = self.board

        if board.is_check():
            moves = list(board.generate_legal_moves())
            if not moves:
                return -MATE + ply
            if ply >= MAX_PLY:
                return evaluate(board)
            best = -INF
            moves.sort(key=lambda m: board.is_capture(m), reverse=True)
            stand_pat = None
        else:
            stand_pat = evaluate(board)
            if stand_pat >= beta or ply >= MAX_PLY:
                return stand_pat
            if stand_pat > alpha:
                alpha = stand_pat
            best = stand_pat
            moves = list(board.generate_legal_captures())
            # Quiet queen promotions.
            back_ranks = chess.BB_RANK_1 | chess.BB_RANK_8
            for m in board.generate_legal_moves(board.pawns, back_ranks & ~board.occupied):
                if m.promotion == chess.QUEEN:
                    moves.append(m)
            moves.sort(key=lambda m: (self._capture_score(m) if board.is_capture(m) else 0)
                       + (8000 if m.promotion == chess.QUEEN else 0), reverse=True)

        for move in moves:
            if stand_pat is not None and move.promotion is None:
                # Delta pruning: even winning this piece cannot raise alpha.
                victim = board.piece_type_at(move.to_square) or chess.PAWN
                if stand_pat + PIECE_VALUE[victim] + 200 < alpha:
                    continue
            board.push(move)
            score = -self._quiesce(-beta, -alpha, ply + 1)
            board.pop()
            if score > best:
                best = score
            if score > alpha:
                alpha = score
            if alpha >= beta:
                break
        return best

    def _pv(self, depth):
        pv = []
        b = self.board.copy(stack=False)
        seen = set()
        while len(pv) < depth:
            key = b._transposition_key()
            if key in seen:
                break
            seen.add(key)
            entry = self.tt.get(key)
            if entry is None or entry[3] is None or not b.is_legal(entry[3]):
                break
            pv.append(entry[3])
            b.push(entry[3])
        if not pv and self.root_best is not None:
            pv = [self.root_best]
        elif pv and pv[0] != self.root_best and self.root_best is not None:
            pv = [self.root_best]
        return pv
