#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PKG_NAME="linux-airplay"
VERSION="1.0.0"
ARCH="all"
STAGE="$ROOT/dist/${PKG_NAME}_${VERSION}_${ARCH}"

rm -rf "$STAGE"
mkdir -p \
  "$STAGE/DEBIAN" \
  "$STAGE/opt/linux-airplay/ui" \
  "$STAGE/opt/linux-airplay/assets" \
  "$STAGE/usr/bin" \
  "$STAGE/usr/share/applications" \
  "$STAGE/usr/share/icons/hicolor/scalable/apps"

cp "$ROOT/podcast_mini_player.py" "$STAGE/opt/linux-airplay/"
cp "$ROOT/podcast_metadata.py" "$STAGE/opt/linux-airplay/"
cp "$ROOT/ui/"* "$STAGE/opt/linux-airplay/ui/"
cp "$ROOT/assets/linux-airplay.svg" "$STAGE/opt/linux-airplay/assets/"
cp "$ROOT/assets/linux-airplay.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/linux-airplay.svg"
chmod +x "$STAGE/opt/linux-airplay/podcast_mini_player.py"

cat > "$STAGE/usr/bin/linux-airplay" <<'EOF'
#!/usr/bin/env bash
export WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1
exec python3 /opt/linux-airplay/podcast_mini_player.py "$@"
EOF
chmod +x "$STAGE/usr/bin/linux-airplay"

cat > "$STAGE/usr/share/applications/linux-airplay.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Linux AirPlay
Comment=Compact Linux AirPlay video receiver, Dynamic Island, and Bluetooth media controller
Exec=/usr/bin/linux-airplay
Icon=linux-airplay
Terminal=false
Categories=AudioVideo;Audio;Video;Player;GTK;
StartupWMClass=com.local.PodcastMiniPlayer
EOF

cat > "$STAGE/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${VERSION}
Section: sound
Priority: optional
Architecture: ${ARCH}
Maintainer: Local Developer <dev@localhost>
Depends: python3, python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-webkit-6.0, pulseaudio-utils, bluez, uxplay, gstreamer1.0-libav, gstreamer1.0-plugins-good
Description: Linux AirPlay Video Receiver & Media Controller
 Compact GTK4 + WebKitGTK app with AirPlay Screen Mirroring (UxPlay),
 floating Picture-in-Picture, Dynamic Island mode, and Bluetooth AVRCP control.
EOF

dpkg-deb --build --root-owner-group "$STAGE" "$ROOT/dist/${PKG_NAME}_${VERSION}_${ARCH}.deb"
rm -rf "$STAGE"
echo "Built: $ROOT/dist/${PKG_NAME}_${VERSION}_${ARCH}.deb"
