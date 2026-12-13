#!/usr/bin/env python3
"""
Fischob -- you are the fish.

A 2D ocean-survival game for the terminal. You spawn as a tiny fish, eat to
grow, hide in kelp, and stay away from sharks. Solo, or multiplayer over UDP
with a listen-server architecture: the host runs the authoritative simulation
and friends join with a join code (an encoded IP:port) or IP:port directly.

Stdlib only. On Windows:  pip install windows-curses
Run:                      python fischob.py
"""

import base64
import curses
import ipaddress
import json
import random
import socket
import sys
import threading
import time

try:
    from urllib.request import urlopen
except ImportError:  # pragma: no cover
    urlopen = None


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------

WORLD_W, WORLD_H = 240, 90
LOGIC_FPS = 30
NET_FPS = 15
DAY_LENGTH = 120.0          # seconds for a full day+night cycle
DEFAULT_PORT = 7777
PLAYER_TIMEOUT = 10.0       # seconds without a state packet -> drop
RESPAWN_TIME = 3.0
MAX_SIZE = 10.0
MAX_FOOD = 70
MAX_SHARKS = 8
DETECT_DAY = 13.0           # shark detection radius
DETECT_NIGHT = 20.0
SHARK_SPEED = 6.5
SHARK_PATROL = 2.5
SHARK_BITE = 1.3            # size damage per bite
SHARK_COOLDOWN = 2.2


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


# --------------------------------------------------------------------------
# world generation (shared by host and clients via the seed)
# --------------------------------------------------------------------------

class World:
    WATER, KELP, ROCK, SAND, AIR = range(5)

    def __init__(self, seed):
        rng = random.Random(seed)
        grid = [[World.WATER] * WORLD_W for _ in range(WORLD_H)]
        surf = []
        h = 6
        for _x in range(WORLD_W):
            h = clamp(h + rng.choice((-1, 0, 0, 1)), 3, 10)
            surf.append(h)
        for x in range(WORLD_W):
            for y in range(WORLD_H):
                if y < surf[x]:
                    grid[y][x] = World.AIR
                elif y >= WORLD_H - 2:
                    grid[y][x] = World.SAND
        for _ in range(26):
            rx = rng.randrange(4, WORLD_W - 8)
            ry = rng.randrange(14, WORLD_H - 6)
            rw, rh = rng.randrange(2, 7), rng.randrange(2, 5)
            for yy in range(ry, min(ry + rh, WORLD_H - 2)):
                for xx in range(rx, min(rx + rw, WORLD_W)):
                    grid[yy][xx] = World.ROCK
        for _ in range(34):
            kx = rng.randrange(2, WORLD_W - 2)
            ky = rng.randrange(12, WORLD_H - 4)
            length = rng.randrange(4, 14)
            for yy in range(ky, max(11, ky - length), -1):
                if grid[yy][kx] == World.WATER:
                    grid[yy][kx] = World.KELP
                else:
                    break
        self.grid = grid
        self.surf = surf
        self.rng = random.Random(seed ^ 0x5EED)

    def at(self, x, y):
        if 0 <= x < WORLD_W and 0 <= y < WORLD_H:
            return self.grid[y][x]
        return World.AIR if y < 0 else World.ROCK

    def swim(self, x, y):
        return self.at(int(x), int(y)) in (World.WATER, World.KELP)

    def hidden(self, x, y):
        return self.at(int(x), int(y)) == World.KELP

    def zone(self, y):
        if y < 28:
            return "shallows"
        if y < 62:
            return "open water"
        return "the deep"

    def random_water(self, rng, min_y=12, tries=250):
        for _ in range(tries):
            x = rng.randrange(2, WORLD_W - 2)
            y = rng.randrange(min_y, WORLD_H - 4)
            if self.swim(x, y):
                return x, y
        return WORLD_W // 2, WORLD_H // 2


# --------------------------------------------------------------------------
# simulation -- authoritative, runs on the host (and in solo)
# --------------------------------------------------------------------------

def player_speed(size):
    return 4.5 + min(size, MAX_SIZE) * 0.35


def slide_move(world, e, speed, dt):
    dx, dy = e["dx"], e["dy"]
    norm = (dx * dx + dy * dy) ** 0.5
    if norm == 0:
        return
    sx = dx / norm * speed * dt
    sy = dy / norm * speed * dt
    if world.swim(e["x"] + sx, e["y"]):
        e["x"] += sx
    if world.swim(e["x"], e["y"] + sy):
        e["y"] += sy
    e["x"] = clamp(e["x"], 1, WORLD_W - 2)
    e["y"] = clamp(e["y"], 1, WORLD_H - 2)


