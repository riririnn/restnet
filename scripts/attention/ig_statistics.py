"""IG and other attributions on the paper's dobutsu models, compared over many positions.

  python3 scripts/attention/ig_statistics.py check MODEL.pt
      figure 2 of the paper again (IG from the all-zero input) and the exact Shapley values of the
      same position, before anything new is trusted
  python3 scripts/attention/ig_statistics.py run RECORDS OUT.npy MODEL.pt [--positions N] [--seed S] [--steps K]
      N positions of each set (the opponent's lion can be taken / every other unfinished position)
      from RECORDS (scripts/attention/dobutsu_all.cc, moves mode: each position in 4 orientations); every
      attribution of every piece, for the value (seen from the side to move) and for the
      probability of the model's own move; then the comparison tables
  python3 scripts/attention/ig_statistics.py shogi GAMES.sgf OUT.npy MODEL.pt [--positions N] [--steps K] [--samples S] [--baselines a,b]
      the same for the 9x9 SL models on floodgate positions, from the baselines of SHOGI_BASELINES
  python3 scripts/attention/ig_statistics.py planes OUT.npy
      the IG of each input plane (summed over the squares), averaged over the inputs as Czech et al.
      (ECAI 2024, figure 5) average each channel's attribution to the value; for run's or shogi's results

A player is a piece on the board, the hand pieces of one kind and side, or (only where the
baseline differs there) the turn and repetition planes, and the rest (empty squares and hands). Methods, one number per player:
  ig_zero, ig_removed, ig_mean   IG from the all-zero input (the paper), from the input with the
                                 pieces removed (turn planes kept), from the average input (Czech et al.)
  shap_zero, shap_removed, shap_mean   exact Shapley values against the same three inputs
  occlusion                      output minus the output with only that player removed
  grad_input                     gradient times input at the position (no path)
"""
import itertools
import math
import sys
from pathlib import Path

import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from attention_move_rank import MOVE_RECORD, decode, features_paper  # noqa: E402
import dobutsu_all_agreement as A  # noqa: E402  the rebuilt environment's 19 planes (board turned to the side to move)
from xai_analysis import integrated_gradients_inputs, load_python_model  # noqa: E402

# the records the paper's figures came from (the environment of 2026-10)
OLD_RECORD = np.dtype([("index", "<u4"), ("orient", "i1"), ("turn", "i1"), ("value", "i1"),
                       ("count", "u1"), ("board", "i1", 12), ("hands", "u1", 6),
                       ("legal", "u1", 17), ("best", "u1", 17), ("win", "u1", 17)])
