"""
Shogi positions for ResTNet XAI analysis: 1-move mates and the positions of a
professional game, with their answers.

The input features and the action ids come from the C++ environment the network
was trained with (build/shogi, env_py), not from a second encoder in Python.
"""

from __future__ import annotations
import os
import numpy as np
import torch

_ROOT = os.path.dirname(os.path.abspath(__file__))
_SHOGI_ACTION_SIZE = 11259   # kShogiPolicySize, minizero/minizero/environment/shogi/shogi.h:24
_env_py = None
_action_ids: dict[bool, dict[str, int]] = {}


def _env_module():
    """env_py of build/shogi, loaded and initialised once."""
    global _env_py
    if _env_py is None:
        from xai_analysis import _load_build_so
        _env_py = _load_build_so(os.path.join(_ROOT, "build", "shogi"), "env_py")
        _env_py.init(os.path.join(_ROOT, "configs", "9x9_shogi", "RRTRRT-bigserver.cfg"))
    return _env_py


# ── coordinate helpers ─────────────────────────────────────────────────────────

def _usi_sq_to_py(file_ch: str, rank_ch: str, is_black: bool) -> int:
    """
    USI square (e.g. '5', 'e') → Python flat index (row*9 + col).
    col 0 = 1筋, col 8 = 9筋 (canonical C++ convertAZ / getFeatures frame).
    """
    shogi_file = int(file_ch)        # 1..9  (1筋..9筋)
    shogi_rank = ord(rank_ch) - ord("a") + 1  # 1..9 (a=一段..i=九段)
    row = shogi_rank - 1
    col = shogi_file - 1             # canonical (C++ convertAZ): 1筋→col0, 9筋→col8
    sq = row * 9 + col
    return (80 - sq) if not is_black else sq


# ── public API ─────────────────────────────────────────────────────────────────

def sfen_to_tensor(sfen: str, device: str = "cpu") -> torch.Tensor:
    """
    The (1, 362, 9, 9) float32 input of a SFEN position, from the C++ getFeatures().

    A position of a game in _GAME_MOVES is replayed from the initial position, so
    the 7 previous positions are filled as in training. Any other SFEN has only the
    current position; the history planes are zeros.
    """
    if sfen.strip() in _GAME_MOVES:
        return _replay(_GAME_MOVES[sfen.strip()]).to(device)
    env = _env_module().Env()
    if not env.set_from_sfen(sfen.strip()):
        raise ValueError(f"Invalid SFEN: {sfen!r}")
    return _features(env).to(device)


def _features(env) -> torch.Tensor:
    return torch.tensor(np.asarray(env.get_features(), dtype=np.float32).reshape(1, 362, 9, 9))


def _replay_env(moves: list[str]):
    """The C++ environment after the USI moves from the initial position."""
    env = _env_module().Env()
    env.reset()
    for m in moves:
        env.act({a.to_console_string(): a for a in env.get_legal_actions()}[m])
    return env


def _replay(moves: list[str]) -> torch.Tensor:
    """Features after playing the USI moves from the initial position."""
    return _features(_replay_env(moves))


def legal_moves(sfen: str) -> list[str] | None:
    """The legal moves (USI) of a preset that comes from a game record; None for any
    other SFEN, whose legal moves this module cannot work out."""
    if sfen.strip() not in _GAME_MOVES:
        return None
    return [a.to_console_string() for a in _replay_env(_GAME_MOVES[sfen.strip()]).get_legal_actions()]


def usi_to_action_id(move: str, is_black: bool = True) -> int:
    """
    The action id of a USI move ('7g7f', '2b3c+', 'P*5e') for the side to move.

    env_py has no call that turns a move string into an id without a position, so
    the ids are looked up in a table of every action's string, made once per side.
    The table does not depend on the position: a drop onto an occupied square still
    has its id. The ids of moves that leave the board all print 'PASS' and are left out.
    """
    if is_black not in _action_ids:
        env_py = _env_module()
        player = env_py.Player.player_1 if is_black else env_py.Player.player_2
        table = {env_py.Action(i, player).to_console_string(): i for i in range(_SHOGI_ACTION_SIZE)}
        table.pop("PASS", None)
        _action_ids[is_black] = table
    move = move.strip()
    if move not in _action_ids[is_black]:
        raise ValueError(f"Cannot parse move: {move!r}")
    return _action_ids[is_black][move]


