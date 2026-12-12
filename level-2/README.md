# Level 2: New friends

**Task.** Win two full games as CYAN against the server's MAGENTA player. CYAN starts with a Kernel and a Ping.

Three rules are added to level 1:

- **Bodyguard.** A Kernel with a friendly piece next to it is protected. Attacking it destroys a guard instead, and the attacker stays
  where it was.
- **Firewall.** After rounds 8, 16, 24 and 26 the outer ring of the board disappears, along with everything on it.
- **Kernel endgame.** If only the two Kernels are left at the end of a turn and they are within 2 tiles of each other, the side that
  just moved loses. Otherwise the more central Kernel wins, and a tie goes to MAGENTA.

## How the solution works

[engine.py](engine.py) holds the rules and an alpha-beta search with iterative deepening. It searches one action deeper at a time
until 1.3 seconds are used (at most 12 actions deep) and plays the best move found so far.

One detail differs from a textbook alpha-beta: a turn is **two** actions, so the side to move does not change after every step. The
search maximises or minimises according to whose action it is, not according to depth.

Positions that are not finished are scored by:

| Term | Value |
|---|---|
| each Ping | 300 |
| distance from the edge, per piece | 15 per ring |
| friendly pieces next to a piece (at most 2) | 40 each |
| win or loss | ±100,000 |

The ring term matters most. It pulls pieces inward before the firewall burns the edge, and it also decides the Kernel endgame.

The trap on this level is capturing the last enemy piece that is not a Kernel. If our own Ping is already gone, that starts the
endgame check at the end of *our* turn, and being close to the enemy Kernel then loses. The search finds this by itself because the
engine applies the rule at the right moment.

## Files

- [engine.py](engine.py), [policy.py](policy.py): the solution that played the live games.
- [sim.py](sim.py): quick games against a random or a searching opponent.
- [second-solver/](second-solver): an independent engine with a transposition table, kept as a cross-check.
- [tests/game.py](tests/game.py): a separate simulator written from the statement.
- [tests/boards/](tests/boards): starting positions recorded from live games.

## Run it

```bash
python level-2/tests/test_game.py      # rules, against results worked out by hand
python level-2/tests/test_engine.py    # the solver's engine against the separate simulator
python level-2/sim.py greedy 12        # 12 games against a searching opponent
```

In our last run the two engines agreed on 2,000 random games (61,021 actions). With a much shorter thinking time than in the contest,
the search won 12 of 12 games against the random opponent and 11 of 12 against the searching one.

That comparison also exposed a mistake in the simulator: it applied the firewall before the endgame check. The organisers' engine,
published with level 3, does it the other way round. The simulator is now corrected.
