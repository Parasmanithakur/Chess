import chess
import pytest
from fastapi.testclient import TestClient

from server.app import Hub, create_app
from server.rooms import GameError, Room, RoomManager


# ------------------------------------------------------------------ Room rules
def seated_room():
    room = Room(id="r")
    w, wt = room.claim_seat(prefer="white")
    b, bt = room.claim_seat()
    assert (w, b) == ("white", "black")
    return room, wt, bt


def test_seats_reconnect_and_spectators():
    room, wt, bt = seated_room()
    assert room.claim_seat(wt) == ("white", wt)
    assert room.claim_seat("bogus") == (None, None)
    assert room.claim_seat(None) == (None, None)


def test_moves_are_validated():
    room, *_ = seated_room()
    with pytest.raises(GameError, match="not your turn"):
        room.move("black", "e7e5")
    with pytest.raises(GameError, match="Illegal"):
        room.move("white", "e2e5")
    with pytest.raises(GameError, match="Not a move"):
        room.move("white", "hello")
    with pytest.raises(GameError, match="Spectators"):
        room.move(None, "e2e4")
    room.move("white", "e2e4")
    assert room.state()["moves"] == [{"uci": "e2e4", "san": "e4"}]
    assert room.state()["turn"] == "black"


def test_cannot_move_before_opponent_joins():
    room = Room(id="r")
    room.claim_seat()
    with pytest.raises(GameError, match="Waiting"):
        room.move("white", "e2e4")


def test_checkmate_ends_game():
    room, *_ = seated_room()
    for i, uci in enumerate(["f2f3", "e7e5", "g2g4", "d8h4"]):
        room.move("white" if i % 2 == 0 else "black", uci)
    assert room.result == {"result": "0-1", "winner": "black", "reason": "checkmate"}
    assert room.state()["legal_moves"] == []
    with pytest.raises(GameError, match="over"):
        room.move("white", "a2a3")


def test_promotion_requires_piece():
    room, *_ = seated_room()
    room.board = chess.Board("8/P6k/8/8/8/8/8/K7 w - - 0 1")
    with pytest.raises(GameError, match="promote"):
        room.move("white", "a7a8")
    room.move("white", "a7a8n")
    assert room.board.piece_at(chess.A8).symbol() == "N"


def test_resign():
    room, *_ = seated_room()
    room.resign("white")
    assert room.result["winner"] == "black" and room.result["reason"] == "resignation"


def test_draw_offer_flow():
    room, *_ = seated_room()
    with pytest.raises(GameError):
        room.accept_draw("black")
    room.offer_draw("white")
    with pytest.raises(GameError):
        room.accept_draw("white")  # can't accept your own offer
    room.decline_draw("black")
    assert room.draw_offer is None
    room.offer_draw("white")
    room.move("white", "e2e4")  # moving withdraws nothing, but the reply clears it
    room.move("black", "e7e5")
    assert room.draw_offer is None
    room.offer_draw("black")
    room.accept_draw("white")
    assert room.result == {"result": "1/2-1/2", "winner": None, "reason": "agreement"}


def test_threefold_claim():
    room, *_ = seated_room()
    with pytest.raises(GameError):
        room.claim_draw("white")
    for _ in range(2):
        for i, uci in enumerate(["g1f3", "g8f6", "f3g1", "f6g8"]):
            room.move("white" if i % 2 == 0 else "black", uci)
    assert room.state()["can_claim_draw"]
    room.claim_draw("white")
    assert room.result["reason"] == "threefold_repetition"


def test_manager_prunes_idle_rooms():
    m = RoomManager(idle_seconds=10)
    a, b = m.create(), m.create()
    a.last_activity -= 100
    assert m.prune() == 1 and m.get(a.id) is None and m.get(b.id) is b


# ------------------------------------------------------------- over the wire
def drain_state(ws):
    while True:
        msg = ws.receive_json()
        if msg["type"] == "state":
            return msg