def action_id_to_usi(action_id: int, is_black: bool = True) -> str:
    """The USI string of an action id of the side to move (ShogiAction::toConsoleString)."""
    env_py = _env_module()
    return env_py.Action(int(action_id), env_py.Player.player_1 if is_black else env_py.Player.player_2).to_console_string()


# ── famous tsume positions ────────────────────────────────────────────────────

# Each entry: {name, sfen, answer_usi, description}
# All positions verified by hand: initial state has no check, answer move delivers checkmate.
TSUME_POSITIONS: list[dict] = [
    {
        "name": "第13問 1手詰め（歩成）",
        "sfen": "6k2/9/5SP2/4b4/9/9/9/9/9 b -2rb4g3s4n4l17p 1",
        "answer_usi": "3c3b+",
        "description": (
            "後手玉3一、後手角5四。▲3二歩成（と金）。\n"
            "と金には4三の銀が利いているため△同玉と取れず、逃げ場を塞いで詰み。\n"
            "▲3二銀成は△同角で不詰め（銀を動かす手は不正解）。"
        ),
    },
    {
        "name": "第14問 1手詰め（香打）",
        "sfen": "6B2/7n1/7pk/9/7PP/9/9/9/9 b L2rb4g4s3n3l15p 1",
        "answer_usi": "L*1d",
        "description": (
            "後手玉1三、守りの桂2二、歩2三。▲1四香。\n"
            "1四には1五歩が利いていて△同玉不可。1二には香が利いている。\n"
            "2二桂は3一角と1三玉の間でピンされ△同桂と取れない。"
        ),
    },
    {
        "name": "第15問 1手詰め（飛成・二段ロケット）",
        "sfen": "7k1/6g2/5s1p1/5pp2/8R/9/9/9/8L b r2b3g3s4n3l15p 1",
        "answer_usi": "1e1a+",
        "description": (
            "後手玉2一。飛(1五)と香(1九)が縦に並ぶ「二段ロケット」。▲1一飛成。\n"
            "龍には1九香が利いていて△同玉不可。3一には龍の横利き、2二には斜め利きがあり、\n"
            "3二には後手の金がいる。▲1二飛成は△3一玉で失敗。"
        ),
    },
    {
        "name": "第16問 1手詰め（銀不成）",
        "sfen": "6+B1l/6S1k/6pp1/5p2p/9/9/9/9/9 b 2rb4g3s4n3l14p 1",
        "answer_usi": "3b2a",
        "description": (
            "後手玉1二。▲2一銀不成で王手。1一は後手香、2三は後手歩で塞がり、\n"
            "1三・2二は3一馬の斜め利きが通る。▲2一馬は2二の利きが消え\n"
            "△1三玉で失敗（不成が正解）。"
        ),
    },
    {
        "name": "藤井-羽生2018 60手目（先手番）",
        "sfen": "l7l/1r2gkg1p/2n1p1np1/p1ppsspR1/1p3p2L/P1P1S1P2/1PSPP1N2/2G2G3/LNK6 b B2Pbp 61",
        "answer_usi": "2d2i",
        "description": (
            "第11回朝日杯将棋オープン戦 準決勝 藤井聡太 対 羽生善治、60手目（先手番）。\n"
            "分布内の中盤局面で policy の entropy が小さい（0.44）。実戦次手は▲2九飛。"
        ),
    },
    {
        "name": "藤井-羽生2018 80手目（先手番）",
        "sfen": "lr6l/4gk2p/2n1pgnp1/3p2p2/P1p1sps1L/2P1S4/LP1PP1N2/1G3G3/1NK4R1 b B4Pbs2p 81",
        "answer_usi": "5f5e",
        "description": (
            "同一対局の80手目（先手番）。policy の entropy が小さい（0.48）。\n"
            "実戦次手は▲5五銀（モデルの policy が最大の手とも一致）。"
        ),
    },
    {
        "name": "藤井-羽生2018 103手目（後手番）",
        "sfen": "lr5p+R/4g1b1p/2n1p1nP1/3p1kp2/P4ps1L/3B2n2/LP+pPP1N2/G3K1G2/s+p7 w GSL3Ps2p 104",
        "answer_usi": "S*5e",
        "description": (
            "同一対局の103手目（▲6六角）の後、後手番。実戦次手は▽5五銀打（駒打ち）。"
        ),
    },
    {
        "name": "藤井-羽生2018 118手目（寄せ・先手番）",
        "sfen": "lr5p+R/4g2+Pp/2+P1pbn2/3p2p2/P3kp2L/6n2/LP+pPP1N2/G3K1G2/s+pb6 b GSNL2P2s2p 119",
        "answer_usi": "N*4g",
        "description": (
            "同一対局の118手目（先手番）。実戦次手は▲4七桂打で、次に羽生が投了。\n"
            "終盤の寄せ局面で policy の entropy が大きい（3.13）。"
        ),
    },
    {
        "name": "藤井-羽生2018 投了図（後手番）",
        "sfen": "lr5p+R/4g2+Pp/2+P1pbn2/3p2p2/P3kp2L/6n2/LP+pPPNN2/G3K1G2/s+pb6 w GSL2P2s2p 120",
        "answer_usi": "",
        "description": (
            "同一対局の最終局面（▲4七桂打まで、後手番）。ここで羽生が投了。\n"
            "120手目は指されないため query 手は空（必要なら任意の手を手入力）。"
        ),
    },
]

