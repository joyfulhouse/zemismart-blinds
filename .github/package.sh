#!/usr/bin/env bash
set -euo pipefail

archive=zemismart_blinds.zip
component=custom_components/zemismart_blinds
git archive --format=zip --output="$archive" --add-file=LICENSE "HEAD:$component"
unzip -p "$archive" LICENSE | cmp - LICENSE
unzip -p "$archive" manifest.json | cmp - "$component/manifest.json"
