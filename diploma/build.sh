#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ ! -f ../vkr-class/vkr.cls ]; then
    echo "Missing template: git submodule update --init vkr-class" >&2
    exit 1
fi
mkdir -p .build
python3 prepare.py
pandoc .build/body.md -f markdown -t latex --no-highlight -o .build/body.tex
python3 normalize.py
TEXINPUTS=".build:" xelatex -interaction=nonstopmode -halt-on-error -output-directory=.build main.tex
TEXINPUTS=".build:" xelatex -interaction=nonstopmode -halt-on-error -output-directory=.build main.tex
TEXINPUTS=".build:" xelatex -interaction=nonstopmode -halt-on-error -output-directory=.build main.tex
cp .build/main.pdf Traider_Pro_VKR.pdf