# 藤井聡太 対 羽生善治, the semifinal of the 11th Asahi Cup (2018-02-17), 119 moves, won by black.
# From the record on https://sakidori-ch.com/fujiisouta-20180217 (credited to 連盟モバイル), read
# with move 86 as 8九歩成 (the page says 8九飛成, which cannot be played) and move 115 as 5五銀打
# (the page leaves out 打); so read, the positions after moves 60, 80 and 118 equal the SFENs above.
FUJII_HABU_2018 = """
    2g2f 8c8d 7g7f 4a3b 6i7h 8d8e 8h7g 3c3d 7i6h 4c4d 3i4h 7a6b 4g4f 6c6d 4h4g 6b6c 4g5f 6c5d
    5i6i 3a4b 6i7i 6a5b 2f2e 2b3c 3g3f 4b4c 2i3g 5a4b 9g9f 9c9d 1g1f 1c1d 4i4h 7c7d 4f4e 4d4e
    7g3c+ 2a3c 2e2d 2c2d 2h2d P*2c 2d2i B*4d B*7g 4d7g+ 6h7g 8a7c B*1g B*4d 1g4d 4c4d 1f1e 1d1e
    P*2d 2c2d 1i1e P*1b 2i2d P*2c 2d2i 7d7e 7g6f 9d9e 9f9e P*9g 9i9g 8e8f 8g8f 8b8f P*8g 8f8a
    3f3e 4d3e 6f5e P*8h 7h8h 5d5e P*4c 3b4c 5f5e S*9i 8h9h P*8h 2i2c+ 8h8i+ 7i6h B*3b 2c2b P*2a
    2b1a N*3f 4h3h 7e7f P*2c 7f7g+ 6h5h 4c4d P*4c 4b4c 5e4d 4c4d B*6f S*5e 6f5e 4d5e S*5f 5e5d
    2c2b+ 3b4c P*7d 3e4f 7d7c+ B*7i S*5e 4f5e 5f5e 5d5e N*4g
""".split()

# SFEN of a preset -> the moves that lead to it, to fill the history planes
_GAME_MOVES: dict[str, list[str]] = {
    p["sfen"]: FUJII_HABU_2018[:int(p["sfen"].split()[3]) - 1]
    for p in TSUME_POSITIONS if p["name"].startswith("藤井-羽生2018")
}

TSUME_NAMES: list[str] = [p["name"] for p in TSUME_POSITIONS]
_TSUME_BY_NAME: dict[str, dict] = {p["name"]: p for p in TSUME_POSITIONS}


def get_tsume(name: str) -> dict:
    """Return position dict by name, or raise KeyError."""
    return _TSUME_BY_NAME[name]
