# Colony: One

Our team's solutions for **Colony: One**, the challenge of the Data/AI track at the 42nd Cloudflight Coding Contest (CCC), 23 October
2026. We finished **7th locally and 22nd worldwide**.

Colony: One is a two-player strategy game on an 8×8 board that shrinks as the game goes on. Over four hours the contest goes from
solving single positions, to playing full games, to a live tournament between neural networks.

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

Naomi, Bogdan and Vlad.

This is a cleaned-up and documented copy of our contest repository. We worked through Bogdan's account during the contest, which is
why the original only has commits from him.

## Licence

The engine in `environment/` belongs to the contest organisers and is for non-commercial use only; see
[environment/LICENSE](environment/LICENSE). The contest statements are not included.
