#!/usr/bin/env bash
set -euo pipefail

archive="ffmpeg-$FFMPEG_VERSION.tar.xz"
curl --fail --location --retry 3 "https://ffmpeg.org/releases/$archive" --output "$archive"
tar -xf "$archive"
mkdir -p media-tools

suffix=""
case "$RUNNER_OS" in
  Windows)
    tls=(--enable-schannel --extra-ldflags=-static)
    suffix=".exe"
    ;;
  macOS)
    tls=(--enable-securetransport)
    ;;
  Linux)
    tls=(--enable-openssl)
    ;;
esac

(
  cd "ffmpeg-$FFMPEG_VERSION"
  ./configure --disable-autodetect --disable-doc --disable-debug \
    --disable-ffplay --disable-shared --enable-static --disable-x86asm \
    --enable-zlib "${tls[@]}"
  make -j 4 "ffmpeg$suffix" "ffprobe$suffix"
  cp "ffmpeg$suffix" "ffprobe$suffix" ../media-tools/
  cp COPYING.LGPLv2.1 ../FFmpeg-LICENSE.txt
)
