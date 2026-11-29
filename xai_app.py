"""
Gradio web UI for ResTNet Shogi XAI analysis.

Run inside the Docker container:
    python xai_app.py
Then open the URL printed in the terminal (default http://localhost:7860).

Methods:
  - Perturbation/Occlusion  (Zeiler & Fergus, ECCV 2014)
  - Integrated Gradients    (Sundararajan et al., ICML 2017)
  - Attention Rollout       (Abnar & Zuidema, ACL 2020)
"""

import io
import os
import sys

import gradio as gr
import matplotlib.pyplot as plt
import matplotlib.font_manager as _fm
import torch
from PIL import Image

# Register IPA Mincho so Japanese text renders in charts
_IPA_PATH = "/usr/share/fonts/opentype/ipafont-mincho/ipam.ttf"
if os.path.isfile(_IPA_PATH):
    _fm.fontManager.addfont(_IPA_PATH)
    _ipa_name = _fm.FontProperties(fname=_IPA_PATH).get_name()
    plt.rcParams["font.family"] = "sans-serif"
    plt.rcParams["font.sans-serif"] = [_ipa_name] + plt.rcParams["font.sans-serif"]
    plt.rcParams["axes.unicode_minus"] = False

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tsume_shogi import TSUME_NAMES, _TSUME_BY_NAME
from xai_analysis import (
    _HAND_ORDER,
    usi_kanji,
    attention_rollout,
    get_pre_softmax_data,
    hand_piece_contribution,
    visualize_hand_contribution,
    get_relative_bias_maps,
    integrated_gradients,
    load_board_from_sgf,
    load_python_model,
    occlusion,
    sgf_file_stats,
    sgf_game_values,
    visualize_ig,
    visualize_per_head,
    visualize_perturbation,
    visualize_pre_softmax_single_head,
    visualize_relative_bias,
    visualize_rollout,
    visualize_single_head,
)

# ── model cache ────────────────────────────────────────────────────────────────
_py_cache: dict = {}


def _get_py_model(model_path: str, device: str):
    """The model rebuilt in Python, checked against the saved one before use.

    The saved model loads in training mode and is put in eval mode before it
    runs: a forward pass in training mode makes BatchNorm use the one position's
    own statistics and overwrites the stored ones.
    """
    key = (model_path, device)
    if key not in _py_cache:
        net = load_python_model(model_path, device=device)
        ts = torch.jit.load(model_path, map_location=device)
        ts.eval()
        x = torch.zeros(1, ts.get_num_input_channels(), ts.get_input_channel_height(),
                        ts.get_input_channel_width(), device=device)
        with torch.no_grad():
            a, b = ts(x), net(x)
        diff = max((a["policy"] - b["policy"]).abs().max().item(),
                   (a["value"] - b["value"]).abs().max().item())
        if diff > 1e-6:
            raise gr.Error("Python のモデルの出力が保存したモデルと一致しない（差 %.1e）" % diff)
        _py_cache[key] = net
    return _py_cache[key]


def _latest_models():
    """The newest checkpoint of each 9x9 run kept for evaluation, then the SL models."""
    import re
    from pathlib import Path
    step = lambda q: int(re.search(r"weight_iter_(\d+)", q.name).group(1))
    found = []
    for d in sorted(p for p in Path("models/9x9_shogi/eval").iterdir() if p.is_dir()):
        newest = max([*d.glob("weight_iter_*.pt"), *d.glob("model/weight_iter_*.pt")], key=step, default=None)
        if newest is not None:
            found.append(str(newest))
    found += [str(p) for p in sorted(Path("models/9x9_shogi").glob("fg_*_weight_iter_*.pt"))]
    return found


def _model_name(path):
    """SL の 10T (models/9x9_shogi/fg_10T_weight_iter_*.pt), SL から始めた RL の 10T
    (models/9x9_shogi/eval/10T_fg/... or eval/rl_10T_from_sl/...), or the architecture
    (models/9x9_shogi/eval/R3RRT/model/...)."""
    import re
    parts = path.split("/")
    sl = re.match(r"fg_(.+)_weight_iter_", parts[-1])
    rl = re.match(r"rl_(.+)_from_sl$|(.+)_fg$", parts[-2]) if len(parts) >= 2 else None
    if sl:
        name = "SL の " + sl.group(1)
    elif rl:
        name = "SL から始めた RL の " + (rl.group(1) or rl.group(2))
    else:
        name = parts[-3] if len(parts) >= 3 else os.path.basename(path)
    return name.replace("R3RRT", "R3(RRT)")


def _sgf_overview(sgf_path: str) -> tuple[str, Image.Image | None]:
    """Return (summary_text, move_distribution_image) for an SGF file."""
    sgf_path = sgf_path.strip() if sgf_path else ""
    if not sgf_path or not os.path.isfile(sgf_path):
        return "SGF ファイルのパスを入力してください。", None

    try:
        stats = sgf_file_stats(sgf_path)
    except Exception as e:
        return f"読み込みエラー: {e}", None

    n = stats["num_games"]
    mc = stats["move_counts"]
    import statistics as _st
    summary = (
        f"📄 {os.path.basename(sgf_path)}\n"
        f"局数       : {n} 局\n"
        f"手数 最小  : {min(mc)} 手\n"
        f"手数 最大  : {max(mc)} 手\n"
        f"手数 平均  : {_st.mean(mc):.1f} 手\n"
        f"手数 中央値: {_st.median(mc):.0f} 手\n"
    )

    # histogram of move counts
    fig, ax = plt.subplots(figsize=(6, 3))
    ax.hist(mc, bins=40, color="#4a90d9", edgecolor="white", linewidth=0.4)
    ax.set_xlabel("手数（何手で終了したか）", fontsize=10)
    ax.set_ylabel("局数", fontsize=10)
    ax.set_title(f"{os.path.basename(sgf_path)} — 各局の手数分布（全 {n} 局）", fontsize=11)
    ax.axvline(_st.mean(mc), color="red",    linestyle="--", linewidth=1.2, label=f"平均 {_st.mean(mc):.0f}手")
    ax.axvline(_st.median(mc), color="orange", linestyle=":",  linewidth=1.2, label=f"中央値 {_st.median(mc):.0f}手")
    ax.legend(fontsize=9)
    plt.tight_layout()
    img = _fig_to_pil(fig)
    return summary, img


def _sgf_value_chart(sgf_path: str, game_idx: int) -> tuple[str, Image.Image | None]:
    """Return (info_text, value_trajectory_image) for one game."""
    sgf_path = sgf_path.strip() if sgf_path else ""
    if not sgf_path or not os.path.isfile(sgf_path):
        return "SGF ファイルのパスを入力してください。", None

    try:
        values, total = sgf_game_values(sgf_path, int(game_idx))
    except Exception as e:
        return f"エラー: {e}", None

    if not values:
        return "V[] フィールドが見つかりません。", None

    import numpy as _np
    moves = list(range(1, len(values) + 1))
    dv    = _np.diff(values)
    crit  = int(_np.argmax(_np.abs(dv))) + 1   # move index (1-based) of max |ΔV|

    fig, ax = plt.subplots(figsize=(7, 3.5))
    ax.plot(moves, values, color="#2c7bb6", linewidth=1.4, label="V（value）")
    ax.axhline(0, color="gray", linewidth=0.8, linestyle="--")
    ax.fill_between(moves, values, 0,
                    where=[v > 0 for v in values], alpha=0.15, color="#d73027", label="先手優勢")
    ax.fill_between(moves, values, 0,
                    where=[v < 0 for v in values], alpha=0.15, color="#4575b4", label="後手優勢")
    ax.axvline(crit, color="crimson", linewidth=1.5, linestyle="-.",
               label=f"形勢最大変動: {crit}手目 (ΔV={dv[crit-1]:+.3f})")
    ax.set_xlabel("手数", fontsize=10)
    ax.set_ylabel("value V（先手視点）", fontsize=10)
    ax.set_title(
        f"{os.path.basename(sgf_path)} — game {int(game_idx)}  "
        f"（全 {total} 手）",
        fontsize=11,
    )
    ax.set_xlim(1, total)
    ax.set_ylim(-1.05, 1.05)
    ax.legend(fontsize=8, loc="best")
    plt.tight_layout()
    img = _fig_to_pil(fig)

    info = (
        f"game {int(game_idx)}: 全 {total} 手\n"
        f"形勢最大変動: {crit} 手目  ΔV={dv[crit-1]:+.3f}\n"
        f"  → 手数欄に「{crit}」を入力して XAI 解析を実行してください"
    )
    return info, img


