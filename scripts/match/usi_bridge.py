#!/usr/bin/env python3
"""
The referee of shogi matches: the job that gogui-twogtp does for the other games.

gogui-twogtp checks every move on a Go board, so it rejects shogi moves. This
script takes the same options and writes the same files, so that MiniZero's
fight-eval.sh and self-eval.sh, the ResTNet authors' playing-performance-go.sh
and minizero/tools/eval.py work for shogi as they do for Go:

  PREFIX.dat      one line per finished game (the table of gogui-twogtp)
  PREFIX-N.sgf    the record of game N, in MiniZero's format (as in self-play)
  PREFIX.lock     exists while the games are played

A program is a command line, as for gogui-twogtp. Both programs are MiniZero
consoles, except that -white-usi makes the -white program a USI engine
(YaneuraOu, AobaZero, ...). How a console searches comes only from its own
command (its cfg and -conf_str), as for the other games. Both kinds of program
write the moves as USI strings ('7g7f'), so the moves are passed on as they are.

Usage (inside the container, from /workspace):
    python3 scripts/match/usi_bridge.py -black "CMD" -white "CMD" -games N -sgffile PREFIX \\
        [-alternate] [-threads N] [-openings FILE] [-white-usi] [-usi-option NAME=VALUE]... [-usi-byoyomi MS] [-verbose]
"""

import argparse
import os
import queue
import re
import shlex
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time

COLUMNS = ["GAME", "RES_B", "RES_W", "RES_R", "ALT", "DUP", "LEN", "TIME_B", "TIME_W", "CPU_B", "CPU_W", "ERR", "ERR_MSG"]


class Console:
    """A MiniZero console started from its command line, driven by its GTP-like commands."""

    def __init__(self, command, verbose=False):
        self.command = command
        self.name = "console"
        self.verbose = verbose
        self.quiet = False   # True once a search printed nothing (program_quiet=true)
        self.searches = queue.Queue()
        self.proc = subprocess.Popen(shlex.split(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, bufsize=1)
        # The console prints its whole config before it reads commands; the reply
        # framing ("=" or "?") is found by scanning, so that output is skipped.
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stderr(self):
        """Read stderr all the time (a full pipe would stop the console). After each search
        the console writes the root node, whose count is the number of simulations plus the
        root's own visit (zero_actor.cpp:177, mcts.cpp:66-73), then the time (console.cpp:182)."""
        count = None
        for line in self.proc.stderr:
            root = re.search(r"root node info: .*count = ([\d.]+)", line)
            if root:
                count = float(root.group(1))
            spent = re.search(r"Spent Time = ([\d.]+)", line)
            if spent:
                self.searches.put((None if count is None else int(count) - 1, float(spent.group(1))))
                count = None

    def last_search(self):
        """(simulations, seconds) of the search that just replied; None, None when the console is quiet."""
        if not self.quiet:
            try:
                return self.searches.get(timeout=10)
            except queue.Empty:
                self.quiet = True
        return None, None

    def send(self, cmd):
        """Send one command and return the reply text (without the '=')."""
        if self.verbose:
            print(f"  >{self.name}: {cmd}", flush=True)
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()
        lines, status = [], None
        while True:
            line = self.proc.stdout.readline()
            if line == "":
                raise RuntimeError(f"console exited on command: {cmd}")
            line = line.rstrip("\n")
            if status is None:
                if line.startswith("=") or line.startswith("?"):
                    status = line[0]
                    lines.append(line[1:].strip())
            elif line == "":
                break
            else:
                lines.append(line)
        reply = "\n".join(lines).strip()
        if self.verbose:
            print(f"  <{self.name}: {reply[:200]}", flush=True)
        if status == "?":
            raise RuntimeError(f"console replied an error to {cmd!r}: {reply}")
        return reply

    def new_game(self):
        self.send("clear_board")

    def play(self, move, color):
        self.send(f"play {color} {move}")

    def think(self, moves, color):
        """The console's move for `color`: a USI move, 'resign', or 'terminal' (PASS: the
        position is already over). reg_genmove searches like genmove but does not play the
        move, so a resigning console's board does not get the move it chose (console.cpp:33,
        181-183); the referee plays every move on both boards."""
        reply = self.send(f"reg_genmove {color}")
        if reply.lower() == "resign":
            return "resign"
        if reply.upper() == "PASS":
            return "terminal"
        return reply

    def close(self):
        try:
            self.proc.stdin.write("quit\n")
            self.proc.stdin.flush()
        except Exception:
            pass
        self.proc.terminate()


class UsiEngine:
    """A USI engine started from its command line: handshake, position/go, bestmove."""

    def __init__(self, command, options, byoyomi_ms, verbose=False):
        self.command = command
        args = shlex.split(command)
        self.name = os.path.basename(args[0])
        self.byoyomi_ms = byoyomi_ms
        self.verbose = verbose
        self.recent = []  # the last lines read, for an abnormal exit
        # the engine runs in its own folder, where YaneuraOu finds its EvalDir
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, bufsize=1,
                                     cwd=os.path.dirname(os.path.abspath(args[0])) or None)
        self._send("usi")
        self._wait_for("usiok")
        for opt in options:
            key, _, value = opt.partition("=")
            self._send(f"setoption name {key} value {value}")
        # isready comes with each game, in new_game

    def _send(self, line):
        if self.verbose:
            print(f"  >{self.name}: {line}", flush=True)
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def _readline(self):
        line = self.proc.stdout.readline()
        if line == "":
            tail = "\n    ".join(self.recent)
            raise RuntimeError(f"USI engine {self.name} exited. last output:\n    {tail}")
        line = line.strip()
        self.recent = (self.recent + [line])[-8:]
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
        # isready before every game, as the shogi GUIs do: YaneuraOu clears its hash and
        # search state there, and its usinewgame does nothing (engine.h, usi.cpp isready)
        self._send("isready")
        self._wait_for("readyok")
        self._send("usinewgame")

    def play(self, move, color):
        pass   # the engine gets the whole move list with each position command

    def think(self, moves, color):
        """A USI move, or 'resign' / 'win' (an entering-king declaration) as the engine said."""
        self._send("position startpos" + (" moves " + " ".join(moves) if moves else ""))
        self._send(f"go byoyomi {int(self.byoyomi_ms)}")
        line = self._wait_for("bestmove", timeout=self.byoyomi_ms / 1000.0 + 60.0)
        return line.split(" ")[1]

    def close(self):
        try:
            self._send("quit")
        except Exception:
            pass
        self.proc.terminate()


