#!/usr/bin/env bash
set -euo pipefail
revision=${1:?expected full commit}
[[ $revision =~ ^[0-9a-f]{40}$ ]] || exit 2
hub=murmansk5000/ironsbot
ghcr="ghcr.io/${PUBLIC_REPOSITORY:-Murmansk-SeerWorkshop/IronsBot}"
for tag in "sha-${revision:0:7}" latest; do
  for repo in "$hub" "${ghcr,,}"; do
    image="$repo:$tag"
    echo "Checking $image" >&2
    result=$(docker pull "$image") || continue
    digest=$(sed -n 's/^Digest: //p' <<< "$result")
    [[ $digest =~ ^sha256:[a-f0-9]{64}$ ]] || continue
    pinned="$repo@$digest"
    docker pull "$pinned" >&2 || continue
    refs=$(docker image inspect "$pinned" --format '{{range .RepoDigests}}{{println .}}{{end}}') || continue
    grep -Fxq "$pinned" <<< "$refs" || continue
    actual=$(docker image inspect "$pinned" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}') || continue
    [[ $actual == "$revision" ]] || continue
    echo "$pinned"
    exit 0
  done
done
echo "No verified public image for $revision" >&2
exit 1
