# Chess
Classic Chess with AI based on NegaMinMAx with Alpha Beta Prunning 

# GUI -PyGames

# Play ->
Player vs Player (same source)
AI vs Player and AI vs AI

# Feature Comming ->
MultiPlayer (different source ) using websockets ->checkout the feature Branch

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

## Setup and tests
```
pip install -r requirements.txt
python -m pytest tests
```