class Sim:
    def __init__(self, seed):
        self.seed = seed
        self.world = World(seed)
        self.rng = random.Random(seed ^ 0xF15C)
        self.t = 0.0
        self.players = {}
        self.sharks = []
        self.foods = []
        self.events = []
        self._next_pid = 1
        for _ in range(MAX_FOOD):
            self._spawn_food()
        for _ in range(MAX_SHARKS):
            self._spawn_shark()

    # -- population --------------------------------------------------------

    def _spawn_food(self):
        kind = 1 if self.rng.random() < 0.3 else 0
        x, y = self.world.random_water(self.rng, min_y=10)
        self.foods.append([float(x), float(y), kind,
                          self.rng.choice((-1, 1))])

    def _spawn_shark(self):
        x, y = self.world.random_water(self.rng, min_y=18)
        self.sharks.append({"x": float(x), "y": float(y),
                            "dx": self.rng.choice((-1, 1)), "dy": 0,
                            "t": self.rng.uniform(1, 3), "cool": 0.0})

    # -- players -----------------------------------------------------------

    def add_player(self, name):
        pid = str(self._next_pid)
        self._next_pid += 1
        x, y = self.world.random_water(self.rng, min_y=12)
        self.players[pid] = {"name": name, "x": float(x), "y": float(y),
                             "dx": 1, "dy": 0, "size": 1.0,
                             "dead": False, "resp": 0.0,
                             "seen": time.time(), "hide": 0.0}
        self.events.append({"t": "msg", "m": name + " joined the ocean"})
        return pid

    def remove_player(self, pid):
        p = self.players.pop(pid, None)
        if p:
            self.events.append({"t": "msg", "m": p["name"] + " left"})

    def apply_state(self, pid, x, y, dx, dy):
        """Client-reported position: clamp, block rocks, mild anti-teleport."""
        p = self.players.get(pid)
        if not p or p["dead"]:
            return
        p["seen"] = time.time()
        x, y = float(x), float(y)
        if (abs(x - p["x"]) + abs(y - p["y"])) > 30:
            return
        if self.world.swim(x, y):
            p["x"] = clamp(x, 1, WORLD_W - 2)
            p["y"] = clamp(y, 1, WORLD_H - 2)
        if dx or dy:
            p["dx"], p["dy"] = dx, dy

    def _kill(self, pid, msg):
        p = self.players[pid]
        p["dead"] = True
        p["resp"] = RESPAWN_TIME
        self.events.append({"t": "die", "id": pid, "m": msg})

    # -- main tick ----------------------------------------------------------

    def step(self, dt):
        self.t += dt
        phase = (self.t % DAY_LENGTH) / DAY_LENGTH
        night = phase >= 0.6
        detect = DETECT_NIGHT if night else DETECT_DAY

        # -- food drift
        for f in self.foods:
            if f[2] == 1:
                f[3] = f[3] if self.rng.random() > 0.05 else -f[3]
                nx = f[0] + f[3] * 1.5 * dt
                if self.world.swim(nx, f[1]):
                    f[0] = nx
                else:
                    f[3] = -f[3]

        # -- sharks
        for s in self.sharks:
            s["cool"] = max(0.0, s["cool"] - dt)
            target, tdist = None, None
            for pid, p in self.players.items():
                if p["dead"]:
                    continue
                d = ((p["x"] - s["x"]) ** 2 + (p["y"] - s["y"]) ** 2) ** 0.5
                if d > detect:
                    continue
                if self.world.hidden(p["x"], p["y"]) and d > 1.5:
                    continue
                if target is None or d < tdist:
                    target, tdist = pid, d
            if target is not None:
                p = self.players[target]
                d = max(tdist, 0.001)
                s["dx"], s["dy"] = (p["x"] - s["x"]) / d, (p["y"] - s["y"]) / d
                slide_move(self.world, s, SHARK_SPEED, dt)
                if tdist < 1.7 and s["cool"] <= 0:
                    s["cool"] = SHARK_COOLDOWN
                    p["size"] -= SHARK_BITE
                    if p["size"] < 1.0:
                        self._kill(target, p["name"] + " was eaten by a shark")
                    else:
                        self.events.append({"t": "bite", "id": target})
            else:
                s["t"] -= dt
                if s["t"] <= 0:
                    s["t"] = self.rng.uniform(1.5, 4.0)
                    s["dx"] = self.rng.choice((-1, 0, 0, 1))
                    s["dy"] = self.rng.choice((-1, 0, 0, 1))
                if s["dx"] or s["dy"]:
                    slide_move(self.world, s, SHARK_PATROL, dt)

        # -- eating
        for pid, p in self.players.items():
            if p["dead"]:
                continue
            for f in self.foods:
                if (abs(f[0] - p["x"]) < 1.2 and abs(f[1] - p["y"]) < 1.2):
                    if f[2] == 0:
                        p["size"] = min(MAX_SIZE, p["size"] + 0.25)
                        f[0] = -999.0
                    elif p["size"] >= 1.6:
                        p["size"] = min(MAX_SIZE, p["size"] + 0.5)
                        f[0] = -999.0

        # -- fish eat fish (players too)
        ids = [pid for pid, p in self.players.items() if not p["dead"]]
        for i, a in enumerate(ids):
            pa = self.players[a]
            for b in ids[i + 1:]:
                pb = self.players[b]
                if abs(pa["x"] - pb["x"]) < 1.3 and abs(pa["y"] - pb["y"]) < 1.3:
                    if pa["size"] >= pb["size"] * 1.4:
                        pa["size"] = min(MAX_SIZE, pa["size"] + 1.0)
                        self._kill(b, pb["name"] + " was eaten by " + pa["name"])
                    elif pb["size"] >= pa["size"] * 1.4:
                        pb["size"] = min(MAX_SIZE, pb["size"] + 1.0)
                        self._kill(a, pa["name"] + " was eaten by " + pb["name"])

        # -- respawns
        for pid, p in self.players.items():
            if p["dead"]:
                p["resp"] -= dt
                if p["resp"] <= 0:
                    x, y = self.world.random_water(self.rng, min_y=12)
                    p.update(x=float(x), y=float(y), size=1.0, dead=False)
                    self.events.append({"t": "respawn", "id": pid,
                                        "m": p["name"] + " respawns small"})

        # -- food cleanup / repopulation
        self.foods = [f for f in self.foods if f[0] > -100]
        if len(self.foods) < MAX_FOOD and self.rng.random() < 0.3:
            self._spawn_food()
        if len(self.sharks) < MAX_SHARKS and self.rng.random() < 0.02:
            self._spawn_shark()

    def is_night(self):
        return ((self.t % DAY_LENGTH) / DAY_LENGTH) >= 0.6

    def snapshot(self):
        ps = [[pid, p["name"], round(p["x"], 1), round(p["y"], 1),
               p["dx"], p["dy"], round(p["size"], 2), p["dead"]]
              for pid, p in self.players.items()]
        sk = [[round(s["x"], 1), round(s["y"], 1),
               1 if s["dx"] >= 0 else -1] for s in self.sharks]
        fd = [[round(f[0], 1), round(f[1], 1), f[2]] for f in self.foods]
        ev = self.events
        self.events = []
        return {"t": "snap", "ti": int(self.t * 10),
                "ph": (self.t % DAY_LENGTH) / DAY_LENGTH,
                "ps": ps, "sk": sk, "fd": fd, "ev": ev}


