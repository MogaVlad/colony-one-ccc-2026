# Level 1: In a pinch

**Task.** Find a password in the story (`BLACK-HOLE-WX-89`), then clear three board positions. In each one you play CYAN and have
two actions. When they are done, your Kernel must stand somewhere MAGENTA's Kernel and Ping cannot reach.

Pieces on this level:

| Piece | Moves | Captures |
|---|---|---|
| Kernel | 1 step in any direction | the piece it steps on |
| Ping | 1–2 tiles straight, onto empty tiles, no jumping | the first piece within 2 tiles on a diagonal |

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
- [tests/gen.py](tests/gen.py), [tests/brute.py](tests/brute.py): random positions and a reference solver.

## Run it

```bash
python level-1/tests/test_level1.py
```

This checks the judge against the 21 hand-made cases, then runs both solvers on the real first position and 40 generated ones.