PART = 5_000_000
SQ = ["abc"[p % 3] + str(4 - p // 3) for p in range(12)]
METHODS = ["ig_zero", "ig_removed", "ig_mean", "shap_zero", "shap_removed", "shap_mean", "occlusion", "grad_input"]


def mirror(s):
    return (s // 3) * 3 + 2 - s % 3


def to_orient0(s, orient):
    """A square of an input in `orient` -> the same square of the position as stored."""
    return [s, mirror(s), 11 - s, 11 - mirror(s)][orient]


def players_of(rec, x, layout="paper"):
    """The players of one input: (name key, mask over the planes, kind). layout "paper": 20 planes,
    squares as stored; "rebuilt": 19 planes, the board turned to the side to move (square s is 11 - s
    for white), hands 12-17, repetition 10-11 and black to move 18."""
    turn = int(rec["turn"])
    out = []
    for s in range(12):
        c = int(rec["board"][s])
        if c:
            m = torch.zeros_like(x)
            q = s if layout == "paper" or turn == 1 else 11 - s
            m[:10, q // 3, q % 3] = 1
            own = (c > 0) == (turn == 1)
            out.append((("board", own, abs(c), to_orient0(s, int(rec["orient"]))), m, s))
    h0 = 10 if layout == "paper" else 12
    for plane in range(h0, h0 + 6):
        if float(x[plane, 0, 0]) > 0:
            m = torch.zeros_like(x)
            m[plane] = 1
            out.append((("hand", plane < h0 + 3, (plane - h0) % 3), m, None))
    m = torch.zeros_like(x)
    if layout == "paper":
        m[16:] = 1
    else:
        m[[10, 11, 18]] = 1
    out.append((("turn",), m, None))
    rest = 1 - torch.stack([mm for _, mm, _ in out]).sum(0).clamp(max=1)
    out.append((("rest",), rest, None))  # empty squares and empty hands; differs from the baseline only for "mean"
    return out


def model_move(net, x, rec, layout="paper"):
    """The model's own move: its most probable legal move, as the model's action id."""
    n = int(rec["n"])
    action = rec["action"][:n].astype(int)
    black = int(rec["turn"]) == 1
    drop, kind, frm, to, d = decode(action, black)
    pol = np.where(drop, 96 + kind * 12 + to, frm * 8 + d) if layout == "paper" else action
    with torch.no_grad():
        p = net(x[None])["policy"][0].cpu().numpy()
    i = int(np.argmax(p[pol]))
    o = int(rec["orient"])
    move0 = (bool(drop[i]), int(kind[i]) if drop[i] else -1, -1 if drop[i] else to_orient0(int(frm[i]), o), to_orient0(int(to[i]), o))
    return int(pol[i]), move0  # the move as the paper's action id, and in the stored position's squares


def outputs(net, batch, sign, action):
    with torch.no_grad():
        o = net(batch)
    return sign * o["value"][:, 0].cpu().numpy(), o["policy"][:, action].cpu().numpy()


def shapley(net, x, base, masks, sign, action):
    """Exact Shapley values of the players against `base`, for (value, move probability); also
    every coalition's output (for the deletion test). Coalition rows follow itertools.product,
    so the first player is the highest bit."""
    n = len(masks)
    pats = np.array(list(itertools.product((0, 1), repeat=n)), dtype=np.int64)
    union = (torch.tensor(pats, dtype=torch.float32, device=x.device) @ torch.stack(masks).view(n, -1)).clamp(max=1).view(-1, *x.shape)
    v, p = outputs(net, base[None] + (x - base)[None] * union, sign, action)
    w = np.array([math.factorial(k) * math.factorial(n - k - 1) / math.factorial(n) for k in range(n)])
    size = pats.sum(1)
    phi = np.zeros((2, n))
    for j in range(n):
        lo = np.nonzero(pats[:, j] == 0)[0]
        hi = lo + (1 << (n - 1 - j))
        phi[0, j] = (w[size[lo]] * (v[hi] - v[lo])).sum()
        phi[1, j] = (w[size[lo]] * (p[hi] - p[lo])).sum()
    return phi, pats, v, p


def ig_players(ig, masks):
    return np.array([float((ig * m.cpu().numpy()).sum()) for m in masks])


def analyse(net, rec, x, mean_input, steps, layout="paper"):
    """Every method for one input."""
    turn = int(rec["turn"])
    sign = (1.0 if turn == 1 else -1.0) if layout == "paper" else 1.0  # the paper's models give the value for sente
    action, move0 = model_move(net, x, rec, layout)
    pl = players_of(rec, x, layout)
    keys = [k for k, _, _ in pl]
    masks = [m for _, m, _ in pl]
    removed = x.clone()
    removed[list(range(16)) if layout == "paper" else list(range(10)) + list(range(12, 18))] = 0  # the pieces removed, turn and repetition planes kept
    bases = {"zero": torch.zeros_like(x), "removed": removed, "mean": mean_input}
    res = {"keys": keys, "squares": [s for _, _, s in pl], "action": action, "move0": move0,
           "x_planes": x.sum((1, 2)).cpu().numpy(), "value_true": int(rec["value"])}
    full_v, full_p = outputs(net, x[None], sign, action)
    res["out"] = (float(full_v[0]), float(full_p[0]))
    for bname, base in bases.items():
        bv, bp = outputs(net, base[None], sign, action)
        res["base_" + bname] = (float(bv[0]), float(bp[0]))
        for t, target in enumerate(("value", "policy")):
            ig = integrated_gradients_inputs(net, x[None], target=target, action_idx=action, steps=steps, sign=sign, baseline=base[None])
            res.setdefault("ig_" + bname, np.zeros((2, len(pl))))[t] = ig_players(ig, masks)
            res.setdefault("ig_sum_" + bname, [0, 0])[t] = float(ig.sum())
            res.setdefault("ig_planes_" + bname, np.zeros((2, x.shape[0])))[t] = ig.sum((1, 2))   # each input plane, summed over the squares
        # Shapley: only players that differ from the baseline take part (the turn player against "removed" does not)
        live = [j for j in range(len(pl)) if float(((x - base) * masks[j]).abs().sum()) > 0]
        phi, pats, v, p = shapley(net, x, base, [masks[j] for j in live], sign, action)
        full = np.zeros((2, len(pl)))
        full[:, live] = phi
        res["shap_" + bname] = full
        if bname == "removed":
            res["coalitions"] = (live, pats, v, p)
    # occlusion: remove one player (back to the pieces-removed input on its planes)
    occ = np.zeros((2, len(pl)))
    for j, m in enumerate(masks):
        if keys[j][0] in ("turn", "rest"):
            continue
        v, p = outputs(net, (x - x * m)[None], sign, action)
        occ[:, j] = (res["out"][0] - v[0], res["out"][1] - p[0])
    res["occlusion"] = occ
    gi = np.zeros((2, len(pl)))
    for t, target in enumerate(("value", "policy")):
        xx = x[None].clone().requires_grad_(True)
        o = net(xx)
        (sign * o["value"][:, 0].sum() if target == "value" else o["policy"][:, action].sum()).backward()
        g = (xx.grad[0] * x).detach()
        gi[t] = [float((g * m).sum()) for m in masks]
    res["grad_input"] = gi
    # every head's weights from the side to move's lion, over the squares as stored (the network's square is
    # 11 - s for white in the rebuilt layout); until 11-17 only the paper's 6T heads (block 5 head 4, block 4 head 1), and nothing for v2
    lion = [s for s in range(12) if int(rec["board"][s]) == 5 * turn]
    if lion and hasattr(net, "get_attn_table"):
        with torch.no_grad():
            att = net.get_attn_table(x[None])["att_table"]   # per T block: (1, heads, 12, 12) in the network's squares
        if att:
            net_sq = [s if layout == "paper" or turn == 1 else 11 - s for s in range(12)]
            a = torch.stack(att, 1)[0].flatten(0, 1)[:, net_sq[lion[0]], :].cpu().numpy()   # (T blocks x heads, 12)
            res["attention"] = a[:, net_sq]
            res["attention_heads"] = ["T%dH%d" % (t + 1, h + 1) for t in range(len(att)) for h in range(att[0].shape[1])]
            res["lion"] = lion[0]
    return res


def check(model_path):
    net = load_python_model(model_path, "cpu")
    net.eval()
    index, orient = 228767705, 2  # figure 2: white to move
    path = "data/dobutsu_all/full_o2/part_%03d.bin" % (index // PART)
    old = np.fromfile(path, dtype=OLD_RECORD, count=1, offset=(index % PART) * OLD_RECORD.itemsize)
    assert old["index"][0] == index
    rec = np.zeros(1, dtype=MOVE_RECORD)
    for f in ("index", "orient", "turn", "value", "count", "board", "hands"):
        rec[f] = old[f]
    rec["n"] = 1  # only the model's move is needed: a3 -> any legal move id works for the value
    rec["action"][0] = 36 + 7 * 8  # a placeholder; the value attributions do not use it
    x = features_paper(rec, "cpu")[0]
    res = analyse(net, rec[0], x, torch.zeros_like(x), 300)
    names = {1: "chick", 2: "elephant", 3: "giraffe", 4: "hen", 5: "lion"}
    print("figure 2: value %.3f (paper 0.99) | all-zero input %.3f" % (res["out"][0], res["base_zero"][0]))
    for j, k in enumerate(res["keys"]):
        what = ("%s %s %s" % (SQ[res["squares"][j]], "own" if k[1] else "opponent", names[k[2]])) if k[0] == "board" else \
            ("%s hand %s" % ("own" if k[1] else "opponent", ["giraffe", "elephant", "chick"][k[2]])) if k[0] == "hand" else "turn and repetition planes"
        print("  %-32s ig_zero %+.2f  shap_zero %+.2f  ig_removed %+.2f  shap_removed %+.2f  occlusion %+.2f" % (
            what, res["ig_zero"][0, j], res["shap_zero"][0, j], res["ig_removed"][0, j], res["shap_removed"][0, j], res["occlusion"][0, j]))
    print("sums: ig_zero %.3f, output - all-zero output %.3f" % (res["ig_sum_zero"][0], res["out"][0] - res["base_zero"][0]))


def run(records, out, model_path, positions, seed, steps, device):
    r = np.fromfile(records, dtype=MOVE_RECORD)
    r4 = r.reshape(-1, 4)
    assert (r4["orient"] == np.arange(4)).all() and (r4["index"] == r4["index"][:, :1]).all()
    finished = (r4["count"][:, 0] == 0) & (r4["value"][:, 0] != 0)
    takeable = (r4["captured"][:, 0] == 5).any(1)
    sets = {"takeable": np.nonzero(takeable)[0], "other": np.nonzero(~finished)[0]}
    net = load_python_model(model_path, device)
    net.eval()
    ts = torch.jit.load(model_path, map_location="cpu")
    shape = (ts.get_num_input_channels(), ts.get_action_size())
    layout = {20: "paper", 19: "rebuilt"}.get(shape[0])
    assert layout is not None and (layout == "paper" or shape == (19, 132)), "not a dobutsu model of either layout: %s" % (shape,)
    feats = features_paper if layout == "paper" else A.features
    print("input layout:", layout, flush=True)
    unf = r[~((r["count"] == 0) & (r["value"] != 0))]
    mean_input = sum(feats(unf[i:i + 8192], device).sum(0) for i in range(0, len(unf), 8192)) / len(unf)
    rng = np.random.default_rng(seed)
    results = []
    for sname, idxs in sets.items():
        for k, pi in enumerate(rng.choice(idxs, positions, replace=False)):
            for o in range(4):
                rec = r4[pi, o]
                x = feats(rec[None], device)[0]
                res = analyse(net, rec, x, mean_input, steps, layout)
                n = int(rec["n"])
                drop, kind, frm, to, d = decode(rec["action"][:n].astype(int), int(rec["turn"]) == 1)
                res["takers"] = sorted(set(frm[(rec["captured"][:n] == 5) & ~drop].tolist()))
                res.update(set=sname, position=int(pi), orient=o, turn=int(rec["turn"]))
                results.append(res)
            if k % 100 == 99:
                print("  %s: %d / %d positions" % (sname, k + 1, positions), flush=True)
    np.save(out, np.array(results, dtype=object), allow_pickle=True)
    summarize(results)


def spearman(a, b):
    ra, rb = np.argsort(np.argsort(a)), np.argsort(np.argsort(b))
    if ra.std() == 0 or rb.std() == 0:
        return np.nan
    return float(np.corrcoef(ra, rb)[0, 1])


def summarize(results):
    T = ("value", "policy")
    print("\n== inputs: %s" % {s: sum(1 for r in results if r["set"] == s) for s in ("takeable", "other")})
    print("\n== output at each baseline (value for the side to move), mean (sd)")
    for b in ("zero", "removed", "mean"):
        for turn, tname in ((1, "sente to move"), (-1, "gote to move")):
            v = [r["base_" + b][0] for r in results if r["turn"] == turn]
            print("  %-8s %-14s value %+.3f (%.3f)" % (b, tname, np.mean(v), np.std(v)))
    print("\n== sum check: |sum of IG over every input - (output - baseline output)|, mean and max")
    for b in ("zero", "removed", "mean"):
        for t in range(2):
            e = [abs(r["ig_sum_" + b][t] - (r["out"][t] - r["base_" + b][t])) for r in results]
            print("  ig_%-8s %-7s %.4f  %.4f" % (b, T[t], np.mean(e), np.max(e)))
    print("\n== the takeable opponent lion: share of inputs where its number is negative (value)")
    for m in METHODS:
        line = []
        for turn, tname in ((1, "sente to move"), (-1, "gote to move")):
            neg = [r[m][0, j] < 0 for r in results if r["set"] == "takeable" and r["turn"] == turn
                   for j, k in enumerate(r["keys"]) if k[0] == "board" and not k[1] and k[2] == 5]
            line.append("%s %.1f%% (n %d)" % (tname, 100 * np.mean(neg), len(neg)))
        print("  %-13s %s" % (m, "   ".join(line)))
    print("\n== the same position in two inputs: share of players (|number| > 0.02 in both) whose sign differs")
    byp = {}
    for r in results:
        byp.setdefault((r["set"], r["position"]), {})[r["orient"]] = r
    for t in range(2):
        for pair, pname in (((0, 2), "sides swapped"), ((0, 1), "mirrored")):
            line = []
            for m in METHODS:
                diff, n = 0, 0
                for g in byp.values():
                    if pair[0] in g and pair[1] in g:
                        a, b = g[pair[0]], g[pair[1]]
                        if t == 1 and a["move0"] != b["move0"]:
                            continue  # the move probability is comparable only for the same move
                        ka = {k: a[m][t, j] for j, k in enumerate(a["keys"])}
                        for j, k in enumerate(b["keys"]):
                            if k in ka and k[0] in ("board", "hand") and abs(ka[k]) > 0.02 and abs(b[m][t, j]) > 0.02:
                                n += 1
                                diff += int(np.sign(ka[k]) != np.sign(b[m][t, j]))
                line.append("%s %.1f%%" % (m, 100 * diff / max(n, 1)))
            print("  %-7s %-13s %s" % (T[t], pname, "  ".join(line)))
    print("\n== agreement with the exact Shapley values (players without the turn planes): rank correlation | same top player")
    for t in range(2):
        for ref in ("shap_zero", "shap_removed"):
            line = []
            for m in METHODS:
                if m == ref:
                    continue
                cs, tops = [], []
                for r in results:
                    sel = [j for j, k in enumerate(r["keys"]) if k[0] in ("board", "hand")]
                    if len(sel) >= 3:
                        cs.append(spearman(r[m][t, sel], r[ref][t, sel]))
                        tops.append(int(np.argmax(r[m][t, sel]) == np.argmax(r[ref][t, sel])))
                line.append("%s %.2f|%.2f" % (m, np.nanmean(cs), np.mean(tops)))
            print("  %-7s vs %-13s %s" % (T[t], ref, "  ".join(line)))
    print("\n== deletion test (pieces removed one by one, the method's largest number first): mean output over the")
    print("   curve minus that of a random order; more negative = removing the pieces the method ranks first lowers the output more")
    for t in range(2):
        line = []
        heads = next((r["attention_heads"] for r in results if "attention_heads" in r), [])
        for m in METHODS + ["attention_" + h for h in heads]:
            ds = []
            for r in results:
                live, pats, v, p = r["coalitions"]
                f = (v, p)[t]
                n = len(live)
                if n < 2:
                    continue
                if m.startswith("attention"):
                    if "attention" not in r or t == 1:
                        continue
                    w = r["attention"][r["attention_heads"].index(m[len("attention_"):])]
                    score = [w[r["squares"][j]] if r["keys"][j][0] == "board" else -1.0 for j in live]
                else:
                    score = [r[m][t, j] for j in live]
                order = np.argsort(-np.array(score), kind="stable")
                row = np.ones(n, dtype=np.int64)
                curve = []
                for k in range(n):
                    row[order[k]] = 0
                    curve.append(f[int((row * (1 << np.arange(n - 1, -1, -1))).sum())])
                size = pats.sum(1)
                rand = [f[size == n - k - 1].mean() for k in range(n)]
                ds.append(np.mean(curve) - np.mean(rand))
            if ds:
                line.append("%s %+.3f" % (m, np.mean(ds)))
        print("  %-7s %s" % (T[t], "  ".join(line)))
    print("\n== the piece (or hand) with the largest number for the value, takeable positions")
    for m in METHODS:
        cat = {}
        for r in results:
            if r["set"] != "takeable":
                continue
            sel = [j for j, k in enumerate(r["keys"]) if k[0] in ("board", "hand")]
            j = sel[int(np.argmax(r[m][0, sel]))]
            k = r["keys"][j]
            if k[0] == "board":
                c = "piece that takes the lion" if (k[1] and r["squares"][j] in r["takers"]) else "opponent lion" if (not k[1] and k[2] == 5) else "own lion" if k[2] == 5 else "other piece"
            else:
                c = "hand" if k[0] == "hand" else "turn planes"
            cat[c] = cat.get(c, 0) + 1
        tot = sum(cat.values())
        print("  %-13s %s" % (m, "  ".join("%s %.1f%%" % (c, 100 * v / tot) for c, v in sorted(cat.items(), key=lambda z: -z[1]))))
    print("\n== share of the total |number| (value) taken by the turn planes / the rest")
    for m in METHODS:
        tot = [np.abs(r[m][0]).sum() for r in results]
        turn = [sum(abs(r[m][0, j]) for j, k in enumerate(r["keys"]) if k[0] == "turn") for r in results]
        rest = [sum(abs(r[m][0, j]) for j, k in enumerate(r["keys"]) if k[0] == "rest") for r in results]
        print("  %-13s turn %.1f%%  rest %.1f%%" % (m, 100 * np.sum(turn) / np.sum(tot), 100 * np.sum(rest) / np.sum(tot)))
    print("\n== overlap of the 3 board squares with the largest |number| (value) and the 3 squares the head attends to most from the")
    print("   side to move's lion; chance 0.75 (3 x 3 / 12), and chance if 3 occupied squares were chosen at random")
    for hi, hname in enumerate(next((r["attention_heads"] for r in results if "attention_heads" in r), [])):
        line = []
        occ_chance = []
        for m in METHODS:
            ov = []
            for r in results:
                if "attention" not in r:
                    continue
                sel = [j for j, k in enumerate(r["keys"]) if k[0] == "board"]
                if len(sel) < 3:
                    continue
                top_m = {r["squares"][j] for j in sorted(sel, key=lambda j: -abs(r[m][0, j]))[:3]}
                top_a = set(np.argsort(-r["attention"][hi])[:3].tolist())
                ov.append(len(top_m & top_a))
                if m == METHODS[0]:
                    occ_chance.append(9.0 / len(sel))
            line.append("%s %.2f" % (m, np.mean(ov)))
        print("  %-15s %s  | chance among occupied squares %.2f" % (hname, "  ".join(line), np.mean(occ_chance)))


# ── 9x9 shogi: IG of the SL models from every baseline the IG literature uses ─────────────────────

# zero: the paper's; removed: the pieces only (board and hand planes of the 8 positions) at 0;
# mean: the average input (Czech et al.); uniform, gauss, blur, maxdist, data: the baselines Sturmfels
# et al. (Distill 2020) compare (data = other positions of the data, "expected gradients")
# kings: the pieces removed but both kings (planes 7 and 21 of each of the 8 positions), as the king-only
# position of Spinnato (2025, SHAP on chess)
SHOGI_BASELINES = ["zero", "removed", "mean", "uniform", "gauss", "blur", "maxdist", "data", "kings"]
SAMPLED = {"uniform", "gauss", "data"}  # IG averaged over several baselines drawn at random


def shogi_players(x):
    """The squares with a piece now, each with every piece plane of the 8 positions at the square
    (as the GUI's IG figure sums them, xai_analysis.ig_parts_9x9)."""
    board = x[0:28].sum(0).view(81) > 0
    return [int(s) for s in torch.nonzero(board).view(-1)]


def square_values(ig, squares):
    """IG summed over the piece planes of the 8 positions at each square."""
    planes = [45 * k + c for k in range(8) for c in range(28)]
    per = ig[planes].sum(0).reshape(81)
    return np.array([per[s] for s in squares])


def shogi_baseline(name, x, mean_input, pool, rng):
    import torch.nn.functional as F
    from xai_analysis import SHOGI_PIECE_PLANES, pieces_removed
    if name == "zero":
        return torch.zeros_like(x)
    if name == "removed":
        return pieces_removed(x[None], SHOGI_PIECE_PLANES)[0]
    if name == "mean":
        return mean_input
    if name == "uniform":
        return torch.rand_like(x)
    if name == "gauss":
        return x + 0.5 * torch.randn_like(x)
    if name == "blur":
        k = torch.tensor([0.06136, 0.24477, 0.38774, 0.24477, 0.06136], device=x.device)  # sigma 1 square
        k2 = (k[:, None] * k[None, :]).expand(x.shape[0], 1, 5, 5).contiguous()
        return F.conv2d(x[None], k2, padding=2, groups=x.shape[0])[0]
    if name == "maxdist":
        return (x < 0.5).float()  # every input in [0, 1]: the farther end of the range
    if name == "data":
        return pool[int(rng.integers(len(pool)))]
    if name == "kings":
        kings = {45 * k + c for k in range(8) for c in (7, 21)}
        return pieces_removed(x[None], [c for c in SHOGI_PIECE_PLANES if c not in kings])[0]
    raise ValueError(name)


def shogi_analyse(net, x, action, squares, mean_input, pool, rng, steps, samples, baselines=SHOGI_BASELINES):
    """For one position: per baseline and per target (value, the model's move probability): the
    output at the baseline, the sum check, and the IG of each square with a piece; and occlusion."""
    def out(batch):
        with torch.no_grad():
            o = net(batch)
        return o["value"][:, 0].cpu().numpy(), o["policy"][:, action].cpu().numpy()
    fv, fp = out(x[None])
    emptied = x[None].repeat(len(squares), 1, 1, 1)
    planes = [45 * k + c for k in range(8) for c in range(28)]
    for i, s in enumerate(squares):
        emptied[i][planes, s // 9, s % 9] = 0
    ov, op = out(emptied)
    res = {"out": (float(fv[0]), float(fp[0])), "occlusion": (fv[0] - ov, fp[0] - op), "x_planes": x.sum((1, 2)).cpu().numpy()}
    for name in baselines:
        n = samples if name in SAMPLED else 1
        acc = {"value": 0, "policy": 0}
        base_out = np.zeros(2)
        for _ in range(n):
            base = shogi_baseline(name, x, mean_input, pool, rng)
            bv, bp = out(base[None])
            base_out += (bv[0], bp[0])
            for t in acc:
                acc[t] = acc[t] + integrated_gradients_inputs(net, x[None], target=t, action_idx=action,
                                                              steps=steps if n == 1 else max(steps // n, 20),
                                                              baseline=base[None])
        ig = {t: acc[t] / n for t in acc}
        base_out /= n
        res[name] = {"base_out": base_out,
                     "sum_err": (abs(ig["value"].sum() - (fv[0] - base_out[0])), abs(ig["policy"].sum() - (fp[0] - base_out[1]))),
                     "squares": (square_values(ig["value"], squares), square_values(ig["policy"], squares)),
                     "planes": (ig["value"].sum((1, 2)), ig["policy"].sum((1, 2)))}   # each of the 362 planes, summed over the squares
    return res


def run_shogi(sgf, out, model_path, positions, steps, samples, device, baselines=SHOGI_BASELINES):
    import time
    from attention_move_rank import shogi_batches
    net = load_python_model(model_path, device)
    net.eval()
    t0 = time.time()
    batches = list(itertools.islice(shogi_batches(sgf, 0.1, 1, 128), max(1, (positions + 127) // 128 + 16)))
    xs = torch.cat([b["x"] for b in batches]).to(device)
    mean_input = xs.mean(0)
    pool = xs[torch.randperm(len(xs), generator=torch.Generator().manual_seed(2))[:256].to(device)]
    rng = np.random.default_rng(3)
    torch.manual_seed(4)
    results, n = [], 0
    for b in batches:
        for i in range(len(b["x"])):
            if n == positions:
                break
            x = b["x"][i].to(device)
            with torch.no_grad():
                pol = net(x[None])["policy"][0].cpu().numpy()
            legal = b["pol_all"][i][b["valid"][i]]
            action = int(legal[np.argmax(pol[legal])])
            squares = shogi_players(x)
            r = shogi_analyse(net, x, action, squares, mean_input, pool, rng, steps, samples, baselines)
            r.update({"game": int(b["game"][i]), "ply": int(b["ply"][i]), "squares_idx": squares, "action": action})
            results.append(r)
            n += 1
    print("%s: %d positions, %.0f s (mean input over %d positions)" % (model_path, n, time.time() - t0, len(xs)), flush=True)
    np.save(out, np.array(results, dtype=object), allow_pickle=True)
    summarize_shogi(results, baselines)


def summarize_shogi(results, baselines=SHOGI_BASELINES):
    print("baseline   | value: at baseline   sum err   rank corr. with occlusion   top square same | policy: at baseline   sum err   rank corr.   top same")
    for name in baselines:
        row = []
        for t in (0, 1):
            bo = np.array([r[name]["base_out"][t] for r in results])
            se = np.array([r[name]["sum_err"][t] for r in results])
            rho = [spearman(r[name]["squares"][t], r["occlusion"][t]) for r in results if len(r["squares_idx"]) > 2]
            top = np.mean([np.argmax(np.abs(r[name]["squares"][t])) == np.argmax(np.abs(r["occlusion"][t])) for r in results])
            row.append("%+.3f (sd %.3f)   %.4f   %.3f   %.2f" % (bo.mean(), bo.std(), se.mean(), np.nanmean(rho), top))
        print("%-10s | %s | %s" % (name, row[0], row[1]))
    print("rank corr. between baselines (value, per position, mean)")
    for a in baselines:
        print("%-10s %s" % (a, " ".join("%5.2f" % np.nanmean([spearman(r[a]["squares"][0], r[b]["squares"][0]) for r in results]) for b in baselines)))


# names of the input planes, for the per-plane table
PIECES5 = ["giraffe", "elephant", "chick", "hen", "lion"]
HAND3 = ["giraffe", "elephant", "chick"]
DOBUTSU_PLANES = {
    19: (["own " + p for p in PIECES5] + ["opponent " + p for p in PIECES5]
         + ["repetition 1st (always 1 in these records)", "repetition 2nd"]
         + ["own hand " + p for p in HAND3] + ["opponent hand " + p for p in HAND3] + ["black to move (plane 18)"]),
    20: (["own " + p for p in PIECES5] + ["opponent " + p for p in PIECES5]
         + ["own hand " + p for p in HAND3] + ["opponent hand " + p for p in HAND3]
         + ["black to move (plane 16)", "white to move (plane 17)", "repetition 1st (always 1)", "repetition 2nd"]),
}
SHOGI_KINDS = ["P", "L", "N", "S", "G", "B", "R", "K", "+P", "+L", "+N", "+S", "+B", "+R"]   # shogi.cpp getFeatures, raw_kind
SHOGI_HAND = ["P", "L", "N", "S", "B", "R", "G"]   # xai_analysis._HAND_ORDER


def shogi_plane_groups():
    """(name, planes): the current position's 45 planes one by one, each of the 7 past positions in 5 groups,
    the turn and the move count."""
    g = [("now own " + k, [i]) for i, k in enumerate(SHOGI_KINDS)] + [("now opponent " + k, [14 + i]) for i, k in enumerate(SHOGI_KINDS)]
    g += [("now repetition %d" % (i + 1), [28 + i]) for i in range(3)]
    g += [("now own hand " + k, [31 + i]) for i, k in enumerate(SHOGI_HAND)] + [("now opponent hand " + k, [38 + i]) for i, k in enumerate(SHOGI_HAND)]
    for t in range(1, 8):
        for name, lo, hi in (("own pieces", 0, 14), ("opponent pieces", 14, 28), ("repetition", 28, 31), ("own hand", 31, 38), ("opponent hand", 38, 45)):
            g.append(("%d before: %s" % (t, name), list(range(45 * t + lo, 45 * t + hi))))
    return g + [("turn (plane 360)", [360]), ("move count (plane 361)", [361])]


def bootstrap(values, units, rng, start=1000):
    """95% percentile intervals of the mean of `values` (inputs x columns), resampling whole units (a position
    with its 4 orientations, or a game). The number of resamples is doubled until no end of an interval
    moves by 0.0005 or more (half a unit of the third decimal, which the explains print)."""
    u, inv = np.unique(units, return_inverse=True)
    sums = np.zeros((len(u), values.shape[1]))
    np.add.at(sums, inv, values)
    counts = np.bincount(inv).astype(float)
    B, prev, ends = start, None, None
    while True:
        means = []
        for c in range(0, B, 2000):
            w = rng.multinomial(len(u), np.full(len(u), 1 / len(u)), size=min(2000, B - c)).astype(float)
            means.append((w @ sums) / (w @ counts)[:, None])
        ends = np.percentile(np.concatenate(means), [2.5, 97.5], axis=0)
        if prev is not None and np.abs(ends - prev).max() < 5e-4:
            return ends[0], ends[1], B
        prev, B = ends, B * 2


def plane_table(rows, x, units, rng):
    """rows: [(name, column)] over inputs; x: (inputs, columns) the input's own sum on those planes."""
    vals = np.stack([c for _, c in rows], 1)
    lo, hi, B = bootstrap(vals, units, rng)
    print("  %-46s %9s  %-21s %9s %9s" % ("plane", "mean", "95% interval", "nonzero", "mean|nz"))
    for j, (name, col) in enumerate(rows):
        nz = x[:, j] != 0
        print("  %-46s %+9.4f  [%+8.4f, %+8.4f] %8.1f%% %+9.4f" % (name, col.mean(), lo[j], hi[j], 100 * nz.mean(),
                                                                   col[nz].mean() if nz.any() else float("nan")))
    print("  (%d resamples of %d units)" % (B, len(np.unique(units))))


def planes(path):
    """The per-plane IG of the value, averaged over the inputs (Czech et al., ECAI 2024, figure 5: "the average
    attribution of each channel to the model's output value"), from each baseline the results have."""
    results = list(np.load(path, allow_pickle=True))
    rng = np.random.default_rng(0)
    if "set" in results[0]:   # dobutsu (run)
        names = DOBUTSU_PLANES[len(results[0]["x_planes"])]
        for sname in ("other", "takeable"):
            rs = [r for r in results if r["set"] == sname]
            if not rs:
                continue
            units = np.array([r["position"] for r in rs])
            print("\n== %s: %d inputs, %d positions (4 orientations each); the model's value (side to move) mean %+.3f;"
                  " the complete analysis: win %.1f%%, draw %.1f%%, loss %.1f%%" % (
                      sname, len(rs), len(np.unique(units)), np.mean([r["out"][0] for r in rs]),
                      *[100 * np.mean([r["value_true"] == v for r in rs]) for v in (1, 0, -1)]))
            for b in ("zero", "removed", "mean"):
                key = "ig_planes_" + b
                if key not in rs[0]:
                    continue
                ig = np.stack([r[key][0] for r in rs])
                x = np.stack([r["x_planes"] for r in rs])
                turn = np.array([r["turn"] for r in rs])
                rows = [(n, ig[:, j]) for j, n in enumerate(names) if not n.startswith("black to move") and not n.startswith("white to move")]
                xs = [x[:, j] for j, n in enumerate(names) if not n.startswith("black to move") and not n.startswith("white to move")]
                for j, n in enumerate(names):
                    if n.startswith("black to move") or n.startswith("white to move"):
                        for t, tname in ((1, "black to move"), (-1, "white to move")):
                            rows.append(("%s, inputs with %s" % (n, tname), np.where(turn == t, ig[:, j], np.nan)))
                            xs.append(np.where(turn == t, x[:, j], 0))
                print("\n -- baseline %s: output at the baseline %+.3f; sum check (|sum - (output - baseline output)|) mean %.4f" % (
                    b, np.mean([r["base_" + b][0] for r in rs]), np.mean([abs(r["ig_sum_" + b][0] - (r["out"][0] - r["base_" + b][0])) for r in rs])))
                plane_table_turn(rows, np.stack(xs, 1), units, rng)
        return
    # 9x9 (shogi)
    games = np.array([r["game"] for r in results])
    groups = shogi_plane_groups()
    x = np.stack([r["x_planes"] for r in results])
    print("\n== 9x9: %d positions from %d games; the model's value (side to move) mean %+.3f" % (
        len(results), len(np.unique(games)), np.mean([r["out"][0] for r in results])))
    for b in [k for k in SHOGI_BASELINES if k in results[0]]:
        ig = np.stack([r[b]["planes"][0] for r in results])
        rows = [(name, ig[:, idx].sum(1)) for name, idx in groups]
        xs = np.stack([x[:, idx].sum(1) for _, idx in groups], 1)
        print("\n -- baseline %s: output at the baseline %+.3f; sum check mean %.4f" % (
            b, np.mean([r[b]["base_out"][0] for r in results]), np.mean([r[b]["sum_err"][0] for r in results])))
        plane_table(rows, xs, games, rng)


def plane_table_turn(rows, x, units, rng):
    """plane_table, where the turn rows hold NaN for the inputs of the other side to move: those rows are
    averaged over their own inputs (the intervals by resampling the same units)."""
    plain = [(n, c) for n, c in rows if not np.isnan(c).any()]
    split = [(n, c, x[:, j]) for j, (n, c) in enumerate(rows) if np.isnan(c).any()]
    plane_table(plain, x[:, [j for j, (n, c) in enumerate(rows) if not np.isnan(c).any()]], units, rng)
    for n, c, xx in split:
        ok = ~np.isnan(c)
        lo, hi, B = bootstrap(c[ok][:, None], units[ok], rng)
        nz = xx[ok] != 0
        print("  %-46s %+9.4f  [%+8.4f, %+8.4f] %8.1f%% %+9.4f" % (n, c[ok].mean(), lo[0], hi[0], 100 * nz.mean(),
                                                                   c[ok][nz].mean() if nz.any() else float("nan")))


def main():
    mode = sys.argv[1]
    if mode == "check":
        return check(sys.argv[2])
    if mode == "planes":   # python3 scripts/attention/ig_statistics.py planes OUT.npy
        return planes(sys.argv[2])
    if mode == "shogi":   # python3 scripts/attention/ig_statistics.py shogi GAMES.sgf OUT.npy MODEL.pt [--positions N] [--steps K] [--samples S]
        a = sys.argv[2:]

        def get(k, d):
            return int(a[a.index(k) + 1]) if k in a else d
        return run_shogi(a[0], a[1], a[2], get("--positions", 200), get("--steps", 300), get("--samples", 8),
                         "cuda" if torch.cuda.is_available() else "cpu",
                         a[a.index("--baselines") + 1].split(",") if "--baselines" in a else SHOGI_BASELINES)
    assert mode == "run"
    args = sys.argv[2:]
    positions = int(args[args.index("--positions") + 1]) if "--positions" in args else 1000
    seed = int(args[args.index("--seed") + 1]) if "--seed" in args else 1
    steps = int(args[args.index("--steps") + 1]) if "--steps" in args else 300
    device = "cuda" if torch.cuda.is_available() else "cpu"
    run(args[0], args[1], args[2], positions, seed, steps, device)


if __name__ == "__main__":
    main()