BESTMOVE_FILE = "data/9x9_attention_bestmoves.npz"
PREMATE_FILE = "data/9x9_attention_premate.npz"   # scripts/attention/attention_presets.py shogi
BEST_ENGINE = "棋譜28局の局面と、水匠5（やねうら王、1秒）の手"
BEST_MATE = "1手詰めの問題と正解手（プリセット）"
BEST_ENGINE_MATE = "棋譜28局の局面のうち、水匠5 が詰みを示した局面と、水匠5 の手"
BEST_PREMATE = "水匠5（100ノード）に詰まされる直前の局面と、モデルが指した手"
BEST_DROP = "棋譜28局の局面のうち、水匠5 の手が駒打ちの局面と、水匠5 の手（持ち駒）"
BEST_BLUNDER = "棋譜28局の局面のうち、モデルが水匠5 と違う手を指し、水匠5 の評価が300以上下がった局面と、モデルが指した手（悪手）"
BEST_SL10T = "floodgate の test の局面と、SL の 10T の手（重みが集中し、重みが最大のマスが行き先と一致した局面）"
BEST_SLR3 = "floodgate の test の局面と、SL の R3(RRT) の手（重みが集中し、重みが最大のマスが行き先と一致した局面）"
# scripts/attention/attention_move_rank.py shogi ... --examples (scripts/attention/gpw_statistics.sh, step_examples)
EXAMPLE_FILES = {BEST_SL10T: ("data/9x9_attention_examples_SL_10T.npz", "SL の 10T"),
                 BEST_SLR3: ("data/9x9_attention_examples_SL_R3RRT.npz", "SL の R3(RRT)")}
BEST_SETS = [BEST_ENGINE, BEST_MATE, BEST_ENGINE_MATE, BEST_PREMATE, BEST_DROP, BEST_BLUNDER, BEST_SL10T, BEST_SLR3]
BLUNDER_CP = 300


def _blunders(d):
    """Set F: (keep, our move, score before and after) for each position of A.

    Kept: our move is not Suisho5's best and its score, two plies later (the side
    to move is ours again), fell by BLUNDER_CP or more, from a position not yet
    lost by far (-1000 or above; 76 of the 112 such moves came after that). A
    mate counts as 30000.
    """
    def cp(s):
        kind, v = str(s).split()
        return (30000 if int(v) >= 0 else -30000) if kind == "mate" else int(v)

    rec, ply = [str(r) for r in d["record"]], [int(p) for p in d["ply"]]
    games = {r: open(r).read().splitlines()[1].split()[2:] for r in set(rec)}
    at = {(r, p): i for i, (r, p) in enumerate(zip(rec, ply))}
    keep, played, scores = [], [], []
    for i, (r, p) in enumerate(zip(rec, ply)):
        m = games[r][p] if p < len(games[r]) else ""
        j = at.get((r, p + 2))
        before, after = cp(d["score"][i]), (cp(d["score"][j]) if j is not None else None)
        keep.append(m != str(d["bestmove"][i]) and after is not None and before >= -1000
                    and before - after >= BLUNDER_CP)
        played.append(m)
        scores.append((before, after))
    return keep, played, scores


def _best_positions(which):
    """Positions and the move to judge: (features, [(n, from, to, label)], note).

    Squares are flat indices in the network's frame (the side to move at the
    bottom), the same frame the features use. A drop has no square it moves
    from, so every set but E leaves drops out, as in the dobutsu viewer. E keeps
    only drops: the query is the square dropped on and `to` is None, and the
    table then shows the largest weight from that square.
    """
    import numpy as np
    from tsume_shogi import TSUME_POSITIONS, _usi_sq_to_py, sfen_to_tensor, usi_to_action_id
    if which == BEST_MATE:
        mates = [t for t in TSUME_POSITIONS if "1手詰め" in t["name"]]
        feats = torch.cat([sfen_to_tensor(t["sfen"]) for t in mates])
        moves = [t["answer_usi"] for t in mates]
        labels = [t["name"] for t in mates]
        black = [t["sfen"].split()[1] == "b" for t in mates]
        note = "1手詰めの問題。履歴のない局面なので、入力は現局面のみ"
    else:
        path = PREMATE_FILE if which == BEST_PREMATE else EXAMPLE_FILES[which][0] if which in EXAMPLE_FILES else BESTMOVE_FILE
        if not os.path.isfile(path):
            raise gr.Error(f"{path} がない")
        d = np.load(path)
        keep = [which != BEST_ENGINE_MATE or str(s).startswith("mate") for s in d["score"]]
        moves = [str(m) for m in d["bestmove"]]
        labels = ["%s %d手目まで" % ("/".join(str(f).split("/")[-2:]), int(p)) for f, p in zip(d["record"], d["ply"])]
        if which == BEST_BLUNDER:
            keep, moves, scores = _blunders(d)
            labels = ["%s 評価 %d→%d" % (s, *sc) if sc[1] is not None else s for s, sc in zip(labels, scores)]
        feats = torch.tensor(d["features"][keep].astype(np.float32))
        moves = [m for m, k in zip(moves, keep) if k]
        labels = [s for s, k in zip(labels, keep) if k]
        black = [bool(b) for b, k in zip(d["black"], keep) if k]
        if which in EXAMPLE_FILES:
            name = EXAMPLE_FILES[which][1]
            note = ("floodgate の test の局面（学習に使っていない 3,000 局から 1 割、39,654 局面）のうち、%sの手（合法手で "
                    "policy が最大の手）で動かす駒のマスからの最大の重み × 81 が、均等でないといえる線 %.3f（重みがほぼ均等な"
                    "論文の自己対局の R3(RRT) の最大）を超え、重みが最大のマスがその手の行き先である局面。そうなる局面が多いヘッドの上位 5 つで、"
                    "ヘッドごとに重みの大きい順に 10 局面（計 %d。どのヘッドかは局面の名前にある）。手は%s の手" % (name, float(d["line"]), len(moves), name))
        else:
            note = {BEST_ENGINE: "棋譜（restnet 対 やねうら王、28局）から1手おきに取った局面",
                    BEST_ENGINE_MATE: "棋譜28局の局面のうち、水匠5 の評価が詰み（mate）の局面。手は水匠5 の手",
                    BEST_PREMATE: "水匠5（100ノード）との対局（10R、16シミュレーション）で詰まされた局面の1手前。"
                                  "手は水匠5 の手ではなく、モデルが指して詰まされた手",
                    BEST_DROP: "棋譜28局の局面のうち、水匠5 の手が駒打ちの局面。手は水匠5 の手",
                    BEST_BLUNDER: "棋譜28局の局面のうち、モデルの指した手（棋譜の次の手）が水匠5 の手と違い、2手後の水匠5 の評価が"
                                  "%d 以上下がった局面（指す前の評価が -1000 以上の局面のみ）。手はモデルが指した手。詰みは 30000 として数える" % BLUNDER_CP}[which]
        note += "。入力は C++ の環境で手順をたどった8局面の履歴つき"
    pairs, left = [], 0
    for n, (m, b) in enumerate(zip(moves, black)):
        drop = "*" in m
        if len(m) < 4 or drop != (which == BEST_DROP):
            left += 1
            continue
        to = _usi_sq_to_py(m[2], m[3], b)
        what = (EXAMPLE_FILES[which][1] + " の手" if which in EXAMPLE_FILES else "指した手" if which in (BEST_PREMATE, BEST_BLUNDER)
                else "正解手" if which == BEST_MATE else "水匠5 の手")
        label = "%s　%s　%s %s" % (labels[n], "先手番" if b else "後手番", what, _move_text(m, feats[n], b))
        pairs.append((n, to if drop else _usi_sq_to_py(m[0], m[1], b), None if drop else to, label,
                      usi_to_action_id(m, b)))
    rule = "駒打ちでない" if which == BEST_DROP else "駒打ちの"
    return feats, pairs, "%s。%d 局面のうち、手が%s %d 局面を除く %d 局面" % (note, len(moves), rule, left, len(pairs))


def _pair_ratio(att, n, h, a, b):
    """Weight from square a to b over the even 1/81; with no b, the largest from a."""
    row = att[n, h, a]
    return float(row.max() if b is None else row[b]) * 81


_best_cache: dict = {}


