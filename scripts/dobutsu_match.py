"""Games of a dobutsu player against the perfect player of Tanaka's complete analysis
(the plan: "Measure" in /home/rin/.claude/plans/generic-tickling-axolotl.md).

Inside the container, from /workspace:
  PYTHONPATH=build/dobutsu python3 scripts/dobutsu_match.py positions RECORDS N SEED ORIENTS OUT
      N states drawn with SEED from RECORDS (scripts/dobutsu_all.cc sample) that are not finished and a
      win or a draw for the side to move; one line for each orientation in ORIENTS (0,2 = both colours)
  PYTHONPATH=build/dobutsu python3 scripts/dobutsu_match.py play POSITIONS PLAYER LIMIT OUT [--cfg CFG] [--seed S]
      PLAYER plays the side to move of every start position, the perfect player the other side.
      PLAYER: a weight file that the console searches with CFG; random (needs --seed); policy:WEIGHT
      (the legal move with the highest policy, no search). LIMIT: plies.
  PYTHONPATH=build/dobutsu python3 scripts/dobutsu_match.py check RECORDS
      the checks without a GPU (the plan: "Checks before use", "Match code, no GPU")
  python3 scripts/dobutsu_match.py summary OUT [OUT2]
"""
import hashlib
import random
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
TABLEBASE = Path("data/dobutsu_tablebase/dobutsu")
CODE = {"C": 1, "E": 2, "G": 3, "H": 4, "L": 5}   # Tanaka's piece codes (dobutsu.h:56-62)
SEARCH = "actor_use_gumbel_noise=false:actor_select_action_by_count=true:actor_select_action_by_softmax_count=false"
SCORE = ("score = (games from a win start that the player wins + games from a draw start that end without "
         "the player making its theoretical value worse) / all games")
COLUMNS = ["start", "index", "orient", "value", "count", "colour", "plies", "player_moves", "first_worse",
           "end", "result", "success", "seconds", "actions"]


class Table:
    """allstates.dat (the sorted keys), winLoss.dat and winLossCount.dat, memory-mapped."""

    def __init__(self, folder=TABLEBASE):
        self.keys = np.memmap(folder / "allstates.dat", dtype="<u8", mode="r")
        self.values = np.memmap(folder / "winLoss.dat", dtype="i1", mode="r")
        self.counts = np.memmap(folder / "winLossCount.dat", dtype="u1", mode="r")
        assert len(self.keys) == len(self.values) == len(self.counts)

    def find(self, key):
        key = np.uint64(key)   # a Python int above 2**63 would be compared as a float
        i = int(np.searchsorted(self.keys, key))
        return i if i < len(self.keys) and self.keys[i] == key else -1

    def look(self, env):
        """(index, value, count) for the side to move; (-1, None, None) if the position is not in the table."""
        i = self.find(key_of(env.to_string()))
        return (i, int(self.values[i]), int(self.counts[i])) if i >= 0 else (-1, None, None)


def pack(board, stands):
    return sum((p & 15) << (4 * i) for i, p in enumerate(board)) + sum(n << (48 + 2 * j) for j, n in enumerate(stands))


def key_of(text):
    """Tanaka's key of our position (State::normalize, dobutsu.h:356-368). Our row r, column c is his
    board[x * 4 + y] with x = 2 - c, y = r; his stands[ptype - 1] are chick, elephant, giraffe, black first."""
    lines = text.splitlines()
    board = [0] * 12
    for y, line in enumerate(lines[2:6]):
        for c, ch in enumerate(line.split()[1:]):
            if ch != ".":
                board[(2 - c) * 4 + y] = CODE[ch.upper()] * (1 if ch.isupper() else -1)
    hand = {line[0]: line.split(":")[1].strip() for line in lines if line[1:7] == " hand:"}
    stands = [hand[side].count(p) for side in "BW" for p in "CEG"]
    if lines[-1].endswith("W"):   # rotateChangeTurn (dobutsu.h:305-317)
        board = [-board[(2 - x) * 4 + 3 - y] for x in range(3) for y in range(4)]
        stands = stands[3:] + stands[:3]
    flipped = [board[(2 - x) * 4 + y] for x in range(3) for y in range(4)]   # flip (dobutsu.h:328-334)
    return min(pack(board, stands), pack(flipped, stands))


def rows_of(text):
    return [line.split()[1:] for line in text.splitlines()[2:6]]


def takes_lion(text, move, black):
    """True if our move string (b2b3; drops are C*b2) takes the opponent's lion."""
    return move[1] != "*" and rows_of(text)[4 - int(move[3])][ord(move[2]) - ord("a")] == ("l" if black else "L")


def by_id(env):
    return sorted(env.get_legal_actions(), key=lambda a: a.get_action_id())


def is_black(env):
    return env.get_turn() == env_py.Player.player_1


