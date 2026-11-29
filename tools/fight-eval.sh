#!/bin/bash
set -e

if [ $# -lt 6 ]
then
	./minizero/tools/fight-eval.sh --help
else
	# CONF_FILE2 is optional, so there are six positional arguments or seven.
	# quick-run.sh always passes seven: it fills CONF_FILE2 with CONF_FILE1.
	n=6
	[[ $5 == *.cfg ]] && n=7
	# gogui-twogtp checks moves on a Go board, so shogi games go to scripts/match/usi_bridge.py
	referee=()
	[[ $1 == shogi ]] && referee=(--twogtp "python3 scripts/match/usi_bridge.py")
	./minizero/tools/fight-eval.sh ${@:1:$n} --sp_executable_file build/$1/restnet_$1 "${referee[@]}" ${@:$((n + 1))}
fi