def _best_attention(model_path, which):
    """Every T block's attention on these positions, kept once computed."""
    if (model_path, which) not in _best_cache:
        _best_cache[(model_path, which)] = _best_attention_once(model_path, which)
    return _best_cache[(model_path, which)]


def _best_attention_once(model_path, which):
    feats, pairs, note = _best_positions(which)
    net = _get_py_model(model_path, "cpu")
    blocks = [i for i, t in enumerate(net.blocks_type.split("_")) if t == "T"]
    if not blocks:
        raise gr.Error("このモデルには Transformer ブロックがないので Attention はありません")
    att = None
    with torch.no_grad():
        for s in range(0, len(feats), 64):
            a = net.get_attn_table(feats[s:s + 64])["att_table"]
            att = a if att is None else [torch.cat([x, y]) for x, y in zip(att, a)]
    return feats, pairs, note, blocks, att


def _best_table(model_path, which):
    _, pairs, note, blocks, att = _best_attention(model_path, which)
    rows = []
    for k, i in enumerate(blocks):
        for h in range(att[k].shape[1]):
            r = [_pair_ratio(att[k], n, h, a, b) for n, a, b, *_ in pairs]
            rows.append(["第%dTブロック（第%dブロック）" % (k + 1, i + 1), "第%dヘッド" % (h + 1),
                         round(sum(r) / len(r), 3), round(min(r), 3), round(max(r), 3)])
    rows.sort(key=lambda r: -r[2])
    what = ("「打つ先のマス」からの重みの最大" if which == BEST_DROP
            else "「動かす駒のマス → 行き先のマス」の重み")
    return note + "。値は%s × 81（1 なら均等と同じ）" % what, rows


def _best_detail(model_path, which, k, h):
    _, pairs, _, _, att = _best_attention(model_path, which)
    rows = [[n, label, round(_pair_ratio(att[k], n, h, a, b), 3)] for n, a, b, label, _ in pairs]
    return sorted(rows, key=lambda r: -r[2])


def _move_text(usi, board_state, is_black):
    """A move as the paper writes it (▲4七桂打); the USI string if the piece cannot be read."""
    try:
        return usi_kanji(usi, board_state, is_black)
    except Exception:
        return usi


