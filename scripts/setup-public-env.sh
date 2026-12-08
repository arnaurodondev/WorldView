#!/usr/bin/env bash
# Create local-only Compose configuration from the checked-in examples.
set -euo pipefail

root_dir="$(cd "$(dirname "$0")/.." && pwd)"
created=0
preserved=0
for example in "$root_dir"/services/*/configs/docker.env.example; do
    [[ -f "$example" ]] || continue
    target="${example%.example}"
    if [[ -e "$target" ]]; then
        echo "Preserved existing ${target#"$root_dir"/}"
        preserved=$((preserved + 1))
    else
        cp "$example" "$target"
        echo "Created ${target#"$root_dir"/}"
        created=$((created + 1))
    fi
done
printf 'Created %s configuration files; preserved %s existing files.\n' "$created" "$preserved"
echo 'These development examples are not production credentials. Review them before starting services.'
