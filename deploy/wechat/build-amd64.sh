#!/usr/bin/env bash
# Build the amd64 WeChat Channels sidecar image from pinned upstream inputs.
# The WeChat package and downloader binary are fetched at build time and are
# never stored in this repository.
#
# Optional environment:
#   WX_IMAGE              image tag (default: fnos-wx-recorder:v261106-amd64)
#   WX_SOURCE_DIR         existing wx_channels_download clone with the pinned commit
#   WX_DOWNLOADER_ARCHIVE local copy of the pinned release tarball
#   WX_WECHAT_DEB         local copy of the official amd64 WeChat deb
#   WX_WECHAT_VERSION     accepted WeChat package version (default: tested version)
#   WX_WECHAT_DEB_SHA256  additionally require this exact deb digest
set -euo pipefail
umask 022

UPSTREAM_REPO="https://github.com/ltaoo/wx_channels_download.git"
UPSTREAM_TAG="v261106"
UPSTREAM_COMMIT="83ef4b634d7996695d66f432fb39e851956bd3a2"
BASE_IMAGE="lscr.io/linuxserver/webtop@sha256:afa60d35bc2a204fbc37eaefe156e65b7bd4f43649825fc4ef6c1138cee633ae"
DOWNLOADER_URL="https://github.com/ltaoo/wx_channels_download/releases/download/${UPSTREAM_TAG}/wx_video_download_${UPSTREAM_TAG}_linux_x86_64.tar.gz"
DOWNLOADER_SHA256="9ce4fd929727388bbd2a819dd09cef04600ea213cba63eb45e4eb76be1597509"
WECHAT_URL="https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.deb"

IMAGE="${WX_IMAGE:-fnos-wx-recorder:v261106-amd64}"
TESTED_WECHAT_VERSION=4.1.13'.29'
WECHAT_VERSION="${WX_WECHAT_VERSION:-$TESTED_WECHAT_VERSION}"

die() {
    echo "build-amd64: $*" >&2
    exit 1
}

for command in docker git curl sha256sum dpkg-deb tar sed grep; do
    command -v "$command" >/dev/null 2>&1 || die "required command not found: $command"
done

work="$(mktemp -d "${TMPDIR:-/tmp}/wx-webtop-build.XXXXXX")"
trap 'rm -rf "$work"' EXIT
source_files="$work/source"
context="$work/context"
mkdir "$source_files" "$context"

# fetch <url> <local override or empty> <destination>
fetch() {
    if [ -n "$2" ]; then
        [ -f "$2" ] || die "file not found: $2"
        cp "$2" "$3"
    else
        curl --fail --location --retry 3 --proto '=https' --output "$3" "$1" || die "download failed: $1"
    fi
}

sha256_of() {
    sha256sum "$1" | cut -d ' ' -f 1
}

# Upstream source: always exported from the pinned commit, never a working tree.
source_repo="${WX_SOURCE_DIR:-}"
if [ -z "$source_repo" ]; then
    source_repo="$work/upstream"
    git init --quiet "$source_repo"
    git -C "$source_repo" fetch --quiet --depth 1 "$UPSTREAM_REPO" "refs/tags/${UPSTREAM_TAG}" \
        || die "cannot fetch ${UPSTREAM_TAG} from ${UPSTREAM_REPO}"
    fetched="$(git -C "$source_repo" rev-parse 'FETCH_HEAD^{commit}')"
    [ "$fetched" = "$UPSTREAM_COMMIT" ] \
        || die "tag ${UPSTREAM_TAG} resolves to ${fetched}, expected ${UPSTREAM_COMMIT}"
fi
git -C "$source_repo" cat-file -e "${UPSTREAM_COMMIT}^{commit}" 2>/dev/null \
    || die "${source_repo} does not contain commit ${UPSTREAM_COMMIT}"
git -C "$source_repo" -c core.autocrlf=false archive "$UPSTREAM_COMMIT" \
    docker/webtop docs/public/SunnyNet.cer internal/config/config.template.yaml \
    | tar -x --no-same-permissions -C "$source_files"