def _best_figure(model_path, which, k, h, n, scale):
    """One head from the move's square, with the move as an arrow (a drop: a frame in the square)
    and its name in the legend; the position's name is in the GUI's table, not in the figure."""
    from tsume_shogi import action_id_to_usi
    feats, pairs, _, _, att = _best_attention(model_path, which)
    a, b, label, aid = next((a, b, label, aid) for m, a, b, label, aid in pairs if m == n)
    raw = [x[n].numpy() for x in att]
    usi = action_id_to_usi(int(aid), "先手番" in label)
    model_move = which in EXAMPLE_FILES or which in (BEST_PREMATE, BEST_BLUNDER)
    fig = visualize_single_head(raw, (a // 9, a % 9), layer_idx=k, head_idx=h, board_state=feats[n:n + 1], scale=scale,
                                moves=[(usi, label.split("　")[-1], "k" if model_move else "#2ca02c", model_move)],
                                title_note="（打つ先，駒のないマス）" if b is None else "")
    return _fig_to_pil(fig)


def _best_hand(model_path, which, choice):
    """The hand-piece contribution for the chosen position and its move, as its own figure:
    a hand piece has no square, so the Attention Map cannot show it."""
    if not choice:
        return None
    n = int(choice.split(":")[0])
    feats, pairs, _, _, _ = _best_attention(model_path, which)
    label, action = next((label, action) for m, _, _, label, action in pairs if m == n)
    net = _get_py_model(model_path, "cpu")
    vo, ve, _ = hand_piece_contribution(net, feats[n:n + 1], target="value")
    po, pe, _ = hand_piece_contribution(net, feats[n:n + 1], target="policy", action_idx=action)
    move = label.split()[-1]
    dropped = _HAND_ORDER.index(move[0]) if len(move) > 1 and move[1] == "*" else None
    return _fig_to_pil(visualize_hand_contribution(vo, ve, po, pe, pol_label="(%s)" % move, dropped=dropped))


def _spread_figure():
    """How even the attention of R3(RRT) becomes as it is trained: for each T block, the standard
    deviation of the logits q.k/sqrt(d) over the keys (averaged over the queries, heads and
    positions of set D), at three checkpoints. 0 means every weight equal."""
    from restnet.learner.network.block_unit import TransformerBlock
    feats = _best_positions(BEST_PREMATE)[0]
    points = [(20000, "models/9x9_shogi/mid/R3RRT/weight_iter_20000.pt"),
              (60000, "models/9x9_shogi/mid/R3RRT/weight_iter_60000.pt"),
              (100000, "models/9x9_shogi/eval/R3RRT/model/weight_iter_100000.pt")]
    spread = []
    for _, path in points:
        net = _get_py_model(path, "cpu")
        blocks = [m for m in net.modules() if isinstance(m, TransformerBlock)]
        seen = []
        hooks = [b.register_forward_pre_hook(lambda m, a: seen.append(a[0])) for b in blocks]
        with torch.no_grad():
            net(feats)
            for h in hooks:
                h.remove()
            row = []
            for b, t in zip(blocks, seen):
                if t.dim() == 4:
                    t = b.conv_to_token(t)
                z = b.ln1(t)
                q, k = b.MSA.projq(z), b.MSA.projk(z)
                row.append(float((torch.einsum("bhqd,bhkd->bhqk", q, k) * b.MSA.scaling).std(-1).mean()))
        spread.append(row)
    fig, ax = plt.subplots(figsize=(5.2, 3.2))
    for k, color in zip(range(len(spread[0])), ("#2a78d6", "#eb6834", "#1baf7a")):
        ax.plot([p for p, _ in points], [r[k] for r in spread], "o-", color=color, lw=2, label="第%dTブロック（第%dブロック）" % (k + 1, (4, 7, 10)[k]))
    ax.set_xlabel("学習の最適化のステップ", fontsize=9)
    ax.set_ylabel("q・k の標準偏差（0 なら均等）", fontsize=9)
    ax.set_ylim(bottom=0)
    ax.grid(color="#e6e5e0", linewidth=0.6)
    ax.spines[["top", "right"]].set_visible(False)
    ax.legend(fontsize=8, frameon=False)
    fig.tight_layout()
    note = "　".join("%d ステップ：%s" % (p, "・".join("%.3f" % v for v in r)) for (p, _), r in zip(points, spread))
    return _fig_to_pil(fig), "R3(RRT) の T1・T2・T3 の q・k の標準偏差（D の局面）　" + note


def _best_choices(model_path, which):
    """Every position of the set, as "n: label", for the position menu."""
    _, pairs, _, _, _ = _best_attention(model_path, which)
    return ["%d: %s" % (n, label) for n, _, _, label, _ in pairs]


def _best_all(model_path, which, choice):
    """One position, every T block and head, from the square the move starts from
    (the square dropped on for E); saved as a PNG, its path returned."""
    import tempfile
    if not choice:
        return None
    n = int(choice.split(":")[0])
    feats, pairs, _, blocks, att = _best_attention(model_path, which)
    a, label = next((a, label) for m, a, _, label, _ in pairs if m == n)
    raw = [x[n].numpy() for x in att]
    fig = visualize_per_head(raw, (a // 9, a % 9), board_state=feats[n:n + 1])
    from xai_analysis import _disp_sq, _is_white_to_move
    heads = raw[0].shape[0]
    r, c = _disp_sq(a // 9, a % 9, _is_white_to_move(feats[n:n + 1]))
    import matplotlib.patches as mpatches
    for ax in fig.axes:   # the query square framed in black, as visualize_single_head does
        ax.add_patch(mpatches.Rectangle((c - 0.5, r - 0.5), 1, 1, linewidth=2, edgecolor="k", facecolor="none", zorder=5))
    for k, i in enumerate(blocks):
        for h in range(heads):
            fig.axes[k * heads + h].set_title("第%dTブロック（第%dブロック） 第%dヘッド  max %.2f" % (
                k + 1, i + 1, h + 1, float(raw[k][h, a].max()) * 81), fontsize=8)
    fig.suptitle("%s\n%s　起点（黒枠）からの Attention。各図を [0, 1] に正規化、max は重み × 81"
                 % (_model_name(model_path), label),
                 fontsize=9)
    img = _fig_to_pil(fig)
    out = os.path.join(tempfile.gettempdir(), "xai_attention", "9x9_all.png")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    img.save(out)
    return out


def _step_best(model_path, which, choice, d):
    choices = _best_choices(model_path, which)
    if not choices:
        return None
    i = choices.index(choice) if choice in choices else (-1 if d > 0 else 0)
    return choices[(i + d) % len(choices)]


def _save_candidate(label, model, png):
    """Copy the figure to data/attention_candidates/ and note it in
    data/attention_selected.tsv (the same files as the dobutsu viewer)."""
    import datetime
    import shutil
    if not png:
        return "保存する図がない"
    os.makedirs("data/attention_candidates", exist_ok=True)
    n = len([f for f in os.listdir("data/attention_candidates") if f.startswith("9x9_")]) + 1
    dst = "data/attention_candidates/9x9_%03d.png" % n
    shutil.copy(png, dst)
    name = _model_name(model) if model else str(model)
    row = [datetime.datetime.now().isoformat(timespec="seconds"), "9x9", label or "", name, "all", "", "paper", dst]
    with open("data/attention_selected.tsv", "a") as f:
        f.write("\t".join(row) + "\n")
    return "保存した：" + dst


def _fig_to_pil(fig: plt.Figure) -> Image.Image:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight")
    buf.seek(0)
    img = Image.open(buf).copy()
    buf.close()
    plt.close(fig)
    return img



# ── Gradio UI ──────────────────────────────────────────────────────────────────

_DESC = """
## ResTNet Shogi — XAI Analysis

| Method | Paper |
|---|---|
| **Perturbation/Occlusion** | Zeiler & Fergus, ECCV 2014 |
| **Integrated Gradients** | Sundararajan et al., ICML 2017 |
| **Attention Rollout** | Abnar & Zuidema, ACL 2020 |
"""

with gr.Blocks(title="ResTNet XAI") as demo:
    gr.Markdown(_DESC)

    # ── SGF 情報パネル ──────────────────────────────────────────────────────────
    with gr.Accordion("① SGF ファイル情報を確認する（手数選択の参考に）", open=False):
        gr.Markdown(
            "**使い方**:\n"
            "1. SGF ファイルのパスを入力し「ファイル情報を表示」で局数・手数分布を確認\n"
            "2. ゲーム番号を入力し「value の推移を表示」でそのゲームの形勢グラフを確認\n"
            "3. グラフの赤い点線（形勢最大変動）付近の手数を、下の XAI 解析の「手数」欄に入力"
        )
        with gr.Row():
            info_sgf_path = gr.Textbox(
                label="SGF file path",
                placeholder="shogi_9x9_gaz_2R1T2R1T_P_TV_n50/sgf/5.sgf",
                scale=3,
            )
            info_btn = gr.Button("ファイル情報を表示", scale=1)
        info_summary_out = gr.Textbox(label="ファイル統計", lines=7, interactive=False)
        info_hist_out    = gr.Image(label="各局の手数分布", type="pil")

        with gr.Row():
            info_game_idx = gr.Number(value=0, precision=0, label="ゲーム番号", scale=1)
            value_btn     = gr.Button("value の推移を表示", scale=1)
        value_info_out  = gr.Textbox(label="形勢情報（推奨手数が表示されます）",
                                     lines=4, interactive=False)
        value_chart_out = gr.Image(label="value の推移のグラフ（赤点線=形勢最大変動）", type="pil")

        info_btn.click(
            fn=_sgf_overview,
            inputs=[info_sgf_path],
            outputs=[info_summary_out, info_hist_out],
        )
        value_btn.click(
            fn=_sgf_value_chart,
            inputs=[info_sgf_path, info_game_idx],
            outputs=[value_info_out, value_chart_out],
        )

    # ── 詰将棋 Attention Map 解析 ──────────────────────────────────────────────
    gr.Markdown("---")
    with gr.Accordion("② 詰将棋 Attention Map 解析（有名局面でアテンションを可視化）", open=True):
        gr.Markdown(
            "有名詰将棋局面を SFEN で入力し、**正解の一手**を USI 表記で与えると、\n"
            "IJCAI-25 論文スタイルで **Attention Map** と **Attention Rollout** を可視化します。\n\n"
            "- **Attention Map**: 指定ヘッドが正解手のマスから盤面のどこに重みを向けているか（生のAttention値、論文Figure5と同じ）\n"
            "- **Attention Rollout**: 全レイヤーの Attention を掛け合わせた値\n\n"
            "USI 表記例: 盤上の駒移動 `7g7f`、成り `2b3c+`、打ち `G*4b`"
        )
        with gr.Row():
            with gr.Column(scale=1, min_width=300):
                _models = _latest_models()
                tsume_model_in = gr.Dropdown(
                    _models, allow_custom_value=True,
                    value=next((m for m in _models if "R3RRT" in m), _models[0] if _models else None),
                    label="Model path (.pt)（各構成の最新。fg_* は SL のモデル、eval/10T_fg と eval/rl_*_from_sl は SL から始めた RL。パスの手入力も可）",
                )
                tsume_preset_in = gr.Dropdown(
                    choices=["（カスタム入力）"] + TSUME_NAMES,
                    value="（カスタム入力）",
                    label="詰将棋プリセット（選択でSFEN・正解手を自動入力）",
                )
                tsume_sfen_in = gr.Textbox(
                    label="SFEN（局面を入力）",
                    value="",
                    placeholder="例: lnsgkgsnl/1r5b1/ppppppppp/... b - 1",
                    lines=2,
                )
                tsume_move_in = gr.Textbox(
                    label="正解の一手（USI表記）",
                    value="",
                    placeholder="例: G*5b  / 7g7f  / 2b3c+",
                )
                tsume_desc_out = gr.Textbox(
                    label="局面の説明",
                    value="",
                    lines=4, interactive=False,
                )
                tsume_board_source_in = gr.Radio(
                    choices=["SFEN入力", "自己対局SGF"],
                    value="SFEN入力",
                    label="盤面ソース（自己対局SGFを選ぶと下のSGF設定を使用）",
                )
                with gr.Accordion("自己対局SGF 設定（C++ build + conf が必要）", open=False):
                    tsume_sgf_path_in = gr.Textbox(
                        label="SGF path",
                        value="shogi_9x9_restnet64_v2/sgf/300.sgf",
                    )
                    tsume_conf_path_in = gr.Textbox(
                        label="Config path (.cfg)",
                        value="shogi_9x9_restnet64_v2/shogi_9x9_restnet64_v2.cfg",
                    )
                    with gr.Row():
                        tsume_game_idx_in = gr.Number(
                            label="Game index", value=0, precision=0)
                        tsume_move_idx_in = gr.Number(
                            label="Move index（その手を指す前の局面）", value=40, precision=0)
                    gr.Markdown(
                        "※ 300.sgf は多数の自己対局を含む集合ファイル。"
                        "Game index は 0〜(局数-1)、範囲外は自動で範囲の端の値になります。"
                    )
                    gr.Markdown(
                        "自己対局SGFでは、その手数で**実際に指された手**を、起点を決める手と IG の手として"
                        "使います（SFEN欄は無視）。"
                    )
                tsume_gpu_in = gr.Checkbox(label="Use GPU (if available)", value=True)
                tsume_run_btn = gr.Button("詰将棋 XAI 解析を実行", variant="primary", size="lg")
                tsume_log_out = gr.Textbox(label="Log", lines=5, interactive=False)

            with gr.Column(scale=2):
                gr.Markdown(
                    "**Attention Map（論文スタイル）**\n\n"
                    "起点のマス＝入力した手の移動元（駒打ちなら打つ先）。どちらの表示でも黒枠。赤いほどそのマスへの重みが大きい。\n"
                    "レイヤー・ヘッドを変えると、そのレイヤー・ヘッドの図を描き直す（モデル再実行なし）。"
                )
                with gr.Row():
                    tsume_layer_sl = gr.Slider(
                        minimum=1, maximum=3, step=1, value=1,
                        label="Layer（Tブロック番号）1〜3",
                    )
                    tsume_head_sl = gr.Slider(
                        minimum=1, maximum=4, step=1, value=1,
                        label="Head（アテンションヘッド番号）1〜4",
                    )
                tsume_scale_in = gr.Radio(
                    ["均等値 1/81 基準（比、固定の目盛り）", "最小〜最大で正規化（論文スタイル）"],
                    value="均等値 1/81 基準（比、固定の目盛り）",
                    label="色の目盛り（最小〜最大は均等に近いヘッドでも差を全色域に引き伸ばす）",
                )
                tsume_subunif_in = gr.Checkbox(
                    value=False,
                    label="一様分布を引く（起点自身への重みを 0 にし 1/N を基準に強調・非論文。最小〜最大のときのみ）",
                )
                tsume_attn_out = gr.Image(label="Attention Map（論文スタイル）", type="pil", format="png")
                gr.Markdown("**Attention Rollout** — 全レイヤーの Attention を掛け合わせた値")
                tsume_rollout_out = gr.Image(label="Attention Rollout", type="pil")
                gr.Markdown("**Integrated Gradients** — この局面の入力ごとの寄与（赤=出力を上げる寄与）")
                tsume_ig_target_in = gr.Radio(
                    choices=["指定した手（詰将棋の正解手、または棋譜で指された手）", "モデルの手（policy が最大の合法手）"],
                    value="指定した手（詰将棋の正解手、または棋譜で指された手）",
                    label="IG — Policy の説明対象",
                )
                tsume_ig_base_in = gr.Radio(
                    choices=["全部 0", "駒と持ち駒を 0（同じ局面の回数・手番・手数は残す）"],
                    value="全部 0",
                    label="IG の基準",
                )
                with gr.Row():
                    tsume_ig_value_out  = gr.Image(label="IG — Value（手番側から見た勝ちやすさ）", type="pil")
                    tsume_ig_policy_out = gr.Image(label="IG — Policy（選んだ手）", type="pil")
                gr.Markdown("同じ IG を盤と持ち駒の棒に分けた図（論文の 1 段の幅に置く用）")
                with gr.Row():
                    tsume_igv_board_out = gr.Image(label="IG — Value の盤", type="pil", format="png")
                    tsume_igv_bars_out = gr.Image(label="IG — Value の持ち駒", type="pil", format="png")
                    tsume_igp_board_out = gr.Image(label="IG — Policy の盤", type="pil", format="png")
                    tsume_igp_bars_out = gr.Image(label="IG — Policy の持ち駒", type="pil", format="png")
                gr.Markdown("**Occlusion / Perturbation** — 各マスを 0 にして出力変化を測定（赤=0 にすると出力が下がるマス）")
                with gr.Row():
                    tsume_occ_value_out  = gr.Image(label="Occlusion — Value", type="pil")
                    tsume_occ_policy_out = gr.Image(label="Occlusion — Policy", type="pil")
                gr.Markdown(
                    "**持ち駒寄与（試作）** — 持ち駒は盤面全体に一様展開されAttentionでは局在化"
                    "できないため、持ち駒を1枚相手に渡して出力変化をスカラーで測定（駒種別・"
                    "先後別）。※持ち駒の寄与の扱いは本体論文で検討予定の暫定手法。")
                tsume_hand_out = gr.Image(label="持ち駒寄与（Value / Policy）", type="pil")
                gr.Markdown("**持ち駒を相手に渡したときの Attention の変化**（入力の手が駒打ちのとき。起点＝打つ先のマス。"
                            "持っているときの比 − その駒を相手に1枚渡したときの比）と、**持ち駒を打つ確率の盤**（○ 入力の手の打つ先）")
                tsume_handattn_out = gr.Image(label="打つ駒を持っているときと1枚相手に渡した後の Attention の差（上と同じブロック・ヘッド。赤＝持っていると多い、青＝少ない）", type="pil")
                tsume_drop_out = gr.Image(label="持ち駒を打つ確率の盤（入力した手とモデルの手が駒打ちのとき、その駒だけ）", type="pil")

        # State: raw_heads / dots_table / board_state / source_square を保持
        _tsume_raw_heads_state  = gr.State(value=None)   # list of (H,N,N) arrays
        _tsume_dots_state       = gr.State(value=None)   # list of (1,H,N,N) tensors
        _tsume_board_state_st   = gr.State(value=None)   # torch tensor (CPU)
        _tsume_src_sq_state     = gr.State(value=None)   # (row, col) or None
        _tsume_extra_state = gr.State(value=None)   # the arrows, and the map after giving a hand piece

        def _tsume_preset_change(name):
            if name == "（カスタム入力）":
                return gr.update(), gr.update(), gr.update()
            pos = _TSUME_BY_NAME.get(name)
            if pos is None:
                return gr.update(), gr.update(), gr.update()
            return pos["sfen"], pos["answer_usi"], pos["description"]

        tsume_preset_in.change(
            fn=_tsume_preset_change,
            inputs=[tsume_preset_in],
            outputs=[tsume_sfen_in, tsume_move_in, tsume_desc_out],
        )

        def _run_tsume(model_path, sfen, usi_move, use_gpu, layer_idx, head_idx,
                       subtract_uniform, scale_mode, ig_policy_target,
                       board_source, sgf_path, conf_path, game_idx, move_idx, ig_baseline="全部 0"):
            import sys, os
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))
            from tsume_shogi import sfen_to_tensor, _usi_sq_to_py, usi_to_action_id

            model_path = model_path.strip()
            if not model_path or not os.path.isfile(model_path):
                raise gr.Error(f"Model not found: {model_path}")

            device = "cuda" if (use_gpu and torch.cuda.is_available()) else "cpu"

            if board_source == "自己対局SGF":
                # ── self-play position loaded from an SGF via the C++ env ──────────
                from xai_analysis import _parse_sgf_game, sgf_file_stats
                from tsume_shogi import action_id_to_usi
                sgf_path  = (sgf_path or "").strip()
                conf_path = (conf_path or "").strip()
                if not sgf_path or not os.path.isfile(sgf_path):
                    raise gr.Error(f"SGF not found: {sgf_path}")
                if not conf_path or not os.path.isfile(conf_path):
                    raise gr.Error("自己対局SGFの読み込みには conf(.cfg) が必要です。")
                # clamp indices into valid ranges (file may hold many games)
                stats  = sgf_file_stats(sgf_path)
                ng     = stats["num_games"]
                gi_req = int(game_idx)
                gi     = max(0, min(gi_req, ng - 1))
                tot_g  = stats["move_counts"][gi] if gi < len(stats["move_counts"]) else 0
                mi_req = int(move_idx)
                mi     = max(0, min(mi_req, max(0, tot_g - 1)))
                clamp_note = []
                if gi != gi_req:
                    clamp_note.append(f"game {gi_req}→{gi} (0–{ng-1})")
                if mi != mi_req:
                    clamp_note.append(f"move {mi_req}→{mi} (0–{tot_g-1})")
                try:
                    board_state, board_info = load_board_from_sgf(
                        sgf_path, conf_path, "shogi",
                        game_idx=gi, move_idx=mi, device=device,
                    )
                except Exception as e:
                    raise gr.Error(f"Failed to load SGF board: {e}")
                # actual self-play move played at this ply (the "answer" move)
                moves, total = _parse_sgf_game(sgf_path, gi)
                if 0 <= mi < total:
                    player_char, action_id = moves[mi]
                    is_black = (player_char == "B")
                    try:
                        usi_move = action_id_to_usi(action_id, is_black)
                    except Exception as e:
                        usi_move = ""
                        log_note = f"(move decode failed: {e})"
                    else:
                        log_note = ""
                else:
                    is_black, usi_move, log_note = True, "", "(no move at this ply)"
                sfen = f"[SGF {os.path.basename(sgf_path)} game {gi} move {mi}/{total}]"
                log = [f"Device: {device}", f"Board: {sfen} (of {ng} games)",
                       f"Self-play move: {usi_move} {log_note}"]
                if clamp_note:
                    log.append("clamped: " + ", ".join(clamp_note))
            else:
                # ── SFEN input path (tsume / manual) ──────────────────────────────
                sfen     = sfen.strip()
                usi_move = usi_move.strip()
                if not sfen:
                    raise gr.Error("SFENを入力してください。")
                if not usi_move:
                    raise gr.Error("正解の一手（USI）を入力してください。")
                log      = [f"Device: {device}", f"SFEN: {sfen}", f"Move: {usi_move}"]
                is_black = sfen.split()[1].lower() == "b" if len(sfen.split()) > 1 else True
                try:
                    board_state = sfen_to_tensor(sfen, device=device)
                except Exception as e:
                    raise gr.Error(f"SFEN parse error: {e}")

            # ── Attention（論文スタイル + Rollout + Pre-softmax） ─────────────────
            py_model     = _get_py_model(model_path, device)
            pre_data     = get_pre_softmax_data(py_model, board_state, device=device)
            raw_heads    = [a[0].cpu().numpy() for a in pre_data["att_table"]]
            if not raw_heads:
                raise gr.Error("このモデルには Transformer ブロックがないので Attention はありません")
            dots_table   = pre_data["dots_table"]   # list of (1, H, N, N) tensors
            num_layers   = len(raw_heads)
            num_heads    = raw_heads[0].shape[0]
            log.append(f"Transformer: {num_layers} layers × {num_heads} heads")
            log.append(f"Pre-softmax logits captured: {len(dots_table)} layer(s)")

            # クエリ位置: 盤上移動 → 移動元、打ち駒 → 打つ先
            src_sq = None
            if "*" not in usi_move:
                core = usi_move.rstrip("+")
                if len(core) >= 4:
                    src_flat = _usi_sq_to_py(core[0], core[1], is_black)
                    src_sq   = (src_flat // 9, src_flat % 9)
            else:
                dest = usi_move[2:]
                if len(dest) >= 2:
                    src_flat = _usi_sq_to_py(dest[0], dest[1], is_black)
                    src_sq   = (src_flat // 9, src_flat % 9)

            li = max(0, min(int(layer_idx) - 1, num_layers - 1))
            hi = max(0, min(int(head_idx)  - 1, num_heads  - 1))

            # compute rollout from raw_heads
            import numpy as _np
            N_sq = board_size * board_size if (board_size := 9) else 81
            eye = _np.eye(N_sq)
            rollout_mat = None
            for rh in raw_heads:
                a_fused = rh.mean(axis=0) + eye
                a_fused /= a_fused.sum(axis=-1, keepdims=True)
                rollout_mat = a_fused if rollout_mat is None else rollout_mat @ a_fused

            # arrows: the move given (the move played, for a game record) and the model's own
            # move, the legal move with the highest policy (only where the legal moves are known)
            from tsume_shogi import _GAME_MOVES, legal_moves
            marks = []
            if usi_move:
                marks.append((usi_move, "%s %s" % ("実際に指された手" if sfen.strip() in _GAME_MOVES else "指定した手",
                                                   _move_text(usi_move, board_state, is_black)), "#2ca02c", False))
            legal = legal_moves(sfen) if board_source != "自己対局SGF" else None
            if legal:
                with torch.no_grad():
                    pol = py_model(board_state)["policy"][0].cpu()
                top = max(legal, key=lambda m: float(pol[usi_to_action_id(m, is_black)]))
                name = _model_name(model_path)
                marks.append((top, "%s の手 %s" % (name, _move_text(top, board_state, is_black)), "k", True))
                log.append(f"Model's move (legal, highest policy): {top}")

            attn_img = None
            rollout_img = None
            if src_sq is not None:
                attn_img = _fig_to_pil(
                    visualize_single_head(
                        raw_heads, src_sq,
                        layer_idx=li, head_idx=hi,
                        board_state=board_state,
                        subtract_uniform=subtract_uniform,
                        scale="ratio" if scale_mode.startswith("均等") else "minmax",
                        moves=marks,
                        title_note="（打つ先，駒のないマス）" if "*" in usi_move else "",
                    )
                )
                if rollout_mat is not None:
                    rollout_img = _fig_to_pil(
                        visualize_rollout(
                            rollout_mat,
                            source_square=src_sq,
                            board_state=board_state,
                        )
                    )

            # ── Integrated Gradients on the SFEN board ───────────────────────────
            # Explain the network output for THIS position. Value = the value output;
            # policy = the specified correct move (converted to its action_id).
            ig_value_img = None
            ig_policy_img = None
            ig_parts = [None] * 4   # value board, value bars, policy board, policy bars
            try:
                # the inputs that raise (red) or lower (blue) the output, from the chosen baseline (IG の基準);
                # the hand pieces, which have no square, as bars (xai_analysis.visualize_ig_parts)
                from xai_analysis import (integrated_gradients_inputs, ig_parts_9x9, visualize_ig_parts,
                                          _draw_moves, _draw_board_grid, _draw_piece_overlay, _disp_map,
                                          _is_white_to_move, usi_kanji, pieces_removed, SHOGI_PIECE_PLANES)
                flip = _is_white_to_move(board_state)
                gote_drop = flip and any(m[0][1] == "*" for m in marks)

                def ig_figure(ig, title, part="both"):
                    board, own, enemy, rest = ig_parts_9x9(ig)

                    def overlay(ax):
                        _draw_board_grid(ax, line_color="#5a3a1a")
                        _draw_piece_overlay(ax, board_state, flip=flip)
                    return _fig_to_pil(visualize_ig_parts(_disp_map(board, flip), own, enemy, rest, title,
                                                          moves=lambda ax: _draw_moves(ax, marks, flip),
                                                          piece_overlay=overlay, flip=gote_drop, part=part))

                bs0 = board_state.to(next(py_model.parameters()).device)   # the model's device: a CPU input to a GPU model fails
                removed = ig_baseline.startswith("駒と持ち駒")
                base = pieces_removed(bs0, SHOGI_PIECE_PLANES) if removed else torch.zeros_like(bs0)
                base_name = "駒と持ち駒を 0" if removed else "全部 0"
                ig_v = integrated_gradients_inputs(py_model, bs0, target="value", baseline=base)
                with torch.no_grad():
                    gap = float(py_model(bs0)["value"]) - float(py_model(base)["value"])
                log.append("IG-value (baseline: %s): sum %+.4f, output - output(baseline) %+.4f" % (base_name, ig_v.sum(), gap))
                v_title = "IG（基準：%s）：value（手番側から見た勝ちやすさ）" % base_name
                ig_value_img = ig_figure(ig_v, v_title)
                ig_parts[0:2] = [ig_figure(ig_v, v_title, p) for p in ("board", "bars")]

                # policy target: the specified correct move, or the model's own top move
                action_idx = None
                if not ig_policy_target.startswith("モデルの手"):
                    try:
                        action_idx = usi_to_action_id(usi_move, is_black)
                    except Exception as e:
                        log.append(f"IG-policy: could not convert '{usi_move}' → action_id ({e}); "
                                   "explaining the model's top move instead")
                if action_idx is None:
                    with torch.no_grad():
                        action_idx = int(py_model(bs0)["policy"][0].argmax())
                from tsume_shogi import action_id_to_usi as _aid2usi
                mv_usi = _aid2usi(int(action_idx), is_black)
                ig_p = integrated_gradients_inputs(py_model, bs0, target="policy", action_idx=action_idx, baseline=base)
                log.append("IG-policy (baseline: %s): %s, sum %+.4f" % (base_name, mv_usi, ig_p.sum()))
                mv_title = "IG（基準：%s）：policy（%sの確率）" % (base_name, usi_kanji(mv_usi, board_state, is_black))   # as the paper writes it
                ig_policy_img = ig_figure(ig_p, mv_title)
                ig_parts[2:4] = [ig_figure(ig_p, mv_title, p) for p in ("board", "bars")]

                # the largest weight from the query in each T block, and the overlap of the top 5 squares of IG and of the head
                if src_sq is not None:
                    import numpy as np   # np is also imported further down in this function, so it is local here
                    q = src_sq[0] * 9 + src_sq[1]
                    log.append("各 T ブロックの起点からの 4 ヘッドの最大（重み×81）：" + "　".join(
                        "第%dTブロック %.3f" % (k + 1, float(rh[:, q].max()) * 81) for k, rh in enumerate(raw_heads)))
                    top_att = set(np.argsort(-raw_heads[li][hi, q])[:5].tolist())
                    for name, ig in (("value", ig_v), ("policy", ig_p)):
                        top_ig = set(np.argsort(-np.abs(ig_parts_9x9(ig)[0]).flatten())[:5].tolist())
                        log.append("IG（%s）の |値| 上位 5 マスと第%dTブロックの第%dヘッドの重みの上位 5 マスの重なり：%d（偶然 %.2f）"
                                   % (name, li + 1, hi + 1, len(top_att & top_ig), 25 / 81))
                ig_action_idx = action_idx   # reuse for occlusion policy target
            except Exception as e:
                log.append(f"IG failed: {e}")
                ig_action_idx = None

            # ── Occlusion / Perturbation on the same board ───────────────────────
            # Set each square to 0 and measure the output change (Zeiler & Fergus 2014).
            occ_value_img = None
            occ_policy_img = None
            try:
                attr_ov, _ = occlusion(py_model, board_state, target="value", device=device)
                log.append(f"Occ-value: range [{attr_ov.min():.4f}, {attr_ov.max():.4f}]")
                occ_value_img = _fig_to_pil(visualize_perturbation(
                    attr_ov, title="Occlusion — Value sensitivity",
                    board_state=board_state,
                ))
                attr_op, occ_action = occlusion(
                    py_model, board_state, target="policy",
                    action_idx=ig_action_idx, device=device,
                )
                log.append(f"Occ-policy: action={occ_action}, "
                           f"range [{attr_op.min():.4f}, {attr_op.max():.4f}]")
                occ_policy_img = _fig_to_pil(visualize_perturbation(
                    attr_op, title=f"Occlusion — Policy sensitivity (action {occ_action})",
                    board_state=board_state,
                ))
            except Exception as e:
                log.append(f"Occlusion failed: {e}")

            # ── Hand-piece contribution (non-spatial; see paper limitation) ──────
            hand_img = None
            try:
                vo, ve, _ = hand_piece_contribution(py_model, board_state,
                                                    target="value", device=device)
                po, pe, hact = hand_piece_contribution(
                    py_model, board_state, target="policy",
                    action_idx=ig_action_idx, device=device)
                pol_lbl = f"({_move_text(usi_move, board_state, is_black)})" if usi_move else f"(action {hact})"
                dropped = _HAND_ORDER.index(usi_move[0]) if len(usi_move) > 1 and usi_move[1] == "*" else None
                hand_img = _fig_to_pil(visualize_hand_contribution(
                    vo, ve, po, pe, pol_label=pol_lbl, dropped=dropped))
                log.append(f"Hand-contrib: value own max={float(vo.max()):+.4f}, "
                           f"enemy max={float(ve.max()):+.4f}")
            except Exception as e:
                log.append(f"Hand contribution failed: {e}")

            # ── Hand pieces on the board: the attention change, and where they would be dropped ──
            handattn_img = drop_img = None
            extra = {"marks": marks}
            try:
                import numpy as np
                from xai_analysis import _HAND_KANJI_LBL, visualize_drop_policy
                letter = usi_move[0] if len(usi_move) > 1 and usi_move[1] == "*" else None
                if letter in _HAND_ORDER and src_sq is not None:
                    i = _HAND_ORDER.index(letter)
                    given = board_state.clone()
                    given[:, 31 + i] -= 1.0
                    given[:, 38 + i] += 1.0
                    raw_given = [a[0].cpu().numpy() for a in get_pre_softmax_data(py_model, given, device=device)["att_table"]]
                    extra.update(raw_given=raw_given, given=given.cpu(), note="%sを持っている − 1枚渡した後" % _HAND_KANJI_LBL[letter])
                    handattn_img = _fig_to_pil(visualize_single_head(
                        raw_heads, src_sq, layer_idx=li, head_idx=hi, board_state=board_state,
                        moves=marks, title_note=extra["note"], minus_heads=raw_given))
                with torch.no_grad():
                    probs_all = py_model(board_state)["policy"][0].cpu().numpy()
                # only the pieces of the move given and of the model's own move, when they are drops
                model_drop = next((m for m, _, _, dashed in extra["marks"] if dashed and m[1] == "*"), None)
                pieces = {m[0] for m in (usi_move, model_drop) if m and len(m) > 1 and m[1] == "*"}
                probs, rings, model_rings = {}, {}, {}
                for k, pc in enumerate(_HAND_ORDER):
                    if float(board_state[0, 31 + k, 0, 0]) <= 0 or pc not in pieces:
                        continue
                    grid = np.zeros(81)
                    for f in range(1, 10):
                        for rk in "abcdefghi":
                            try:
                                grid[_usi_sq_to_py(str(f), rk, is_black)] = probs_all[usi_to_action_id("%s*%d%s" % (pc, f, rk), is_black)]
                            except Exception:
                                pass   # not a legal square for this piece in the action space
                    probs[_HAND_KANJI_LBL[pc]] = grid
                    if letter == pc:
                        rings[_HAND_KANJI_LBL[pc]] = _usi_sq_to_py(usi_move[2], usi_move[3], is_black)
                    if model_drop and model_drop[0] == pc:
                        model_rings[_HAND_KANJI_LBL[pc]] = _usi_sq_to_py(model_drop[2], model_drop[3], is_black)
                if probs:
                    drop_img = _fig_to_pil(visualize_drop_policy(probs, board_state=board_state, marks=rings,
                                                                 model_marks=model_rings))
            except Exception as e:
                log.append(f"Hand-piece maps failed: {e}")

            bs_cpu = board_state.cpu()
            return (attn_img, rollout_img, ig_value_img, ig_policy_img,
                    occ_value_img, occ_policy_img, hand_img, handattn_img, drop_img,
                    raw_heads, dots_table, bs_cpu, src_sq, extra,
                    "\n".join(log), *ig_parts)

        tsume_run_btn.click(
            fn=_run_tsume,
            inputs=[tsume_model_in, tsume_sfen_in, tsume_move_in,
                    tsume_gpu_in, tsume_layer_sl, tsume_head_sl, tsume_subunif_in,
                    tsume_scale_in, tsume_ig_target_in,
                    tsume_board_source_in, tsume_sgf_path_in, tsume_conf_path_in,
                    tsume_game_idx_in, tsume_move_idx_in, tsume_ig_base_in],
            outputs=[tsume_attn_out, tsume_rollout_out,
                     tsume_ig_value_out, tsume_ig_policy_out,
                     tsume_occ_value_out, tsume_occ_policy_out, tsume_hand_out,
                     tsume_handattn_out, tsume_drop_out,
                     _tsume_raw_heads_state, _tsume_dots_state,
                     _tsume_board_state_st, _tsume_src_sq_state, _tsume_extra_state,
                     tsume_log_out,
                     tsume_igv_board_out, tsume_igv_bars_out, tsume_igp_board_out, tsume_igp_bars_out],
        )

        # Pre-softmax出力先
        with gr.Row():
            tsume_presoftmax_out = gr.Image(
                label="Pre-softmax Logits（softmax前のQ·K内積、約60倍コントラスト）",
                type="pil",
            )

        # レイヤー / ヘッド変更で Attention Map + Pre-softmax を再描画
        def _update_attn_head(raw_heads, dots_table, board_state, src_sq, extra, layer_idx, head_idx,
                              subtract_uniform, scale_mode):
            if raw_heads is None or src_sq is None:
                return gr.update(), gr.update(), gr.update()
            extra = extra or {}
            num_layers = len(raw_heads)
            num_heads  = raw_heads[0].shape[0]
            li = max(0, min(int(layer_idx) - 1, num_layers - 1))
            hi = max(0, min(int(head_idx)  - 1, num_heads  - 1))
            bs = board_state if board_state is not None else None

            scale = "ratio" if scale_mode.startswith("均等") else "minmax"
            attn_img = _fig_to_pil(
                visualize_single_head(raw_heads, src_sq, layer_idx=li, head_idx=hi,
                                      board_state=bs, subtract_uniform=subtract_uniform,
                                      scale=scale, moves=extra.get("marks"))
            )
            hand_img = gr.update()
            if extra.get("raw_given") is not None:
                hand_img = _fig_to_pil(
                    visualize_single_head(raw_heads, src_sq, layer_idx=li, head_idx=hi, board_state=bs,
                                          moves=extra.get("marks"), title_note=extra["note"],
                                          minus_heads=extra["raw_given"]))

            pre_img = None
            if dots_table:
                pre_img = _fig_to_pil(
                    visualize_pre_softmax_single_head(
                        dots_table, src_sq, layer_idx=li, head_idx=hi, board_state=bs
                    )
                )

            return attn_img, pre_img, hand_img

        for _sl in [tsume_layer_sl, tsume_head_sl, tsume_subunif_in, tsume_scale_in]:
            _sl.change(
                fn=_update_attn_head,
                inputs=[_tsume_raw_heads_state, _tsume_dots_state,
                        _tsume_board_state_st, _tsume_src_sq_state, _tsume_extra_state,
                        tsume_layer_sl, tsume_head_sl, tsume_subunif_in, tsume_scale_in],
                outputs=[tsume_attn_out, tsume_presoftmax_out, tsume_handattn_out],
            )

    # ── 手の行き先への Attention ───────────────────────────────────────────────
    gr.Markdown("---")
    with gr.Accordion("手の行き先への Attention（全ブロック・全ヘッド）", open=True):
        gr.Markdown(
            "動物将棋と同じ判定。起点＝選んだ集まりの手で動かす駒のマス、行き先＝その手で駒が移るマス"
            "（駒を取る手も同じマス）。値は起点から行き先への重み × 81 の平均で、1 なら均等と同じ。"
            "手が駒打ちの局面は除く。「水匠5 の手が駒打ちの局面（持ち駒）」の集まりだけは駒打ちの局面で、起点＝打つ先のマス、値＝そこからの重みの最大。")
        with gr.Row():
            _bm = _latest_models()
            best_model_in = gr.Dropdown(_bm, allow_custom_value=True, scale=3,
                                        value=next((m for m in _bm if "R3RRT" in m), _bm[0] if _bm else None),
                                        label="モデル")
            best_set_in = gr.Radio(BEST_SETS, value=BEST_ENGINE, scale=3, label="局面と手")
            best_btn = gr.Button("計算する", variant="primary", scale=1)
        best_note = gr.Textbox(label="対象", lines=2, interactive=False)
        best_table = gr.Dataframe(headers=["ブロック", "ヘッド", "行き先への比（平均）", "最小", "最大"],
                                  interactive=False,
                                  label="平均の大きい順。行をクリックすると、そのヘッドの局面ごとの値が下に出る")
        best_head = gr.State(None)
        best_detail = gr.Dataframe(headers=["番号", "局面と手", "行き先への比"], interactive=False,
                                   label="選んだヘッドの局面ごとの値（大きい順）。行をクリックすると、その局面の図が下に出る")
        best_scale_in = gr.Radio(["論文と同じ（最小〜最大で [0, 1] に正規化）", "均等値 1/81 基準（比、固定の目盛り）"],
                                 value="論文と同じ（最小〜最大で [0, 1] に正規化）", label="色の目盛り")
        best_img = gr.Image(label="起点からの Attention（どちらの表示でも黒枠）。右上のボタンで保存", type="pil")
        best_pick = gr.State(None)
        gr.Markdown("**局面を選んで、全 T ブロック・全ヘッドを並べて見る**（上の表を使わずに選べる）")
        with gr.Row():
            best_pos_in = gr.Dropdown([], label="局面（選んだ集まりの全局面）", scale=4)
            best_prev = gr.Button("← 前の局面", scale=1)
            best_next = gr.Button("次の局面 →", scale=1)
        best_all_img = gr.Image(label="選んだ局面の全 T ブロック・全ヘッド（起点＝動かす駒のマス、駒打ちは打つ先のマス）",
                                type="filepath")
        best_hand_img = gr.Image(label="持ち駒の寄与（選んだ局面とその手。右上のボタンで保存）", type="pil")
        gr.Markdown("### 学習で Attention が均等になる過程（R3(RRT)、3 つの checkpoint）")
        spread_btn = gr.Button("標準偏差の図を描く（CPU で約1分）")
        spread_img = gr.Image(label="T ブロックごとの q・k の標準偏差（右上のボタンで保存）", type="pil")
        spread_note = gr.Textbox(label="数値", lines=2)
        with gr.Row():
            best_save = gr.Button("この図を候補に保存（data/attention_candidates/）", scale=1)
            best_saved = gr.Textbox(label="保存", lines=1, scale=3)

        def _pick_best_head(model_path, which, data, evt: gr.SelectData):
            row = data.values[evt.index[0]] if hasattr(data, "values") else data[evt.index[0]]
            k = int(row[0][1:].split("（")[0]) - 1
            h = int(row[1][3:]) - 1
            return (k, h), _best_detail(model_path, which, k, h)

        def _pick_best_position(model_path, which, head, data, scale, evt: gr.SelectData):
            row = data.values[evt.index[0]] if hasattr(data, "values") else data[evt.index[0]]
            n = int(row[0])
            return n, _best_figure(model_path, which, *head, n, "ratio" if scale.startswith("均等") else "minmax")

        def _rescale(model_path, which, head, n, scale):
            if head is None or n is None:
                return None
            return _best_figure(model_path, which, *head, n, "ratio" if scale.startswith("均等") else "minmax")

        best_btn.click(_best_table, [best_model_in, best_set_in], [best_note, best_table])
        best_table.select(_pick_best_head, [best_model_in, best_set_in, best_table], [best_head, best_detail])
        best_detail.select(_pick_best_position,
                           [best_model_in, best_set_in, best_head, best_detail, best_scale_in], [best_pick, best_img])
        best_scale_in.change(_rescale, [best_model_in, best_set_in, best_head, best_pick, best_scale_in], best_img)
        for c in (best_model_in, best_set_in):
            c.change(lambda m, w: gr.update(choices=_best_choices(m, w), value=None), [best_model_in, best_set_in],
                     best_pos_in)
        best_btn.click(lambda m, w: gr.update(choices=_best_choices(m, w), value=None), [best_model_in, best_set_in],
                       best_pos_in)
        best_pos_in.change(_best_all, [best_model_in, best_set_in, best_pos_in], best_all_img)
        best_pos_in.change(_best_hand, [best_model_in, best_set_in, best_pos_in], best_hand_img)
        spread_btn.click(_spread_figure, None, [spread_img, spread_note])
        best_prev.click(lambda m, w, c: _step_best(m, w, c, -1), [best_model_in, best_set_in, best_pos_in], best_pos_in)
        best_next.click(lambda m, w, c: _step_best(m, w, c, 1), [best_model_in, best_set_in, best_pos_in], best_pos_in)
        best_save.click(_save_candidate, [best_pos_in, best_model_in, best_all_img], best_saved)

    # ── Relative Position Bias 可視化 ───────────────────────────────────────────
    gr.Markdown("---")
    with gr.Accordion("③ Relative Position Bias 可視化（モデルが学習した位置依存性）", open=False):
        gr.Markdown(
            "各Tブロック・各ヘッドの相対位置ごとのバイアスを可視化します。\n\n"
            "- **赤** = 正バイアス（その位置への Attention の重みを大きくする）\n"
            "- **青** = 負バイアス（その位置への Attention の重みを小さくする）\n"
            "- 学習が進んでいないと全て白（ゼロ付近）になります\n\n"
            "クエリ位置（緑×）からの相対バイアスを9×9盤面上に表示します。"
        )
        with gr.Row():
            bias_model_in = gr.Textbox(
                label="Model path (.pt)",
                value="shogi_9x9_restnet64_v2/model/weight_iter_60000.pt",
                placeholder="shogi_9x9_gaz_2R1T2R1T_P_TV_n50/model/weight_iter_200.pt",
                scale=3,
            )
            bias_gpu_in = gr.Checkbox(label="Use GPU", value=False, scale=1)
        with gr.Row():
            bias_row_in = gr.Number(value=4, precision=0, label="クエリ行 (0〜8)", scale=1)
            bias_col_in = gr.Number(value=4, precision=0, label="クエリ列 (0〜8)", scale=1)
            bias_btn    = gr.Button("Relative Bias を表示", variant="primary", scale=2)
        bias_log_out = gr.Textbox(label="Log", lines=3, interactive=False)
        bias_img_out = gr.Image(label="Relative Position Bias（全レイヤー×全ヘッド）", type="pil")

        def _run_bias(model_path, use_gpu, qrow, qcol):
            model_path = model_path.strip()
            if not model_path or not os.path.isfile(model_path):
                raise gr.Error(f"Model not found: {model_path}")
            device = "cuda" if (use_gpu and torch.cuda.is_available()) else "cpu"
            py_model = _get_py_model(model_path, device)
            bias_maps = get_relative_bias_maps(py_model)
            if not bias_maps:
                return "relative_bias_table が見つかりませんでした。", None
            num_layers = len(bias_maps)
            num_heads  = len(bias_maps[0])
            src_sq = (int(qrow), int(qcol))
            fig = visualize_relative_bias(bias_maps, source_square=src_sq)
            log = f"relative_bias: {num_layers} T-layer(s) × {num_heads} head(s)  query={src_sq}"
            return log, _fig_to_pil(fig)

        bias_btn.click(
            fn=_run_bias,
            inputs=[bias_model_in, bias_gpu_in, bias_row_in, bias_col_in],
            outputs=[bias_log_out, bias_img_out],
        )


if __name__ == "__main__":
    demo.launch(
        server_name="0.0.0.0",
        server_port=None,
        share=False,
        show_error=True,
        theme=gr.themes.Soft(),
    )
