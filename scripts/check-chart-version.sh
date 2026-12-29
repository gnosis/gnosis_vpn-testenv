#!/usr/bin/env bash
# Fails when a chart changed since BASE_REF without a higher version, or when its version is already released (tag helm-<chart>-<version>).
# Usage: check-chart-version.sh CHART_DIR BASE_REF
set -euo pipefail

chart_dir="${1:?chart directory}"
base_ref="${2:?base ref}"

version_of() { sed -n 's/^version: *//p' | head -n1 | tr -d "\"'"; }

name=$(basename "$chart_dir")
version=$(version_of <"$chart_dir/Chart.yaml")
[ -n "$version" ] || {
    echo "::error::no version in $chart_dir/Chart.yaml"
    exit 1
}

if git diff --quiet "$base_ref" -- "$chart_dir"; then
    echo "$name unchanged since $base_ref"
    exit 0
fi

if git cat-file -e "$base_ref:$chart_dir/Chart.yaml" 2>/dev/null; then
    base_version=$(git show "$base_ref:$chart_dir/Chart.yaml" | version_of)
    highest=$(printf '%s\n%s\n' "$base_version" "$version" | sort -V | tail -n1)
    if [ "$version" = "$base_version" ] || [ "$highest" != "$version" ]; then
        echo "::error::$name changed but its version is $version (base $base_version): bump version in $chart_dir/Chart.yaml"
        exit 1
    fi
fi

if [ -n "$(git tag -l "helm-$name-$version")" ]; then
    echo "::error::$name $version is already released (tag helm-$name-$version): a published version is never overridden"
    exit 1
fi
echo "$name $version is a new version"
