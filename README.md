# Fischob

> You are the fish. Eat, grow, explore the ocean — and stay off the menu.

**Fischob** is a 2D ocean-survival game that runs entirely in your terminal,
written in pure Python (stdlib only). You spawn as a tiny fish at the bottom
of the food chain: eat pellets and smaller fish to grow, hide in kelp when a
shark picks up your trail, and try to get big before something bigger gets
you.

Status: **in development** — no releases yet, but the game is playable.

## Features

- **You are the fish** — no rods, no boats, just fins and instincts
- **Eat & grow** — pellets (+0.25), smaller fish (+0.5), and yes, other
  players (+1.0) if they're 40% smaller than you
- **Sharks with hunting AI** — they patrol, spot you, chase, and bite; the
  deeper (and darker) it gets, the worse your odds
- **Kelp = safety** — break line of sight and sharks lose you
- **Dash & stamina** — a burst of speed that costs you; manage it or die with it
- **Day/night cycle** — sharks see much farther at night
- **A big scrolling ocean** — 240×90 cells with rocks, kelp forests, and
  depth zones, camera following you the whole way
- **Multiplayer** — listen-server architecture over UDP; the host runs the
  simulation and friends join with a code or `ip:port`
- **Zero dependencies** — the entire game is one Python file

## Install & run

You need Python 3.8+ and a terminal at least ~80×24.

```bash
git clone https://github.com/ishowdih/fischob
cd fischob
cd src
python fischob.py
