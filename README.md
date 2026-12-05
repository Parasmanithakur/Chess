# Chess
Classic Chess with AI based on NegaMinMAx with Alpha Beta Prunning 

# GUI -PyGames

# Play ->
Player vs Player (same source)
AI vs Player and AI vs AI

Online multiplayer in the browser (see below)

![](https://github.com/Parasmanithakur/Chess/blob/main/Untitled.png)

# AI (`chessai` package)
The AI runs on [python-chess](https://python-chess.readthedocs.io/) for fast, correct move generation:
iterative deepening alpha-beta (PVS) with a depth-aware transposition table, quiescence search,
move ordering (hash move, MVV-LVA, killers, history), null-move pruning, late move reductions,
mate-distance scoring (faster mates preferred) and repetition / fifty-move draw detection.
`SmartMoveFinder.py` adapts it to the pygame UI (2 s per move by default).

## Bot player for a server
```python
import chess
from chessai import Bot, choose_move_async

board = chess.Board()
move = Bot("medium").choose_move(board)               # levels: easy, medium, hard
move = await choose_move_async(board, level="hard")   # asyncio: runs in a worker process
```

# Online multiplayer (`server` package)
A FastAPI websocket server that owns every game: in-memory rooms, a shareable join link,
server-side move validation with python-chess, and the new position broadcast to both
players and any spectators. Resign, draw offers, threefold / fifty-move claims and a
"play the computer" option (the `chessai` bot, run in a worker process) are built in.

```
uvicorn server.app:app --reload
```
Open http://localhost:8000, click **New game**, and send the link to your opponent.
Whoever opens it first takes the free seat; later visitors watch. A player who reloads
or reconnects gets their seat back (the seat token is kept in the browser's localStorage).
Rooms live in memory, so they are lost on restart and are dropped after 6 idle hours.

The websocket protocol is documented at the top of `server/app.py`.

## Setup and tests
```
pip install -r requirements.txt
python -m pytest tests
```