def read_openings(path):
    """The starting positions of scripts/match/make_openings.py (name, source, plies, USI moves),
    ordered one of each name, then the next of each name."""
    by_name = {}
    for row in open(path):
        name, _, _, moves = row.rstrip("\n").split("\t")
        by_name.setdefault(name, []).append(moves.split())
    names = list(by_name)
    return [(n, by_name[n][k]) for k in range(max(map(len, by_name.values())))
            for n in names if k < len(by_name[n])]


# the ends by the rules (shogi.cpp:191-280); a game that is not over has RR[resign] (shogi.h:413)
END_REASONS = ("mate", "stalemate", "sennichite", "perpetual_check", "declaration", "cap")


def ended(judge):
    """(reason, RE) when the judge's board is over by the rules, else None. The move cap
    (env_shogi_max_moves of the console's cfg) is one of these ends."""
    record = judge.send("game_string")
    reason = re.search(r"RR\[([^\]]*)\]", record)
    if reason and reason.group(1) in END_REASONS:
        return reason.group(1), "%.6f" % float(re.search(r"RE\[([^\]]*)\]", record).group(1))
    return None


def play_game(black, white, judge, opening, searches):
    """One game from the position after `opening`. Returns (result, reason, moves, seconds):
    result from Black's side as eval.py reads it (1.000000, -1.000000, 0.000000). Appends
    (ply, colour, program, simulations, seconds) of every console move to `searches`."""
    players = {"b": black, "w": white}
    for p in (black, white):
        p.new_game()
    moves = []
    for i, m in enumerate(opening):
        for p in (black, white):
            p.play(m, "bw"[i % 2])
        moves.append(m)
    seconds = {"b": 0.0, "w": 0.0}
    while True:
        end = ended(judge)   # before every move, so no program is asked to move after the end
        if end:
            return end[1], end[0], moves, seconds
        color = "bw"[len(moves) % 2]
        start = time.time()
        move = players[color].think(moves, color)
        seconds[color] += time.time() - start
        if isinstance(players[color], Console) and move != "terminal":
            searches.append((len(moves), color, players[color].name) + players[color].last_search())
        if move in ("resign", "win"):
            # the other side wins a resignation; the engine wins its own declaration
            black_wins = (move == "win") == (color == "b")
            return ("1.000000" if black_wins else "-1.000000"), ("resign" if move == "resign" else "declaration"), \
                moves, seconds
        if move == "terminal":
            raise RuntimeError(f"the {color} console says the game is over, the judge's board does not")
        for p in (black, white):
            p.play(move, color)
        moves.append(move)


