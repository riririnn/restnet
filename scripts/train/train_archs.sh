#!/bin/bash
# Train every architecture the ResTNet paper compares on 9x9 Go, one after
# another, on one of our games: dobutsu (3x4) or minishogi (5x5).
#
# The learning rate schedule is set in the configs, not here. All eleven get the
# same one, which is what the comparison needs.
#
# Runs are sequential, not parallel: eleven runs sharing one GPU would each be
# slower and the wall-clock total no better.
#
# One run failing does not stop the rest. A GPU fault stopped 6T at iteration 11
# on 2026-09-12, and the nine architectures not yet trained were not run, because
# this script used to exit on the first failure. Days of queued work should not
# all stop because of one transient fault. Failures are collected and reported at the end,
# and the exit status is nonzero if there were any.
#
# Keeping every checkpoint of all eleven runs would need about 360GB, more than
# this disk has free, so each finished run is thinned: one .pt every KEEP_EVERY
# iterations, and only the last .pkl. The .pkl is twice the size of the .pt
# because it also contains the SGD momentum, which only a resume needs. Fifty points
# is plenty to draw a curve. Set KEEP_EVERY=1 to keep everything.
#
# Usage:
#   ./scripts/train/train_archs.sh GAME [ITERATIONS] [ARCH]...
#
#   GAME        dobutsu or minishogi; configs come from configs/GAME/
#   ITERATIONS  iterations per architecture (default 500, the paper's count)
#   ARCH        which ones to run, e.g. RRTRRT 6R (default: all eleven)
#
# Environment:
#   OUT         where the runs go: models/OUT/<ARCH> (default: models/GAME/<ARCH>),
#               so a new set can be kept next to the one before it
#   KEEP_EVERY  keep one checkpoint every this many iterations (default 10)
#   RESUME      1 continues a half-finished run instead of leaving it alone
#   RUN_ARGS    extra arguments for quick-run, e.g. on a bigger machine:
#               RUN_ARGS="-b 512 -c 8 -conf_str zero_num_threads=16:zero_num_parallel_games=1024:learner_num_thread=16"
#
# List mode, for the sweep of block orders and head counts (inside the container):
#   ./scripts/train/train_archs.sh GAME ITERATIONS --list models/GAME/SET/list1.txt
#
#   Each line of the list is "RUN CONFIG WORKERS" (scripts/train/gen_arch_configs.sh --sweep
#   writes the lists). The runs go in order to models/GAME/SET/RUN, trained from
#   models/GAME/SET/configs/CONFIG.cfg with WORKERS self-play workers. One row per
#   attempt goes to models/GAME/SET/runs.tsv (ok, failed or stopped); the hours of a
#   run are the sum of its rows after its last failed row. A run whose last row is
#   "ok" at ITERATIONS is skipped. A failed run stops the sweep until its folder is
#   moved to models/GAME/SET/failed/; then it is trained again. Touch
#   models/GAME/SET/STOP to end the sweep before the next run. The list is read
#   once, so an edit takes effect at the next start. One sweep per game at a time
#   (lock models/GAME/.sweep.lock).
#
#   PORT         zero server port (default 9998: 9999 belongs to the 9x9 training)
#   B, C         games and threads per self-play worker (default 512 and 8)
#   STALL_MIN    stop a run whose Training.log has not changed for this many minutes (default 0, never)
#   MIN_FREE_GB  do not start a run with less free space than this (default 20)
#   KEEP_LAST    the last checkpoints kept by thinning, besides every KEEP_EVERY-th (default 5)
#   RESUME       1 continues a run that was stopped, or cut off without a row (reboot, lost container)
#   LR_MISMATCH_OK  1 allows configs whose learning-rate steps are not 70% and 90% of ITERATIONS (Step 0)
#   CHECK_CODE   0 skips the check that the training code is the code of the first run (tests only)
#
# A finished run is skipped, so re-running the script fills in what is missing.
# An interrupted run is NOT resumed here: zero-server asks
# "(R)estart / (C)ontinue / (Q)uit?" and that answer should be a person's.
set -e

