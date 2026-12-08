#!/usr/bin/env python3
"""Linux Podcast Mini Player — GTK4 + WebKitGTK 6.0 frontend with BlueZ AVRCP backend."""

import os
os.environ.setdefault("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", "1")

import ctypes
import http.server
import json
import math
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, WebKit

try:
    gi.require_version("GdkX11", "4.0")
    from gi.repository import GdkX11
except Exception:
    GdkX11 = None

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import podcast_metadata as meta

BLUEZ = "org.bluez"
PLAYER_IFACE = "org.bluez.MediaPlayer1"
DEVICE_IFACE = "org.bluez.Device1"

# Seek calibration measured on iPhone Podcasts over AVRCP
SEEK_CURVE = {
    "ff": [(0.0, 0.0), (1.0, 2.5), (2.0, 5.0), (4.0, 14.0), (8.0, 103.0)],
    "rw": [(0.0, 0.0), (1.0, 0.5), (2.0, 2.0), (4.0, 11.0), (8.0, 90.0)],
}
SEEK_TAIL_RATE = 25.0
SEEK_TOLERANCE_S = 4.0
SEEK_MAX_ATTEMPTS = 6
SEEK_MAX_HOLD_S = 25.0
SEEK_SETTLE_S = 1.1

HOST_CSS = b"""
window.host-window {
    background-color: #0c0c0e;
}
headerbar.host-header {
    background-color: #0c0c0e;
    border-bottom: none;
    box-shadow: none;
    min-height: 28px;
    padding: 2px 6px 0 6px;
}
window.island-host,
window.island-host.background {
    background: transparent;
    background-color: transparent;
    background-image: none;
    border: none;
    box-shadow: none;
}
"""


def distance_for_hold(direction, hold_s):
    pts = SEEK_CURVE[direction]
    for (h0, d0), (h1, d1) in zip(pts, pts[1:]):
        if hold_s <= h1:
            return d0 + (d1 - d0) * (hold_s - h0) / (h1 - h0)
    h_last, d_last = pts[-1]
    return d_last + (hold_s - h_last) * SEEK_TAIL_RATE


def hold_for_distance(direction, dist_s):
    pts = SEEK_CURVE[direction]
    for (h0, d0), (h1, d1) in zip(pts, pts[1:]):
        if dist_s <= d1:
            return h0 + (h1 - h0) * (dist_s - d0) / max(1e-6, d1 - d0)
    h_last, d_last = pts[-1]
    return h_last + (dist_s - d_last) / SEEK_TAIL_RATE


def run_cmd(args, timeout=3):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def find_player_and_next():
    tree = run_cmd(["busctl", "--system", "tree", BLUEZ])
    m = re.search(r"(/org/bluez/hci\d+/dev_[0-9A-Fa-f_]+/player\d+)", tree)
    if not m:
        return None, []
    player_path = m.group(1)
    prefix = re.escape(player_path)
    items = re.findall(rf"({prefix}/NowPlaying/item\d+)", tree)
    return player_path, items


def get_next_queue_item(now_playing_items, current_item_path):
    for item_path in now_playing_items:
        if item_path == current_item_path:
            continue
        name = get_string_property(item_path, "Name", iface="org.bluez.MediaItem1")
        meta_raw = get_property(item_path, "org.bluez.MediaItem1", "Metadata")
        dur_m = re.search(r'"Duration"\s+u\s+(\d+)', meta_raw)
        dur_ms = int(dur_m.group(1)) if dur_m else 0
        if name or dur_ms:
            return {"title": name, "duration_ms": dur_ms, "item_path": item_path}
    return None


def get_property(path, iface, name):
    if not path:
        return ""
    return run_cmd(["busctl", "--system", "get-property", BLUEZ, path, iface, name])


def _unescape_busctl(raw_str):
    """Decode busctl C-style escapes including UTF-8 octal sequences like \\360\\237\\244\\277."""
    if not raw_str:
        return ""
    s = raw_str.replace(r'\"', '"').replace(r"\\", "\\")
    out = bytearray()
    i = 0
    while i < len(s):
        if s[i] == "\\" and i + 3 < len(s) and all(c in "01234567" for c in s[i + 1 : i + 4]):
            out.append(int(s[i + 1 : i + 4], 8))
            i += 4
        else:
            out.extend(s[i].encode("utf-8"))
            i += 1
    return out.decode("utf-8", errors="replace")


def get_string_property(path, name, iface=PLAYER_IFACE):
    raw = get_property(path, iface, name)
    m = re.search(r'\bs\s+"((?:[^"\\]|\\.)*)"', raw)
    return _unescape_busctl(m.group(1)) if m else ""


def get_device_alias(player_path):
    if not player_path:
        return ""
    device_path = player_path.rsplit("/", 1)[0]
    return get_string_property(device_path, "Alias", iface=DEVICE_IFACE)


def get_track(path):
    raw = get_property(path, PLAYER_IFACE, "Track")
    track = {}
    pattern = r'"(Title|Artist|Album|Genre|Duration)"\s+([su])\s+(?:"((?:[^"\\]|\\.)*)"|(\d+))'
    for key, typ, string_value, number_value in re.findall(pattern, raw):
        if typ == "u":
            track[key] = int(number_value or "0")
        else:
            track[key] = _unescape_busctl(string_value)
    item_m = re.search(r'"Item"\s+o\s+"([^"]+)"', raw)
    if item_m:
        track["Item"] = item_m.group(1)
    return track


def get_position(path):
    raw = get_property(path, PLAYER_IFACE, "Position")
    m = re.search(r"\bu\s+(\d+)", raw)
    return int(m.group(1)) if m else 0


