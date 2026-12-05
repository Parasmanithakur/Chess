import asyncio
import os
import sys
import threading

import chess
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from chessai import MATE, Bot, Searcher, choose_move_async, evaluate, shutdown_executor  # noqa: E402


def search(fen, **kw):
    kw.setdefault("time_limit", 5)
    return Searcher().search(chess.Board(fen), **kw)


@pytest.mark.parametrize("fen", [
    "r1bqkb1r/pppp1ppp/2n2n2/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR w KQkq - 4 4",  # Scholar's mate
    "6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1",  # back rank
    "rnbqkbnr/pppp1ppp/8/4p3/6P1/5P2/PPPPP2P/RNBQKBNR b KQkq - 0 2",  # fool's mate
])
def test_finds_mate_in_one(fen):
    board = chess.Board(fen)
    r = search(fen, max_depth=3)
    board.push(r.move)
    assert board.is_checkmate()
    assert r.mate_in == 1


def test_smothered_mate_in_two():
    # 1. Qg8+ Rxg8 2. Nf7#
    r = search("r6k/6pp/7N/8/8/1Q6/8/6K1 w - - 0 1", max_depth=6)
    assert r.mate_in == 2
    assert r.move == chess.Move.from_uci("b3g8")


def test_rook_mate_in_two():
    r = search("3k4/8/4K3/8/8/8/8/7R w - - 0 1", max_depth=6)
    assert r.mate_in == 2


def test_prefers_faster_mate():
    # Qg7# mates at once; slower mates exist too and must score lower.
    fen = "7k/8/5KQ1/8/8/8/8/8 w - - 0 1"
    r = search(fen, max_depth=6)
    b = chess.Board(fen)
    b.push(r.move)
    assert b.is_checkmate()
    assert r.score == MATE - 1


def test_wins_hanging_queen():
    r = search("4k3/8/8/3q4/8/8/8/3RK3 w - - 0 1", max_depth=4)
    assert r.move == chess.Move.from_uci("d1d5")


def test_quiescence_sees_recapture():
    # Qxd5 wins a pawn but loses the queen to cxd5. Even a depth-1 search must see that.
    r = search("4k3/8/2p5/3p4/8/8/8/3QK3 w - - 0 1", max_depth=1)
    assert r.move != chess.Move.from_uci("d1d5")


def test_avoids_stalemate_when_winning():
    # Qc7?? stalemates; Qc8# wins.
    fen = "k7/8/1K6/8/8/8/8/2Q5 w - - 0 1"
    r = search(fen, max_depth=4)
    b = chess.Board(fen)
    b.push(r.move)
    assert b.is_checkmate()


def test_kq_vs_k_mates_in_self_play():
    board = chess.Board("8/8/8/4k3/8/8/8/3QK3 w - - 0 1")
    white, black = Bot(max_depth=64, time_limit=0.3), Bot(max_depth=64, time_limit=0.1)
    for _ in range(60):
        if board.is_game_over():
            break
        bot = white if board.turn == chess.WHITE else black
        board.push(bot.choose_move(board))
    assert board.is_checkmate(), board.fen()


def test_repeated_searches_always_return_a_legal_move():
    # The old code could return None from a stale transposition entry.
    board = chess.Board()
    searcher = Searcher()
    for _ in range(30):
        if board.is_game_over():
            break
        r = searcher.search(board, max_depth=3)
        assert r.move in board.legal_moves
        board.push(r.move)


def test_losing_side_takes_repetition():
    # Black is a queen down. After Nf3 Nf6 Ng1, Ng8 repeats the first position,
    # which the search scores as a draw, so Black should choose it.
    board = chess.Board("rnb1kbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1")
    for uci in ["g1f3", "g8f6", "f3g1"]:
        board.push_uci(uci)
    r = Searcher().search(board, max_depth=4)
    assert r.move == chess.Move.from_uci("f6g8")
    assert r.score == 0


def test_root_moves_restriction():
    r = search(chess.STARTING_FEN, max_depth=3, root_moves=[chess.Move.from_uci("a2a3")])
    assert r.move == chess.Move.from_uci("a2a3")


def test_stop_event_returns_quickly():
    stop = threading.Event()
    stop.set()
    r = Searcher().search(chess.Board(), max_depth=64, stop_event=stop)
    assert r.move in chess.Board().legal_moves
    assert r.time < 2


def test_evaluation_is_symmetric():
    b = chess.Board("r1bqkb1r/pppp1ppp/2n2n2/4p3/2B1P3/5N2/PPPP1PPP/RNBQK2R w KQkq - 4 4")
    assert evaluate(b) == evaluate(b.mirror())


def test_bot_levels_and_game_over():
    board = chess.Board()
    for level in ("easy", "medium", "hard"):
        assert Bot(level, time_limit=0.2).choose_move(board) in board.legal_moves
    with pytest.raises(ValueError):
        Bot().choose_move(chess.Board("7k/5QQ1/8/8/8/8/8/K7 b - - 0 1"))


def test_choose_move_async():
    board = chess.Board()
    board.push_uci("e2e4")
    try:
        move = asyncio.run(choose_move_async(board, level="easy"))
    finally:
        shutdown_executor()
    assert move in board.legal_moves


# ------------------------------------------------------------ pygame adapter
def test_smart_move_finder_adapter():
    import ChessEng
    import SmartMoveFinder

    SmartMoveFinder.TIME_LIMIT = 0.3
    gs = ChessEng.GameState()
    for _ in range(12):
        valid = gs.getValidMoves()
        if gs.checkmate or gs.stalemate:
            break
        move = SmartMoveFinder.findBestMove(gs, valid)
        assert move in valid
        gs.makeMove(move)
        board = SmartMoveFinder.gameStateToBoard(gs)
        assert board.board_fen() == SmartMoveFinder._placement_from_gs(gs)
        assert len(board.move_stack) == len(gs.moveLog)  # history replayed