# --------------------------------------------------------------------------
# join codes -- a FIS-xxxx-... code is just the host's ip:port in base32
# --------------------------------------------------------------------------

def encode_code(ip, port):
    raw = ("%s:%d" % (ip, int(port))).encode()
    body = base64.b32encode(raw).decode().rstrip("=")
    cks = chr(ord("A") + sum(raw) % 26)
    groups = [body[i:i + 4] for i in range(0, len(body), 4)]
    return "FIS-" + cks + "-" + "-".join(groups)


def decode_code(code):
    parts = [p for p in code.strip().upper().replace(" ", "").split("-") if p]
    if parts and parts[0] == "FIS":
        parts = parts[1:]
    if len(parts) < 3:
        raise ValueError("code too short")
    cks, body = parts[0], "".join(parts[1:])
    body += "=" * ((8 - len(body) % 8) % 8)
    raw = base64.b32decode(body)
    if chr(ord("A") + sum(raw) % 26) != cks:
        raise ValueError("code checksum mismatch")
    ip, port = raw.decode().rsplit(":", 1)
    ipaddress.ip_address(ip)
    return ip, int(port)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def public_ip():
    if urlopen is None:
        return None
    try:
        return urlopen("https://api.ipify.org", timeout=3).read().decode().strip()
    except Exception:
        return None


# --------------------------------------------------------------------------
# networking -- UDP, JSON datagrams, listen server on the host
# --------------------------------------------------------------------------

