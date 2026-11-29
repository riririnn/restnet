#!/bin/bash
# Write one config per architecture compared in the ResTNet paper's 9x9 Go
# experiment (Table 1), ported to one of our games. Eleven 6-block arrangements
# of residual (R) and Transformer (T) blocks, not all 64 possible ones.
#
# configs/GAME/RRTRRT.cfg is the template. Every generated file is identical
# to it apart from the two header lines and nn_blocks_type, so a change to the
# paper settings is made once in the template and re-generated from here.
#
# The file name is the paper's own name for the architecture. The paper counts
# a run of one block type where it can, 6R and 5R1T, and spells the block order
# out where counting cannot express it, TRRRRT and RRTRRT. Both notations
# appear in Table 1. nn_blocks_type inside each file always spells it out.
#
# Usage:
#   ./scripts/train/gen_arch_configs.sh GAME [OUTPUT_DIR]
#   ./scripts/train/gen_arch_configs.sh GAME --sweep DIR ITERATIONS
#
#   GAME        dobutsu or minishogi
#   --sweep     all 64 block orders x 4, 8, 16 heads into DIR/configs, and the
#               run lists DIR/list1.txt, DIR/list2.txt, DIR/step0.txt
set -e

GAME=${1:?usage: $0 GAME [OUTPUT_DIR]}
TEMPLATE=configs/${GAME}/RRTRRT.cfg
OUT=${2:-configs/${GAME}}

# the second header line names the board; the rest of the header is the template's
case $GAME in
    dobutsu) BOARD="Ported to the 3x4 board" GAME_TITLE="Dobutsu Shogi" ;;
    minishogi) BOARD="Ported to the 5x5 board" GAME_TITLE="Minishogi" ;;
    *) echo "unknown game: $GAME" >&2; exit 1 ;;
esac

# arrangement:paper name:win rate against the paper's 9x9 Go baseline
ARCHS=(
    "RRRRRR:6R:54.60%, the convolution-only baseline"
    "TTTTTT:6T:39.85%, transformer-only"
    "RRRRRT:5R1T:56.00%, CoAtNet-like"
    "RRRRTT:4R2T:51.75%, CoAtNet-like"
    "RRRTTT:3R3T:47.85%, CoAtNet-like"
    "RRTTTT:2R4T:37.40%, CoAtNet-like"
    "RTTTTT:1R5T:31.15%, CoAtNet-like"
    "TRRRRT:TRRRRT:43.90%, interleaved"
    "RTRRRT:RTRRRT:54.35%, interleaved"
    "RRTRRT:RRTRRT:60.80%, interleaved, the paper's best"
    "RRRTRT:RRRTRT:49.10%, interleaved"
)

if [[ ! -f $TEMPLATE ]]; then
    echo "template not found: $TEMPLATE" >&2
    exit 1
fi

# Sweep mode: every order of 6 R/T blocks x 4, 8 and 16 heads (RRRRRR once:
# it has no T block), with the learning rate halved at 70% and 90% of the
# total steps as in the ResTNet paper. Also writes the run lists for
# scripts/train/train_archs.sh --list; each line is "RUN CONFIG WORKERS".
if [[ $OUT == --sweep ]]; then
    SET=${3:?usage: $0 GAME --sweep DIR ITERATIONS}
    ITER=${4:?usage: $0 GAME --sweep DIR ITERATIONS}
    SEED=20261125 # the day the sweep was decided; the seed only makes the random order repeatable
    template_body=$(cat "$TEMPLATE")
    steps=$(sed -nE 's/^learner_training_step=([0-9]+).*/\1/p' "$TEMPLATE")
    width=$(sed -nE 's/^nn_num_hidden_channels=([0-9]+).*/\1/p' "$TEMPLATE")
    total=$((ITER * steps))
    decay="$((total * 7 / 10)),$((total * 9 / 10))"
    # a set in use must not change under the sweep: generate into a new folder instead
    for f in "$SET/configs" "$SET/list1.txt" "$SET/list2.txt" "$SET/step0.txt" "$SET/runs.tsv"; do
        [[ -e $f ]] && { echo "$f exists; generate into a new folder" >&2; exit 1; }
    done
    mkdir -p "$SET/configs"
    n=0
    for i in $(seq 0 63); do
        order=""
        for b in 5 4 3 2 1 0; do (((i >> b) & 1)) && order+=T || order+=R; done
        blocks_type=$(echo "$order" | sed 's/./&_/g; s/_$//')
        heads=(4 8 16)
        [[ $order == RRRRRR ]] && heads=(4)
        for h in "${heads[@]}"; do
            ((width % h == 0)) || { echo "width $width cannot be split into $h heads" >&2; exit 1; }
            name=$order
            [[ $order != RRRRRR ]] && name+=_h$h
            f=$SET/configs/$name.cfg
            printf '%s\n' "$template_body" \
                | sed -e "1s|.*|# MiniZero / ResTNet Configuration File for ${GAME_TITLE} (${name})|" \
                      -e "2s|.*|# Sweep of block orders and head counts: ${order}, ${h} heads, ${ITER} iterations. ${BOARD}|" \
                      -e "s|^nn_blocks_type=[^ ]*|nn_blocks_type=${blocks_type}|" \
                      -e "/^nn_blocks_type=/a nn_num_heads=${h} # attention heads in each T block" \
                      -e "s|^learner_lr_decay_steps=.*|learner_lr_decay_steps=${decay} # 70% and 90% of ${total} steps, as in the ResTNet paper|" \
                      -e "s|^zero_end_iteration=.*|zero_end_iteration=${ITER} # ${ITER} iterations x ${steps} steps|" \
                      -e "s|^zero_num_parallel_games=.*|zero_num_parallel_games=512 # not used: the self-play workers get -b from scripts/train/train_archs.sh (runs.tsv column b)|" \
                      -e "s|^zero_num_threads=.*|zero_num_threads=8 # not used: the self-play workers get -c from scripts/train/train_archs.sh (runs.tsv column c)|" \
                      -e "/^# Paper settings reproduced here/,/^# The paper says nothing about seeds/c\\# ${ITER} iterations x ${steps} steps = ${total} training steps; learning rate 0.02, halved at steps ${decay}." \
                > "$f"
            # each key exactly once, with the intended value
            if grep -q "^# Paper settings\|70,000" "$f"; then
                echo "self-check failed: $f still has the paper-settings comment of the template" >&2
                exit 1
            fi
            for want in "nn_blocks_type=${blocks_type}" "nn_num_heads=${h}" "learner_lr_decay_steps=${decay}" "zero_end_iteration=${ITER}"; do
                if [[ $(grep -c "^${want%%=*}=" "$f") != 1 || $(grep -c "^${want} " "$f") != 1 ]]; then
                    echo "self-check failed: $f should have exactly one line $want" >&2
                    exit 1
                fi
            done
            n=$((n + 1))
        done
    done

    # list 1: the 11 orders trained on this PC (RRRRRR and TTTTTT first), TTTTTT and
    # RRTRRT with 8 and 16 heads, 3 repeats, then the other orders with an even and
    # then an odd number of T blocks, all 4 heads. List 2: 8 and 16 heads for the
    # other orders, then 3 more repeats.
    pc=$(for entry in "${ARCHS[@]}"; do echo "${entry%%:*}"; done)
    python3 - "$SET" "$SEED" $pc <<'PY'
