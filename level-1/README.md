# Level 1: In a pinch

**Task.** Play two actions and leave your Kernel on a tile where MAGENTA's Kernel and Ping cannot reach it. There are three positions
to clear.

## The game on this level

You are Kernel-76, a lone Kernel at the entrance of a new world, and something else got there first. Before the game starts, a
terminal asks for the name of the black hole. The answer is in the story: `BLACK-HOLE-WX-89`.

- The board has 8×8 tiles. Columns are A–H and rows are 1–8, as in chess.
- CYAN is you and moves first. MAGENTA is the opponent.
- A turn is exactly **two actions**. One piece may take both, and you cannot skip an action.
- Whoever loses their Kernel loses the game.

| Piece | Moves | Captures |
|---|---|---|
| Kernel (K) | 1 step in any direction | the piece it steps on |
| Ping (P) | 1–2 tiles straight, onto empty tiles, no jumping | the first piece within 2 tiles on a diagonal |

The Ping is the dangerous one: it moves straight but captures diagonally. With two actions it can move first and capture second, so a
Kernel can be in danger even when nothing attacks it yet.

The first position. `c` is CYAN, our side, and `m` is MAGENTA:

```
8 .. .. .. .. mK .. .. ..
7 .. .. .. .. .. .. .. ..
6 .. .. .. .. .. .. .. ..
5 .. .. .. cK .. .. .. ..
4 .. .. .. .. .. .. .. ..
3 .. .. .. .. .. .. .. ..
2 .. .. .. .. .. .. .. ..
1 .. .. .. mP .. .. .. ..
  A  B  C  D  E  F  G  H
```

Our solver plays D5 → C4 → C5. From there, no two MAGENTA actions capture the Kernel.

## How the solution works

The board is small enough to check everything, so there is no heuristic here.

1. List every pair of actions CYAN can play (`actions` and `apply` in [solve.py](solve.py)).
2. If a pair captures the enemy Kernel, play it: the position is won.
3. Otherwise, for each resulting board, try every two-action reply MAGENTA has (`magenta_can_kill`). Keep the first pair after which
   no reply captures our Kernel.

The statement did not say whether "safe" meant safe from one enemy action or from a whole enemy turn. We used the stricter reading,
two actions, because a position that passes it is also safe under the weaker one.

## Files

- [solve.py](solve.py): text board in, two moves out. Contains the small rules engine.
- [policy.py](policy.py): the same search for the live game. It reads the server's game state as JSON and answers with the index of a
  legal action, one action at a time.
- [tests/rules.py](tests/rules.py): a second rules engine, written separately from the statement and used only as the judge.
- [tests/make_cases.py](tests/make_cases.py): 21 positions with answers worked out by hand.
- [tests/boards/](tests/boards): the three positions from the live level.
- [tests/gen.py](tests/gen.py), [tests/brute.py](tests/brute.py): random positions and a reference solver.

## Run it

```bash
python level-1/tests/test_level1.py
```

This checks the judge against the 21 hand-made cases, then runs both solvers on the three real positions and 40 generated ones.