class Host:
    def __init__(self, sim, port):
        self.sim = sim
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("", port))
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.addr_of = {}
        self.lock = threading.Lock()
        self.running = True
        self.thread = threading.Thread(target=self._recv, daemon=True)
        self.thread.start()

    def _recv(self):
        while self.running:
            try:
                data, addr = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                msg = json.loads(data.decode())
            except (ValueError, UnicodeDecodeError):
                continue
            mt = msg.get("t")
            if mt == "join":
                with self.lock:
                    pid = self.sim.add_player(str(msg.get("name", "fish"))[:16])
                    self.addr_of[pid] = addr
                self._send({"t": "wel", "id": pid, "seed": self.sim.seed,
                            "port": self.port}, addr)
            elif mt == "st":
                with self.lock:
                    self.sim.apply_state(msg.get("id"), msg.get("x", 0),
                                         msg.get("y", 0), msg.get("dx", 0),
                                         msg.get("dy", 0))
                    if msg.get("id") in self.sim.players:
                        self.addr_of[msg["id"]] = addr
            elif mt == "ping":
                self._send({"t": "pong", "ts": msg.get("ts", 0)}, addr)
            elif mt == "bye":
                with self.lock:
                    self.sim.remove_player(msg.get("id"))
                    self.addr_of.pop(msg.get("id"), None)

    def _send(self, obj, addr):
        try:
            self.sock.sendto(json.dumps(obj, separators=(",", ":")).encode(),
                             addr)
        except OSError:
            pass

    def broadcast(self, obj):
        data = json.dumps(obj, separators=(",", ":")).encode()
        with self.lock:
            addrs = list(self.addr_of.values())
        for addr in addrs:
            try:
                self.sock.sendto(data, addr)
            except OSError:
                pass

    def drop_timed_out(self):
        now = time.time()
        with self.lock:
            gone = [pid for pid, p in self.sim.players.items()
                    if now - p["seen"] > PLAYER_TIMEOUT]
            for pid in gone:
                self.sim.remove_player(pid)
                self.addr_of.pop(pid, None)

    def stop(self):
        self.running = False
        try:
            self.sock.close()
        except OSError:
            pass


class Client:
    def __init__(self, host_addr):
        self.host_addr = host_addr
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", 0))
        self.id = None
        self.seed = None
        self.snap = None
        self.rtt = None
        self.lock = threading.Lock()
        self.running = True

    def _send(self, obj):
        try:
            self.sock.sendto(json.dumps(obj, separators=(",", ":")).encode(),
                             self.host_addr)
        except OSError:
            pass

    def join(self, name, tries=12):
        self.sock.settimeout(0.5)
        for _ in range(tries):
            self._send({"t": "join", "name": name})
            try:
                data, _addr = self.sock.recvfrom(65536)
                msg = json.loads(data.decode())
            except (socket.timeout, OSError, ValueError):
                continue
            if msg.get("t") == "wel":
                self.id = msg["id"]
                self.seed = msg["seed"]
                break
        else:
            return False
        self.sock.settimeout(0.05)
        threading.Thread(target=self._recv, daemon=True).start()
        return True

    def _recv(self):
        while self.running:
            try:
                data, _addr = self.sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                msg = json.loads(data.decode())
            except (ValueError, UnicodeDecodeError):
                continue
            if msg.get("t") == "snap":
                with self.lock:
                    self.snap = msg
            elif msg.get("t") == "pong":
                with self.lock:
                    self.rtt = int((time.time() - msg.get("ts", 0)) * 1000)

    def send_state(self, x, y, dx, dy):
        self._send({"t": "st", "id": self.id, "x": round(x, 2),
                    "y": round(y, 2), "dx": dx, "dy": dy})

    def send_ping(self):
        self._send({"t": "ping", "ts": time.time()})

    def send_bye(self):
        self._send({"t": "bye", "id": self.id})

    def get_snap(self):
        with self.lock:
            return self.snap

    def stop(self):
        self.running = False
        try:
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------
# rendering (curses)
# --------------------------------------------------------------------------

PAIR_WATER, PAIR_DEEP, PAIR_KELP, PAIR_ROCK, PAIR_SAND = 1, 2, 3, 4, 5
PAIR_SHARK, PAIR_NPC, PAIR_ACCENT = 6, 7, 5

SPR_PLAYER_R, SPR_PLAYER_L = "><>", "<><"
SPR_SHARK_R, SPR_SHARK_L = ">==##>", "<##==>"


def init_colors():
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(PAIR_WATER, curses.COLOR_CYAN, -1)
    curses.init_pair(PAIR_DEEP, curses.COLOR_BLUE, -1)
    curses.init_pair(PAIR_KELP, curses.COLOR_GREEN, -1)
    curses.init_pair(PAIR_ROCK, curses.COLOR_WHITE, -1)
    curses.init_pair(PAIR_SAND, curses.COLOR_YELLOW, -1)
    curses.init_pair(PAIR_SHARK, curses.COLOR_RED, -1)
    curses.init_pair(PAIR_NPC, curses.COLOR_MAGENTA, -1)


def terrain_cell(world, wx, wy, night):
    cell = world.at(wx, wy)
    if cell == World.AIR:
        return (" ", 0, 0)
    dim = curses.A_DIM if night else 0
    if cell == World.ROCK:
        return ("#", PAIR_ROCK, dim)
    if cell == World.SAND:
        return (".", PAIR_SAND, dim)
    if cell == World.KELP:
        return ("W", PAIR_KELP, dim)
    if world.at(wx, wy - 1) == World.AIR:
        return ("~", PAIR_WATER, dim)
    deep = wy > WORLD_H * 0.66
    return ("~", PAIR_DEEP if deep else PAIR_WATER, dim)