def perfect_move(table, env):
    """The move of scripts/dobutsu_all.cc make(): take the lion if possible; otherwise win in the fewest
    plies, lose in the most, or keep the draw. Among equal moves the smallest action id (ids are in the
    mover's frame, so the rule picks the same move in both colours)."""
    text, black, sfen, best = env.to_string(), is_black(env), sfen_of(env), None
    legal = by_id(env)
    for a in legal:   # first, because the other moves of such a position can leave the table
        if takes_lion(text, a.to_console_string(), black):
            return a
    for a in legal:
        nxt = env_py.Env()   # the position after the move, without the history: enough for the table
        assert nxt.set_from_sfen(sfen)
        nxt.act(a)
        i, v, c = table.look(nxt)
        if i < 0:
            raise RuntimeError("a move of the perfect player leaves the table: " + sfen_of(env))
        rank = (v, c if v == -1 else -c if v == 1 else 0)   # v is the opponent's value: -1 is our win
        if best is None or rank < best[0]:
            best = (rank, a)
    return best[1]


def end_of(env):
    """How the engine ended the game: capture, try or repetition."""
    board = sum(rows_of(env.to_string()), [])
    if "L" not in board or "l" not in board:
        return "capture"
    return "repetition" if env.get_eval_score(False) == 0 else "try"


class Console:
    """A network searched by the console with the plan's "Model" row (scripts/shogi_eval.py Engine)."""

    def __init__(self, weight, cfg, exe):
        from shogi_eval import Engine
        self.engine = Engine(exe, cfg, weight, SEARCH)
        keys = ["nn_file_name", "actor_num_simulation", "actor_use_gumbel", "actor_use_gumbel_noise", "actor_gumbel_sample_size",
                "actor_select_action_by_count", "actor_select_action_by_softmax_count", "actor_use_dirichlet_noise", "actor_resign_threshold"]
        reply = self.engine.send("get_conf_str " + ":".join(keys))   # the console answers key=value and its description, line by line
        self.conf_str = ":".join(line.split(" #")[0].strip() for line in reply.splitlines() if "=" in line and not line.startswith("#"))

    def start(self, sfen):
        self.engine.send("load_sfen " + sfen)

    def move(self, env):
        reply = self.engine.send("genmove " + ("b" if is_black(env) else "w"))
        for a in env.get_legal_actions():
            if a.to_console_string() == reply:
                return a
        raise RuntimeError("the console answered %r, not a legal move" % reply)

    def tell(self, env, action):
        self.engine.send("play %s %s" % ("b" if is_black(env) else "w", action.to_console_string()))

    def same_board(self, env):
        board = self.engine.send("showboard")
        if board != env.to_string().strip():
            raise RuntimeError("the console's board differs from the referee's:\n%s\n%s" % (board, env.to_string()))


class Random:
    def __init__(self, seed):
        self.rng = random.Random(seed)

    def move(self, env):
        return self.rng.choice(by_id(env))


class Policy:
    """The legal move with the highest policy of the TorchScript model on env.get_features(), no search."""

    def __init__(self, weight):
        import torch
        self.torch = torch
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        self.net = torch.jit.load(weight, map_location=self.device).eval()

    def move(self, env):
        x = self.torch.tensor(env.get_features(), device=self.device).view(1, -1, 4, 3)
        with self.torch.no_grad():
            p = self.net(x)["policy"][0].float().cpu().numpy()
        return max(by_id(env), key=lambda a: p[a.get_action_id()])   # max keeps the first: the smallest id


def play_game(table, sfen, player, limit):
    """One game; the player moves first. End rules of the plan, in this order after every move: (1) the engine
    ends the game; (2) the player's move made the player's theoretical value worse; (3) the position after
    the player's move is not in the table; (4) the move limit."""
    env = env_py.Env()
    assert env.set_from_sfen(sfen)
    getattr(player, "start", lambda s: None)(sfen)
    me = env.get_turn()
    value = start_value = table.look(env)[1]
    actions, first_worse, moves, end = [], "-", 0, None
    while end is None:
        if env.is_terminal():
            end = end_of(env)
            break
        if len(actions) >= limit:
            end = "limit"
            break
        mine = env.get_turn() == me
        a = player.move(env) if mine else perfect_move(table, env)
        if not mine:
            getattr(player, "tell", lambda e, x: None)(env, a)
        env.act(a)
        actions.append(a.get_action_id())
        getattr(player, "same_board", lambda e: None)(env)
        if mine:
            moves += 1
            if not env.is_terminal():
                i, v, _ = table.look(env)
                if i < 0:
                    end = "missing"
                elif -v < value:
                    first_worse, end = moves, "worse"
    score = env.get_eval_score(False) * (1 if me == env_py.Player.player_1 else -1)
    result = {1: "win", 0: "draw", -1: "loss"}[int(score)] if end in ("capture", "try", "repetition") else "-"
    success = result == "win" if start_value == 1 else end in ("repetition", "limit") or result == "win"
    return dict(plies=len(actions), player_moves=moves, first_worse=first_worse, end=end, result=result,
                success=int(success), actions=",".join(map(str, actions)))


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_tsv(path):
    lines = [line.rstrip("\n").split("\t") for line in open(path) if not line.startswith("#")]
    return [dict(zip(lines[0], r)) for r in lines[1:]]


