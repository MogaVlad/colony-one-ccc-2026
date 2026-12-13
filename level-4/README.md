# Level 4: the tournament

Level 4 was a live tournament. Every team uploaded one ONNX model, and the server kept playing the models against each other and
updating a rating. A new upload replaced the old model. There was no "solved": the job was to build a stronger player than everyone
else before time ran out.

This page covers the game, the models we built, how we decided what to upload, and what we learned.

## The game

Both teams now have all six pieces. Daemon, Trace and Ice are new. The starting position is the same for both sides, rotated by 180
degrees ([scene.json](scene.json)). `c` is CYAN and `m` is MAGENTA:

```
8 .. .. .. .. .. mD .. mK
7 .. .. .. .. mE .. mI ..
6 .. .. .. .. .. .. .. mT
5 .. .. .. .. .. .. mP ..
4 .. cP .. .. .. .. .. ..
3 cT .. .. .. .. .. .. ..
2 .. cI .. cE .. .. .. ..
1 cK .. cD .. .. .. .. ..
  A  B  C  D  E  F  G  H
```

| Piece | Moves | Captures |
|---|---|---|
| Ping | 1–2 tiles straight | diagonally within 2 tiles, moves onto the target |
| Daemon | up to 3 tiles straight | shoots a piece next to it, or moves onto one 2–3 tiles away |
| Exploit | knight's jump | by landing on the piece |
| Trace | 1 tile straight | shoots diagonally at a distance of 2–3 tiles |
| Ice | up to 2 tiles in any direction | on contact |
| Kernel | 1 tile in any direction | by moving onto the piece |

How the pieces differ in practice:

- **Daemon and Trace shoot.** They destroy a piece without moving. The Daemon does this to its neighbours; the Trace hits from further
  away, but cannot shoot at a piece right next to it.
- **The Exploit jumps**, so nothing can block it.
- **Ice** is the most flexible piece and the one our hand-written model values highest.
- **Guards fall in a fixed order**: Ping, Exploit, Trace, Daemon, Ice.

A turn is still two actions, so most attacks come as a pair: one action to get into position and one to capture. The bodyguard,
firewall and Kernel endgame rules from [level 2](../level-2) apply, and MAGENTA wins every tie to make up for CYAN moving first.

The model contract is the one from [level 3](../level-3), with 100 simulations per action instead of 60. The search also adds
random noise at the root, so the same two models play different games each time.

## How the models developed

Ratings are from the live leaderboard, as written down in our notes during the contest.

| Step | Model | Idea | Live rating |
|---|---|---|---|
| 0 | organisers' sample | fixed policy, value 0 | ~1251 |
| 1 | hand-written network | the level 3 model, no training | ~1460 |
| 2 | improved hand-written network | better weights | 1618 |
| 3 | gen2 | first trained residual network | 1776 |
| 4 | gen5 | more self-play | 1841 |
| 5 | `ens5_hyb` | gen5 + hand-written knowledge + tactical rules | 1932, peak 1954 |
| 6 | three further models | each beat the previous one locally | rating fell, we went back to step 5 |
| 7 | `gen15csym` | later generation + symmetry averaging | ~1978 |
| 8 | `gen22csym` | stronger generation + symmetry averaging | 2181 |
| 9 | `r11sym` | larger network, fine-tuned on positions from live games | last upload in our notes |