def blit(overlay, x, y, sprite, pair, facing_right, bold):
    xi, yi = int(round(x)), int(round(y))
    start = xi if facing_right else xi - len(sprite) + 1
    for i, ch in enumerate(sprite):
        overlay[(start + i, yi)] = (ch, pair, bold)


def draw_row(stdscr, y, cells):
    """Draw a row of (ch, pair, flags) tuples, batching same-attr runs."""
    x = 0
    w = stdscr.getmaxyx()[1]
    while x < len(cells) and x < w:
        pair, flags = cells[x][1], cells[x][2]
        run = []
        while x < len(cells) and x < w and cells[x][1] == pair \
                and cells[x][2] == flags:
            run.append(cells[x][0])
            x += 1
        try:
            stdscr.addstr(y, x - len(run), "".join(run),
                          curses.color_pair(pair) | flags)
        except curses.error:
            pass


def draw_game(stdscr, world, view, own, toasts, show_map, show_help, ping):
    h, w = stdscr.getmaxyx()
    hud = 3
    vh, vw = h - hud, w
    night = view["ph"] >= 0.6
    stdscr.erase()

    if show_map:
        draw_map(stdscr, world, view, own, vh, vw)
    elif show_help:
        draw_help(stdscr, vh, vw)
    else:
        cam_x = int(clamp(own["x"] - vw / 2, 0, max(0, WORLD_W - vw)))
        cam_y = int(clamp(own["y"] - vh / 2, 0, max(0, WORLD_H - vh)))
        overlay = {}
        for f in view["fd"]:
            if f[2] == 0:
                overlay[(int(f[0]), int(f[1]))] = ("*", PAIR_ROCK, curses.A_DIM)
            else:
                overlay[(int(f[0]), int(f[1]))] = ("><"[f[2] > 0:][:1] or ">",
                                                   PAIR_NPC, 0)
        for s in view["sk"]:
            blit(overlay, s[0], s[1],
                 SPR_SHARK_R if s[2] >= 0 else SPR_SHARK_L,
                 PAIR_SHARK, s[2] >= 0, curses.A_BOLD)
        for p in view["ps"]:
            if p[0] == own["id"] or p[7]:
                continue
            blit(overlay, p[2], p[3],
                 SPR_PLAYER_R if p[4] >= 0 else SPR_PLAYER_L,
                 PAIR_SAND, p[4] >= 0, 0)
        if not own["dead"]:
            blit(overlay, own["x"], own["y"],
                 SPR_PLAYER_R if own["dx"] >= 0 else SPR_PLAYER_L,
                 PAIR_ACCENT, own["dx"] >= 0, curses.A_BOLD)

        for sy in range(vh):
            wy = cam_y + sy
            row = []
            for sx in range(vw):
                wx = cam_x + sx
                if (wx, wy) in overlay:
                    row.append(overlay[(wx, wy)])
                else:
                    row.append(terrain_cell(world, wx, wy, night))
            draw_row(stdscr, sy, row)

    # HUD
    zone = world.zone(own["y"])
    size_bar = "#" * int(own["size"]) + "-" * (int(MAX_SIZE) - int(own["size"]))
    stam_bar = "#" * int(own["stam"] / 10) + "-" * (10 - int(own["stam"] / 10))
    clock = "night" if night else "day"
    online = len(view["ps"])
    line1 = " %s  size [%s] %.1f  stamina [%s]  %s  %s  fish: %d" % (
        own["name"], size_bar, own["size"], stam_bar, zone, clock, online)
    if ping is not None:
        line1 += "  ping %dms" % ping
    line2 = " [wasd] swim  [space] dash  [m] map  [h] help  [q] quit"
    try:
        stdscr.addstr(vh, 0, line1[:w - 1], curses.A_BOLD)
        stdscr.addstr(vh + 1, 0, line2[:w - 1], curses.A_DIM)
    except curses.error:
        pass

    if own["dead"]:
        msg = "  You were eaten! respawning...  "
        try:
            stdscr.addstr(vh // 2, max(0, (w - len(msg)) // 2), msg,
                          curses.color_pair(PAIR_SHARK) | curses.A_BOLD)
        except curses.error:
            pass

    now = time.time()
    for i, (m, exp) in enumerate(toasts[-3:]):
        if exp > now:
            try:
                stdscr.addstr(vh - 1 - i, 1, m[:w - 3], curses.A_DIM)
            except curses.error:
                pass
    stdscr.refresh()


