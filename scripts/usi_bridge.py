#!/usr/bin/env python3
"""
Play a restnet shogi model against an external USI engine (YaneuraOu, Elmo, ...).

The two programs use different protocols -- restnet uses MiniZero's GTP-like
console (moves are integer action ids), the external engine uses USI (moves are
strings like '7g7f') -- so this module keeps the game in USI move notation and
converts at the restnet boundary via scripts/shogi_coords.py.

Time control follows the AlphaZero paper's rating setup: both sides get the same
thinking time per move (the paper used 1 second per move for the training-time
Elo tournament, 1 minute per move for the main matches).

Usage (inside the container, from /workspace):
    python3 scripts/usi_bridge.py \
        --conf configs/9x9_shogi/RRTRRT-bigserver.cfg \
        --model shogi_9x9_restnet64_v2/model/weight_iter_9000.pt \
        --usi-engine /path/to/YaneuraOu \
        --usi-option Threads=1 --usi-option USI_Hash=1024 \
        --games 10 --time-per-move 1.0
"""

import argparse
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from shogi_coords import action_id_to_usi, usi_to_action_id  # noqa: E402


class Engine:
    """A MiniZero console, driven by its GTP-like commands."""

    def __init__(self, executable: str, conf: str, model: str, conf_str: str = ""):
        cs = f"nn_file_name={model}"
        if conf_str:
            cs = f"{conf_str}:{cs}"
        self.model = model
        self.proc = subprocess.Popen(
            [executable, "-conf_file", conf, "-conf_str", cs],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        # Console prints the full config on startup before entering GTP mode;
        # the first command's framed reply ("= ...") is still parsed correctly
        # because we scan for the "=" / "?" prefix.

    def send(self, cmd: str) -> str:
        """Send one GTP command, return the reply text (without '=' prefix)."""
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()
        lines = []
        status = None
        while True:
            line = self.proc.stdout.readline()
            if line == "":
                raise RuntimeError(f"engine exited on command: {cmd}")
            line = line.rstrip("\n")
            if status is None:
                if line.startswith("="):
                    status = "ok"
                    lines.append(line[1:].strip())
                elif line.startswith("?"):
                    status = "fail"
                    lines.append(line[1:].strip())
                # else: startup banner / config dump — skip
            else:
                if line == "":
                    break
                lines.append(line)
        reply = "\n".join(lines).strip()
        if status == "fail":
            raise RuntimeError(f"engine replied error to {cmd!r}: {reply}")
        return reply

    def last_action_id(self) -> int | None:
        """Parse the most recent move's action ID from game_string."""
        record = self.send("game_string")
        ids = re.findall(r";[BW]\[(\d+)\]", record)
        return int(ids[-1]) if ids else None

    def close(self):
        try:
            self.proc.stdin.write("quit\n")
            self.proc.stdin.flush()
        except Exception:
            pass
        self.proc.terminate()


class UsiEngine:
    """Minimal USI driver: handshake, position/go, bestmove."""

    def __init__(self, executable, options=None, cwd=None, name=None, verbose=False):
        self.name = name or os.path.basename(executable)
        self.verbose = verbose
        self.recent = []  # last lines read, for diagnosing an abnormal exit
        self.proc = subprocess.Popen(
            [executable],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
            cwd=cwd or os.path.dirname(os.path.abspath(executable)) or None,
        )
        self._send("usi")
        self._wait_for("usiok")
        for opt in options or []:
            key, _, value = opt.partition("=")
            self._send(f"setoption name {key} value {value}")
        self._send("isready")
        self._wait_for("readyok")
        self._send("usinewgame")

    def _send(self, line):
        if self.verbose:
            print(f"  >{self.name}: {line}", flush=True)
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def _readline(self):
        line = self.proc.stdout.readline()
        if line == "":
            tail = "\n    ".join(self.recent[-8:])
            raise RuntimeError(
                f"USI engine {self.name} exited. last output:\n    {tail}")
        line = line.strip()
        self.recent.append(line)
        if self.verbose:
            print(f"  <{self.name}: {line}", flush=True)
        return line

    def _wait_for(self, token, timeout=60.0):
        deadline = time.time() + timeout
        while True:
            line = self._readline()
            if line.split(" ")[0] == token:
                return line
            if time.time() > deadline:
                raise RuntimeError(f"timeout waiting for {token!r} from {self.name}")

    def new_game(self):
        self._send("usinewgame")

    def bestmove(self, moves, byoyomi_ms):
        """Ask for a move given the USI move list so far. Returns a USI move,
        or 'resign' / 'win' (declaration) as the engine reported it."""
        pos = "position startpos" + (" moves " + " ".join(moves) if moves else "")
        self._send(pos)
        self._send(f"go byoyomi {int(byoyomi_ms)}")
        line = self._wait_for("bestmove", timeout=byoyomi_ms / 1000.0 + 60.0)
        return line.split(" ")[1]

    def close(self):
        try:
            self._send("quit")
            self.proc.stdin.flush()
        except Exception:
            pass
        self.proc.terminate()


class RestnetPlayer:
    """restnet console wrapped to use USI move strings."""

    def __init__(self, executable, conf, model, conf_str="", name=None):
        self.name = name or os.path.basename(model)
        self.engine = Engine(executable, conf, model, conf_str)

    def new_game(self):
        self.engine.send("clear_board")

    def bestmove(self, moves, is_black):
        """Generate a move for the side to move. `moves` is unused because the
        engine keeps its own board (updated by apply_move). Returns a USI move, or
        'resign' / 'terminal' (minizero reports a terminal position -- mate,
        stalemate, sennichite, cap -- as a 'PASS' reply to genmove)."""
        reply = self.engine.send(f"genmove {'b' if is_black else 'w'}")
        if reply.lower() == "resign":
            return "resign"
        if reply.upper() == "PASS":
            return "terminal"
        action_id = self.engine.last_action_id()
        if action_id is None:
            raise RuntimeError("no move found in game_string after genmove")
        return action_id_to_usi(action_id, is_black)

    def apply_move(self, usi_move, is_black):
        """Play the opponent's move on this engine's board."""
        action_id = usi_to_action_id(usi_move, is_black)
        self.engine.send(f"play {'b' if is_black else 'w'} {action_id}")

    def final_score(self):
        return float(self.engine.send("final_score") or 0.0)

    def close(self):
        self.engine.close()


class RestnetOpponent:
    """A second restnet model, driven through the same interface as the USI side.

    The USI side is stateless: it is given the whole move list each turn. This
    one keeps a board, so it replays the moves it has not applied yet before searching.
    """

    def __init__(self, player):
        self.player = player
        self.name = player.name
        self.seen = 0

    def new_game(self):
        self.player.new_game()
        self.seen = 0

    def bestmove(self, moves, byoyomi_ms):
        for i in range(self.seen, len(moves)):
            self.player.apply_move(moves[i], (i % 2) == 0)
        self.seen = len(moves)
        mv = self.player.bestmove(moves, (len(moves) % 2) == 0)
        if mv not in ("resign", "terminal"):
            self.seen += 1   # our own move is appended by play_game
        return mv

    def close(self):
        self.player.close()


class RandomOpponent:
    """Plays a legal move chosen uniformly at random, from minizero's own move list."""

    def __init__(self, conf, seed):
        import random
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "build", "shogi"))
        import env_py
        env_py.init(conf)
        self.env_py = env_py
        self.rng = random.Random(seed)
        self.name = "random"

    def new_game(self):
        pass

    def bestmove(self, moves, byoyomi_ms):
        env = self.env_py.Env()
        env.reset()
        for m in moves:
            env.act({a.to_console_string(): a for a in env.get_legal_actions()}[m])
        legal = env.get_legal_actions()
        if not legal:  # mated (or stalemated): nothing to play
            return "resign"
        return self.rng.choice(legal).to_console_string()

    def close(self):
        pass