GAME=${1:?usage: $0 GAME [ITERATIONS] [ARCH]...}
shift
ITER=${1:-500}
shift || true
KEEP_EVERY=${KEEP_EVERY:-10}

# Thin a finished run: one .pt every KEEP_EVERY iterations, only the last .pkl.
# Runs after training, never during, so a resume always has its checkpoint.
prune_run() {
    local dir=$1 step=$2 final=$3
    [[ $KEEP_EVERY -le 1 ]] && return 0
    local before after
    before=$(du -sm "$dir/model" | cut -f1)
    for f in "$dir"/model/weight_iter_*.pt; do
        local n=${f##*weight_iter_}
        n=${n%.pt}
        # keep the last KEEP_LAST (at least the last one), and every KEEP_EVERY-th iteration
        ((n > final - ${KEEP_LAST:-1} * step || n == final)) && continue
        (((n / step) % KEEP_EVERY == 0)) && continue
        # started from the host, the container wrote the files as root and this cannot
        # delete them; say so and go on to the next run instead of exiting under set -e
        rm -f "$f" 2>/dev/null || { echo "      not pruned: ${dir}/model is not writable (owned by root); delete the extra checkpoints with docker later" >&2; return 0; }
    done
    find "$dir/model" -name 'weight_iter_*.pkl' ! -name "weight_iter_${final}.pkl" -delete 2>/dev/null || true
    after=$(du -sm "$dir/model" | cut -f1)
    echo "      pruned ${dir}/model: ${before}MB -> ${after}MB"
}

# Valid-run check of one run folder. Prints one tab-separated line: state, reason,
# block order and head count read from the final .pt, parameter count, self-play
# connections at the last server start, number of server starts, mean self-play
# seconds per iteration, number of broken self-play games the server dropped.
check_run() { # RUN_DIR WORKERS ORDER HEADS STEPS_PER_ITER
    python3 - "$@" "$ITER" "$B" "$C" <<'PY'
import datetime, glob, os, re, signal, sys
signal.signal(signal.SIGINT, signal.SIG_IGN)  # a Ctrl+C during the check must not lose the row of this attempt
d, workers, order, heads, steps, iters, b, c = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6]), sys.argv[7], sys.argv[8]
read = lambda f: open(os.path.join(d, f), errors="replace").read() if os.path.exists(os.path.join(d, f)) else ""
fail = []
final = iters * steps
pts = sorted(int(re.search(r"weight_iter_(\d+)\.pt$", f).group(1)) for f in glob.glob(d + "/model/weight_iter_*.pt"))
if not pts or pts[-1] != final:
    fail.append("largest checkpoint %s, not %d" % (pts[-1] if pts else "none", final))
log = read("Training.log")
if log.count("[Optimization] Finished.") != iters:
    fail.append("%d optimizations, not %d" % (log.count("[Optimization] Finished."), iters))
started = {int(x) for x in re.findall(r"\[SelfPlay\] Start (\d+)", log)}
missing = [s for s in range(0, final, steps) if s not in started]
if missing:
    fail.append("no self-play start for step %d" % missing[0])
when = lambda s: datetime.datetime.strptime(s, "%Y/%m/%d_%H:%M:%S.%f")
sec, t0 = [], None
for stamp, what in re.findall(r"^\[(\S+)\] \[SelfPlay\] (Start|Finished)", log, re.M):
    if what == "Start":
        t0 = when(stamp)
    elif t0:
        sec.append((when(stamp) - t0).total_seconds())
        t0 = None
