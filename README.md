# Linux AirPlay

A compact Linux desktop app built with **GTK4 + WebKitGTK 6.0** that combines an **AirPlay Screen Mirroring & Audio Receiver** (`uxplay`), a **Bluetooth AVRCP Media Controller** (`bluez`), an edge-snapping **Dynamic Island**, and a floating **Picture-in-Picture (PiP)** video window.

---

## Features

- **AirPlay Video & Audio Receiver (`uxplay`)**
  - Streams live iPhone Screen Mirroring video directly inside the app window (`16:9` widescreen) with audio routed to your Linux output (`pulsesink`).
  - **Floating Picture-in-Picture (PiP)**: Pop out the video into an always-on-top, draggable, corner-resizable (`220×124` to `720×405`) window.
- **Bluetooth AVRCP Media Control (`org.bluez.MediaPlayer1`)**
  - Play / Pause, `-15s` / `+30s` tap skip, hold-to-scrub Rewind / Fast Forward, and calibrated interactive seekbar.
  - Linux output volume & mute control via `pactl`.
- **Dynamic Island Mode**
  - Activates automatically when you minimize the window (or press `I`).
  - Drag and snap to any screen edge (**Top**, **Bottom**, **Left**, **Right**) with a radial seekbar around a spinning circular thumbnail and blur-in hover controls.
- **Rich Metadata, Lyrics & Show Notes**
  - Automatically fetches podcast/music cover art, **Up Next** episode info (from BlueZ `NowPlaying` and RSS feeds), chapters, show notes, Podcasting 2.0 transcripts (`VTT`/`SRT`/`JSON`), and synced lyrics (`LRCLIB`).

---

## Phase 1: Direct App Install (Ubuntu 24.04+)

Use this if you just want to install and run **Linux AirPlay** as a desktop app.

### 1. Update apt & Enable Required Services
`uxplay` uses Avahi (mDNS) for AirPlay discovery, and Bluetooth requires `bluetooth.service`:
```bash
sudo apt update
sudo apt install -y avahi-daemon
sudo systemctl enable --now avahi-daemon bluetooth
```

### 2. Install the `.deb` Package
`apt` will automatically install all required runtime dependencies (`python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `gir1.2-webkit-6.0`, `bluez`, `pulseaudio-utils`, `uxplay`, `gstreamer1.0-libav`, `gstreamer1.0-plugins-good`):
```bash
sudo apt install -y ./dist/linux-airplay_1.0.0_all.deb
```

### 3. Allow AirPlay Through Firewall (`ufw`, if enabled)
Check if `ufw` is active (`sudo ufw status`). If it is active, allow mDNS and `uxplay`'s AirPlay ports:
```bash
sudo ufw allow 5353/udp
sudo ufw allow 7000,7001,7100/tcp
sudo ufw allow 6000,6001,7011/udp
```

### 4. Launch or Uninstall
- **Launch:** Open **Linux AirPlay** from your Ubuntu App Grid / Dock (right-click → **Pin to Dash**), or run `linux-airplay` in a terminal.
- **Uninstall:**
  ```bash
  sudo apt remove -y linux-airplay
  ```

---

## Phase 2: Develop & Customize from Source

Use this if you want to modify the UI, styling, or backend behavior.

### 1. Install Dependencies Manually
- **Core (Bluetooth Audio & UI):** `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `gir1.2-webkit-6.0`, `bluez`, `pulseaudio-utils`
- **AirPlay Video / Screen Mirroring:** `uxplay`, `gstreamer1.0-libav`, `gstreamer1.0-plugins-good`, `avahi-daemon` *(optional if you only use Bluetooth audio)*

```bash
sudo apt update
sudo apt install -y python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-webkit-6.0 \
  bluez pulseaudio-utils uxplay gstreamer1.0-libav gstreamer1.0-plugins-good avahi-daemon
```

### 2. Run Directly from Source
```bash
./podcast_mini_player.py
```

### 3. Rebuild & Reinstall the `.deb` After Your Changes
Once you're happy with your changes in `ui/` or the Python files, rebuild and reinstall the system package:
```bash
./build-deb.sh
sudo apt install --reinstall -y ./dist/linux-airplay_1.0.0_all.deb
```

---

## Usage

### Bluetooth Audio / Podcasts / Music
1. Pair and connect your iPhone to your Linux PC via Bluetooth.
2. Open **Linux AirPlay** and start playing audio on your iPhone.

### AirPlay Video (Screen Mirroring)
1. Click the **AirPlay** button in the top-right bar of **Linux AirPlay**.
2. On your iPhone (on the same Wi-Fi network), open **Control Center → Screen Mirroring** and select **`Linux AirPlay`**.
3. Click the **PiP** button on the top-right of the video box (or press `P`) to pop the video into a floating Picture-in-Picture window.

> **Note:** `uxplay` supports **Screen Mirroring** and **AirPlay Audio**. Tapping the AirPlay icon *inside* the YouTube app sends an AirPlay 2 FairPlay URL rather than a video stream, so iOS falls back to audio-only. Use **Control Center → Screen Mirroring** for video.

---

## Keyboard Shortcuts

| Key | Action |
| :--- | :--- |
| `Space` | Play / Pause |
| `Left` / `Right` | Previous / Next |
| `M` | Mute / Unmute Linux output |
| `L` | Toggle Lyrics / Transcript & Show Notes panel |
| `I` | Toggle Dynamic Island mode |
| `P` | Toggle Picture-in-Picture (PiP) video window |
| `Ctrl+Q` | Quit |

---

## Project Structure

- `podcast_mini_player.py` — GTK4 + WebKitGTK 6.0 host, BlueZ AVRCP controller, calibrated seek engine, `uxplay` MJPEG bridge, X11 Dynamic Island & PiP window manager.
- `podcast_metadata.py` — iTunes Search, RSS feed, Up Next, transcript, chapter, and LRCLIB lyrics fetcher.
- `ui/` — Frontend HTML, CSS, and JS (`index.html`, `app.js`, `island.html`, `island.js`, `pip.html`, `pip.js`, `styles.css`).
- `assets/linux-airplay.svg` — Application icon.
- `build-deb.sh` — Ubuntu `.deb` packaging script.