def _adjudicate(restnet, restnet_is_black, n_moves):
    """Decide the result from restnet's board using minizero's own rules
    (final_score: >0 black won, <0 white won, 0 draw)."""
    score = restnet.final_score()
    if score == 0:
        return "D", n_moves
    black_won = score > 0
    return ("R" if black_won == restnet_is_black else "U"), n_moves


def play_game(restnet, usi, restnet_is_black, byoyomi_ms, max_moves=512, opening=()):
    """Play one game from the position after `opening` (USI moves from the start).
    Returns (result, n_moves, moves) with result in {'R','U','D'} for restnet win /
    usi win / draw, and moves the USI move list, the opening included."""
    restnet.new_game()
    usi.new_game()
    for i, m in enumerate(opening):
        restnet.apply_move(m, i % 2 == 0)

    moves = list(opening)
    is_black = len(moves) % 2 == 0
    result = None

    while len(moves) < max_moves:
        restnet_to_move = (is_black == restnet_is_black)

        if restnet_to_move:
            mv = restnet.bestmove(moves, is_black)
            if mv == "resign":
                result = "U"; break
            if mv == "terminal":  # restnet's board is already decided (mate/draw)
                result, _ = _adjudicate(restnet, restnet_is_black, len(moves)); break
            usi_side_move = mv
        else:
            mv = usi.bestmove(moves, byoyomi_ms)
            if mv == "resign":
                result = "R"; break
            if mv == "win":       # entering-king declaration by the USI engine
                result = "U"; break
            if mv == "terminal":  # a second restnet's board is already decided
                result, _ = _adjudicate(restnet, restnet_is_black, len(moves))
                break
            usi_side_move = mv
            restnet.apply_move(mv, is_black)

        moves.append(usi_side_move)
        is_black = not is_black

    if result is None:  # reached the move cap: capped games are drawn under training rules
        result, _ = _adjudicate(restnet, restnet_is_black, len(moves))
    return result, len(moves), moves


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--conf", required=True, help="restnet config .cfg")
    ap.add_argument("--model", required=True, help="restnet model .pt")
    ap.add_argument("--executable", default="build/shogi/restnet_shogi")
    ap.add_argument("--conf_str",
                    default="actor_select_action_by_count=true:"
                            "actor_select_action_by_softmax_count=false:"
                            "actor_use_dirichlet_noise=false",
                    help="extra conf_str for restnet. Default = greedy play (pick "
                         "the most-visited move), softmax sampling and Dirichlet "
                         "noise off -- restnet's strongest play, matching the "
                         "self-play Elo setup. Without this restnet samples moves "
                         "at temperature 1 and plays far below its strength.")
    ap.add_argument("--usi-engine", default="",
                    help="path to the USI engine; leave out when --opponent-model is given")
    ap.add_argument("--opponent-model", default="",
                    help="play a second restnet model instead of a USI engine")
    ap.add_argument("--random-opponent", action="store_true",
                    help="play against uniformly random legal moves")
    ap.add_argument("--seed", type=int, default=0, help="seed for --random-opponent")
    ap.add_argument("--opponent-conf", default="",
                    help="config for --opponent-model (default: --conf). The network "
                         "shape comes from the model file, so one config serves both")
    ap.add_argument("--usi-option", action="append", default=[],
                    help="USI setoption, e.g. --usi-option Threads=1 (repeatable)")
    ap.add_argument("--usi-cwd", default="", help="working directory for the USI engine")
    ap.add_argument("--games", type=int, default=10)
    ap.add_argument("--time-per-move", type=float, default=1.0,
                    help="seconds per move for both sides (AZ paper: 1s for the "
                         "training Elo tournament)")
    ap.add_argument("--restnet-sim-cap", type=int, default=8000,
                    help="max MCTS simulations restnet may run inside the per-move "
                         "time limit. Needed because think_time_limit only STOPS the "
                         "search early -- the search still ends at actor_num_simulation "
                         "first (64 by default, ~0.1s), so it must be raised so that the "
                         "time limit ends the search. Raise if restnet finishes before the time; "
                         "bounded by tree-pool RAM = (cap+1) x tree_max_children nodes.")
    ap.add_argument("--out", default="", help="write the result summary here")
    ap.add_argument("--usi-byoyomi", type=float, default=0.0,
                    help="seconds per move for the USI engine (default: --time-per-move). "
                         "Set it when restnet runs a fixed number of simulations "
                         "(--time-per-move 0) and NodesLimit stops the engine")
    ap.add_argument("--openings", default="",
                    help="starting positions (scripts/make_openings.py): each is played "
                         "twice with colours swapped, cycling through the openings")
    ap.add_argument("--record-dir", default="",
                    help="save each game's moves here as a USI record "
                         "(startpos moves ...), loadable in ShogiHome for review")
    ap.add_argument("--verbose", action="store_true",
                    help="print every USI line sent/received (for debugging)")
    args = ap.parse_args()

    if args.record_dir:
        os.makedirs(args.record_dir, exist_ok=True)

    if not os.path.isfile(args.model):
        sys.exit(f"model not found: {args.model}")

    # match restnet's thinking time to the USI engine's. Raise num_simulation to
    # the cap so the time limit (not the 64-sim default) ends the search.
    conf_str = args.conf_str
    if args.time_per_move > 0:
        extra = (f"actor_mcts_think_time_limit={args.time_per_move}:"
                 f"actor_num_simulation={args.restnet_sim_cap}")
        conf_str = (conf_str + ":" if conf_str else "") + extra

    restnet = RestnetPlayer(args.executable, args.conf, args.model, conf_str)
    if args.random_opponent:
        usi = RandomOpponent(args.conf, args.seed)
    elif args.opponent_model:
        usi = RestnetOpponent(RestnetPlayer(args.executable,
                                            args.opponent_conf or args.conf,
                                            args.opponent_model, conf_str))
    elif args.usi_engine:
        usi = UsiEngine(args.usi_engine, args.usi_option, args.usi_cwd or None,
                        verbose=args.verbose)
    else:
        sys.exit("give --usi-engine, --opponent-model or --random-opponent")

    byoyomi_ms = 1000 * (args.usi_byoyomi or args.time_per_move)
    openings = []
    if args.openings:
        by_name = {}
        for row in open(args.openings):
            name, _, _, moves = row.rstrip("\n").split("\t")
            by_name.setdefault(name, []).append(moves.split())
        names = list(by_name)  # cycle through the openings: one of each, then the next of each
        openings = [(n, by_name[n][k]) for k in range(max(map(len, by_name.values())))
                    for n in names if k < len(by_name[n])]

    wins = draws = losses = 0
    lines = []
    t0 = time.time()
    try:
        for g in range(args.games):
            restnet_is_black = (g % 2 == 0)
            name, opening = openings[g // 2] if openings else ("startpos", [])
            t1 = time.time()
            result, n_moves, game_moves = play_game(restnet, usi, restnet_is_black, byoyomi_ms,
                                                    opening=opening)
            if result == "R":
                wins += 1
            elif result == "U":
                losses += 1
            else:
                draws += 1
            tag = 'win ' if result == 'R' else 'loss' if result == 'U' else 'draw'
            line = (f"game {g}: {tag}  moves={n_moves}  {time.time()-t1:.0f}s"
                    f"  [restnet={'black' if restnet_is_black else 'white'}]  opening={name}")
            print(line, flush=True)
            lines.append(line)
            if args.record_dir:
                color = "black" if restnet_is_black else "white"
                path = os.path.join(args.record_dir, f"game{g}_restnet-{color}_{tag.strip()}.usi")
                with open(path, "w") as f:
                    f.write(f"# restnet={color} result={tag.strip()} moves={n_moves} opening={name}\n")
                    f.write("startpos moves " + " ".join(game_moves) + "\n")
    finally:
        restnet.close()
        usi.close()

    total = wins + draws + losses
    score = wins + 0.5 * draws
    summary = (
        f"\n=== {restnet.name} vs {usi.name} ({args.time_per_move}s/move) ===\n"
        f"games={total}  W-D-L = {wins}-{draws}-{losses}"
        f"  score={score}/{total} ({100*score/max(total,1):.1f}%)\n"
        f"total time: {(time.time()-t0)/60:.1f} min\n"
    )
    print(summary, flush=True)
    if args.out:
        with open(args.out, "w") as f:
            f.write("\n".join(lines) + "\n" + summary)


if __name__ == "__main__":
    main()