Our notes stop about an hour before the end of the contest, with `r11sym` playing. The
[official results](https://codingcontest.org/hall-of-fame) list our team, Trei patrate, with a final rating of 2177: **22nd of 382
worldwide and 7th at our venue in Cluj-Napoca**.

### 1. Hand-written knowledge

The [level 3 network](../level-3) was a useful start: no training, and clearly better than the sample model. Its limit is that it
only knows what we wrote into it.

### 2. Self-play

From gen2 on, the models learned by playing against themselves. Each round of this is one "generation". The details are in
[How we trained the models](#how-we-trained-the-models).

### 3. Combining learned and hand-written knowledge

`ens5_hyb` puts several things in one ONNX graph of 502 nodes:

- the policy of gen5 plus half of the hand-written policy scores;
- 70 % of the learned value and 30 % of the hand-written one;
- exact tactical rules, computed inside the graph, that override the network in clear-cut positions.

It beat gen5 in 87 of 144 local games (60 %).

### 4. Symmetry averaging

The rules do not change if the board is mirrored left to right, but a trained network does not answer exactly the same for a position
and its mirror image. The `sym` models evaluate both and average them. This happens inside the graph, in one pass with a doubled
batch. It needs no training and adds nothing to the file size: 219 wins in 400 games (54.8 %) against the same network without it.

### 5. Learning from live games

Self-play only shows a network its own style. The next step was to train on positions from real tournament games as well. That gave
`r11sym`, which won 161 of 260 games (62 %) against `gen22csym`.

## How we trained the models

All training happened during the contest. The first trained network was playing live about 20 minutes after level 4 opened, and
`gen22csym` followed an hour and 40 minutes later.

### The network

All trained models are small residual networks, the same family as AlphaZero's. They read the 16 input planes with 3×3 convolutions
and end in two outputs: scores for the possible moves (policy) and one number for who is winning (value).

| Model | Channels | Residual blocks | Parameters |
|---|---|---|---|
| `gen15csym`, `gen22csym` | 48 | 4 | 197,000 |
| `big1sym` | 64 | 6 | 478,000 |
| `r11sym`, `r12sym` | 80 | 8 | 1,075,000 |

The 5 MiB upload limit leaves room for about 1.3 million parameters, so file size was a tighter limit than speed.

`r11sym` and `r12sym` also have separate final layers for CYAN and MAGENTA. The two sides need different play: MAGENTA wins every tie
and can afford to wait, while CYAN has to attack.

### The training steps

1. **Distillation.** Starting self-play from random moves is slow. The first network instead learned to copy a search, which is slower
   but stronger than the network alone.
2. **Self-play.** The network plays against itself with the referee's own tree search. The search looks ahead, so the move it settles
   on is usually better than the network's first guess. For each position the network is then trained to predict two things: which
   moves the search preferred, and who won the game.
3. **Repeat.** The improved network plays the next games, which gives better training data. Each generation had to prove itself
   against earlier ones and the greedy bot.
4. **Fine-tuning on live games.** For the `r` models we replayed our live games and added three kinds of positions: ordinary ones from
   our games, the ones where we made a mistake, and ones from the strongest teams' games. For `r12sym`, the newest self-play data was mixed
   in too.
5. **An optimistic policy.** In the `r` models, positions that ended better than the network expected count more in training. This
   pushes it towards moves with hidden potential. The idea comes from KataGo, a strong open-source Go program.
6. **Export.** The finished PyTorch network is converted to ONNX, wrapped with the symmetry averaging described above, and checked with
   the organisers' validator.

An early version of the network and its export is in [level-3/experiments/alphazero-net](../level-3/experiments/alphazero-net), and a
small data generator and trainer is in [level-3/experiments/value-net](../level-3/experiments/value-net).

## How we chose what to upload

A bad upload costs rating, so a new model had to pass several checks:

1. **The official validator**, for format, size and speed.
2. **A match against the current model.** We used an arena with the referee's own search settings and alternating sides, and stopped
   once the result was statistically clear (a sequential probability ratio test). It takes about 190 games to tell a 60 % player from
   an equal one, so a 12–8 result means very little.
3. **Games against stand-ins**: hand-written opponents that copy the habits of strong live players.
4. **A trial period.** We watched roughly the first ten live games and went back if the model did clearly worse.

Checks 3 and 4 were added after step 6 in the table. Three uploads in a row had beaten their predecessor locally and then lost
rating. Strength is not transitive: A beats B and B beats C does not mean that A beats C, and a model tuned against its own
relatives can get worse against everyone else.

## What we learned about the game

From replaying 81 of our live games:

- **Pieces are lost to combinations, not to carelessness.** 86 % of enemy captures (310 of 361) hit a piece that was not under attack
  when the turn began. The same enemy piece moved with the first action and captured with the second.
- **Moving the Kernel early goes badly.** We won 15 of 34 games where our Kernel moved in the first two rounds and 32 of 47 where it
  did not. This is a correlation, not proof. `r11sym_k12` tests the idea by marking down early Kernel moves.
- **Breaking the last bodyguard can lose the game.** If the guard was the enemy's last other piece, only the Kernels may remain and
  the endgame rule decides at once. Eleven games ended that way, and MAGENTA won eight of them.
- **The side matters.** Between trained models CYAN, who moves first, won 57 % of local games (229 of 400).

What did not help: adjusting the confidence of the outputs, using a different network for each side, and adding more hand-written
rules to the stronger networks.

## The models in this folder

All of them are in [models/](models). You can look inside them with [Netron](https://netron.app).

| File | Size | What it is |
|---|---|---|
| `ens5_hyb.onnx` | 4.5 MB | gen5 + hand-written knowledge + tactical rules; played live |
| `gen15csym.onnx` | 0.8 MB | self-play + symmetry; played live |
| `gen22csym.onnx` | 0.8 MB | self-play + symmetry; played live, best recorded rating |
| `r11sym.onnx` | 4.3 MB | fine-tuned on live positions + symmetry; last upload in our notes |
| `r11sym_k12.onnx` | 4.3 MB | `r11sym` with early Kernel moves marked down; not uploaded |
| `r12sym.onnx` | 4.3 MB | successor of `r11sym`; won 36 of 80 against it, so not uploaded |
| `big1sym.onnx` | 1.9 MB | a different network trained from scratch; tests not finished |
| `ens2sym.onnx` | 5.1 MB | average of two networks; tests not finished |

### How they compare

We ran all of them against each other again for this write-up: 20 games per pair, alternating sides, 100 simulations, 900 games in
total. "Hand-written" is the level 3 model.

| Model | Games won | Win rate | Elo in this table |
|---|---|---|---|
| `r12sym` | 146 / 180 | 81 % | 1958 |
| `big1sym` | 135 / 180 | 75 % | 1895 |
| `r11sym` | 124 / 180 | 69 % | 1837 |
| `r11sym_k12` | 124 / 180 | 69 % | 1837 |
| `ens2sym` | 109 / 180 | 61 % | 1759 |
| `gen22csym` | 104 / 180 | 58 % | 1732 |
| `gen15csym` | 96 / 180 | 53 % | 1688 |
| `ens5_hyb` | 41 / 180 | 23 % | 1140 |
| hand-written | 16 / 180 | 9 % | 673 |
| greedy bot | 5 / 180 | 3 % | 482 |

These Elo numbers only compare the rows with each other, not with the live leaderboard.

The table shows how uncertain such comparisons are. `r12sym` comes first and beat `r11sym` 14–6 here, but during the contest it won
only 36 of 80 against it. Together that is 50 of 100, so there is no clear difference between the two. The large steps are
reliable: the seven `sym` models won 138 of their 140 games against `ens5_hyb`, our best model halfway through.

## Run it

From the root of the repository:

```bash
pip install numpy onnx onnxruntime psutil

# watch one game, board by board
python tools/replay.py level-4/models/r11sym.onnx greedy --level 4

# a match between two models
python tools/arena.py level-4/models/r11sym.onnx --opp level-4/models/gen22csym.onnx --side both --level 4 --games 40

# every model against every other
python tools/ladder.py level-4/models/*.onnx --games 10
```
