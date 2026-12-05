"""Move finder used by the pygame UI (ChessMain.py).

The search itself lives in the ``chessai`` package, which runs on python-chess
for fast and correct legality checks. This module converts ChessEng's
GameState to a python-chess board, searches it, and maps the answer back to
one of ChessEng's own Move objects.
"""
import random

import chess

from chessai import Searcher
from chessai.search import MATE_BOUND

DEPTH = 64          # maximum depth; the time limit normally stops the search first
TIME_LIMIT = 2.0    # seconds per AI move

_searcher = Searcher()
scoreList = []


def findRandomMove(validMoves):
    return validMoves[random.randint(0, len(validMoves) - 1)]


def _square(row, col):
    """ChessEng (row 0 = rank 8) to a python-chess square."""
    return chess.square(col, 7 - row)


def gameStateToBoard(gs):
    """Build a python-chess Board for a ChessEng GameState.

    The move log is replayed from the start position so repetitions are known
    to the search. If that is not possible (for example a position loaded from
    FEN), the board is built from the current position alone.
    """
    board = chess.Board()
    try:
        for move in gs.moveLog:
            uci = _square(move.startRow, move.startCol), _square(move.endRow, move.endCol)
            promotion = chess.QUEEN if move.isPawnPromotion else None
            board.push(board.find_move(uci[0], uci[1], promotion))
        if _placement(board) == _placement_from_gs(gs) and board.turn == gs.whiteMove:
            return board
    except (ValueError, AttributeError):
        pass
    return chess.Board(_fen_from_gs(gs))


def _placement(board):
    return board.board_fen()


def _placement_from_gs(gs):
    rows = []
    for row in gs.board:
        out, empty = "", 0
        for sq in row:
            if sq == "--":
                empty += 1
                continue
            if empty:
                out += str(empty)
                empty = 0
            out += sq[1].upper() if sq[0] == "w" else sq[1].lower()
        if empty:
            out += str(empty)
        rows.append(out)
    return "/".join(rows)


def _fen_from_gs(gs):
    rights = gs.currentCastlingRight
    castling = ("K" if rights.wks else "") + ("Q" if rights.wqs else "") \
        + ("k" if rights.bks else "") + ("q" if rights.bqs else "")
    ep = "-"
    if gs.enpassantPossible:
        r, c = gs.enpassantPossible
        ep = chess.square_name(_square(r, c))
    turn = "w" if gs.whiteMove else "b"
    board = chess.Board(f"{_placement_from_gs(gs)} {turn} {castling or '-'} {ep} 0 {len(gs.moveLog) // 2 + 1}")
    board.castling_rights = board.clean_castling_rights()  # drop rights the pieces no longer allow
    return board.fen()


def _to_engine_move(move, validMoves):
    for m in validMoves:
        if _square(m.startRow, m.startCol) == move.from_square and _square(m.endRow, m.endCol) == move.to_square:
            return m
    return None


def findBestMove(gs, validMoves, returnQueue=None):
    """Search the position and return (and put on returnQueue) a ChessEng Move."""
    global scoreList
    board = gameStateToBoard(gs)
    # Only allow moves that ChessEng also accepts, so the UI can always play the answer.
    allowed = [m for m in board.legal_moves if _to_engine_move(m, validMoves) is not None]
    if not allowed:
        best = findRandomMove(validMoves) if validMoves else None
    else:
        result = _searcher.search(board, max_depth=DEPTH, time_limit=TIME_LIMIT, root_moves=allowed)
        best = _to_engine_move(result.move, validMoves)
        if result.mate_in is not None:
            text = f"mate in {abs(result.mate_in)}" if result.mate_in > 0 else f"mated in {abs(result.mate_in)}"
        else:
            text = f"{result.score / 100:+.2f}"
        scoreList = [text]
        print(f"AI: {result.move} ({text}) depth {result.depth}, {result.nodes} nodes, {result.time:.1f}s")
    if returnQueue is not None:
        returnQueue.put(best)
    return best


def scoreReturn():
    return scoreList


def scoreBoard(gs):
    """Static evaluation in pawns, positive = good for White (kept for old callers)."""
    from chessai import evaluate
    board = gameStateToBoard(gs)
    if board.is_checkmate():
        return -MATE_BOUND if board.turn == chess.WHITE else MATE_BOUND
    score = evaluate(board) / 100
    return score if board.turn == chess.WHITE else -score
