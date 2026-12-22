"""Split the starting positions of make_openings.py into one file per use, with no position in two files.

A position is the board, the pieces in hand and the side to move (env_py to_string). Rows that reach the
same position are kept once (the first row in the file). The rows of each opening are shuffled with --seed
and cut, in order, into the uses below, so every file holds all nine openings; usi_bridge.py reads a file
from the top, one of each opening in turn.

Run inside the container (env_py is built for its python):
  PYTHONPATH=build/shogi python3 scripts/match/split_openings.py data/openings.tsv data/openings
writes data/openings_node.tsv, data/openings_problem.tsv, data/openings_dev.tsv and data/openings_results.tsv,
with the columns of openings.tsv.
"""
import argparse
import random

import env_py
from make_openings import OPENINGS

# rows per opening: the Suisho5 node test, the problem stage, trials of the cause and method stages, the results stage
USES = [("node", 10), ("problem", 300), ("dev", 200), ("results", 300)]


def position(moves):
    """The board, the pieces in hand and the side to move after the USI `moves`."""
    env = env_py.Env()
    env.reset()
    for usi in moves:
        env.act({a.to_console_string(): a for a in env.get_legal_actions()}[usi])
    return env.to_string()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("openings", help="the file of make_openings.py")
    ap.add_argument("prefix", help="writes PREFIX_node.tsv, PREFIX_problem.tsv, PREFIX_dev.tsv, PREFIX_results.tsv")
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args()
    rows = open(args.openings).read().splitlines()
    seen, by_name = set(), {}
    for row in rows:
        name, _, _, moves = row.split("\t")
        key = position(moves.split())
        if key not in seen:
            seen.add(key)
            by_name.setdefault(name, []).append(row)
    print("rows %d, positions %d" % (len(rows), len(seen)))
    if sorted(by_name) != sorted(OPENINGS):
        raise SystemExit("openings in the file: %s" % " ".join(by_name))
    out = {use: [] for use, _ in USES}
    for name, kept in by_name.items():
        random.Random(args.seed).shuffle(kept)
        start = 0
        for use, n in USES:
            out[use] += kept[start:start + n]
            start += n
        if start > len(kept):
            raise SystemExit("%s has only %d positions" % (name, len(kept)))
        print("%s: %d positions, %d not used" % (name, len(kept), len(kept) - start))
    for use, _ in USES:
        with open("%s_%s.tsv" % (args.prefix, use), "w") as f:
            f.write("".join(row + "\n" for row in out[use]))
        print("%s_%s.tsv: %d rows" % (args.prefix, use, len(out[use])))


if __name__ == "__main__":
    main()
