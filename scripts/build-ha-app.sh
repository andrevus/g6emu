#!/bin/sh
# Assemble the Home Assistant app in dist/ha-app: the files in ha-app/ plus this checkout in app/, which the
# Dockerfile installs. CI builds the released image from it. With --local, the result is for the local apps
# folder: copy dist/ha-app to /addons/g6emu, and the Supervisor builds it there instead of pulling the image.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
out="$root/dist/ha-app"
rm -rf "$out"
mkdir -p "$out/app"
cd "$root"
cp ha-app/* "$out/"
git ls-files -co --exclude-standard -- pyproject.toml README.md LICENSE NOTICE src | while read -r f; do
  mkdir -p "$out/app/$(dirname "$f")"
  cp "$f" "$out/app/$f"
done
if [ "${1:-}" = "--local" ]; then
  grep -v '^image:' ha-app/config.yaml > "$out/config.yaml"
fi
echo "$out is ready"
