# Agent harness

The system we built before the contest. It runs several AI coding agents (Claude Code sessions) on the same problem at once and takes
care of everything around them, so that work on a new level starts a minute or two after it appears.

It is kept here as an archive. It was written for one contest on one Linux machine and is not meant to be installed elsewhere.

## How it works

1. **Bridge.** Attaches to the contest browser, notices a new level, downloads its files and records the site's answers.
2. **Intake.** Turns the files into text, images, inputs and expected outputs.
3. **Orchestrator.** An agent that reads the task, writes a short brief and gives each worker a different angle.
4. **Workers.** Five agents, each with its own role and folder. On the last levels extra "explorers" try unusual approaches.
5. **Gate.** Runs every candidate against the examples and checks. Nothing is uploaded without passing.
6. **Submit.** Uploads the winner through the browser and sends the verdict back to the workers.

A copy of the contest site ([mock/](mock)) let us rehearse the whole loop before the contest.

## Where to look

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): the parts and how they talk to each other.
- [docs/AUTONOMY.md](docs/AUTONOMY.md): what the system had to do without help.
- [prompts/](prompts): the role cards of the orchestrator and workers.
- [harness/](harness): the code. [ccckit/](ccckit): a small data toolkit for the agents.

For the contest it ran several agents on paid AI accounts, controlled a logged-in browser and could upload on its own. Don't start it
just to look around.