downloader="$work/downloader.tar.gz"
fetch "$DOWNLOADER_URL" "${WX_DOWNLOADER_ARCHIVE:-}" "$downloader"
actual="$(sha256_of "$downloader")"
[ "$actual" = "$DOWNLOADER_SHA256" ] \
    || die "downloader archive sha256 is ${actual}, expected ${DOWNLOADER_SHA256}"
tar -xzf "$downloader" --no-same-owner -C "$context" wx_video_download

# Tencent's URL always serves the latest release, so check what actually arrived.
deb="$context/wechat-amd64.deb"
fetch "$WECHAT_URL" "${WX_WECHAT_DEB:-}" "$deb"
package="$(dpkg-deb -f "$deb" Package)" || die "WeChat download is not a valid deb package"
arch="$(dpkg-deb -f "$deb" Architecture)"
version="$(dpkg-deb -f "$deb" Version)"
deb_sha256="$(sha256_of "$deb")"
[ "$package" = "wechat" ] && [ "$arch" = "amd64" ] \
    || die "unexpected package ${package} (${arch}), expected wechat (amd64)"
[ "$version" = "$WECHAT_VERSION" ] \
    || die "WeChat version is ${version}, expected ${WECHAT_VERSION}; supply the tested deb with WX_WECHAT_DEB, or set WX_WECHAT_VERSION=${version} to accept an untested release"
if [ -n "${WX_WECHAT_DEB_SHA256:-}" ] && [ "$deb_sha256" != "$WX_WECHAT_DEB_SHA256" ]; then
    die "WeChat deb sha256 is ${deb_sha256}, expected ${WX_WECHAT_DEB_SHA256}"
fi
echo "WeChat ${version} (${arch}) sha256=${deb_sha256}"

cp "$source_files/docs/public/SunnyNet.cer" "$context/SunnyNet.cer"
cp -R "$source_files/docker/webtop/rootfs" "$context/rootfs"

# Adapt the official arm64 Dockerfile: pinned base, amd64 deb, ffmpeg, and no
# global.js (the pinned tag does not ship one).
dockerfile="$context/Dockerfile"
sed -e "s|^FROM .*|FROM ${BASE_IMAGE}|" \
    -e '/^COPY WeChatLinux_arm64\.deb /d' \
    -e '0,/^RUN set -eux;/{s|^RUN set -eux;|RUN --mount=type=bind,source=wechat-amd64.deb,target=/tmp/wechat-amd64.deb,readonly set -eux;|;}' \
    -e '/rm -f \/tmp\/WeChatLinux_arm64\.deb;/d' \
    -e 's|WeChatLinux_arm64\.deb|wechat-amd64.deb|g' \
    -e 's|^\( *\)locales \\$|&\n\1ffmpeg \\|' \
    -e '/^COPY global\.js /d' \
    "$source_files/docker/webtop/Dockerfile" >"$dockerfile"
grep -qxF "FROM ${BASE_IMAGE}" "$dockerfile" \
    && grep -q '^ *ffmpeg \\$' "$dockerfile" \
    && grep -qF 'source=wechat-amd64.deb,target=/tmp/wechat-amd64.deb,readonly' "$dockerfile" \
    && ! grep -Eq 'arm64|global\.js' "$dockerfile" \
    || die "upstream Dockerfile does not match the expected layout"

# Seed config. The upstream Dockerfile additionally binds api/proxy to 0.0.0.0
# and enables TUN.
config="$context/config.yaml"
cp "$source_files/internal/config/config.template.yaml" "$config"

# set_config <section> <key> <value>
set_config() {
    sed -i "/^$1:/,/^[^[:space:]]/s|^\(  $2: \).*|\1$3|" "$config"
    sed -n "/^$1:/,/^[^[:space:]]/p" "$config" | grep -qxF "  $2: $3" \
        || die "upstream config template has no $1.$2"
}
set_config download dir '"/config/Downloads"'
set_config download playDoneAudio false
set_config mcp enabled true
set_config db filepath '"/config/wx_video_download/data.db"'

docker build --platform linux/amd64 --tag "$IMAGE" "$context"
echo "Built image: ${IMAGE}"
