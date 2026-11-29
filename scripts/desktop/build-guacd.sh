#!/usr/bin/env bash
set -euo pipefail

build_dir="$(mktemp -d)"
trap 'rm -rf -- "$build_dir"' EXIT
cd "$build_dir"

curl -fsSL https://codeload.github.com/apache/guacamole-server/tar.gz/refs/tags/1.6.0 -o source.tar.gz
# GUACAMOLE-2306 is scheduled for 1.7.0. Backport only the RDP audio fix.
curl -fsSL https://github.com/apache/guacamole-server/commit/e474ca431ea3d3f163b0f09ec0e48a0c59c42314.patch -o wave2.patch
sha256sum --check <<'SHA256'
913b05d19beabed4a3066e6e2be3078783048f55c7a9d2e3a012897a8766c245  source.tar.gz
40af0ff84566f3d6f0b49777588ca93ae32a90bbb68e5f474558e45ab1ef0356  wave2.patch
SHA256

tar -xzf source.tar.gz
cd guacamole-server-1.6.0
git apply ../wave2.patch
# Keep the 1.6.0 build on its original dependency versions.
docker build --tag agent-ops-guacd:1.6.0-wave2 \
  --build-arg 'WITH_FREERDP=2\.11\.7' \
  --build-arg 'WITH_LIBSSH2=libssh2-1\.11\.1' \
  --build-arg 'WITH_LIBTELNET=0\.23' \
  --build-arg 'WITH_LIBVNCCLIENT=LibVNCServer-0\.9\.15' \
  --build-arg 'WITH_LIBWEBSOCKETS=v4\.3\.5' \
  .