def test_two_players_over_websocket():
    client = TestClient(create_app())
    created = client.post("/api/rooms", json={"color": "black"}).json()
    assert created["color"] == "black"
    assert created["join_url"].endswith("/play/" + created["room_id"])
    assert client.get(f"/play/{created['room_id']}").status_code == 200
    url = f"/ws/{created['room_id']}"

    with client.websocket_connect(url) as black:
        black.send_json({"type": "join", "token": created["token"]})
        assert black.receive_json() == {"type": "joined", "color": "black", "token": created["token"]}
        s = drain_state(black)
        assert s["seats"] == {"white": False, "black": True}

        with client.websocket_connect(url) as white:
            white.send_json({"type": "join"})
            joined = white.receive_json()
            assert joined["color"] == "white" and joined["token"]
            drain_state(white)
            assert drain_state(black)["connected"] == {"white": True, "black": True}

            black.send_json({"type": "move", "uci": "e7e5"})
            assert black.receive_json()["type"] == "error"

            white.send_json({"type": "move", "uci": "e2e4"})
            for ws in (white, black):
                s = drain_state(ws)
                assert s["last_move"] == "e2e4" and s["turn"] == "black"

            with client.websocket_connect(url) as spectator:
                spectator.send_json({"type": "join"})
                assert spectator.receive_json()["color"] is None
                drain_state(spectator)
                drain_state(white); drain_state(black)
                spectator.send_json({"type": "resign"})
                assert spectator.receive_json()["type"] == "error"

            drain_state(white); drain_state(black)  # spectator left
            black.send_json({"type": "offer_draw"})
            assert drain_state(white)["draw_offer"] == "black"
            drain_state(black)
            white.send_json({"type": "accept_draw"})
            assert drain_state(black)["result"]["reason"] == "agreement"

    assert client.get(f"/api/rooms/{created['room_id']}").json()["result"]["result"] == "1/2-1/2"


def test_bad_messages_and_unknown_room():
    client = TestClient(create_app())
    with client.websocket_connect("/ws/nope") as ws:
        assert ws.receive_json()["type"] == "error"
    rid = client.post("/api/rooms", json={}).json()["room_id"]
    with client.websocket_connect(f"/ws/{rid}") as ws:
        ws.send_json({"type": "join"})
        ws.receive_json(); drain_state(ws)
        ws.send_text("not json")
        assert ws.receive_json()["message"] == "Messages must be JSON."
        ws.send_json({"type": "fly"})
        assert "Unknown" in ws.receive_json()["message"]


def test_bot_opponent_replies():
    async def fake_bot(board, level):
        return next(iter(board.legal_moves))

    client = TestClient(create_app(Hub(bot_move=fake_bot)))
    created = client.post("/api/rooms", json={"color": "white", "opponent": "bot", "bot_level": "easy"}).json()
    with client.websocket_connect(f"/ws/{created['room_id']}") as ws:
        ws.send_json({"type": "join", "token": created["token"]})
        ws.receive_json()
        s = drain_state(ws)
        assert s["bot"] == {"color": "black", "level": "easy"}
        ws.send_json({"type": "move", "uci": "e2e4"})
        assert drain_state(ws)["turn"] == "black"
        s = drain_state(ws)  # the bot's reply
        assert s["turn"] == "white" and len(s["moves"]) == 2
        ws.send_json({"type": "offer_draw"})
        assert "bot" in ws.receive_json()["message"]


def test_bot_plays_white_first_with_real_ai():
    client = TestClient(create_app())
    with client:
        created = client.post("/api/rooms", json={"color": "black", "opponent": "bot", "bot_level": "easy"}).json()
        with client.websocket_connect(f"/ws/{created['room_id']}") as ws:
            ws.send_json({"type": "join", "token": created["token"]})
            ws.receive_json()
            drain_state(ws)
            s = drain_state(ws)
            assert len(s["moves"]) == 1 and s["turn"] == "black"