starts = [s for s in re.split(r"(?m)^=+\n", read("Worker.log")) if s.strip()]
for k, s in enumerate(starts):
    for line in re.findall(r"\[Log\] \S+ sp: (.*)", s):
        m = re.search(r"zero_training_directory=([^:\"\s]+)", line)
        bad = [kv for kv in ("zero_num_parallel_games=" + b, "zero_num_threads=" + c) if not re.search(r"\b%s\b" % kv, line)]
        if bad or not m or os.path.normpath(m.group(1)) != os.path.normpath(d):
            fail.append("server start %d: a self-play worker ran without %s" % (k + 1, " ".join(bad) or "this training directory"))
            break
    # an earlier start may have fewer workers (cut off while they connected), never more: more means foreign workers joined
    n_sp = len(re.findall(r"\[Worker Connection\] \S+ sp$", s, re.M))
    n_op = len(re.findall(r"\[Worker Connection\] \S+ op$", s, re.M))
    n_seeds = len(set(re.findall(r"\[Log\] \S+ sp: .*program_seed=(\d+)", s)))
    if n_sp > workers or n_op > 1 or n_seeds != n_sp:
        fail.append("server start %d: %d self-play and %d optimization connections with %d different seeds" % (k + 1, n_sp, n_op, n_seeds))
broken = read("Worker.log").count("[Worker Error] Receive broken self-play games")
last = starts[-1] if starts else ""
sp = len(re.findall(r"\[Worker Connection\] \S+ sp$", last, re.M))
op = len(re.findall(r"\[Worker Connection\] \S+ op$", last, re.M))
if sp != workers or op != 1:
    fail.append("last server start: %d self-play and %d optimization connections, not %d and 1" % (sp, op, workers))
lost = re.findall(r".*\[Worker Disconnection\].*", last)
if lost:
    fail.append("last server start: " + lost[0])
seeds = set(re.findall(r"\[Log\] \S+ sp: .*program_seed=(\d+)", last))
if len(seeds) != workers:
    fail.append("last server start: %d different self-play seeds, not %d" % (len(seeds), workers))
if "failed to load" in read("op.log"):
    fail.append("op.log: failed to load the config")
blocks = nheads = params = "-"
if pts and pts[-1] == final:
    try:
        import torch
        net = torch.jit.load("%s/model/weight_iter_%d.pt" % (d, final), map_location="cpu")
        blocks = net.blocks_type.replace("_", "")
        tables = {v.shape[1] for k, v in net.state_dict().items() if k.endswith("relative_bias_table")}
        nheads = tables.pop() if len(tables) == 1 else (0 if not tables else -1)
        params = sum(p.numel() for p in net.parameters())
        if blocks != order or nheads != (heads if "T" in order else 0):
            fail.append("the final weights have %s with %s heads, not %s with %d" % (blocks, nheads, order, heads))
    except Exception as e:
        fail.append("cannot read the final weights: %s" % str(e).splitlines()[0])
print("\t".join(map(str, ["failed" if fail else "ok", " | ".join(fail) if fail else "-", blocks, nheads, params, sp, len(starts),
                          "%.1f" % (sum(sec) / len(sec)) if sec else "-", broken])))
PY
}