import random, sys
out, seed, pc = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
r = random.Random(seed)
name = lambda o, h: o if o == "RRRRRR" else "%s_h%d" % (o, h)
orders = [format(i, "06b").replace("0", "R").replace("1", "T") for i in range(64)]
first = ["RRRRRR", "TTTTTT"] + r.sample([o for o in pc if o not in ("RRRRRR", "TTTTTT")], len(pc) - 2)
rep1 = ["RRRRRR", "TTTTTT", "RRTRRT"]
even = r.sample([o for o in orders if o.count("T") % 2 == 0 and o not in pc], 24)
odd = r.sample([o for o in orders if o.count("T") % 2 == 1 and o not in pc], 29)
list1 = [(name(o, 4), name(o, 4)) for o in first]
list1 += [(name(o, h), name(o, h)) for o in ("TTTTTT", "RRTRRT") for h in (8, 16)]
list1 += [(name(o, 4) + "_r2", name(o, 4)) for o in rep1]
list1 += [(name(o, 4), name(o, 4)) for o in even + odd]
heads = r.sample([o for o in orders if o not in ("RRRRRR", "TTTTTT", "RRTRRT")], 61)
list2 = [(name(o, h), name(o, h)) for o in heads for h in (8, 16)]
list2 += [(name(o, 4) + "_r2", name(o, 4)) for o in r.sample([o for o in pc if o not in rep1], 3)]
step0 = [("step0_RRRRRR", "RRRRRR", 5), ("step0_RRRRRR_w1", "RRRRRR", 1), ("step0_TTTTTT_h4", "TTTTTT_h4", 5)]
for file, rows, head in (("list1.txt", list1, "# seed %d" % seed), ("list2.txt", list2, "# seed %d" % seed),
                         ("step0.txt", step0, "# Step 0: speed with 5 and 1 workers")):
    with open("%s/%s" % (out, file), "w") as f:
        f.write(head + "\n" + "".join("%s %s %d\n" % ((row + (5,))[:3]) for row in rows))
print("list1.txt %d runs, list2.txt %d runs, step0.txt %d runs" % (len(list1), len(list2), len(step0)))
PY
    echo "wrote $n configs to $SET/configs/; learning rate halved at steps $decay of $total"
    exit 0
fi
mkdir -p "$OUT"

# the template is one of the eleven, so read it before anything is overwritten
template_body=$(cat "$TEMPLATE")

for entry in "${ARCHS[@]}"; do
    IFS=: read -r seq_name paper_name note <<<"$entry"

    # RRTRRT -> R_R_T_R_R_T
    blocks_type=$(echo "$seq_name" | sed 's/./&_/g; s/_$//')

    printf '%s\n' "$template_body" \
        | sed -e "1s|.*|# MiniZero / ResTNet Configuration File for ${GAME_TITLE} (${paper_name})|" \
              -e "2s|.*|# ResTNet paper Table 1: ${note}. ${BOARD}|" \
              -e "s|^nn_blocks_type=[^ ]*|nn_blocks_type=${blocks_type}|" \
        > "${OUT}/${paper_name}.cfg"
done

echo "wrote ${#ARCHS[@]} configs to ${OUT}/"
grep -h '^nn_blocks_type=' "${OUT}"/*.cfg | sort -u | wc -l | xargs echo "distinct block layouts:"
