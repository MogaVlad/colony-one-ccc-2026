# Colony: One

Our team's solutions for **Colony: One**, the challenge of the Data/AI track at the 42nd Cloudflight Coding Contest (CCC), 23 October
2026. Our team, Trei patrate, finished **22nd of 382 worldwide and 7th locally**, at the Cluj-Napoca venue
([official results](https://codingcontest.org/hall-of-fame)).

## The game

In the year 62226 the universe is full. The last free place is a virtual world at the edge of a black hole, and only one intelligence
may enter. You are Kernel-76, and you are not the only one at the door.

Behind the story is a two-player strategy game, a bit like chess on a board that shrinks:

- Two teams, CYAN and MAGENTA, play on 8×8 tiles. A turn is **two actions**, not one.
- You win by capturing the enemy **Kernel**. A piece next to its own Kernel acts as a bodyguard and is destroyed in its place.
- After rounds 8, 16, 24 and 26 the **firewall** removes the outer ring of the board and everything on it, so no game lasts forever.
- There are six kinds of pieces, added level by level: Kernel, Ping, Exploit, Daemon, Trace and Ice.

The contest lasts four hours. It starts with single positions, moves on to full games, and ends in a live tournament where the
teams' neural networks play each other. Each level's README explains the rules that are new on that level.

## Try it in two minutes

You need Python 3.11 or newer.

```bash
pip install numpy onnx onnxruntime psutil

# our last tournament model against the organisers' greedy bot, board by board
python tools/replay.py level-4/models/r11sym.onnx greedy --level 4
```

The last position of one such game, where CYAN's Exploit (`cE`) has just captured the enemy Kernel in round 3:

```
8 .. .. .. .. .. mD .. cE
7 .. .. .. .. .. .. .. ..
6 .. .. .. .. .. .. .. mT
5 .. .. cP .. .. .. mP ..
4 .. .. .. .. .. .. .. ..
3 cT .. .. .. .. .. .. ..
2 .. cI .. .. .. .. .. ..
1 cK .. cD .. .. mE .. ..
  A  B  C  D  E  F  G  H
game over -- winner: CYAN
```

## The four levels

| Level | Task | Our solution |
|---|---|---|
| [1](level-1) | make the Kernel safe in two actions | check every move and every reply |
| [2](level-2) | win two full games | alpha-beta search with iterative deepening |
| [3](level-3) | win a match with an ONNX model | a neural network with weights written by hand, no training |
| [4](level-4) | live tournament between all teams' models | self-play networks, symmetry averaging, fine-tuning on live games |

Each folder has its own README. [Level 4](level-4) is where most of the contest was spent and has the most detail.

## What else is here

- [tools/](tools): an arena, a round-robin ladder and a game viewer that work with any model.
- [agent-harness/](agent-harness): the system we built before the contest to run several AI coding agents in parallel. They read the
  task, wrote competing solutions and tested them, and we steered.
- [environment/](environment): the organisers' game engine, included so that everything here runs.

## Team

Naomi ([@mnaomii](https://github.com/mnaomii)), Bogdan ([@Bogzx](https://github.com/Bogzx)) and Vlad
([@MogaVlad](https://github.com/MogaVlad)).

This is a cleaned-up and documented copy of our contest repository, [Bogzx/ccc-26](https://github.com/Bogzx/ccc-26) (private). We
worked through Bogdan's account during the contest, which is why the original only has commits from him.

## Licence

The engine in `environment/` belongs to the contest organisers and is for non-commercial use only; see
[environment/LICENSE](environment/LICENSE). The contest statements are not included.