run_list() {
    set +e
    local list=${1#./}
    local dir=$(dirname "$list")
    PORT=${PORT:-9998} B=${B:-512} C=${C:-8} STALL_MIN=${STALL_MIN:-0} MIN_FREE_GB=${MIN_FREE_GB:-20} KEEP_LAST=${KEEP_LAST:-5}
    local tsv=$dir/runs.tsv logdir=$dir/logs failed_in_row=0 n_ok=0 n_failed=0 halted="" v
    local paths=(restnet minizero tools/quick-run.sh scripts/zero-server.sh scripts/zero-worker.sh scripts/build.sh
                 scripts/train/train_archs.sh scripts/train/gen_arch_configs.sh CMakeLists.txt)
    local pattern="zero-worker.sh $GAME|zero-server.sh $GAME|restnet_$GAME .*-mode (sp|zero_server)|train.py $GAME"

    for v in ITER PORT B C STALL_MIN MIN_FREE_GB KEEP_LAST KEEP_EVERY; do
        [[ ${!v} =~ ^[0-9]+$ ]] || { echo "$v must be a whole number, not '${!v}'" >&2; return 1; }
    done
    [[ -f $list ]] || { echo "no list file $list" >&2; return 1; }
    # quick-run puts every run under models/, whatever -n says
    [[ $dir == models/* ]] || { echo "the list must be under models/, e.g. models/$GAME/sweep/list1.txt" >&2; return 1; }
    [[ $container ]] || { echo "run this inside the container (scripts/start-container.sh)" >&2; return 1; }
    # one sweep of a game at a time, also across containers (they share models/); quick-run's processes inherit the lock
    mkdir -p "$logdir" "models/$GAME"
    exec 9>>"models/$GAME/.sweep.lock"
    flock -n 9 || { echo "another $GAME sweep, or a process left from one, holds models/$GAME/.sweep.lock (this or another container)" >&2; return 1; }
    # one row per attempt; the hours of a run are the sum of its rows after its last failed row
    tsv_row() { local IFS=$'\t'; echo "$*" >>"$tsv"; }
    [[ -f $tsv ]] || tsv_row run config workers iterations lr_decay_steps state reason blocks heads params sp_connections server_starts \
        resumed port b c code_commit code_check minizero_commit start_utc end_utc hours selfplay_s_per_iter sha256 broken_games
    echo "list $list: $ITER iterations, port $PORT, -b $B -c $C, stall limit ${STALL_MIN} min (0 = none), keep every $KEEP_EVERY-th and the last $KEEP_LAST checkpoints"

    # the list is read once: an edit takes effect at the next start
    local lines line run config workers
    mapfile -t lines <"$list"
    for line in "${lines[@]}"; do
        read -r run config workers _ <<<"$line"
        [[ -z $run || $run == \#* ]] && continue
        local base=${run#step0_}
        base=${base%_[rwb][0-9]*}
        if ! [[ $workers =~ ^[1-9][0-9]*$ && -n $config && $base == "$config" ]]; then
            echo "!!!!! stopping: the list line \"$line\" is not RUN CONFIG WORKERS, with RUN = CONFIG, step0_CONFIG, CONFIG_rN, CONFIG_wN or CONFIG_bN" >&2
            halted=1
            break
        fi
        # the last row of this run: its state and its iterations
        local last=$(awk -F'\t' -v r="$run" '$1 == r { s = $6 " " $4 } END { print s }' "$tsv")
        if [[ $last == "ok $ITER" ]]; then
            echo "===== $run: ok in runs.tsv, skipping ====="
            continue
        fi

        # the checks before a run
        local stop=""
        [[ -e $dir/STOP ]] && stop="$dir/STOP exists"
        [[ -z $stop && ${last%% *} == ok ]] && stop="runs.tsv has $run trained to ${last#* } iterations, not $ITER"
        [[ -z $stop && ${last%% *} == failed && -e $dir/$run ]] &&
            stop="$run failed; move it away first: mkdir -p $dir/failed && mv $dir/$run $dir/failed/${run}_$(date +%Y%m%d)"
        [[ -z $stop ]] && ((failed_in_row >= 2)) && stop="the last 2 runs failed"
        local free=$(df -B1 --output=avail "$dir" | tail -n1 | tr -dc 0-9)
        [[ -z $stop ]] && ((free < MIN_FREE_GB * 1024 ** 3)) && stop="only $((free / 1024 ** 3)) GiB free in $dir"
        local hex=$(printf ':%04X' "$PORT") f
        for f in /proc/net/tcp /proc/net/tcp6; do
            [[ -z $stop && -r $f ]] && awk -v p="$hex" '$2 ~ p"$" && $4 == "0A" { f = 1 } END { exit !f }' "$f" && stop="port $PORT is in use"
        done
        [[ -z $stop ]] && pgrep -af "$pattern" >/dev/null && stop="a $GAME training process is still running: $(pgrep -af "$pattern" | head -n1)"
        local commit=$(git rev-parse HEAD 2>/dev/null) mz=$(git -C minizero rev-parse HEAD 2>/dev/null) code_check=skipped
        if [[ -z $stop && ${CHECK_CODE:-1} != 0 ]]; then
            if [[ -z $commit ]]; then
                stop="git does not work here; run: git config --global --add safe.directory '*'"
            elif ! git diff --quiet HEAD -- "${paths[@]}" || ! git -C minizero diff --quiet HEAD; then
                stop="the training code has uncommitted changes: git status -- ${paths[*]}"
            else
                [[ -f $dir/code_commit ]] || echo "$commit" >"$dir/code_commit"
                if git diff --quiet "$(cat "$dir/code_commit")" HEAD -- "${paths[@]}"; then
                    code_check=same
                else
                    stop="the training code differs from commit $(cat "$dir/code_commit") of the first run; to accept the change, delete $dir/code_commit"
                fi
            fi
        fi
        local cfg=$dir/configs/$config.cfg run_dir=$dir/$run
        local steps=$(sed -nE 's/^learner_training_step=([0-9]+).*/\1/p' "$cfg" 2>/dev/null)
        [[ -z $stop && -z $steps ]] && stop="no $cfg"
        local final=$((ITER * ${steps:-0})) order=${config:0:6} heads=4 resumed=no resume=""
        [[ $config =~ _h([0-9]+) ]] && heads=${BASH_REMATCH[1]}
        local decay=$(sed -nE 's/^learner_lr_decay_steps=([0-9,]*).*/\1/p' "$cfg" 2>/dev/null)
        [[ -z $stop && $decay != "$((final * 7 / 10)),$((final * 9 / 10))" && ${LR_MISMATCH_OK:-0} != 1 ]] &&
            stop="$cfg halves the learning rate at steps ${decay:-none}, not at 70% and 90% of $final (LR_MISMATCH_OK=1 allows it, e.g. for Step 0)"
        if [[ -z $stop && -d $run_dir && ! -f $run_dir/model/weight_iter_${final}.pt ]]; then
            # only a run that was stopped, or cut off without a row (reboot, lost container), is continued
            if [[ ${RESUME:-0} != 1 ]]; then
                stop="$run_dir exists without an ok row; continue it with RESUME=1"
            else
                resumed=yes resume="ZERO_RUN_STAGE=c"
            fi
        fi
        if [[ $stop ]]; then
            echo "!!!!! stopping before $run: $stop" >&2
            [[ $stop != "$dir/STOP exists" ]] && halted=1
            break
        fi

        local start=$(date +%s) code=0 why="" qr="" interrupted=""
        # from here until the row is written, Ctrl+C or TERM only marks the attempt as stopped
        trap 'interrupted=1; [[ $qr ]] && kill -TERM $qr 2>/dev/null' INT TERM
        if [[ ! -f $run_dir/model/weight_iter_${final}.pt ]]; then
            echo "===== $run: $config, $workers workers, $ITER iterations$([[ $resumed == yes ]] && echo ", continued") ====="
            local sp_gpu=$(printf '0%.0s' $(seq "$workers"))
            env $resume tools/quick-run.sh train "$GAME" "$cfg" "$ITER" -n "$run_dir" -b "$B" -c "$C" -p "$PORT" --sp_gpu "$sp_gpu" \
                >>"$logdir/$run.log" 2>&1 &
            qr=$!
            [[ $interrupted ]] && kill -TERM "$qr" 2>/dev/null
            while [[ -z $interrupted ]] && kill -0 "$qr" 2>/dev/null; do
                sleep 30 &
                local nap=$!
                wait $nap
                kill $nap 2>/dev/null
                [[ $interrupted ]] && break
                # a resumed run's Training.log keeps the old time until the server writes, so count from this start
                local changed=$(stat -c %Y "$run_dir/Training.log" 2>/dev/null || echo 0)
                ((changed < start)) && changed=$start
                if ((STALL_MIN > 0 && $(date +%s) - changed > STALL_MIN * 60)); then
                    why="stalled: Training.log unchanged for $STALL_MIN min"
                    kill -TERM "$qr" 2>/dev/null
                fi
            done
            wait "$qr"
            code=$?
            qr=""
            if [[ $interrupted ]]; then
                trap - INT TERM
                local end=$(date +%s)
                echo "!!!!! $run: stopped by hand; continue it later with RESUME=1" >&2
                tsv_row "$run" "$config" "$workers" "$ITER" "$decay" stopped "stopped by hand" - - - - - "$resumed" "$PORT" "$B" "$C" \
                    "$(cat "$dir/code_commit" 2>/dev/null || echo -)" "$code_check" "${mz:--}" "$(date -u -d @"$start" +%FT%TZ)" \
                    "$(date -u -d @"$end" +%FT%TZ)" "$(awk -v s=$((end - start)) 'BEGIN { printf "%.2f", s / 3600 }')" - - -
                return 130
            fi
        fi

        local result=$(check_run "$run_dir" "$workers" "$order" "$heads" "$steps")
        if [[ $why || -z $result ]]; then
            result="failed	${why:-the check did not run}	-	-	-	-	-	-	-"
        elif ((code != 0)); then
            result="failed	quick-run exited with $code; $(echo "$result" | cut -f2)$(echo "$result" | cut -f3- | sed 's/^/\t/')"
        fi
        local sha=""
        [[ -f $run_dir/model/weight_iter_${final}.pt ]] && sha=$(sha256sum "$run_dir/model/weight_iter_${final}.pt" | cut -c1-64)
        local end=$(date +%s) state reason blocks nheads params sp starts sp_sec broken
        IFS=$'\t' read -r state reason blocks nheads params sp starts sp_sec broken <<<"$result"
        tsv_row "$run" "$config" "$workers" "$ITER" "$decay" "$state" "$reason" "$blocks" "$nheads" "$params" "$sp" "$starts" "$resumed" \
            "$PORT" "$B" "$C" "$(cat "$dir/code_commit" 2>/dev/null || echo -)" "$code_check" "${mz:--}" \
            "$(date -u -d @"$start" +%FT%TZ)" "$(date -u -d @"$end" +%FT%TZ)" "$(awk -v s=$((end - start)) 'BEGIN { printf "%.2f", s / 3600 }')" \
            "$sp_sec" "${sha:--}" "${broken:--}"

        if [[ $state == ok ]]; then
            echo "      $run: ok"
            prune_run "$run_dir" "$steps" "$final"
            failed_in_row=0
            n_ok=$((n_ok + 1))
        else
            echo "!!!!! $run: failed: $reason (log: $logdir/$run.log)" >&2
            failed_in_row=$((failed_in_row + 1))
            n_failed=$((n_failed + 1))
        fi
        trap - INT TERM
        if [[ $interrupted ]]; then
            echo "!!!!! stopped by hand after $run" >&2
            return 130
        fi
    done
    echo "===== $list: $n_ok ok and $n_failed failed in this start; every attempt is in $tsv ====="
    ((n_failed == 0)) && [[ -z $halted ]]
}

if [[ ${1:-} == --list ]]; then
    run_list "${2:?usage: $0 GAME ITERATIONS --list FILE}"
    exit $?
fi

# paper order: the two ends of the sweep, then CoAtNet-like, then interleaved
ALL_ARCHS=(6R 6T 5R1T 4R2T 3R3T 2R4T 1R5T TRRRRT RTRRRT RRTRRT RRRTRT)
ARCHS=("${ALL_ARCHS[@]}")
[[ $# -gt 0 ]] && ARCHS=("$@")

OUT=${OUT:-$GAME}
LOGDIR=models/${OUT}/logs
mkdir -p "$LOGDIR"

declare -a DONE=() FAILED=() MANUAL=()

for arch in "${ARCHS[@]}"; do
    cfg=configs/${GAME}/${arch}.cfg
    dir=models/${OUT}/${arch}

    if [[ ! -f $cfg ]]; then
        echo "!!!!! ${arch}: no ${cfg}; run scripts/train/gen_arch_configs.sh ${GAME}" >&2
        FAILED+=("${arch} (no config)")
        continue
    fi

    # checkpoints are named by training step, not by iteration
    steps_per_iter=$(sed -nE 's/^learner_training_step=([0-9]+).*/\1/p' "$cfg")
    final_step=$((ITER * steps_per_iter))

    # a run is finished when the last iteration's weights are on disk
    if [[ -f ${dir}/model/weight_iter_${final_step}.pt ]]; then
        echo "===== ${arch}: already trained to ${ITER} iterations, skipping ====="
        continue
    fi
    # a half-finished folder is left alone unless RESUME says to continue it:
    # zero-server asks "(R)estart / (C)ontinue / (Q)uit?" and that answer should
    # be a person's. With RESUME=1, ZERO_RUN_STAGE answers Continue, and the
    # iteration to start from is one past the optimizations finished in Training.log.
    resume=""
    if [[ -d $dir ]]; then
        if [[ ${RESUME:-0} -eq 1 ]]; then
            resume="ZERO_RUN_STAGE=c"
            echo "===== ${arch}: continuing from iteration $(( $(grep -c "\[Optimization\] Finished\." "$dir/Training.log" 2>/dev/null || true) + 1 )) ====="
        else
            echo "!!!!! ${arch}: ${dir} exists but is incomplete; leaving it alone" >&2
            echo "      RESUME=1 continues it instead" >&2
            MANUAL+=("$arch")
            continue
        fi
    else
        echo "===== ${arch}: ${ITER} iterations ====="
    fi

    # append, so a rerun keeps the record of what failed last time
    env ${resume} tools/quick-run.sh train "$GAME" "$cfg" "$ITER" -n "$dir" ${RUN_ARGS} 2>&1 |
        tee -a "${LOGDIR}/${arch}.log" || true

    if [[ -f ${dir}/model/weight_iter_${final_step}.pt ]]; then
        prune_run "$dir" "$steps_per_iter" "$final_step"
        DONE+=("$arch")
    else
        echo "!!!!! ${arch}: stopped early, no weight_iter_${final_step}.pt." >&2
        echo "      Not pruning: a resume needs the .pkl files kept." >&2
        FAILED+=("$arch")
    fi
done

cat <<EOF

===== done =====
trained this run  ${DONE[*]:-none}
stopped early     ${FAILED[*]:-none}
left for a person ${MANUAL[*]:-none}

models     models/${OUT}/<ARCH>/model/
logs       ${LOGDIR}/

Before comparing architectures, look at one loss curve. If it is still falling
at the last iteration, these runs are too short and the ranking is premature.
EOF

if [[ ${#FAILED[@]} -gt 0 || ${#MANUAL[@]} -gt 0 ]]; then
    cat >&2 <<EOF

Read the tail of the log for each name above. A CUDA error there comes from the GPU,
not from the training: check the kernel log for the same minute.

  journalctl -k -S "<the minute it stopped>" | grep -i "PCIe Bus Error\|Xid"

To continue a stopped run, answer (C)ontinue and then y:

  tools/quick-run.sh train ${GAME} configs/${GAME}/<ARCH>.cfg ${ITER} -n models/${OUT}/<ARCH>

or run this script again with RESUME=1.
EOF
    exit 1
fi
