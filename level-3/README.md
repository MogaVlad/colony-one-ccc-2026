# Level 3: a model instead of a program

**Task.** Train a model, upload it and win one match as CYAN against a greedy bot.

## The game on this level

MAGENTA now sends a stronger opponent, and both teams get a new piece:

| Piece | Moves | Captures |
|---|---|---|
| Exploit (E) | an L-shaped jump like a chess knight, over any piece | by landing on an enemy piece |

The pieces from [level 1](../level-1) and the rules from [level 2](../level-2) still apply. If several guards stand next to a Kernel,
the Ping is destroyed before the Exploit.

The starting position is the same for both sides, rotated by 180 degrees. `c` is CYAN, our side, and `m` is MAGENTA:

```
8 .. .. .. .. .. .. .. mK
7 .. .. .. .. mE .. .. ..
6 .. .. .. .. .. .. .. ..
5 .. .. .. .. .. .. mP ..
4 .. cP .. .. .. .. .. ..
3 .. .. .. .. .. .. .. ..
2 .. .. .. cE .. .. .. ..
1 cK .. .. .. .. .. .. ..
  A  B  C  D  E  F  G  H
```

The big change is how you play. You no longer send moves or code, only a neural network in ONNX format. The server runs the game and
the search, and asks your network for advice. The greedy bot takes the most valuable capture available and otherwise moves at random.

## What the model has to do

| | Shape | Meaning |
|---|---|---|
| input `observation` | (B, 16, 8, 8) | our pieces, their pieces, burnt tiles, actions left, firewall timer, side to move |
| output `policy` | (B, 4096) | a score for every from-tile/to-tile pair |
| output `value` | (B,) | who is winning, from −1 to 1 |

The file may be at most 5 MiB. The server runs Monte Carlo tree search with 60 simulations per action: `policy` decides which moves
are explored and `value` scores the positions reached. The full contract is in
[environment/docs/submission.md](../environment/docs/submission.md).

## What passed the level

The level asks for one win and allows repeated uploads. The organisers' sample model, which has fixed policy scores and a value of 0,
wins about 44 % of its matches (21 of 48 in our arena) from the server's search alone. We uploaded it while the real model was still
being built, and it passed. That saved time for level 4, where strength counts.

## The real model: a network with no training

[build_model.py](build_model.py) writes the weights of a network by hand. It uses one convolution layer with 9×9 filters, and each
filter is the capture pattern of one piece type. Sliding the filter over the enemy's pieces gives a map of the tiles they can reach
in one action, and a second set gives the tiles they can reach in two. Blocking pieces are ignored, so the maps slightly overestimate.

- **Value**: `tanh` of material (Ping 0.25, Trace and Exploit 0.30, Daemon 0.35, Ice 0.40), plus a small bonus for a central Kernel,
  minus the danger to our own Kernel from the threat maps.
- **Policy**: prefers captures, above all of the Kernel, then central tiles. It marks down moves onto threatened tiles, with the
  strongest penalty for the Kernel.

The result is [model.onnx](model.onnx) (2.6 MB). The script reproduces that file byte for byte.

| Model, as CYAN against the greedy bot | Wins |
|---|---|
| organisers' sample | 21 / 48 (44 %) |
| hand-written, first version without threat maps | 20 / 24 (83 %) |
| hand-written, final | 46 / 48 (96 %) |

It was also our first entry on [level 4](../level-4).

## Files

- [build_model.py](build_model.py), [model.onnx](model.onnx): the hand-written network.
- [tests/engine3.py](tests/engine3.py), [tests/fuzz.py](tests/fuzz.py): our own fast engine, checked against the official one on
  random games.
- [experiments/value-net/](experiments/value-net): a data generator and trainer for a small value-only network.
- [experiments/alphazero-net/](experiments/alphazero-net): the residual policy/value network and its ONNX export, an early version of
  the approach used on level 4.

## Run it

```bash
pip install numpy onnx onnxruntime psutil
python level-3/build_model.py my_model.onnx
python environment/tools/validate_submission.py level-3/model.onnx
python tools/arena.py level-3/model.onnx --games 48
python level-3/tests/fuzz.py 100
```

The scripts in `experiments/` also need PyTorch.
