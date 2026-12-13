# Level 2: New friends

**Task.** Win two full games as CYAN against the server's MAGENTA player.

## The game on this level

The Ping from level 1 changes sides and becomes your bodyguard. Now you play whole games, and you win by capturing the enemy Kernel.
The pieces move as in [level 1](../level-1), and three rules are added.

**Bodyguard.** A Kernel with a friendly piece on any of the 8 tiles around it is protected. If it is attacked, the guard is destroyed
instead, the Kernel survives and the attacker stays where it was. Each attack removes one guard, so a second attack in the same turn
can still hit the Kernel.

**Firewall.** The board shrinks. The outer ring disappears at the end of certain rounds (a round is one turn each), along with every
piece on it:

| End of round | 8 | 16 | 24 | 26 |
|---|---|---|---|---|
| Board left | 6×6 | 4×4 | 2×2 | nothing |

If the firewall destroys one Kernel, the other team wins. If it destroys both at once, MAGENTA wins. No game can last longer than 26
rounds, and there are no draws.

**Kernel endgame.** If only the two Kernels are left at the end of a turn, the game is decided at once:

- within 2 tiles of each other, the team that just finished its turn loses;
- otherwise the Kernel closer to the centre wins, and if both are on the same ring, MAGENTA wins.

The two starting positions. `c` is CYAN, our side, and `m` is MAGENTA:

```
8 .. .. .. .. .. .. .. ..        8 .. .. .. .. .. .. .. mK
7 .. .. .. .. .. .. .. ..        7 .. .. .. .. .. .. .. ..
6 .. .. .. .. .. .. .. ..        6 .. .. .. .. .. .. .. ..
5 .. mK .. .. .. .. .. ..        5 .. .. .. .. .. .. .. ..
4 .. .. .. .. .. .. .. ..        4 .. cP .. .. .. .. .. ..
3 .. .. .. .. .. .. .. ..        3 .. .. .. .. .. .. .. ..
2 .. .. .. .. cP .. .. cK        2 .. .. .. .. .. .. .. ..
1 .. .. .. .. .. .. .. ..        1 cK .. .. .. .. .. .. ..
  A  B  C  D  E  F  G  H           A  B  C  D  E  F  G  H
```

We have one piece more, but waiting does not win: without the Ping only the Kernels are left, and MAGENTA wins any tie.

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

The trap on this level is the Kernel endgame. It is checked at the end of every turn, and when the Kernels are close it goes against
the side that just moved, so the same position can be won or lost depending on whose turn it was. The search handles this by itself
because the engine applies the rule at the right moment.

## Files

- [engine.py](engine.py), [policy.py](policy.py): the solution that played the live games.
- [sim.py](sim.py): quick games against a random or a searching opponent.
- [second-solver/](second-solver): an independent engine with a transposition table, kept as a cross-check.
- [tests/game.py](tests/game.py): a separate simulator written from the statement.
- [tests/boards/](tests/boards): the two starting positions from the live level.

## Run it

```bash
python level-2/tests/test_game.py      # rules, against results worked out by hand
python level-2/tests/test_engine.py    # the solver's engine against the separate simulator
python level-2/tests/test_scenes.py    # the two real positions, played to the end
python level-2/sim.py greedy 12        # 12 random positions against a searching opponent
```

The solver wins both real positions in every test game, within five rounds. In our last run the two engines agreed on 2,000 random games (61,021 actions). With a much shorter thinking time than in the contest,
the search won 12 of 12 games against the random opponent and 11 of 12 against the searching one.

That comparison also exposed a mistake in the simulator: it applied the firewall before the endgame check. The organisers' engine,
published with level 3, does it the other way round. The simulator is now corrected.
