#!/bin/sh
# Run from frontend/ after the frozen Yarn install. Write notices to stdout.
set -eu
yarn licenses generate-disclaimer --production --offline --silent

# Next also ships precompiled dependencies outside the Yarn dependency graph.
find node_modules/next/dist/compiled -type f \( -iname 'license*' -o -iname 'notice*' -o -iname 'copying*' \) |
  LC_ALL=C sort | while IFS= read -r notice; do
    printf '\n-----\n\n%s\n\n' "${notice#node_modules/}"
    cat "$notice"
  done