class Match:
    """The games of one pairing and the files gogui-twogtp writes for it."""

    def __init__(self, args):
        self.args = args
        self.dat = args.sgffile + ".dat"
        self.search_file = args.sgffile + "-search.tsv"
        self.rows = {}      # game number -> row (list of strings)
        self.records = {}   # game number -> action ids, to find duplicate games
        if os.path.exists(self.dat):
            for line in open(self.dat).read().split("ERR_MSG\n", 1)[1].splitlines():
                row = line.split("\t")
                g = int(row[0])
                self.rows[g] = row
                sgf = self._sgf(g) if os.path.exists(self._sgf(g)) else self._sgf(g) + ".wait"
                self.records[g] = self._ids(open(sgf).read())

    def _sgf(self, g):
        return f"{self.args.sgffile}-{g}.sgf"

    @staticmethod
    def _ids(record):
        return re.findall(r";[BW]\[(\d+)\]", record)

    def header(self):
        a = self.args
        return "".join([
            "# Black: console\n", f"# BlackCommand: {a.black}\n",
            f"# Date: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n", f"# Host: {socket.gethostname()}\n",
            f"# Openings: {a.openings or '-'}\n", "# Referee: scripts/match/usi_bridge.py\n",
            f"# White: {'usi' if a.white_usi else 'console'}\n", f"# WhiteCommand: {a.white}\n",
            "#\n", "#" + "\t".join(COLUMNS) + "\n",
        ])

    def add(self, g, result, reason, moves, seconds, record, searches):
        """Write the row of game g (the .dat is written whole after each game), then its
        searches and its record."""
        ids = self._ids(record)
        dup = next((str(h) for h, r in sorted(self.records.items()) if r == ids), "-")
        alt = g % 2 if self.args.alternate else 0
        self.rows[g] = [str(g), result, result, reason, str(alt), dup, str(len(moves)),
                        f"{seconds['b']:.1f}", f"{seconds['w']:.1f}", "0", "0", "0", ""]
        self.records[g] = ids
        with open(self.dat + ".tmp", "w") as f:
            f.write(self.header())
            for h in sorted(self.rows):
                f.write("\t".join(self.rows[h]) + "\n")
        os.replace(self.dat + ".tmp", self.dat)
        new = not os.path.exists(self.search_file)
        with open(self.search_file, "a") as f:
            if new:
                f.write("game\tply\tcolour\tprogram\tsimulations\tseconds\n")
            for s in searches:
                f.write("\t".join([str(g)] + ["-" if v is None else str(v) for v in s]) + "\n")
        # fight-eval.sh and self-eval.sh skip a pairing once the last game's record exists,
        # so that record waits until every other game is in the .dat
        with open(self._sgf(g) + (".wait" if g == self.args.games - 1 else ""), "w") as f:
            f.write(record + "\n")
        self.release_last()

    def release_last(self):
        last = self._sgf(self.args.games - 1)
        if all(g in self.rows for g in range(self.args.games)) and os.path.exists(last + ".wait"):
            os.replace(last + ".wait", last)


def start(args):
    """The two programs and the console whose board decides the result."""
    black = Console(args.black, args.verbose)
    white = UsiEngine(args.white, args.usi_option, args.usi_byoyomi, args.verbose) if args.white_usi \
        else Console(args.white, args.verbose)
    black.name, white.name = "black", "white"
    return black, white