def draw_map(stdscr, world, view, own, vh, vw):
    fx = max(1, WORLD_W // max(1, vw - 2))
    fy = max(1, WORLD_H // max(1, vh - 4))
    try:
        stdscr.addstr(0, 1, " ocean map -- press any key to close ",
                      curses.A_BOLD)
    except curses.error:
        pass
    for my in range(vh - 4):
        row = []
        for mx in range(vw - 2):
            wx, wy = mx * fx, my * fy
            cell = world.at(wx, wy)
            if cell == World.ROCK:
                ch, pair = "#", PAIR_ROCK
            elif cell == World.SAND:
                ch, pair = ".", PAIR_SAND
            elif cell == World.KELP:
                ch, pair = "W", PAIR_KELP
            elif cell == World.AIR:
                ch, pair = " ", 0
            else:
                ch, pair = "~", PAIR_WATER
            row.append((ch, pair, curses.A_DIM))
        def put(cx, cy, ch, pair, bold):
            if 0 <= cx < len(row):
                row[cx] = (ch, pair, curses.A_BOLD if bold else 0)
        for f in view["fd"]:
            put(int(f[0] // fx), int(f[1] // fy), ".", 0, False)
        for s in view["sk"]:
            put(int(s[0] // fx), int(s[1] // fy), "^", PAIR_SHARK, True)
        for p in view["ps"]:
            if not p[7]:
                put(int(p[2] // fx), int(p[3] // fy), "o", PAIR_SAND, False)
        put(int(own["x"]) // fx, int(own["y"]) // fy, "@", PAIR_ACCENT, True)
        draw_row(stdscr, my + 2, row)


def draw_help(stdscr, vh, vw):
    lines = [
        " FISCHOB -- how to play",
        "",
        " You are a small fish in a big ocean. Eat things smaller than",
        " you, grow, and never let anything bigger catch you.",
        "",
        "   wasd / arrows   swim (you keep swimming that way)",
        "   space           dash -- burst of speed, costs stamina",
        "   m               toggle the ocean map",
        "   h / ?           toggle this help",
        "   q / esc         quit to menu",
        "",
        "   * pellets       +0.25 size",
        "   < npc fish      +0.50 size (you need size 1.6+)",
        "   W kelp          hide here -- sharks lose sight of you",
        "   >==##> sharks   they hunt harder at night",
        "",
        " Fish 40% bigger than you can eat YOU. Growth is the only armor.",
        "",
        " press any key to close",
    ]
    for i, ln in enumerate(lines[:vh]):
        try:
            stdscr.addstr(i + 1, 2, ln[:vw - 3],
                          curses.A_BOLD if i == 0 else 0)
        except curses.error:
            pass


# --------------------------------------------------------------------------
# game loop (runs for solo, host, and client)
# --------------------------------------------------------------------------

DIRS = {
    curses.KEY_UP: (0, -1), curses.KEY_DOWN: (0, 1),
    curses.KEY_LEFT: (-1, 0), curses.KEY_RIGHT: (1, 0),
    ord("w"): (0, -1), ord("s"): (0, 1),
    ord("a"): (-1, 0), ord("d"): (1, 0),
}


def game_loop(stdscr, world, own, mode, sim=None, host=None, client=None):
    init_colors()
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)

    dash_timer = 0.0
    toasts = []
    show_map = show_help = False
    last = time.time()
    last_net = 0.0
    last_ping = 0.0

    while True:
        now = time.time()
        dt = min(0.05, now - last)
        last = now

        # ---- input
        quit_requested = False
        while True:
            k = stdscr.getch()
            if k == -1:
                break
            if k in DIRS:
                own["dx"], own["dy"] = DIRS[k]
                show_map = show_help = False
            elif k == ord(" "):
                if own["stam"] >= 25 and not own["dead"]:
                    dash_timer = 0.4
                    own["stam"] -= 25
            elif k in (ord("m"), ord("M")):
                show_map, show_help = not show_map, False
            elif k in (ord("h"), ord("H"), ord("?")):
                show_help, show_map = not show_help, False
            elif k in (27, ord("q")):
                quit_requested = True
        if quit_requested:
            return

        # ---- move own fish
        if not own["dead"]:
            dash_timer = max(0.0, dash_timer - dt)
            dashing = dash_timer > 0 and own["stam"] > 0
            speed = player_speed(own["size"]) * (2.2 if dashing else 1.0)
            slide_move(world, own, speed, dt)
        own["stam"] = clamp(own["stam"] + 18.0 * dt, 0, 100)

        # ---- simulate / network
        if mode in ("solo", "host"):
            sim.apply_state(own["id"], own["x"], own["y"], own["dx"], own["dy"])
            sim.step(dt)
            p = sim.players.get(own["id"])
            if p:
                if own["dead"] and not p["dead"]:
                    own["x"], own["y"] = p["x"], p["y"]
                own["size"], own["dead"] = p["size"], p["dead"]
            if mode == "host":
                if now - last_net >= 1.0 / NET_FPS:
                    last_net = now
                    host.drop_timed_out()
                    host.broadcast(sim.snapshot())
        elif client is not None:
            if now - last_net >= 1.0 / NET_FPS:
                last_net = now
                client.send_state(own["x"], own["y"], own["dx"], own["dy"])
            if now - last_ping >= 2.0:
                last_ping = now
                client.send_ping()

        # ---- build the view
        if mode in ("solo", "host"):
            snap = sim.snapshot()
        else:
            snap = client.get_snap() or {"ph": 0.0, "ps": [], "sk": [],
                                         "fd": [], "ev": []}

        for ev in snap.get("ev", []):
            toasts.append((ev.get("m", ""), now + 4.0))
        for row in snap.get("ps", []):
            if row[0] == own["id"]:
                own["size"] = row[6]
                if own["dead"] and not row[7]:
                    own["x"], own["y"] = row[2], row[3]
                own["dead"] = row[7]
                if not own["dead"] and abs(row[2] - own["x"]) \
                        + abs(row[3] - own["y"]) > 15:
                    own["x"], own["y"] = row[2], row[3]
                break

        view = {"ph": snap.get("ph", 0.0), "ps": snap.get("ps", []),
                "sk": snap.get("sk", []), "fd": snap.get("fd", [])}
        if mode == "client":
            # keep own fish out of the remote list -- we draw ours locally
            view["ps"] = [p for p in view["ps"] if p[0] != own["id"]]
            view["ps"].append([own["id"], own["name"], own["x"], own["y"],
                               own["dx"], own["dy"], own["size"], own["dead"]])

        ping = client.rtt if client is not None else None
        draw_game(stdscr, world, view, own, toasts, show_map, show_help, ping)


# --------------------------------------------------------------------------
# menus
# --------------------------------------------------------------------------

with open("logo.txt", "r") as f:
    LOGO = f.read().splitlines()


def input_text(stdscr, y, prompt, default=""):
    curses.echo()
    curses.curs_set(1)
    stdscr.addstr(y, 2, prompt)
    stdscr.refresh()
    box = curses.newwin(1, 40, y + 1, 4)
    box.addstr(0, 0, default)
    box.refresh()
    result = box.getstr(0, len(default), 39).decode(errors="ignore").strip()
    curses.noecho()
    curses.curs_set(0)
    return result or default


def message(stdscr, text):
    h, w = stdscr.getmaxyx()
    stdscr.erase()
    for i, ln in enumerate(text.split("\n")):
        try:
            stdscr.addstr(h // 2 - 2 + i, 2, ln[:w - 3])
        except curses.error:
            pass
    stdscr.refresh()
    stdscr.nodelay(False)
    stdscr.getch()
    stdscr.nodelay(True)


def main_menu(stdscr):
    init_colors()
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)
    while True:
        h, w = stdscr.getmaxyx()
        stdscr.erase()
        for i, ln in enumerate(LOGO):
            try:
                stdscr.addstr(2 + i, 4, ln, curses.color_pair(PAIR_ACCENT)
                              | curses.A_BOLD)
            except curses.error:
                pass
        tag = "you are the fish. eat, grow, survive."
        opts = ["[1] dive solo", "[2] host multiplayer",
                "[3] join with code", "[4] join with ip:port", "[q] quit"]
        for i, o in enumerate(opts):
            try:
                stdscr.addstr(10 + i, 8, o, curses.A_BOLD if i == 0 else 0)
            except curses.error:
                pass
        try:
            stdscr.addstr(9, 8, tag, curses.A_DIM)
        except curses.error:
            pass
        stdscr.refresh()
        k = stdscr.getch()
        if k in (ord("q"), 27):
            return None
        if k in (ord("1"), ord("2"), ord("3"), ord("4")):
            return chr(k)


def do_name(stdscr):
    return input_text(stdscr, 16, "name your fish:",
                      "noob" + str(random.randrange(100, 999)))[:16]


def do_solo(stdscr, name):
    seed = random.randrange(1, 10 ** 9)
    sim = Sim(seed)
    pid = sim.add_player(name)
    own = dict(sim.players[pid], id=pid, stam=100.0)
    game_loop(stdscr, sim.world, own, "solo", sim=sim)


def do_host(stdscr, name):
    port_s = input_text(stdscr, 16, "port to listen on:", str(DEFAULT_PORT))
    try:
        port = int(port_s)
    except ValueError:
        port = DEFAULT_PORT
    seed = random.randrange(1, 10 ** 9)
    sim = Sim(seed)
    pid = sim.add_player(name)
    try:
        host = Host(sim, port)
    except OSError as e:
        message(stdscr, "could not bind port %d:\n%s" % (port, e))
        return
    ip = public_ip() or lan_ip()
    code = encode_code(ip, host.port)
    stdscr.erase()
    lines = [
        " listen server running on port %d" % host.port,
        "",
        " your join code (share this):",
        "   " + code,
        "",
        " or share directly:  %s:%d" % (ip, host.port),
        " lan address:        %s:%d" % (lan_ip(), host.port),
        "",
        " note: friends outside your network need the port open",
        " (router port-forward) for the code / public ip to work.",
        "",
        " press any key to start fishing...",
    ]
    h, w = stdscr.getmaxyx()
    for i, ln in enumerate(lines):
        try:
            stdscr.addstr(3 + i, 4, ln[:w - 6],
                          curses.A_BOLD if i == 0 or "FIS-" in ln else 0)
        except curses.error:
            pass
    stdscr.refresh()
    stdscr.nodelay(False)
    stdscr.getch()
    stdscr.nodelay(True)
    own = dict(sim.players[pid], id=pid, stam=100.0)
    try:
        game_loop(stdscr, sim.world, own, "host", sim=sim, host=host)
    finally:
        host.stop()


def do_join(stdscr, name, addr):
    client = Client(addr)
    stdscr.erase()
    try:
        stdscr.addstr(3, 4, " knocking on %s:%d ..." % addr)
        stdscr.refresh()
    except curses.error:
        pass
    if not client.join(name):
        client.stop()
        message(stdscr, " no answer from %s:%d\n\n check the ip/port, the "
                        "host being online, and\n that their port is open."
                % addr)
        return
    world = World(client.seed)
    own = {"id": client.id, "name": name, "x": WORLD_W / 2, "y": WORLD_H / 2,
           "dx": 1, "dy": 0, "size": 1.0, "dead": False, "stam": 100.0}
    try:
        game_loop(stdscr, world, own, "client", client=client)
    finally:
        client.send_bye()
        client.stop()


# --------------------------------------------------------------------------
# selftest -- headless, run with:  python fischob.py --selftest
# --------------------------------------------------------------------------

def selftest():
    sim = Sim(1234)
    assert len(sim.foods) == MAX_FOOD and len(sim.sharks) == MAX_SHARKS
    pid = sim.add_player("tester")
    start_x = sim.players[pid]["x"]
    for _ in range(60):
        sim.apply_state(pid, sim.players[pid]["x"] + 1,
                        sim.players[pid]["y"], 1, 0)
        sim.step(1 / 30)
    assert sim.players[pid]["x"] > start_x, "fish did not move"
    snap = sim.snapshot()
    assert any(r[0] == pid for r in snap["ps"]), "player missing from snapshot"
    for _ in range(600):
        sim.step(1 / 30)
    assert 0 < len(sim.foods) <= MAX_FOOD + 5

    code = encode_code("93.184.216.34", 7777)
    ip, port = decode_code(code)
    assert (ip, port) == ("93.184.216.34", 7777), (ip, port)
    try:
        decode_code("FIS-A-AAAA-AAAA")
        raise AssertionError("bad code accepted")
    except ValueError:
        pass

    sim2 = Sim(99)
    host = Host(sim2, 0)
    c1, c2 = Client(("127.0.0.1", host.port)), Client(("127.0.0.1", host.port))
    assert c1.join("alpha"), "client 1 failed to join"
    assert c2.join("beta"), "client 2 failed to join"
    assert c1.seed == 99 and c2.seed == 99
    ox = sim2.players[c1.id]["x"]
    ty = sim2.players[c1.id]["y"]
    tx = None
    for try_i in range(1, 40):
        if sim2.world.swim(ox + try_i, ty):
            tx = ox + try_i
            break
    for _ in range(40):
        host.drop_timed_out()
        host.broadcast(sim2.snapshot())
        time.sleep(0.01)
    c1.send_state(tx, ty, 1, 0)
    seen_before = sim2.players[c1.id]["seen"]
    time.sleep(0.3)
    host.drop_timed_out()
    p = sim2.players[c1.id]
    assert p["seen"] > seen_before, "host did not accept client state"
    assert p["x"] == tx, "host did not apply client position"
    assert c1.get_snap() is not None, "client got no snapshot"
    assert len(c1.get_snap()["ps"]) == 2, "snapshot missing players"
    for c in (c1, c2):
        c.send_bye()
        c.stop()
    host.stop()
    print("selftest OK")


# --------------------------------------------------------------------------

def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    try:
        curses.wrapper(_run)
    except KeyboardInterrupt:
        pass


def _run(stdscr):
    while True:
        choice = main_menu(stdscr)
        if choice is None:
            return
        if choice in ("3", "4"):
            name = do_name(stdscr)
            if choice == "3":
                code = input_text(stdscr, 16, "join code:", "")
                try:
                    addr = decode_code(code)
                except ValueError as e:
                    message(stdscr, "bad code: %s" % e)
                    continue
            else:
                raw = input_text(stdscr, 16, "host ip:port:", "")
                try:
                    ip, port = raw.rsplit(":", 1)
                    addr = (ip.strip(), int(port))
                except (ValueError, IndexError):
                    message(stdscr, "bad address, use  1.2.3.4:7777")
                    continue
            do_join(stdscr, name, addr)
        else:
            name = do_name(stdscr)
            if choice == "1":
                do_solo(stdscr, name)
            else:
                do_host(stdscr, name)


if __name__ == "__main__":
    main()