def positions(records, n, seed, orients, out):
    from dobutsu_all_agreement import RECORD
    r = np.fromfile(records, dtype=RECORD)
    o = r[r["orient"] == 0]
    ok = o[(o["value"] >= 0) & ~((o["count"] == 0) & (o["value"] != 0))]
    chosen = np.random.default_rng(seed).choice(ok["index"], n, replace=False)
    with open(out, "x") as f:
        f.write("# %d of the %d states in %s (sha256 %s) that are not finished and a win or a draw for the side "
                "to move, drawn with numpy default_rng(%d); orientations %s\n" % (n, len(ok), records, sha256(records), seed, orients))
        f.write("start\tindex\torient\tvalue\tcount\tsfen\n")
        k = 0
        for index in chosen:
            for orient in map(int, orients.split(",")):
                rec = r[(r["index"] == index) & (r["orient"] == orient)]
                f.write("%d\t%d\t%d\t%d\t%d\t%s\n" % (k, index, orient, rec["value"][0], rec["count"][0], sfen_of_record(rec)))
                k += 1


def play(pos_path, who, limit, out, cfg=None, seed=None, exe="build/dobutsu/restnet_dobutsu"):
    table = Table()
    if who == "random":
        player = Random(int(seed))
    elif who.startswith("policy:"):
        player = Policy(who[7:])
    else:
        player = Console(who, cfg, exe)
    starts = read_tsv(pos_path)
    with open(out, "x") as f:
        f.write("# player %s; cfg %s; limit %d plies; seed of the random player %s; positions %s (sha256 %s)\n"
                % (who, cfg, limit, seed, pos_path, sha256(pos_path)))
        f.write("# conf_str %s\n" % getattr(player, "conf_str", "-"))
        f.write("# sha256 restnet_dobutsu %s, env_py %s\n" % (sha256(exe) if Path(exe).exists() else "-", sha256(env_py.__file__)))
        f.write("# %s\n" % SCORE)
        f.write("\t".join(COLUMNS) + "\n")
        for s in starts:
            t = time.time()
            g = play_game(table, s["sfen"], player, limit)
            g.update(s, colour="b" if s["sfen"].split()[1] == "b" else "w", seconds="%.2f" % (time.time() - t))
            f.write("\t".join(str(g[c]) for c in COLUMNS) + "\n")
            f.flush()


def summary(paths):
    files = [read_tsv(p) for p in paths]
    for p, g in zip(paths, files):
        print("%s: %d games" % (p, len(g)))
        print("  %s" % SCORE)
        for name, part in (("all", g), ("win starts", [x for x in g if x["value"] == "1"]), ("draw starts", [x for x in g if x["value"] == "0"])):
            if part:
                print("  %-11s score %d / %d = %.3f" % (name, sum(int(x["success"]) for x in part), len(part), np.mean([int(x["success"]) for x in part])))
        ends = {}
        for x in g:
            ends[x["end"]] = ends.get(x["end"], 0) + 1
        print("  ends %s; plies mean %.1f, max %d; seconds per game mean %.2f, total %.0f" % (
            ends, np.mean([int(x["plies"]) for x in g]), max(int(x["plies"]) for x in g),
            np.mean([float(x["seconds"]) for x in g]), sum(float(x["seconds"]) for x in g)))
        colours = {}
        for x in g:
            colours.setdefault(x["index"], {})[x["colour"]] = x["success"]
        both = [c for c in colours.values() if len(c) == 2]
        if both:
            print("  both colours of %d states: the two colours give different results on %d (%.3f)" % (
                len(both), sum(c["b"] != c["w"] for c in both), np.mean([c["b"] != c["w"] for c in both])))
    if len(files) == 2:
        a, b = ({x["start"]: x for x in g} for g in files)
        same = [k for k in a if k in b]
        print("%d start positions in both files: different results on %d (%.3f); identical records %d" % (
            len(same), sum(a[k]["success"] != b[k]["success"] for k in same),
            np.mean([a[k]["success"] != b[k]["success"] for k in same]), sum(a[k]["actions"] == b[k]["actions"] for k in same)))


