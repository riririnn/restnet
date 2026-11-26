# Sweep of block orders and head counts: server steps

The server is kut-wei-ws01. Every command says where it runs. "Container" means the
container started in step 2, working directory `/workspace`.

## 1. Get the code (host, `~/restnet`)

```bash
git fetch && git status          # "up to date" or "behind"; if "diverged", stop
git pull
git submodule update --init
git submodule status             # minizero b2ec636..., no leading + or -
```

## 2. Start the container (host, `~/restnet`)

```bash
tmux new -s sweep
./scripts/start-container.sh --name sweep -v /mnt/hdd1/models:/mnt/hdd1/models
```

Check (container): `ls /workspace/models` lists the model folders, and `df -h /mnt/hdd1/models`
shows at least 425 GiB free. (`df -h /mnt/hdd1` inside the container shows the SSD, not the HDD.)

A second shell in the same container: `Ctrl-b c` (a new tmux window on the host), then
`docker exec -it sweep bash` (host). It starts in `/workspace`.

## 3. Build (container)

```bash
scripts/build.sh dobutsu
scripts/build.sh shogi
```

Both builds are needed after this pull. The Python learner now asks the build for the head
count (`get_nn_num_heads`), and an old build does not have it. `quick-run.sh train` builds
by itself, but `quick-run.sh pretrain` and workers started by hand do not. A 9x9 training
that is already running is not affected: it loaded the old code when it started.

## 4. Write the configs and the run lists (container)

```bash
./scripts/gen_arch_configs.sh dobutsu --sweep models/dobutsu/step0 200
./scripts/gen_arch_configs.sh dobutsu --sweep models/dobutsu/sweep 200
```

You should see `wrote 190 configs` twice. The generator refuses a folder that already has a set.

## 5. Step 0: speed test (container, first tmux window)

```bash
LR_MISMATCH_OK=1 ./scripts/train_archs.sh dobutsu 20 --list models/dobutsu/step0/step0.txt
```

The 3 runs are RRRRRR with 5 workers, RRRRRR with 1 worker, and TTTTTT with 4 heads and
5 workers, each for 20 iterations. `LR_MISMATCH_OK=1` is needed because the configs halve
the learning rate at 70% and 90% of 200 iterations, not of 20.
At this PC's speed this takes at most about 2 hours: with 1 worker, the first 20 iterations
took 33 min for 6R and 49 min for 6T (models/dobutsu/v2/*/Training.log). The server is not measured.

During the first run, in the second shell (container):

```bash
nvidia-smi | tee models/dobutsu/step0/nvidia-smi.txt
nvidia-smi dmon -s u -c 60 | tee models/dobutsu/step0/dmon.txt
```

You should see `ok` for all 3 runs in `models/dobutsu/step0/runs.tsv`. Copy to this PC:
`runs.tsv`, `nvidia-smi.txt`, `dmon.txt`, the 3 `Training.log` files, and for a run that is
not `ok` also its `Worker.log` and `logs/<run>.log`. Add one line: did a 9x9 training run at
the same time, and with how many workers? Claude Code then computes the projected days of the
sweep and proposes the stall limit (`STALL_MIN`). Then delete `models/dobutsu/step0`.

## 6. The sweep (container, first tmux window)

```bash
STALL_MIN=<value from Step 0> ./scripts/train_archs.sh dobutsu 200 --list models/dobutsu/sweep/list1.txt
```

- Each run uses port 9998 (`PORT=` changes it), `-b 512 -c 8` and 5 workers.
- Before every run the script checks the port, the free space (20 GiB), leftover dobutsu
  processes, and that the training code is the code of the first run.
- One row per attempt goes to `models/dobutsu/sweep/runs.tsv`. The hours of a run are the
  sum of its rows after its last failed row.
- After each finished run, the script keeps every 10th checkpoint and the last 5.
- The list is read once when the command starts. An edit of the list takes effect at the next start.

After list 1 ends and you have made the head decision: in the container, delete from
`models/dobutsu/sweep/list2.txt` the lines of the orders you did not choose, then run the
same command with `list2.txt` (same folder, same `runs.tsv` and `code_commit`).

## 7. Every day (container)

```bash
tail -n 5 models/dobutsu/sweep/runs.tsv | cut -f1,6,7,22
nvidia-smi
```

Every state should be `ok`, and the hours should be within the projection of Step 0.

## 8. Trouble

| Situation | What to do (container) |
|---|---|
| End the sweep after the current run | `touch models/dobutsu/sweep/STOP`. To go on later: `rm models/dobutsu/sweep/STOP`, then the same sweep command |
| Stop now | Ctrl+C once in the sweep window. The run is recorded `stopped`; to go on, the same sweep command with `RESUME=1` in front |
| Reboot or lost container | Host: `tmux attach -t sweep` (or `tmux new -s sweep`), start the container (step 2), then the same sweep command with `RESUME=1` in front |
| A run failed (the sweep stops at the next start and prints the command) | `mkdir -p models/dobutsu/sweep/failed && mv models/dobutsu/sweep/<run> models/dobutsu/sweep/failed/<run>_<date>`, then the same sweep command. The run is trained again from the start |
| "the training code differs from commit …" | Undo the change, or delete `models/dobutsu/sweep/code_commit` to accept it (later runs then use other code) |
| "port 9998 is in use" | Something else uses the port. Start with `PORT=<free port>` in front |
| "another dobutsu sweep … holds models/dobutsu/.sweep.lock" | A sweep, or a process left from one, still runs in this or another container. Find it before you start again |

Do not use the `pkill` lines of `mdfolder/server_kut_wei_ws01.md` in the sweep container:
they kill the workers of the current run, and the run fails. Stop with STOP or Ctrl+C.

## 9. Copy to this PC

`runs.tsv`, `logs/`, and of each run `Training.log`, `Worker.log`, `op.log`, the cfg and
the final weights (`model/weight_iter_40000.pt`). If the matches of the first look run on
this PC, also copy `model/weight_iter_{0,20000,30000,39200,39400,39600,39800}.pt` of the
first 18 runs. How to copy: your choice.
