#!/bin/bash
set -e

if [ $# -lt 5 ] || [ $(($# % 2)) -eq 0 ];
then
	./minizero/tools/self-eval.sh --help
else
	# gogui-twogtp checks moves on a Go board, so shogi games go to scripts/match/usi_bridge.py
	referee=()
	[[ $1 == shogi ]] && referee=(--twogtp "python3 scripts/match/usi_bridge.py")
	./minizero/tools/self-eval.sh ${@:1:5} --sp_executable_file build/$1/restnet_$1 "${referee[@]}" ${@:6:$#-5}
fi