def check(records):
    """The plan's "Match code, no GPU" checks on the win and draw starts (orientation 0) of RECORDS."""
    from dobutsu_all_agreement import RECORD
    import dobutsu_viewer as V
    table = Table()
    r = np.fromfile(records, dtype=RECORD)
    starts = r[(r["value"] >= 0) & ~((r["count"] == 0) & (r["value"] != 0))]
    fails = []

    # every start position, in all four orientations, is found at its table index
    wrong = 0
    for k in range(len(starts)):
        env = env_py.Env()
        assert env.set_from_sfen(sfen_of_record(starts[k:k + 1]))
        wrong += table.look(env)[0] != int(starts["index"][k])
    print("lookup: %d start records (4 orientations), %d at the wrong index" % (len(starts), wrong))
    fails += ["lookup"] if wrong else []

    o0 = starts[starts["orient"] == 0]
    seen = {}
    for name, mover in (("perfect", None), ("random", Random(1))):
        bad, ends, t = [], {}, time.time()
        for k in range(len(o0)):
            v0, c0 = int(o0["value"][k]), int(o0["count"][k])
            env = env_py.Env()
            assert env.set_from_sfen(sfen_of_record(o0[k:k + 1]))
            first, plies, end, pp_value = env.get_turn(), 0, None, -v0
            while end is None:
                text, black = env.to_string(), is_black(env)
                rnd = mover is not None and env.get_turn() == first
                legal = by_id(env)
                a = mover.move(env) if rnd else perfect_move(table, env)
                could = any(takes_lion(text, b.to_console_string(), black) for b in legal)
                took = takes_lion(text, a.to_console_string(), black)
                env.act(a)
                plies += 1
                if took:
                    if not env.is_terminal():
                        bad.append((k, "a capture did not end the game"))
                    end = "capture"
                    break
                i, v, c = table.look(env)
                if i < 0:
                    end = "missing"
                    if not (rnd and could):
                        bad.append((k, "a missing position not right after a missed capture"))
                    break
                seen[sfen_of(env)] = (v, c)
                won = env.is_terminal() and env.get_eval_score(False) != 0
                if won != (v == -1 and c == 0):
                    bad.append((k, "the engine's end (%s) and the table (%d, %d) disagree at ply %d" % (won, v, c, plies)))
                if mover is None and v0 == 0 and v != 0:
                    bad.append((k, "the value left the draw at ply %d" % plies))
                if env.is_terminal():
                    end = end_of(env)
            ends[end] = ends.get(end, 0) + 1
            score = env.get_eval_score(False) * (1 if first == env_py.Player.player_1 else -1)   # for the side that started
            if mover is None:
                want = ("try", c0) if v0 == 1 and c0 % 2 else ("capture", c0 + 1) if v0 == 1 else ("repetition", None)
                if end != want[0] or (want[1] is not None and plies != want[1]) or (v0 == 1 and score != 1):
                    bad.append((k, "value %d count %d ended by %s at ply %d" % (v0, c0, end, plies)))
            elif end != "missing" and -score < pp_value:
                bad.append((k, "the perfect player got less than its theoretical value"))
        print("%s against the perfect player: %d games (%d win, %d draw starts), ends %s, %d problems, %.0f s" % (
            name, len(o0), (o0["value"] == 1).sum(), (o0["value"] == 0).sum(), ends, len(bad), time.time() - t))
        for b in bad[:10]:
            print("   start", b[0], b[1])
        fails += [name] if bad else []

    # the lookup and Tanaka's checkState give the same value and count
    t, n, differ = time.time(), 0, 0
    for sfen, (v, c) in sorted(seen.items()):
        env = env_py.Env()
        assert env.set_from_sfen(sfen)
        _, theirs, _, _ = V.check_state(env)
        if theirs is None:
            continue   # a position that checkState does not find
        n += 1   # checkState prints the position's value for black (winLoseTable.cc:89-90), the table's is the mover's
        differ += (theirs[0] * (1 if is_black(env) else -1), theirs[1]) != (v, c)
    print("checkState: %d of %d positions from these games found, %d differ, %.0f s" % (n, len(seen), differ, time.time() - t))
    fails += ["checkState"] if differ or n == 0 else []
    print("all ok" if not fails else "FAILED: " + ", ".join(fails))
    return not fails


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[0] != "summary":   # the summary also runs outside the container
        import env_py
        from dobutsu_env_check import sfen_of, sfen_of_record

    def opt(name):
        return a[a.index(name) + 1] if name in a else None
    if a[0] == "positions":
        positions(a[1], int(a[2]), int(a[3]), a[4], a[5])
    elif a[0] == "play":
        play(a[1], a[2], int(a[3]), a[4], cfg=opt("--cfg"), seed=opt("--seed"))
    elif a[0] == "check":
        sys.exit(0 if check(a[1]) else 1)
    elif a[0] == "summary":
        summary(a[1:])