def main():
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("-black", required=True, help="command of the first program (a MiniZero console)")
    ap.add_argument("-white", required=True, help="command of the second program")
    ap.add_argument("-games", type=int, required=True)
    ap.add_argument("-sgffile", required=True, help="PREFIX of PREFIX.dat, PREFIX-N.sgf and PREFIX.lock")
    ap.add_argument("-alternate", action="store_true", help="the programs change colours every game")
    ap.add_argument("-auto", action="store_true", help="accepted as for gogui-twogtp")
    ap.add_argument("-size", help="accepted as for gogui-twogtp; the board is 9x9")
    ap.add_argument("-komi", help="accepted as for gogui-twogtp; shogi has no komi")
    ap.add_argument("-threads", type=int, default=1, help="games played at the same time, each with its own programs")
    ap.add_argument("-openings", default="", help="starting positions (scripts/match/make_openings.py), each played "
                    "twice with -alternate, cycling through the opening names and starting again after the last")
    ap.add_argument("-white-usi", action="store_true", help="the -white program is a USI engine")
    ap.add_argument("-usi-option", action="append", default=[], help="setoption of the USI engine, NAME=VALUE")
    ap.add_argument("-usi-byoyomi", type=float, default=0, help="milliseconds per move of the USI engine (go byoyomi)")
    ap.add_argument("-verbose", action="store_true", help="print every command and reply")
    args = ap.parse_args()
    if args.white_usi and args.usi_byoyomi <= 0:
        sys.exit("give -usi-byoyomi with -white-usi")

    lock = args.sgffile + ".lock"
    try:
        open(lock, "x").close()
    except FileExistsError:
        sys.exit(f"{lock} exists: another referee writes these files, or one stopped before it removed it")
    openings = read_openings(args.openings) if args.openings else []
    match = Match(args)
    todo = [g for g in range(args.games) if g not in match.rows]
    shared = threading.Lock()   # todo, match, failed and the output
    failed = []
    running = []                # the programs of every worker, closed at the end
    t0 = time.time()

    def worker():
        """Play games until none is left, each worker with its own two programs (gogui-twogtp
        -threads); the game number alone decides colours and opening, not the worker."""
        programs = None
        while True:
            with shared:
                if not todo:
                    return
                g = todo.pop(0)
            try:
                if programs is None:
                    programs = start(args)
                    with shared:
                        running.append(programs)
                p1, p2 = programs
                black, white = (p2, p1) if args.alternate and g % 2 else (p1, p2)
                # with -alternate both colours of an opening come one after the other
                name, opening = openings[(g // 2 if args.alternate else g) % len(openings)] if openings else ("startpos", [])
                searches = []
                result, reason, moves, seconds = play_game(black, white, p1, opening, searches)
                # the console writes RE[0] and RR[resign] for a game that is not over by the
                # rules (base_env.h:222, shogi.h:413), so a resignation gets its result here
                record = re.sub(r"RE\[[^\]]*\]", f"RE[{result}]", p1.send("game_string"), count=1)
                record = re.sub(r"RR\[[^\]]*\]", f"RR[{reason}]", record, count=1)
            except Exception as e:
                with shared:
                    print(f"game {g}: failed: {e}", flush=True)
                    failed.append(g)
                    if programs in running:
                        running.remove(programs)
                for p in programs or ():
                    p.close()
                programs = None
                continue
            with shared:
                match.add(g, result, reason, moves, seconds, record, searches)
                print(f"game {g}: RES_B={result} {reason} moves={len(moves)} opening={name} "
                      f"[black program plays {'white' if black is p2 else 'black'}]", flush=True)

    # quick-run's cleanup sends SIGTERM inside the container (quick-run.sh:313-326): stop like
    # Ctrl-C, so that the lock goes and the summary is written. A docker kill from the host
    # (quick-run.sh:296-305) cannot be caught; its lock has to be removed by hand.
    def stop(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        workers = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, min(args.threads, len(todo))))]
        for w in workers:
            w.start()
        for w in workers:
            while w.is_alive():
                w.join(0.5)   # a short wait, so that a signal is handled at once
        match.release_last()
    finally:
        with shared:
            todo.clear()   # no worker starts another game
        for programs in list(running):
            for p in programs:
                try:
                    p.close()   # quick-run may have stopped the programs already
                except Exception:
                    pass
        os.remove(lock)
        summary(args, match, failed, t0)
    sys.exit(1 if failed else 0)


def summary(args, match, failed, t0):
    wins = draws = 0
    for g, row in match.rows.items():
        p1_black = row[4] == "0"
        wins += row[1] == ("1.000000" if p1_black else "-1.000000")
        draws += row[1] == "0.000000"
    total = len(match.rows)
    print(f"\n=== {args.sgffile}: games={total}/{args.games} failed={len(failed)}  black program W-D-L = "
          f"{wins}-{draws}-{total - wins - draws}  score={(wins + draws / 2) / max(total, 1):.3f}  "
          f"time {(time.time() - t0) / 60:.1f} min ===", flush=True)
    if os.path.exists(match.search_file):
        sims = {}
        for row in list(open(match.search_file))[1:]:
            _, _, _, program, n, _ = row.rstrip("\n").split("\t")
            if n != "-":
                sims.setdefault(program, []).append(int(n))
        for program, n in sorted(sims.items()):
            print(f"simulations per move, {program} program: mean {statistics.mean(n):.0f}, "
                  f"SD {statistics.pstdev(n):.0f}, min {min(n)}, max {max(n)} ({len(n)} moves)", flush=True)


if __name__ == "__main__":
    main()