def call_player_action_iface(path, iface, method):
    if not path:
        return False
    try:
        proc = subprocess.run(
            ["busctl", "--system", "call", BLUEZ, path, iface, method],
            capture_output=True,
            text=True,
            timeout=4,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def call_player_action(path, method):
    return call_player_action_iface(path, PLAYER_IFACE, method)


def get_volume_and_mute():
    vol_raw = run_cmd(["pactl", "get-sink-volume", "@DEFAULT_SINK@"])
    m = re.search(r"(\d+)%", vol_raw)
    vol = int(m.group(1)) if m else None
    mute_raw = run_cmd(["pactl", "get-sink-mute", "@DEFAULT_SINK@"])
    muted = "yes" in mute_raw.lower() if mute_raw else False
    return vol, muted


def set_volume(value):
    run_cmd(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{value}%"], timeout=2)


def toggle_mute():
    run_cmd(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"], timeout=2)


def path_to_file_uri(path):
    return GLib.filename_to_uri(path, None) if path and os.path.exists(path) else ""


class PodcastMiniPlayer(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id="com.local.LinuxAirPlay",
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._shutting_down = False
        self.poll_timer_id = None
        self.window = None
        self.island_win = None
        self.pip_win = None
        self.main_wv = None
        self.island_wv = None
        self.pip_wv = None
        self.path = None
        self.is_playing = False
        self.is_muted = False
        self.poll_in_flight = False
        self.poll_epoch = 0
        self.is_seeking = False
        self.seek_cancel_event = threading.Event()
        self.is_holding_scrub = False
        self.scrub_was_playing = False
        self.scrub_cancel_event = threading.Event()
        self.skip_hold_until = 0.0
        self.seek_gain = {"ff": 1.0, "rw": 1.0}
        self.volume_timer_id = None

        self.last_position = 0
        self.last_duration = 0
        self.position_stamp = 0.0
        self.last_title = "No iPhone Connected"
        self.last_artist = "Connect via Bluetooth or AirPlay"
        self.last_eyebrow = "Connect via Bluetooth or AirPlay"
        self.scrubbing_text = ""

        self.current_track_key = None
        self.current_info = meta.MediaInfo()
        self.current_album_raw = ""
        self.now_playing_items = []
        self.current_item_path = ""
        self.episode_history = []
        self.panel_open = False

        # Dynamic Island state
        self.island_mode = False
        self.island_edge = "top"  # "top" | "bottom" | "left" | "right"
        self.island_expanded = False
        self.island_pos = None
        self.island_drag_origin = None
        self.island_is_dragging = False
        self.island_leave_timer_id = None
        self.island_anim_timer_id = None
        self.island_shape_t = 0.0
        self.main_loaded = False
        self.island_loaded = False
        self._x11 = None
        self._xext = None
        self._x11_dpy = None

        # AirPlay Receiver (UxPlay) state
        self.airplay_proc = None
        self.airplay_status = "off"  # "off" | "ready" | "streaming" | "missing"
        self.airplay_video_active = False
        self.airplay_stream_url = ""
        self.mjpeg_server = None

        # Picture-in-Picture (PiP) state
        self.pip_mode = False
        self.pip_win = None
        self.pip_wv = None
        self.pip_loaded = False
        self.pip_pos = None
        self.pip_size = (320, 180)
        self.pip_drag_origin = None
        self.pip_is_dragging = False
        self.pip_resize_origin = None

    def _ensure_x11(self):
        if self._x11_dpy:
            return self._x11, self._xext, self._x11_dpy
        try:
            x11 = ctypes.cdll.LoadLibrary("libX11.so.6")
            x11.XOpenDisplay.restype = ctypes.c_void_p
            dpy = x11.XOpenDisplay(None)
            if not dpy:
                return None, None, None
            xext = ctypes.cdll.LoadLibrary("libXext.so.6")
            self._x11 = x11
            self._xext = xext
            self._x11_dpy = dpy
            return x11, xext, dpy
        except Exception:
            return None, None, None

    def _on_unix_signal(self):
        self._quit_app()
        return GLib.SOURCE_REMOVE

    def _on_window_close_request(self, _win):
        self._quit_app()
        return True

    def _quit_app(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        self._cancel_seek()
        self.scrub_cancel_event.set()
        for attr in ("poll_timer_id", "volume_timer_id", "island_leave_timer_id", "island_anim_timer_id"):
            tid = getattr(self, attr, None)
            if tid:
                try:
                    GLib.source_remove(tid)
                except Exception:
                    pass
                setattr(self, attr, None)
        self._stop_airplay(notify=False)
        if self.mjpeg_server:
            try:
                self.mjpeg_server.server_close()
            except Exception:
                pass
            self.mjpeg_server = None
        self.main_loaded = False
        self.island_loaded = False
        self.pip_loaded = False
        for attr in ("island_win", "pip_win", "window"):
            win = getattr(self, attr, None)
            setattr(self, attr, None)
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
        self.quit()

    def do_shutdown(self):
        self._shutting_down = True
        self._stop_airplay(notify=False)
        if self.mjpeg_server:
            try:
                self.mjpeg_server.server_close()
            except Exception:
                pass
            self.mjpeg_server = None
        if self._x11 and self._x11_dpy:
            try:
                self._x11.XCloseDisplay(self._x11_dpy)
            except Exception:
                pass
            self._x11_dpy = None
        Adw.Application.do_shutdown(self)

    def do_startup(self):
        Adw.Application.do_startup(self)
        Gtk.Window.set_default_icon_name("linux-airplay")
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self._quit_app())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Primary>q"])
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_unix_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_unix_signal)

    def _make_webview(self, html_filename, on_message, transparent=False):
        ucm = WebKit.UserContentManager()
        ucm.register_script_message_handler("bridge")
        ucm.connect("script-message-received::bridge", on_message)

        wv = WebKit.WebView(user_content_manager=ucm)
        settings = wv.get_settings()
        settings.set_allow_file_access_from_file_urls(True)
        settings.set_enable_developer_extras(False)
        rgba = Gdk.RGBA()
        if transparent:
            rgba.parse("rgba(0, 0, 0, 0)")
        else:
            rgba.parse("#0c0c0e")
        wv.set_background_color(rgba)

        uri = GLib.filename_to_uri(os.path.join(HERE, "ui", html_filename), None)
        wv.load_uri(uri)
        return wv

    def do_activate(self):
        if getattr(self, "window", None):
            if self.island_mode:
                self._exit_island_mode()
            elif self.pip_mode:
                self._exit_pip_mode(restore=True)
            else:
                self.window.set_visible(True)
                self.window.unminimize()
                self.window.present()
            return

        win = Adw.ApplicationWindow(application=self)
        win.set_title("Linux AirPlay")
        win.set_default_size(410, 580)
        win.set_resizable(False)
        win.add_css_class("host-window")
        self.window = win

        css = Gtk.CssProvider()
        css.load_from_data(HOST_CSS)
        Gtk.StyleContext.add_provider_for_display(
            win.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        toolbar_view = Adw.ToolbarView()
        win.set_content(toolbar_view)

        header = Adw.HeaderBar()
        header.add_css_class("host-header")
        header.set_title_widget(Gtk.Box())
        toolbar_view.add_top_bar(header)

        self.main_wv = self._make_webview("index.html", self._on_bridge_message, transparent=False)
        self.main_wv.connect("load-changed", self._on_main_load_changed)
        toolbar_view.set_content(self.main_wv)

        self._build_island_window()
        self._build_pip_window()
        win.connect("close-request", self._on_window_close_request)
        win.connect("realize", self._on_main_window_realized)
        win.present()

        self._schedule_poll()
        self.poll_timer_id = GLib.timeout_add_seconds(1, self._schedule_poll)

    def _on_main_load_changed(self, _wv, event):
        if event == WebKit.LoadEvent.FINISHED:
            self.main_loaded = True
            self._push_media_to_ui()
            self._push_state_to_ui()

    def _eval_js(self, wv, loaded, js_code):
        if not self._shutting_down and loaded and wv:
            wv.evaluate_javascript(js_code, -1, None, None, None, None)

    def _push_state_to_ui(self):
        if self._shutting_down:
            return
        payload = json.dumps(
            {
                "connected": bool(self.path),
                "device": getattr(self, "last_device", "Disconnected"),
                "title": self.last_title,
                "artist": self.last_artist,
                "eyebrow": self.last_eyebrow,
                "playing": self.is_playing,
                "position": self.last_position,
                "duration": self.last_duration,
                "volume": getattr(self, "last_volume", None),
                "muted": self.is_muted,
                "scrubbingText": self.scrubbing_text,
                "artworkUri": path_to_file_uri(self.current_info.artwork_path),
                "airplayStatus": self.airplay_status,
                "airplayVideoActive": self.airplay_video_active,
                "airplayInstalled": bool(shutil.which("uxplay")),
                "airplayStreamUrl": self.airplay_stream_url,
            }
        )
        self._eval_js(self.main_wv, self.main_loaded, f"window.updateState({payload});")
        self._eval_js(
            self.island_wv, self.island_loaded, f"window.updateIslandState({payload});"
        )
        self._eval_js(
            self.pip_wv, self.pip_loaded, f"window.updatePipState({payload});"
        )

    def _push_media_to_ui(self):
        if self._shutting_down:
            return
        info = self.current_info
        payload = json.dumps(
            {
                "artworkUri": path_to_file_uri(info.artwork_path),
                "cues": [
                    {"startMs": c.start_ms, "endMs": c.end_ms, "text": c.text}
                    for c in info.cues
                ],
                "plainText": info.plain_text,
                "cuesSource": info.cues_source,
                "chapters": [
                    {"startMs": ch.start_ms, "title": ch.title} for ch in info.chapters
                ],
                "description": info.description,
                "upNext": [
                    {
                        "title": ep.title,
                        "summary": ep.summary,
                        "durationMs": ep.duration_ms,
                        "itemPath": ep.item_path,
                    }
                    for ep in info.up_next[:1]
                ],
            }
        )
        self._eval_js(self.main_wv, self.main_loaded, f"window.updateMedia({payload});")

    def _on_bridge_message(self, _ucm, result):
        try:
            raw = result.to_string()
            msg = json.loads(raw)
        except Exception:
            return

        mtype = msg.get("type")
        if mtype == "play_pause":
            self._on_play_clicked()
        elif mtype == "action":
            self._send_action(msg.get("method", ""))
        elif mtype == "play_item":
            item_path = msg.get("itemPath", "")
            if item_path:
                threading.Thread(
                    target=lambda: (
                        run_cmd(["busctl", "--system", "call", BLUEZ, item_path, "org.bluez.MediaItem1", "Play"]),
                        GLib.idle_add(self._schedule_poll),
                    ),
                    daemon=True,
                ).start()
            else:
                self._send_action("Next")
        elif mtype == "hold_start":
            self._start_hold_scrub(msg.get("method", ""))
        elif mtype == "hold_stop":
            self._stop_hold_scrub()
        elif mtype == "seek_to":
            self._start_seek_to(int(msg.get("ms", 0)))
        elif mtype == "set_volume":
            val = int(msg.get("value", 100))
            if self.volume_timer_id:
                GLib.source_remove(self.volume_timer_id)
            self.volume_timer_id = GLib.timeout_add(45, self._apply_volume_async, val)
        elif mtype == "toggle_mute":
            self.is_muted = not self.is_muted
            threading.Thread(target=toggle_mute, daemon=True).start()
            self._push_state_to_ui()
        elif mtype == "toggle_panel":
            self.panel_open = bool(msg.get("open", False))
            self.window.set_default_size(770 if self.panel_open else 410, 580)
        elif mtype == "enter_island":
            self._enter_island_mode()
        elif mtype == "exit_island":
            self._exit_island_mode()
        elif mtype == "toggle_airplay":
            self._toggle_airplay()
        elif mtype == "enter_pip":
            self._enter_pip_mode()
        elif mtype == "exit_pip":
            self._exit_pip_mode(restore=bool(msg.get("restore", True)))
        elif mtype == "pip_resize_start":
            self._on_pip_resize_start()
        elif mtype == "pip_resize_step":
            self._on_pip_resize_step()
        elif mtype == "pip_resize_end":
            self._on_pip_resize_end()

    # ---------- Picture-in-Picture (PiP) Floating Window ----------

    def _build_pip_window(self):
        win = Gtk.Window(application=self)
        win.set_decorated(False)
        win.set_resizable(True)
        win.remove_css_class("background")
        win.add_css_class("island-host")
        w, h = self.pip_size
        win.set_default_size(w, h)
        win.set_size_request(1, 1)
        self.pip_win = win

        self.pip_wv = self._make_webview("pip.html", self._on_bridge_message, transparent=True)
        self.pip_wv.connect("load-changed", self._on_pip_load_changed)
        win.set_child(self.pip_wv)

        drag = Gtk.GestureDrag()
        drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        drag.connect("drag-begin", self._on_pip_drag_begin)
        drag.connect("drag-update", self._on_pip_drag_update)
        drag.connect("drag-end", self._on_pip_drag_end)
        win.add_controller(drag)

        win.connect("close-request", self._on_window_close_request)
        win.connect("realize", lambda *_: GLib.idle_add(self._apply_pip_geometry))

    def _on_pip_load_changed(self, _wv, event):
        if event == WebKit.LoadEvent.FINISHED:
            self.pip_loaded = True
            self._push_state_to_ui()

    def _enter_pip_mode(self):
        if self.pip_mode:
            return
        self.pip_mode = True
        self.window.set_visible(False)
        self.pip_win.present()
        self._push_state_to_ui()
        GLib.idle_add(self._apply_pip_geometry)
        GLib.timeout_add(70, self._apply_pip_geometry)

    def _exit_pip_mode(self, restore=True):
        if not self.pip_mode:
            return
        self.pip_mode = False
        self.pip_win.set_visible(False)
        if restore:
            self.window.set_visible(True)
            self.window.unminimize()
            self.window.present()
        else:
            self._enter_island_mode()

    def _apply_pip_geometry(self):
        if not self.pip_win or not self.pip_win.get_visible() or not GdkX11:
            return False
        surface = self.pip_win.get_surface()
        if not surface or not isinstance(surface, GdkX11.X11Surface):
            return False
        x11, _xext, dpy = self._ensure_x11()
        if not dpy:
            return False
        try:
            geom = self._get_monitor_geometry()
            pw, ph = self.pip_size
            if self.pip_pos is None:
                x = geom.x + geom.width - pw - 24
                y = geom.y + geom.height - ph - 24
                self.pip_pos = (x, y)
            else:
                x, y = self.pip_pos
            xid = surface.get_xid()
            x11.XMoveResizeWindow(
                dpy, ctypes.c_ulong(xid),
                ctypes.c_int(x), ctypes.c_int(y),
                ctypes.c_uint(pw), ctypes.c_uint(ph),
            )
            self._apply_xshape_rounded_rect(dpy, xid, pw, ph, 16)
            wm_state = x11.XInternAtom(dpy, b"_NET_WM_STATE", 0)
            atom_type = x11.XInternAtom(dpy, b"ATOM", 0)
            atoms = (ctypes.c_ulong * 3)(
                x11.XInternAtom(dpy, b"_NET_WM_STATE_ABOVE", 0),
                x11.XInternAtom(dpy, b"_NET_WM_STATE_SKIP_TASKBAR", 0),
                x11.XInternAtom(dpy, b"_NET_WM_STATE_STICKY", 0),
            )
            x11.XChangeProperty(
                dpy, ctypes.c_ulong(xid), wm_state, atom_type, 32, 0, atoms, 3
            )
            x11.XFlush(dpy)
        except Exception:
            pass
        return False

    def _apply_xshape_rounded_rect(self, dpy, xid, w, h, r):
        class XRectangle(ctypes.Structure):
            _fields_ = [
                ("x", ctypes.c_short),
                ("y", ctypes.c_short),
                ("width", ctypes.c_ushort),
                ("height", ctypes.c_ushort),
            ]
        rects = (XRectangle * h)()
        for row in range(h):
            cut = 0
            if row < r:
                dy = r - row - 0.5
                cut = int(r - math.sqrt(max(0.0, r * r - dy * dy)))
            elif row >= h - r:
                dy = row - (h - r) + 0.5
                cut = int(r - math.sqrt(max(0.0, r * r - dy * dy)))
            rects[row].x = cut
            rects[row].y = row
            rects[row].width = max(1, w - 2 * cut)
            rects[row].height = 1
        self._xext.XShapeCombineRectangles(
            dpy, ctypes.c_ulong(xid), 0, 0, 0, rects, h, 0, 3
        )

    def _on_pip_drag_begin(self, _gesture, _sx, _sy):
        if self.pip_resize_origin or not self.pip_win or not GdkX11:
            return
        wx, wy = self.pip_pos or (100, 100)
        rx, ry = self._get_root_pointer_pos()
        self.pip_drag_origin = (wx, wy, rx, ry)
        self.pip_is_dragging = False

    def _on_pip_drag_update(self, _gesture, _ox, _oy):
        if self.pip_resize_origin or not self.pip_drag_origin:
            return
        wx, wy, sx, sy = self.pip_drag_origin
        rx, ry = self._get_root_pointer_pos()
        dx, dy = rx - sx, ry - sy
        if not self.pip_is_dragging and math.hypot(dx, dy) < 7:
            return
        self.pip_is_dragging = True
        nx, ny = int(wx + dx), int(wy + dy)
        self.pip_pos = (nx, ny)
        surface = self.pip_win.get_surface()
        x11, _xext, dpy = self._ensure_x11()
        if surface and isinstance(surface, GdkX11.X11Surface) and dpy:
            x11.XMoveWindow(dpy, ctypes.c_ulong(surface.get_xid()), ctypes.c_int(nx), ctypes.c_int(ny))
            x11.XFlush(dpy)

    def _on_pip_drag_end(self, _gesture, _ox, _oy):
        self.pip_is_dragging = False
        self.pip_drag_origin = None

    def _on_pip_resize_start(self):
        self.pip_is_dragging = False
        self.pip_drag_origin = None
        rx, ry = self._get_root_pointer_pos()
        w, h = self.pip_size
        self.pip_resize_origin = (w, h, rx, ry)

    def _on_pip_resize_step(self):
        if not self.pip_resize_origin or not self.pip_win or not GdkX11:
            return
        ow, oh, sx, sy = self.pip_resize_origin
        rx, ry = self._get_root_pointer_pos()
        nw = max(220, min(720, int(ow + (rx - sx))))
        nh = max(124, min(405, int(round(nw * 9 / 16))))
        self.pip_size = (nw, nh)
        self.pip_win.set_default_size(nw, nh)
        surface = self.pip_win.get_surface()
        x11, _xext, dpy = self._ensure_x11()
        if surface and isinstance(surface, GdkX11.X11Surface) and dpy:
            xid = surface.get_xid()
            x11.XResizeWindow(dpy, ctypes.c_ulong(xid), ctypes.c_uint(nw), ctypes.c_uint(nh))
            self._apply_xshape_rounded_rect(dpy, xid, nw, nh, 16)
            x11.XFlush(dpy)

    def _on_pip_resize_end(self):
        self.pip_resize_origin = None

    # ---------- AirPlay Video Receiver (UxPlay) ----------

    def _toggle_airplay(self):
        if self.airplay_proc and self.airplay_proc.poll() is None:
            self._stop_airplay()
            return
        if not shutil.which("uxplay"):
            self.airplay_status = "missing"
            self._push_state_to_ui()
            return
        self._start_airplay()

    def _ensure_mjpeg_server(self):
        if self.mjpeg_server:
            return

        app = self

        class MJPEGHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-cache, private")
                self.end_headers()
                while app.airplay_proc and app.airplay_proc.poll() is None:
                    try:
                        with socket.create_connection(("127.0.0.1", 18889), timeout=2) as upstream:
                            upstream.settimeout(None)
                            while app.airplay_proc and app.airplay_proc.poll() is None:
                                chunk = upstream.recv(65536)
                                if not chunk:
                                    break
                                if not app.airplay_video_active and b"\xff\xd8" in chunk:
                                    app.airplay_video_active = True
                                    GLib.idle_add(app._push_state_to_ui_idle)
                                self.wfile.write(chunk)
                                self.wfile.flush()
                    except OSError:
                        time.sleep(0.15)
                    except (BrokenPipeError, ConnectionResetError):
                        return

            def log_message(self, format, *args):
                pass

        class ThreadedHTTPServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.mjpeg_server = ThreadedHTTPServer(("127.0.0.1", 18888), MJPEGHandler)
        threading.Thread(target=self.mjpeg_server.serve_forever, daemon=True).start()

    def _start_airplay(self):
        self._stop_airplay()
        self._ensure_mjpeg_server()
        # Clean up any leftover uxplay instance so mDNS name doesn't conflict
        subprocess.run(["pkill", "-x", "uxplay"], capture_output=True)
        vsink = (
            "videoconvert ! video/x-raw,format=I420 ! jpegenc quality=80 "
            "! multipartmux boundary=frame ! tcpserversink host=127.0.0.1 port=18889 sync=false async=false"
        )
        try:
            env = os.environ.copy()
            env["GST_DEBUG"] = "2"
            cmd = [
                "stdbuf", "-oL", "-eL",
                "uxplay", "-n", "Linux AirPlay", "-nh", "-nohold", "-p",
                "-reset", "0", "-vsync", "no", "-vd", "avdec_h264",
                "-vs", vsink, "-as", "pulsesink",
            ]
            self.airplay_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=env,
            )
            self.airplay_status = "ready"
            self.airplay_stream_url = ""
            self._push_state_to_ui()
            threading.Thread(
                target=self._watch_airplay, args=(self.airplay_proc,), daemon=True
            ).start()
        except Exception:
            self.airplay_proc = None
            self.airplay_status = "off"
            self.airplay_stream_url = ""
            self._push_state_to_ui()

    def _watch_airplay(self, proc):
        stop_timer = [None]

        def schedule_video_off():
            if stop_timer[0]:
                GLib.source_remove(stop_timer[0])
            def off():
                stop_timer[0] = None
                self.airplay_status = "ready"
                self.airplay_video_active = False
                self.airplay_stream_url = ""
                self._push_state_to_ui()
                return False
            stop_timer[0] = GLib.timeout_add(4000, off)
            return False

        def cancel_video_off():
            if stop_timer[0]:
                GLib.source_remove(stop_timer[0])
                stop_timer[0] = None
            return False

        try:
            with open("/tmp/uxplay_airplay.log", "w", encoding="utf-8") as logf:
                for line in proc.stdout:
                    logf.write(line)
                    logf.flush()
                    low = line.lower()
                    if "open-source airplay mirroring" in low:
                        continue
                    if "no longer true" in low or "teardown" in low:
                        GLib.idle_add(schedule_video_off)
                    elif any(k in low for k in ("raop_rtp_mirror starting", "begin streaming to gstreamer video", "begin video")):
                        GLib.idle_add(cancel_video_off)
                        if not self.airplay_video_active or self.airplay_status != "streaming":
                            self.airplay_status = "streaming"
                            self.airplay_video_active = True
                            self.airplay_stream_url = f"http://127.0.0.1:18888/stream?t={int(time.time()*1000)}"
                            GLib.idle_add(self._push_state_to_ui_idle)
                    elif any(k in low for k in ("connection request from", "raop_rtp starting audio")):
                        if self.airplay_status == "ready":
                            self.airplay_status = "streaming"
                            if not self.airplay_stream_url:
                                self.airplay_stream_url = f"http://127.0.0.1:18888/stream?t={int(time.time()*1000)}"
                            GLib.idle_add(self._push_state_to_ui_idle)
        except Exception:
            pass
        if self.airplay_proc is proc:
            self.airplay_proc = None
            self.airplay_status = "off"
            self.airplay_video_active = False
            self.airplay_stream_url = ""
            GLib.idle_add(self._push_state_to_ui_idle)

    def _push_state_to_ui_idle(self):
        self._push_state_to_ui()
        return False

    def _stop_airplay(self, notify=True):
        if self.airplay_proc and self.airplay_proc.poll() is None:
            try:
                self.airplay_proc.terminate()
                self.airplay_proc.wait(timeout=2)
            except Exception:
                try:
                    self.airplay_proc.kill()
                except Exception:
                    pass
        self.airplay_proc = None
        self.airplay_status = "off"
        self.airplay_video_active = False
        self.airplay_stream_url = ""
        if notify:
            self._push_state_to_ui()

    # ---------- Dynamic Island (Edge-Snapping, 60fps XShape Morph) ----------

    def _island_window_bounds(self, edge):
        return (78, 284) if edge in ("left", "right") else (470, 64)

    def _island_pill_rect(self, edge, t):
        """Return (px, py, pw, ph) inside the edge's fixed window for t in [0..1]."""
        W, H = self._island_window_bounds(edge)
        if edge in ("left", "right"):
            cw, ch, ew, eh = 58, 64, 74, 280
        else:
            cw, ch, ew, eh = 320, 60, 464, 60
        pw = int(round(cw + (ew - cw) * t))
        ph = int(round(ch + (eh - ch) * t))

        if edge == "top":
            return ((W - pw) // 2, 0, pw, ph)
        if edge == "bottom":
            return ((W - pw) // 2, H - ph, pw, ph)
        if edge == "left":
            return (0, (H - ph) // 2, pw, ph)
        return (W - pw, (H - ph) // 2, pw, ph)

    def _build_island_window(self):
        win = Gtk.Window(application=self)
        win.set_decorated(False)
        win.set_resizable(True)
        win.remove_css_class("background")
        win.add_css_class("island-host")
        w, h = self._island_window_bounds(self.island_edge)
        win.set_default_size(w, h)
        win.set_size_request(1, 1)
        self.island_win = win

        self.island_wv = self._make_webview("island.html", self._on_bridge_message, transparent=True)
        self.island_wv.connect("load-changed", self._on_island_load_changed)
        win.set_child(self.island_wv)

        motion = Gtk.EventControllerMotion()
        motion.connect("enter", self._on_island_enter)
        motion.connect("leave", self._on_island_leave)
        win.add_controller(motion)

        drag = Gtk.GestureDrag()
        drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        drag.connect("drag-begin", self._on_island_drag_begin)
        drag.connect("drag-update", self._on_island_drag_update)
        drag.connect("drag-end", self._on_island_drag_end)
        win.add_controller(drag)

        win.connect("close-request", self._on_window_close_request)
        win.connect("realize", lambda *_: GLib.idle_add(self._apply_island_geometry))

    def _on_island_load_changed(self, _wv, event):
        if event == WebKit.LoadEvent.FINISHED:
            self.island_loaded = True
            self._eval_js(self.island_wv, True, f"window.setEdge('{self.island_edge}');")
            self._eval_js(
                self.island_wv, True, f"window.setExpanded({str(self.island_expanded).lower()});"
            )
            self._push_state_to_ui()

    def _on_main_window_realized(self, win):
        surface = win.get_surface()
        if surface:
            surface.connect("notify::state", self._on_toplevel_state_changed)

    def _on_toplevel_state_changed(self, surface, _pspec):
        minimized = bool(surface.get_state() & Gdk.ToplevelState.MINIMIZED)
        if minimized and not self.island_mode:
            GLib.idle_add(self._enter_island_mode)

    def _enter_island_mode(self):
        if self.island_mode:
            return False
        self.island_mode = True
        self.island_expanded = False
        self.island_shape_t = 0.0
        self.window.set_visible(False)
        self.island_win.present()
        self._eval_js(self.island_wv, self.island_loaded, "window.setExpanded(false);")
        GLib.idle_add(self._apply_island_geometry)
        GLib.timeout_add(70, self._apply_island_geometry)
        return False

    def _exit_island_mode(self):
        if not self.island_mode:
            return False
        self.island_mode = False
        self.island_win.set_visible(False)
        self.window.set_visible(True)
        self.window.unminimize()
        self.window.present()
        return False

    def _on_island_enter(self, _ctrl, _x, _y):
        if self.island_leave_timer_id:
            GLib.source_remove(self.island_leave_timer_id)
            self.island_leave_timer_id = None
        if not self.island_expanded:
            self.island_expanded = True
            self._eval_js(self.island_wv, self.island_loaded, "window.setExpanded(true);")
            self._start_shape_anim(target=1.0)

    def _on_island_leave(self, _ctrl):
        if self.island_is_dragging:
            return
        if self.island_leave_timer_id:
            GLib.source_remove(self.island_leave_timer_id)
        self.island_leave_timer_id = GLib.timeout_add(240, self._collapse_island)

    def _collapse_island(self):
        self.island_leave_timer_id = None
        if self.island_is_dragging:
            return False
        self.island_expanded = False
        self._eval_js(self.island_wv, self.island_loaded, "window.setExpanded(false);")
        self._start_shape_anim(target=0.0)
        return False

    def _start_shape_anim(self, target):
        if self.island_anim_timer_id:
            GLib.source_remove(self.island_anim_timer_id)
            self.island_anim_timer_id = None
        start_t = self.island_shape_t
        start_time = time.monotonic()
        duration = 0.26

        def step():
            elapsed = time.monotonic() - start_time
            u = min(1.0, elapsed / duration)
            # Cubic ease-out matching CSS cubic-bezier(0.22, 1, 0.36, 1)
            eased = 1.0 - (1.0 - u) ** 3
            self.island_shape_t = start_t + (target - start_t) * eased
            self._apply_island_shape_only()
            if u >= 1.0:
                self.island_anim_timer_id = None
                return False
            return True

        self.island_anim_timer_id = GLib.timeout_add(16, step)

    def _on_island_drag_begin(self, _gesture, _start_x, _start_y):
        if self.island_leave_timer_id:
            GLib.source_remove(self.island_leave_timer_id)
            self.island_leave_timer_id = None
        wx, wy = self.island_pos or self._get_island_x11_pos()
        rx, ry = self._get_root_pointer_pos()
        self.island_drag_origin = (wx, wy, rx, ry)
        self.island_is_dragging = False

    def _on_island_drag_update(self, _gesture, _offset_x, _offset_y):
        if not self.island_drag_origin:
            return
        wx, wy, sx, sy = self.island_drag_origin
        rx, ry = self._get_root_pointer_pos()
        dx, dy = rx - sx, ry - sy
        if not self.island_is_dragging and math.hypot(dx, dy) < 7:
            return
        self.island_is_dragging = True
        nx, ny = int(wx + dx), int(wy + dy)
        self.island_pos = (nx, ny)
        self._move_island_x11(nx, ny, reshape=False)

    def _get_root_pointer_pos(self):
        x11, _xext, dpy = self._ensure_x11()
        if not dpy:
            return (0, 0)
        try:
            root = x11.XDefaultRootWindow(dpy)
            ret_root, ret_child = ctypes.c_ulong(), ctypes.c_ulong()
            rx, ry = ctypes.c_int(), ctypes.c_int()
            wx, wy = ctypes.c_int(), ctypes.c_int()
            mask = ctypes.c_uint()
            x11.XQueryPointer(
                dpy, ctypes.c_ulong(root),
                ctypes.byref(ret_root), ctypes.byref(ret_child),
                ctypes.byref(rx), ctypes.byref(ry),
                ctypes.byref(wx), ctypes.byref(wy),
                ctypes.byref(mask),
            )
            return (rx.value, ry.value)
        except Exception:
            return (0, 0)

    def _on_island_drag_end(self, _gesture, _offset_x, _offset_y):
        was_dragging = self.island_is_dragging
        self.island_is_dragging = False
        self.island_drag_origin = None
        if was_dragging:
            self._snap_island_to_nearest_edge()

    def _get_monitor_geometry(self, point=None):
        display = self.island_win.get_display()
        monitors = display.get_monitors()
        if point is not None:
            px, py = point
            for i in range(monitors.get_n_items()):
                g = monitors.get_item(i).get_geometry()
                if g.x <= px < g.x + g.width and g.y <= py < g.y + g.height:
                    return g
        surface = self.island_win.get_surface()
        mon = (display.get_monitor_at_surface(surface) if surface else None) or monitors.get_item(0)
        return mon.get_geometry()

    def _edge_center_pos(self, edge, geom=None):
        if geom is None:
            geom = self._get_monitor_geometry()
        W, H = self._island_window_bounds(edge)
        if edge == "top":
            return (geom.x + (geom.width - W) // 2, geom.y + 32)
        if edge == "bottom":
            return (geom.x + (geom.width - W) // 2, geom.y + geom.height - H)
        if edge == "left":
            return (geom.x, geom.y + (geom.height - H) // 2)
        return (geom.x + geom.width - W, geom.y + (geom.height - H) // 2)

    def _snap_island_to_nearest_edge(self):
        W, H = self._island_window_bounds(self.island_edge)
        x, y = self.island_pos or self._get_island_x11_pos()
        cx = x + W / 2.0
        cy = y + H / 2.0
        geom = self._get_monitor_geometry(point=(cx, cy))

        distances = {
            "top": abs(cy - geom.y),
            "bottom": abs((geom.y + geom.height) - cy),
            "left": abs(cx - geom.x),
            "right": abs((geom.x + geom.width) - cx),
        }
        edge = min(distances, key=distances.get)
        self.island_edge = edge
        nw, nh = self._island_window_bounds(edge)
        self.island_win.set_size_request(1, 1)
        self.island_win.set_default_size(nw, nh)
        self.island_pos = self._edge_center_pos(edge, geom=geom)
        self._eval_js(self.island_wv, self.island_loaded, f"window.setEdge('{edge}');")
        self._apply_island_geometry(geom=geom)

    def _apply_island_geometry(self, geom=None):
        if not self.island_win or not self.island_win.get_visible():
            return False
        W, H = self._island_window_bounds(self.island_edge)
        self.island_win.set_size_request(1, 1)
        self.island_win.set_default_size(W, H)
        x, y = self._edge_center_pos(self.island_edge, geom=geom)
        self.island_pos = (x, y)
        self._move_island_x11(x, y, resize=(W, H), set_flags=True)
        # Re-assert position/size after GTK layout settles so WM never leaves stale width
        GLib.timeout_add(60, lambda: self._move_island_x11(x, y, resize=(W, H)) or False)
        return False

    def _apply_island_shape_only(self):
        if not self.island_win or not self.island_win.get_visible() or not GdkX11:
            return
        surface = self.island_win.get_surface()
        if not surface or not isinstance(surface, GdkX11.X11Surface):
            return
        x11, _xext, dpy = self._ensure_x11()
        if not dpy:
            return
        try:
            xid = surface.get_xid()
            px, py, pw, ph = self._island_pill_rect(self.island_edge, self.island_shape_t)
            self._apply_xshape_rounded(dpy, xid, px, py, pw, ph, self.island_edge)
            x11.XFlush(dpy)
        except Exception:
            pass

    def _get_island_x11_pos(self):
        if not self.island_win or not GdkX11:
            return (100, 32)
        surface = self.island_win.get_surface()
        if not surface or not isinstance(surface, GdkX11.X11Surface):
            return (100, 32)
        x11, _xext, dpy = self._ensure_x11()
        if not dpy:
            return (100, 32)
        try:
            xid = surface.get_xid()
            root = x11.XDefaultRootWindow(dpy)
            wx, wy, child = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
            x11.XTranslateCoordinates(
                dpy, ctypes.c_ulong(xid), ctypes.c_ulong(root), 0, 0,
                ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(child),
            )
            return (wx.value, wy.value)
        except Exception:
            return (100, 32)

    def _apply_xshape_rounded(self, dpy, xid, ox, oy, w, h, edge):
        class XRectangle(ctypes.Structure):
            _fields_ = [
                ("x", ctypes.c_short),
                ("y", ctypes.c_short),
                ("width", ctypes.c_ushort),
                ("height", ctypes.c_ushort),
            ]

        if edge == "left":
            r = min(w, h) // 2
            tl = bl = 0
            tr = br = r
        elif edge == "right":
            r = min(w, h) // 2
            tl = bl = r
            tr = br = 0
        else:
            r = 24
            tl = r if edge != "top" else 0
            tr = r if edge != "top" else 0
            bl = r if edge != "bottom" else 0
            br = r if edge != "bottom" else 0

        rects = (XRectangle * h)()
        for row in range(h):
            left_cut = 0
            right_cut = 0
            if row < tl:
                dy = tl - row - 0.5
                left_cut = int(tl - math.sqrt(max(0.0, tl * tl - dy * dy)))
            elif row >= h - bl and bl > 0:
                dy = row - (h - bl) + 0.5
                left_cut = int(bl - math.sqrt(max(0.0, bl * bl - dy * dy)))

            if row < tr:
                dy = tr - row - 0.5
                right_cut = int(tr - math.sqrt(max(0.0, tr * tr - dy * dy)))
            elif row >= h - br and br > 0:
                dy = row - (h - br) + 0.5
                right_cut = int(br - math.sqrt(max(0.0, br * br - dy * dy)))

            rects[row].x = ox + left_cut
            rects[row].y = oy + row
            rects[row].width = max(1, w - left_cut - right_cut)
            rects[row].height = 1

        self._xext.XShapeCombineRectangles(
            dpy, ctypes.c_ulong(xid), 0, 0, 0, rects, h, 0, 3
        )

    def _move_island_x11(self, x, y, resize=None, set_flags=False, reshape=True):
        if not self.island_win or not GdkX11:
            return
        surface = self.island_win.get_surface()
        if not surface or not isinstance(surface, GdkX11.X11Surface):
            return
        x11, _xext, dpy = self._ensure_x11()
        if not dpy:
            return
        try:
            xid = surface.get_xid()
            if resize:
                rw, rh = resize
                x11.XMoveResizeWindow(
                    dpy, ctypes.c_ulong(xid),
                    ctypes.c_int(x), ctypes.c_int(y),
                    ctypes.c_uint(rw), ctypes.c_uint(rh),
                )
            else:
                x11.XMoveWindow(dpy, ctypes.c_ulong(xid), ctypes.c_int(x), ctypes.c_int(y))
            if reshape:
                px, py, pw, ph = self._island_pill_rect(self.island_edge, self.island_shape_t)
                self._apply_xshape_rounded(dpy, xid, px, py, pw, ph, self.island_edge)
            if set_flags:
                wm_state = x11.XInternAtom(dpy, b"_NET_WM_STATE", 0)
                atom_type = x11.XInternAtom(dpy, b"ATOM", 0)
                atoms = (ctypes.c_ulong * 3)(
                    x11.XInternAtom(dpy, b"_NET_WM_STATE_ABOVE", 0),
                    x11.XInternAtom(dpy, b"_NET_WM_STATE_SKIP_TASKBAR", 0),
                    x11.XInternAtom(dpy, b"_NET_WM_STATE_STICKY", 0),
                )
                x11.XChangeProperty(
                    dpy, ctypes.c_ulong(xid), wm_state, atom_type, 32, 0, atoms, 3
                )
            x11.XFlush(dpy)
        except Exception:
            pass

    # ---------- BlueZ Playback & Calibrated Seeking ----------

    def _on_play_clicked(self):
        if not self.path:
            return
        self._cancel_seek()
        method = "Pause" if self.is_playing else "Play"
        self.is_playing = not self.is_playing
        self._push_state_to_ui()
        self._send_action(method)

    def _send_action(self, method):
        path = self.path
        if not path or not method:
            return
        self._cancel_seek()

        # Optimistic instant jump for skip clicks (hold for 1.2s so stale BlueZ polls don't snap it back)
        if method in ("Next", "Previous") and self.last_duration > 0:
            self.poll_epoch += 1
            self.skip_hold_until = time.monotonic() + 1.2
            delta_ms = 30000 if method == "Next" else -15000
            self.last_position = max(0, min(self.last_duration, self.last_position + delta_ms))
            self._push_state_to_ui()

        def worker():
            if call_player_action(path, method):
                if method in ("Next", "Previous"):
                    time.sleep(0.8)
                GLib.idle_add(self._trigger_immediate_poll)

        threading.Thread(target=worker, daemon=True).start()

    def _start_hold_scrub(self, method):
        if not self.path or not method:
            return
        self._cancel_seek()
        self.scrub_cancel_event.set()
        self.is_holding_scrub = True
        self.scrub_was_playing = self.is_playing
        self.scrubbing_text = "REWINDING" if method == "Rewind" else "FAST FWD"
        self._push_state_to_ui()

        path = self.path
        direction = "ff" if method == "FastForward" else "rw"
        start_pos = self.last_position
        cancel_ev = threading.Event()
        self.scrub_cancel_event = cancel_ev

        def scrub_worker():
            if not call_player_action(path, method):
                return
            t0 = time.monotonic()
            while not cancel_ev.is_set():
                elapsed = time.monotonic() - t0
                moved = distance_for_hold(direction, elapsed) * self.seek_gain[direction]
                est = int(max(0, min(self.last_duration or 10**9, start_pos + (moved if direction == "ff" else -moved) * 1000)))
                GLib.idle_add(self._update_seek_ui, est)
                time.sleep(0.1)

        threading.Thread(target=scrub_worker, daemon=True).start()

    def _stop_hold_scrub(self):
        if not self.is_holding_scrub:
            return
        self.is_holding_scrub = False
        self.scrub_cancel_event.set()
        self.scrubbing_text = ""
        self._push_state_to_ui()
        if not self.path:
            return
        path = self.path
        was_playing = self.scrub_was_playing

        def worker():
            call_player_action(path, "Release")
            time.sleep(0.6)
            call_player_action(path, "Play" if was_playing else "Pause")
            GLib.idle_add(self._trigger_immediate_poll)

        threading.Thread(target=worker, daemon=True).start()

    def _cancel_seek(self):
        if self.is_seeking:
            self.seek_cancel_event.set()
            self.is_seeking = False
            self.scrubbing_text = ""

    def _start_seek_to(self, target_ms):
        self._cancel_seek()
        path = self.path
        if not path:
            return

        cancel_event = threading.Event()
        self.seek_cancel_event = cancel_event
        self.is_seeking = True
        was_playing = self.is_playing
        self.scrubbing_text = "SEEKING…"
        self._push_state_to_ui()

        def worker():
            pos = get_position(path)
            for _ in range(SEEK_MAX_ATTEMPTS):
                if cancel_event.is_set():
                    break
                diff_s = (target_ms - pos) / 1000.0
                if abs(diff_s) <= SEEK_TOLERANCE_S:
                    break

                forward = diff_s > 0
                direction = "ff" if forward else "rw"
                method = "FastForward" if forward else "Rewind"
                wanted = abs(diff_s) * (0.9 if abs(diff_s) > 60 else 1.0)
                hold = max(0.35, min(SEEK_MAX_HOLD_S, hold_for_distance(direction, wanted / self.seek_gain[direction])))

                if not call_player_action(path, method):
                    break

                t0 = time.monotonic()
                while not cancel_event.is_set():
                    elapsed = time.monotonic() - t0
                    if elapsed >= hold:
                        break
                    moved = distance_for_hold(direction, elapsed) * self.seek_gain[direction]
                    est = int(max(0, min(self.last_duration, pos + (moved if forward else -moved) * 1000)))
                    GLib.idle_add(self._update_seek_ui, est)
                    time.sleep(0.1)

                call_player_action(path, "Release")
                time.sleep(SEEK_SETTLE_S)
                new_pos = get_position(path)
                predicted = distance_for_hold(direction, hold)
                actual = abs(new_pos - pos) / 1000.0
                if predicted > 3 and actual > 1:
                    ratio = max(0.3, min(3.0, actual / predicted))
                    self.seek_gain[direction] = 0.5 * self.seek_gain[direction] + 0.5 * ratio

                GLib.idle_add(self._update_seek_ui, new_pos)
                pos = new_pos

            if not cancel_event.is_set():
                status = get_string_property(path, "Status").lower()
                if was_playing and status != "playing":
                    call_player_action(path, "Play")
                elif not was_playing and status == "playing":
                    call_player_action(path, "Pause")

            GLib.idle_add(self._finish_seek_ui)

        threading.Thread(target=worker, daemon=True).start()

    def _update_seek_ui(self, pos_ms):
        self.last_position = pos_ms
        self._push_state_to_ui()
        return False

    def _finish_seek_ui(self):
        self.is_seeking = False
        self.scrubbing_text = ""
        self._trigger_immediate_poll()
        return False

    def _apply_volume_async(self, value):
        self.volume_timer_id = None
        threading.Thread(target=set_volume, args=(value,), daemon=True).start()
        return False

    def _trigger_metadata_fetch(
        self, track_key, title, artist, album, duration, player_name, next_hint=None
    ):
        self.current_track_key = track_key
        self.current_info = meta.MediaInfo()
        self._push_media_to_ui()

        def worker():
            info = meta.fetch_media_info(
                title, artist, album, duration, player_name, next_hint=next_hint
            )
            GLib.idle_add(self._apply_media_info, track_key, info)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_media_info(self, track_key, info):
        if track_key != self.current_track_key:
            return False
        self.current_info = info
        if info.season_episode:
            self.last_eyebrow = info.season_episode
        self._push_media_to_ui()
        self._push_state_to_ui()
        return False

    def _trigger_immediate_poll(self):
        self._schedule_poll()
        return False

    def _schedule_poll(self):
        if self._shutting_down:
            return False
        if self.poll_in_flight:
            return True
        self.poll_in_flight = True

        def worker():
            data = {"path": None, "now_playing_items": [], "epoch": self.poll_epoch, "volume": None, "muted": False}
            try:
                path, now_playing_items = find_player_and_next()
                data["path"] = path
                data["now_playing_items"] = now_playing_items
                if path:
                    data["device"] = get_device_alias(path) or "iPhone"
                    data["player_name"] = get_string_property(path, "Name")
                    track = get_track(path)
                    data["track"] = track
                    data["next_hint"] = get_next_queue_item(
                        now_playing_items, track.get("Item", "")
                    )
                    data["position"] = get_position(path)
                    data["status"] = get_string_property(path, "Status")
                vol, muted = get_volume_and_mute()
                data["volume"] = vol
                data["muted"] = muted
            except Exception:
                pass
            GLib.idle_add(self._apply_poll_result, data)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _apply_poll_result(self, data):
        self.poll_in_flight = False
        if self._shutting_down:
            return False
        self.path = data["path"]

        if self.path:
            self.now_playing_items = data.get("now_playing_items", [])
            self.last_device = data["device"]
            track = data["track"]
            self.current_item_path = track.get("Item", "")
            player_name = data.get("player_name", "")
            title = track.get("Title", "") or player_name or "iPhone Media"
            artist = track.get("Artist", "") or "AirPlay & Bluetooth"
            album = track.get("Album", "")
            duration = track.get("Duration", 0)
            position = data["position"]
            status = data["status"] or "Connected"

            self.is_playing = status.lower() == "playing"
            self.last_title = title
            self.last_artist = artist
            clean_album = album if (album and album.strip().lower() != artist.strip().lower()) else ""
            self.current_album_raw = clean_album

            if self.current_info.season_episode:
                self.last_eyebrow = self.current_info.season_episode
            else:
                self.last_eyebrow = " · ".join(p for p in (artist, clean_album) if p)

            track_key = (title, artist, album)
            if track_key != self.current_track_key and title not in ("Apple Podcasts", ""):
                self._trigger_metadata_fetch(
                    track_key, title, artist, album, duration, player_name,
                    next_hint=data.get("next_hint"),
                )

            if (
                not self.is_seeking
                and not self.is_holding_scrub
                and time.monotonic() >= self.skip_hold_until
                and data.get("epoch") == self.poll_epoch
            ):
                self.last_position = position
                self.position_stamp = time.monotonic()
            self.last_duration = duration
        else:
            self._cancel_seek()
            self.is_playing = False
            self.current_track_key = None
            self.current_info = meta.MediaInfo()
            self.last_device = "Disconnected"
            self.last_title = "No iPhone Connected"
            self.last_artist = "Connect via Bluetooth or AirPlay"
            self.last_eyebrow = "Connect via Bluetooth or AirPlay"
            self.last_position = 0
            self.last_duration = 0
            self._push_media_to_ui()

        self.last_volume = data["volume"]
        self.is_muted = data["muted"]
        self._push_state_to_ui()
        return False


if __name__ == "__main__":
    try:
        ctypes.CDLL("libc.so.6").prctl(15, b"linux-airplay\0", 0, 0, 0)
    except Exception:
        pass
    GLib.set_prgname("linux-airplay")
    GLib.set_application_name("Linux AirPlay")
    PodcastMiniPlayer().run(sys.argv)
