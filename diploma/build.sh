#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -f ../vkr-class/vkr.cls ] || [ ! -f ../vkr-class/setup.tex ]; then
    echo "Missing original VKR template: git submodule update --init vkr-class" >&2
    exit 1
fi
mkdir -p .build
python3 prepare.py
cp ../vkr-class/xltabular.sty .build/
for pass in 1 2 3; do
    TEXINPUTS=".build:${TEXINPUTS:-}" xelatex -interaction=nonstopmode -halt-on-error -output-directory=.build main.tex
done
cp .build/main.pdf Traider_Pro_VKR.pdf
