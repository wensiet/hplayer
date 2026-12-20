#!/usr/bin/env bash
# Build and sign the hplayer Tizen wrapper into hplayer.wgt, then (with no args other than the URL)
# print how to install it. Needs Tizen Studio CLI and a Samsung "TV" certificate profile.
#
#   ./build-wgt.sh <server-url> <certificate-profile>
#   ./build-wgt.sh http://192.168.1.10:8080/ hplayer
#
# The profile is made once in Certificate Manager (author + distributor with the TV's DUID).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
URL="${1:?usage: ./build-wgt.sh <server-url> <certificate-profile>}"
PROFILE="${2:?usage: ./build-wgt.sh <server-url> <certificate-profile>}"
TIZEN="${TIZEN:-$HOME/tizen-studio/tools/ide/bin/tizen}"
[[ -x "$TIZEN" ]] || { echo "tizen CLI not found at $TIZEN (set TIZEN=...)"; exit 1; }

BUILD="$HERE/.build"
rm -rf "$BUILD" "$HERE/hplayer.wgt"
mkdir -p "$BUILD"
cp "$HERE/config.xml" "$HERE/icon.png" "$HERE/main.js" "$BUILD/"
# bake the server URL into index.html (keep the source file untouched)
sed "s#HPLAYER_URL#${URL//#/\\#}#" "$HERE/index.html" > "$BUILD/index.html"

"$TIZEN" package -t wgt -s "$PROFILE" -- "$BUILD" >/dev/null
mv "$BUILD"/*.wgt "$HERE/hplayer.wgt"
rm -rf "$BUILD"
echo "built $HERE/hplayer.wgt for $URL"
echo
echo "install it on the TV (developer mode on, this Mac's IP entered there):"
echo "  SDB=\$HOME/tizen-studio/tools/sdb"
echo "  \$SDB connect <TV-IP>:26101"
echo "  \$SDB devices"
echo "  $TIZEN install -n $HERE/hplayer.wgt -t \$(\$SDB devices | awk 'NR==2{print \$1}')"
