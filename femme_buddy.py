"""Multi-monitor desktop buddy application with roomba-only stereo panning audio."""

from collections import deque
import json
import math
from pathlib import Path
import random
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from types import SimpleNamespace
import wave

import numpy as np
from PIL import Image, ImageOps, ImageSequence, ImageTk

try:
    from screeninfo import get_monitors
except Exception:
    get_monitors = None

try:
    import pystray
except Exception:
    pystray = None

try:
    import sounddevice as sd
except Exception:
    sd = None

if sys.platform == "win32":
    import ctypes

    user32 = ctypes.windll.user32
    HWND_TOPMOST = -1
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040
else:
    user32 = None

if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
else:
    APP_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = APP_DIR

CONFIG_PATH = APP_DIR / "buddy_config.json"
DEFAULT_AUDIO_FILENAME = "buddy_loop.wav"
AUDIO_ENABLED_SPRITES = {"femme_roomba.gif"}

DEFAULT_TRANSPARENT_COLOR = "#00ff00"
DEFAULT_ALPHA_THRESHOLD = 160
DEFAULT_PATROL_SPEED = 3
CORNER_ESCAPE_SECONDS = 5.0
OSCILLATION_WINDOW_SECONDS = 6.0
OSCILLATION_THRESHOLD = 3

SPRITE_OPTIONS = (
    ("Default (femme_roomba.gif)", "femme_roomba.gif"),
    ("Bounce (femme_roomba_bounce.gif)", "femme_roomba_bounce.gif"),
    ("Party (femme_roomba_party.gif)", "femme_roomba_party.gif"),
)

DEFAULT_SPRITE_PROFILE = {
    "scale_height": 120,
    "frames": None,
    "min_frame_ms": 40,
    "composite_frames": False,
    "min_bbox_side": 16,
    "mirror_walls": True,
}

SPRITE_PROFILES = {
    "femme_roomba.gif": {
        "scale_height": 120,
        "frames": None,
        "min_frame_ms": 40,
        "composite_frames": False,
        "min_bbox_side": 16,
        "mirror_walls": True,
    },
    "femme_roomba_bounce.gif": {
        "scale_height": 240,
        "frames": [1, 1, 2, 2, 4, 4, 6, 6, 9, 9],
        "min_frame_ms": 65,
        "composite_frames": False,
        "min_bbox_side": 16,
        "mirror_walls": False,
    },
    "femme_roomba_party.gif": {
        "scale_height": 240,
        "frames": None,
        "min_frame_ms": 30,
        "composite_frames": False,
        "min_bbox_side": 16,
        "mirror_walls": True,
    },
}

BANK_KEYS = (
    "bottom_left",
    "bottom_right",
    "top_left",
    "top_right",
    "left_up",
    "left_down",
    "right_up",
    "right_down",
)

DIRECTION_GROUPS = {
    "bottom_left": "horizontal",
    "bottom_right": "horizontal",
    "top_left": "horizontal",
    "top_right": "horizontal",
    "left_up": "vertical",
    "left_down": "vertical",
    "right_up": "vertical",
    "right_down": "vertical",
}


def resolve_bundled_path(filename):
    """Resolve a bundled asset across ``RESOURCE_DIR`` and ``APP_DIR``.

    Args:
        filename (str): Asset filename.

    Returns:
        Path: Existing resolved path if found, otherwise ``RESOURCE_DIR / filename``.
    """
    for directory in (RESOURCE_DIR, APP_DIR):
        candidate = directory / filename
        if candidate.exists():
            return candidate.resolve()
    return RESOURCE_DIR / filename


def is_roomba_sprite(sprite_path):
    """Return True if ``sprite_path`` is one of the roomba-only audio presets.

    Args:
        sprite_path (Path | str): Sprite path to inspect.

    Returns:
        bool: True only for sprites listed in ``AUDIO_ENABLED_SPRITES``.
    """
    if not sprite_path:
        return False
    return Path(sprite_path).name.lower() in AUDIO_ENABLED_SPRITES


def get_sprite_profile(sprite_path):
    """Return the playback and orientation profile for a sprite path.

    Args:
        sprite_path (Path | str): Target sprite file path.

    Returns:
        dict[str, object]: Merged profile dictionary with defaults.
    """
    path = Path(sprite_path) if sprite_path else Path("")
    if not str(path):
        return dict(DEFAULT_SPRITE_PROFILE)

    profile = dict(DEFAULT_SPRITE_PROFILE)
    override = SPRITE_PROFILES.get(path.name.lower())
    if override:
        profile.update(override)
    return profile


def discover_bundled_sprites():
    """Find available bundled sprite presets in resource and app directories.

    Returns:
        list[tuple[str, str]]: Pairs of ``(label, path_string)``.
    """
    options = []
    seen = set()

    for directory in (RESOURCE_DIR, APP_DIR):
        for label, filename in SPRITE_OPTIONS:
            path = directory / filename
            if not path.exists():
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            options.append((label, str(path)))

    return options or [("Placeholder (no sprite found)", "")]


def load_config_file(config_path=CONFIG_PATH):
    """Load persisted launcher configuration from disk.

    Args:
        config_path (Path): JSON path. Defaults to ``CONFIG_PATH``.

    Returns:
        dict[str, object]: Parsed config dictionary, or ``{}`` on error.
    """
    if not config_path.exists():
        return {}
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_config_file(data, config_path=CONFIG_PATH):
    """Write launcher configuration to disk as formatted JSON.

    Args:
        data (dict[str, object]): Configuration values to persist.
        config_path (Path): Destination JSON path. Defaults to ``CONFIG_PATH``.
    """
    try:
        config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"Could not save config: {exc}")


def load_wav_mono_float32(wav_path):
    """Load a PCM WAV file into a normalized mono ``float32`` array.

    Args:
        wav_path (Path | str): Path to a WAV file.

    Returns:
        np.ndarray | None: Mono float32 samples in ``[-1.0, 1.0]``, or None.
    """
    path = Path(wav_path) if wav_path else Path("")
    if not str(path) or not path.exists():
        return None
    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
    except Exception as exc:
        print(f"Could not load audio ({path}): {exc}")
        return None

    if sample_width == 2:
        data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    elif sample_width == 1:
        data = (
            np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0
        ) / 128.0
    else:
        return None

    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return np.ascontiguousarray(data, dtype=np.float32)


def load_monitors_fallback(tk_root):
    """Detect connected monitors sorted left-to-right, top-to-bottom.

    Args:
        tk_root (tk.Misc): Tk root used for screen-size fallback.

    Returns:
        list[object]: Monitor descriptors with geometry attributes.
    """
    if get_monitors is not None:
        try:
            monitors = list(get_monitors())
            if monitors:
                return sorted(monitors, key=lambda m: (m.x, m.y))
        except Exception as exc:
            print(f"Monitor detection fallback triggered: {exc}")

    tk_root.update_idletasks()
    return [
        SimpleNamespace(
            x=0,
            y=0,
            width=tk_root.winfo_screenwidth(),
            height=tk_root.winfo_screenheight(),
            is_primary=True,
        )
    ]


def force_window_above_taskbar(window, hwnd_override=None):
    """Re-assert topmost z-order so a window stays over Windows bars.

    Args:
        window (tk.Misc): Target Tk window.
        hwnd_override (int | None): Optional native HWND override.
    """
    if user32 is None:
        window.attributes("-topmost", True)
        return
    try:
        hwnd = hwnd_override or window.winfo_id()
        top_hwnd = user32.GetAncestor(hwnd, 2) or hwnd
        user32.SetWindowPos(
            top_hwnd,
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
    except Exception:
        window.attributes("-topmost", True)


class BuddyAudioVoice:
    """Independent looping audio instance owned by a single buddy.

    Args:
        buffer (np.ndarray): Mono float32 PCM loop.
        phase_offset (int): Starting sample offset. Defaults to 0.
        volume (float): Per-voice relative volume. Defaults to 1.0.
    """

    def __init__(self, buffer, phase_offset=0, volume=1.0):
        """Initialize voice state and stereo gain targets."""
        self.buffer = buffer
        length = len(buffer) if buffer is not None else 0
        self.pos = int(phase_offset) % max(1, length) if length else 0
        self.volume = float(volume)
        self.muted = False
        self.cur_l = 0.5
        self.cur_r = 0.5
        self.target_l = 0.5
        self.target_r = 0.5

    def set_pan_from_x(self, center_x, union_left, union_right):
        """Update constant-power L/R target gains from normalized X position.

        Args:
            center_x (float): Buddy horizontal center in desktop coordinates.
            union_left (int): Leftmost X of blended monitors.
            union_right (int): Rightmost X of blended monitors.
        """
        span = max(1.0, float(union_right - union_left))
        norm = (float(center_x) - float(union_left)) / span
        pan = max(-1.0, min(1.0, norm * 2.0 - 1.0))
        angle = (pan + 1.0) * (math.pi / 4.0)
        self.target_l = math.cos(angle) * self.volume
        self.target_r = math.sin(angle) * self.volume


class IndependentStereoEngine:
    """Single stereo output stream mixing independent ``BuddyAudioVoice`` objects.

    Args:
        sample_rate (int): Output sample rate in Hz. Defaults to 44100.
        block_size (int): Audio callback block size. Defaults to 1024.
        master_gain (float): Shared slider gain in ``[0.0, 1.0]``. Defaults to 0.35.
    """

    def __init__(self, sample_rate=44100, block_size=1024, master_gain=0.35):
        """Initialize mixer locks, voice registry, and stream state."""
        self.sample_rate = int(sample_rate)
        self.block_size = int(block_size)
        self.master_gain = float(master_gain)
        self.enabled = False
        self.paused = False
        self._lock = threading.Lock()
        self._voices = {}
        self._stream = None

    def set_master_gain(self, value):
        """Update the shared master audio slider value.

        Args:
            value (float): Gain clamped to ``[0.0, 1.0]``.
        """
        self.master_gain = max(0.0, min(1.0, float(value)))

    def set_paused(self, paused):
        """Pause or resume audio mixing without detaching voices."""
        self.paused = bool(paused)

    def attach_voice(self, buddy_id, voice):
        """Register a buddy's independent audio voice and start stream if needed."""
        with self._lock:
            self._voices[buddy_id] = voice
        if self.enabled and self._stream is None:
            self.start()

    def detach_voice(self, buddy_id):
        """Remove a buddy's audio voice when that buddy closes."""
        with self._lock:
            self._voices.pop(buddy_id, None)

    def start(self):
        """Start the PortAudio stereo output stream if available."""
        if sd is None or self._stream is not None:
            return
        try:
            self._stream = sd.OutputStream(
                samplerate=self.sample_rate,
                blocksize=self.block_size,
                channels=2,
                dtype="float32",
                callback=self._callback,
            )
            self._stream.start()
            self.enabled = True
        except Exception as exc:
            print(f"Audio stream unavailable: {exc}")
            self._stream = None
            self.enabled = False

    def set_enabled(self, enabled):
        """Enable or disable stereo playback."""
        desired = bool(enabled)
        if desired:
            self.enabled = True
            if self._stream is None:
                self.start()
        else:
            self.enabled = False

    def _callback(self, outdata, frames, _time_info, _status):
        """Mix all active independent voices into a stereo output buffer."""
        outdata.fill(0.0)
        if not self.enabled or self.paused:
            return

        with self._lock:
            voices = [
                v
                for v in self._voices.values()
                if not v.muted and v.buffer is not None and len(v.buffer) > 0
            ]
            if not voices:
                return

            gain_scale = self.master_gain / math.sqrt(len(voices))
            offsets = np.arange(frames, dtype=np.int64)

            for voice in voices:
                buf = voice.buffer
                length = len(buf)
                idx = (offsets + voice.pos) % length
                chunk = buf[idx]
                voice.pos = int((voice.pos + frames) % length)

                l_ramp = np.linspace(
                    voice.cur_l, voice.target_l, frames, dtype=np.float32
                )
                r_ramp = np.linspace(
                    voice.cur_r, voice.target_r, frames, dtype=np.float32
                )
                voice.cur_l = voice.target_l
                voice.cur_r = voice.target_r

                outdata[:, 0] += chunk * l_ramp * gain_scale
                outdata[:, 1] += chunk * r_ramp * gain_scale

        np.clip(outdata, -1.0, 1.0, out=outdata)

    def stop(self):
        """Stop and close the stereo output stream."""
        self.enabled = False
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class SpriteAssetCache:
    """Caches decoded, oriented, chroma-keyed sprite banks per sprite path.

    Args:
        tk_root (tk.Misc): Owning Tk root for ``ImageTk.PhotoImage`` instances.
        alpha_threshold (int): Hard alpha cutoff (0-255). Defaults to 160.
    """

    def __init__(self, tk_root, alpha_threshold=DEFAULT_ALPHA_THRESHOLD):
        """Initialize the per-process sprite cache."""
        self.tk_root = tk_root
        self.alpha_threshold = alpha_threshold
        self._cache = {}

    def get_bundle(self, sprite_path):
        """Return cached sprite banks, sizes, and frame delays for a path."""
        path = Path(sprite_path) if sprite_path else Path("")
        key = str(path.resolve()) if str(path) and path.exists() else str(path)
        if key in self._cache:
            return self._cache[key]
        if not str(path) or not path.exists():
            return None

        profile = get_sprite_profile(path)
        try:
            bundle = self._build_bundle(path, profile)
        except Exception as exc:
            print(f"Failed to load sprite ({path}): {exc}")
            return None

        self._cache[key] = bundle
        return bundle

    def _apply_chroma_key(self, image):
        """Key transparent pixels to ``#00ff00`` for Tk transparency."""
        rgba = image.convert("RGBA")
        red, green, blue, alpha = rgba.split()
        hard_alpha = alpha.point(lambda px: 255 if px >= self.alpha_threshold else 0)
        hard_rgba = Image.merge("RGBA", (red, green, blue, hard_alpha))

        background = Image.new("RGBA", rgba.size, (0, 255, 0, 255))
        composited = Image.alpha_composite(background, hard_rgba).convert("RGB")

        pixels = composited.load()
        mask = hard_alpha.load()
        width, height = composited.size
        for y in range(height):
            for x in range(width):
                if mask[x, y] == 0:
                    pixels[x, y] = (0, 255, 0)
        return composited

    def _crop_to_content(self, frame):
        """Trim empty alpha margins around a sprite frame."""
        rgba = frame.convert("RGBA")
        bbox = rgba.getchannel("A").getbbox()
        if not bbox:
            return rgba
        cropped = rgba.crop(bbox)
        return cropped if cropped.width >= 8 and cropped.height >= 8 else rgba

    def _build_oriented_images(self, frame, scale_height, mirror_walls):
        """Scale and orient a single frame for every edge and direction."""
        base = self._crop_to_content(frame)
        if scale_height and base.height > 0:
            ratio = scale_height / base.height
            base = base.resize(
                (max(1, int(base.width * ratio)), scale_height),
                Image.Resampling.LANCZOS,
            )

        mirrored = ImageOps.mirror(base)
        left_base = base.rotate(-90, expand=True)
        right_base = mirrored.rotate(90, expand=True)

        if mirror_walls:
            left_up, left_down = left_base, ImageOps.flip(left_base)
            right_up, right_down = right_base, ImageOps.flip(right_base)
        else:
            left_up = left_down = left_base
            right_up = right_down = right_base

        return {
            "bottom_left": base,
            "bottom_right": mirrored,
            "top_left": ImageOps.flip(base),
            "top_right": ImageOps.flip(mirrored),
            "left_up": left_up,
            "left_down": left_down,
            "right_up": right_up,
            "right_down": right_down,
        }

    def _extract_gif_frames(self, img, profile):
        """Extract RGBA frames and per-frame delays in milliseconds."""
        frame_count = getattr(img, "n_frames", 1)
        min_ms = int(profile["min_frame_ms"])
        if frame_count <= 1:
            return [(img.convert("RGBA"), max(100, min_ms))]

        default_delay = max(max(int(img.info.get("duration", 60)), 20), min_ms)
        if not profile["composite_frames"]:
            return [
                (
                    frame.copy().convert("RGBA"),
                    max(int(frame.info.get("duration", default_delay)), min_ms),
                )
                for frame in ImageSequence.Iterator(img)
            ]

        canvas_size = img.size
        accum = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
        frames = []
        for frame in ImageSequence.Iterator(img):
            delay = max(int(frame.info.get("duration", default_delay)), min_ms)
            dispose = frame.info.get("disposal", 0)
            prev_accum = accum.copy() if dispose == 3 else None

            rgba = frame.convert("RGBA")
            if rgba.size != canvas_size:
                layer = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
                layer.paste(rgba, (0, 0))
                rgba = layer

            accum = Image.alpha_composite(accum, rgba)
            frames.append((accum.copy(), delay))

            if dispose == 2:
                accum = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
            elif dispose == 3 and prev_accum is not None:
                accum = prev_accum
        return frames

    def _build_bundle(self, path, profile):
        """Build padded PhotoImage banks and dimensions for one sprite file."""
        with Image.open(path) as img:
            raw_frames = self._extract_gif_frames(img, profile)

        min_side = int(profile["min_bbox_side"])
        valid_frames = [
            (frame, duration)
            for frame, duration in raw_frames
            if (bbox := frame.getchannel("A").getbbox())
            and (bbox[2] - bbox[0]) >= min_side
            and (bbox[3] - bbox[1]) >= min_side
        ]
        pool = valid_frames or raw_frames
        if not pool:
            return None

        override = profile.get("frames")
        frames_to_use = (
            [pool[i] for i in override if 0 <= i < len(pool)] or pool
            if override
            else pool
        )

        scale_height = int(profile["scale_height"])
        mirror_walls = bool(profile.get("mirror_walls", True))

        oriented_frames = []
        group_dims = {"horizontal": [2, 2], "vertical": [2, 2]}
        for frame, duration in frames_to_use:
            oriented = self._build_oriented_images(frame, scale_height, mirror_walls)
            oriented_frames.append((oriented, duration))
            for key, image in oriented.items():
                group = DIRECTION_GROUPS[key]
                group_dims[group][0] = max(group_dims[group][0], image.width + 2)
                group_dims[group][1] = max(group_dims[group][1], image.height + 2)

        for dims in group_dims.values():
            dims[0] += dims[0] % 2
            dims[1] += dims[1] % 2

        banks = {key: [] for key in BANK_KEYS}
        frame_delays_ms = []
        for oriented, duration in oriented_frames:
            for key, image in oriented.items():
                max_w, max_h = group_dims[DIRECTION_GROUPS[key]]
                padded = Image.new("RGBA", (max_w, max_h), (0, 0, 0, 0))
                padded.paste(
                    image,
                    ((max_w - image.width) // 2, (max_h - image.height) // 2),
                    image,
                )
                banks[key].append(ImageTk.PhotoImage(self._apply_chroma_key(padded)))
            frame_delays_ms.append(duration)

        bank_sizes = {
            key: tuple(group_dims[group]) for key, group in DIRECTION_GROUPS.items()
        }
        return {
            "banks": banks,
            "bank_sizes": bank_sizes,
            "frame_delays_ms": frame_delays_ms,
        }


class BuddyLauncher:
    """Minimal startup dialog for selecting one of the bundled buddy models."""

    def __init__(self):
        """Build, display, and run the launcher window."""
        self.saved_config = load_config_file()
        self.options = discover_bundled_sprites()
        self.selected_config = None

        self.win = tk.Tk()
        self.win.title("Femme Roomba Buddy")
        self.win.resizable(False, False)

        ttk.Label(
            self.win,
            text="Select Model",
            font=("Segoe UI", 11, "bold"),
        ).pack(anchor="w", padx=14, pady=(12, 6))

        labels = [label for label, _ in self.options]
        self.choice_var = tk.StringVar(value=labels[0])
        self._restore_previous_choice(labels)

        self.combo = ttk.Combobox(
            self.win,
            textvariable=self.choice_var,
            values=labels,
            state="readonly",
            width=38,
        )
        self.combo.pack(fill="x", padx=14, pady=4)

        button_row = ttk.Frame(self.win)
        button_row.pack(fill="x", padx=14, pady=(12, 14))
        ttk.Button(button_row, text="Launch", command=self.launch).pack(side="right")
        ttk.Button(button_row, text="Quit", command=self.win.destroy).pack(
            side="right", padx=(0, 8)
        )

        self.win.mainloop()

    def _restore_previous_choice(self, labels):
        """Select the previously launched sprite if it matches a current option."""
        last_path = self.saved_config.get("sprite_path", "")
        if not last_path:
            return
        target = Path(last_path).resolve()
        for label, path_str in self.options:
            if path_str and Path(path_str).resolve() == target and label in labels:
                self.choice_var.set(label)
                return

    def launch(self):
        """Validate the selected model, save config, and close the launcher."""
        label = self.choice_var.get()
        sprite_path = next((path for lbl, path in self.options if lbl == label), "")

        if sprite_path and not Path(sprite_path).exists():
            messagebox.showwarning("Missing File", f"File not found:\n{sprite_path}")
            return

        config = {"sprite_path": sprite_path}
        save_config_file(config)
        self.selected_config = config
        self.win.destroy()


class FemmeRoombaBuddy:
    """Frameless, always-on-top buddy window managed by ``BuddyManager``.

    Args:
        manager (BuddyManager): Owning multi-buddy controller.
        sprite_path (Path | str): Sprite path for this instance.
        asset_cache (SpriteAssetCache): Shared sprite bank cache.
        spawn_index (int): Stagger index for initial placement. Defaults to 0.
        audio_voice (BuddyAudioVoice | None): Optional roomba-only voice.
    """

    def __init__(
        self, manager, sprite_path, asset_cache, spawn_index=0, audio_voice=None
    ):
        """Create the buddy ``Toplevel`` window and start animation/patrol."""
        self.manager = manager
        self.sprite_path = Path(sprite_path) if sprite_path else Path("")
        self.profile = get_sprite_profile(self.sprite_path)
        self.asset_cache = asset_cache
        self.audio_voice = audio_voice
        self.is_closing = False

        self.window = tk.Toplevel(manager.root)
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.config(bg=DEFAULT_TRANSPARENT_COLOR)
        try:
            self.window.wm_attributes("-transparentcolor", DEFAULT_TRANSPARENT_COLOR)
        except tk.TclError:
            self.window.attributes("-alpha", 0.95)

        self.monitors = manager.monitors
        self.taskbar_offset = 0
        self.top_margin = 0
        self.side_margin = 0

        self.union_left = manager.union_left
        self.union_top = manager.union_top
        self.union_right = manager.union_right
        self.union_bottom = manager.union_bottom

        bundle = self.asset_cache.get_bundle(self.sprite_path)
        if bundle:
            self.banks = bundle["banks"]
            self.bank_sizes = bundle["bank_sizes"]
            self.frame_delays_ms = bundle["frame_delays_ms"]
            self.width, self.height = self.bank_sizes["bottom_left"]
            first_photo = self.banks["bottom_left"][0]
            self.canvas = tk.Canvas(
                self.window,
                width=self.width,
                height=self.height,
                bg=DEFAULT_TRANSPARENT_COLOR,
                highlightthickness=0,
            )
            self.canvas.pack()
            self.sprite_id = self.canvas.create_image(
                0, 0, anchor="nw", image=first_photo
            )
        else:
            self.banks = {key: [] for key in BANK_KEYS}
            self.bank_sizes = {key: (120, 120) for key in BANK_KEYS}
            self.frame_delays_ms = []
            self.width, self.height = 120, 120
            self.canvas = tk.Canvas(
                self.window,
                width=self.width,
                height=self.height,
                bg=DEFAULT_TRANSPARENT_COLOR,
                highlightthickness=0,
            )
            self.canvas.pack()
            self.canvas.create_oval(30, 20, 90, 80, fill="#ff85c0", outline="")
            self.sprite_id = None

        self.frame_index = 0
        self.edge = "bottom"
        self.dir = -1
        self.speed = DEFAULT_PATROL_SPEED
        self.turn_cooldown = 0
        self.corner_cooldown = 0
        self.escape_deadline_monotonic = 0.0
        self.last_corner_key = None
        self.recent_corners = deque(maxlen=8)
        self.idle_ticks = 0
        self.is_dragging = False
        self.drag_offset_x = 0
        self.drag_offset_y = 0
        self._audio_tick = 0
        self._anim_after_id = None
        self._step_after_id = None

        primary = next(
            (m for m in self.monitors if getattr(m, "is_primary", False)),
            self.monitors[0],
        )
        bounds = self.get_edge_bounds_for_monitor(primary)
        stagger = (spawn_index * 70) % max(1, (bounds["right"] - bounds["left"]) + 1)
        self.x = max(bounds["left"], bounds["right"] - 40 - stagger)
        self.y = bounds["bottom"]

        self.apply_edge_sprite()
        self.sync_audio_pan()
        self.window.geometry(f"{self.width}x{self.height}+{int(self.x)}+{int(self.y)}")
        force_window_above_taskbar(self.window)

        self._bind_events()
        self.update_loop()
        if len(self.banks.get("bottom_left") or []) > 1:
            self.schedule_next_frame(self.frame_delays_ms[0])

    def _bind_events(self):
        """Attach drag, pause, and close bindings."""
        self.canvas.bind("<ButtonPress-1>", self.on_drag_start)
        self.canvas.bind("<B1-Motion>", self.on_drag_motion)
        self.canvas.bind("<ButtonRelease-1>", self.on_drag_stop)
        self.canvas.bind("<Double-Button-1>", lambda _e: self.manager.toggle_pause())
        self.window.bind("<Escape>", lambda _e: self.manager.close_all())
        self.window.bind("<Control-q>", lambda _e: self.manager.close_all())
        self.window.protocol("WM_DELETE_WINDOW", self.manager.close_all)

    def sync_audio_pan(self):
        """Update this buddy's stereo pan target from its current screen X."""
        if self.audio_voice is None:
            return
        center_x = self.x + (self.width / 2.0)
        self.audio_voice.set_pan_from_x(center_x, self.union_left, self.union_right)

    def get_edge_bounds_for_monitor(self, monitor):
        """Compute clamped patrol coordinates for a single monitor."""
        left = monitor.x + self.side_margin
        right = max(left, monitor.x + monitor.width - self.side_margin - self.width)
        top = monitor.y + self.top_margin
        bottom = max(
            top, monitor.y + monitor.height - self.taskbar_offset - self.height
        )
        return {"left": left, "right": right, "top": top, "bottom": bottom}

    def get_outer_bounds(self):
        """Compute clamped patrol coordinates across all blended monitors."""
        left = self.union_left + self.side_margin
        right = max(left, self.union_right - self.side_margin - self.width)
        top = self.union_top + self.top_margin
        bottom = max(top, self.union_bottom - self.taskbar_offset - self.height)
        return {"left": left, "right": right, "top": top, "bottom": bottom}

    def current_bank_key(self):
        """Select the sprite bank key matching ``self.edge`` and ``self.dir``."""
        if self.edge == "bottom":
            return "bottom_left" if self.dir < 0 else "bottom_right"
        if self.edge == "top":
            return "top_left" if self.dir < 0 else "top_right"
        if self.edge == "left":
            return "left_up" if self.dir < 0 else "left_down"
        return "right_up" if self.dir < 0 else "right_down"

    def apply_edge_sprite(self):
        """Update canvas dimensions and image for the current frame and bank."""
        if self.sprite_id is None:
            return
        key = self.current_bank_key()
        bank = self.banks.get(key) or []
        if not bank:
            return
        photo = bank[min(self.frame_index, len(bank) - 1)]
        width, height = self.bank_sizes[key]
        if (width, height) != (self.width, self.height):
            self.width, self.height = width, height
            self.canvas.config(width=self.width, height=self.height)
        self.canvas.coords(self.sprite_id, 0, 0)
        self.canvas.itemconfig(self.sprite_id, image=photo)

    def schedule_next_frame(self, delay_ms):
        """Schedule the next animation frame callback."""
        if self.is_closing or self.manager.is_closing:
            return
        self._anim_after_id = self.window.after(
            max(20, int(delay_ms)), self.animate_gif
        )

    def animate_gif(self):
        """Advance the sprite animation index if not paused."""
        if self.is_closing or self.manager.is_closing:
            return
        bank = self.banks.get("bottom_left") or []
        if self.sprite_id is not None and not self.manager.is_paused and bank:
            self.frame_index = (self.frame_index + 1) % len(bank)
            self.apply_edge_sprite()
            delay = self.frame_delays_ms[self.frame_index]
        else:
            delay = 120
        self.schedule_next_frame(delay)

    def on_drag_start(self, event):
        """Record pointer offset when dragging begins."""
        self.is_dragging = True
        self.drag_offset_x = event.x
        self.drag_offset_y = event.y

    def on_drag_motion(self, event):
        """Move the window with the cursor during a drag."""
        new_x = self.window.winfo_x() + (event.x - self.drag_offset_x)
        new_y = self.window.winfo_y() + (event.y - self.drag_offset_y)
        self.window.geometry(f"+{new_x}+{new_y}")
        self.x = new_x
        self.sync_audio_pan()

    def on_drag_stop(self, _event):
        """Snap the buddy to the nearest outer edge of the blended display."""
        self.is_dragging = False
        x = self.window.winfo_x()
        y = self.window.winfo_y()
        bounds = self.get_outer_bounds()

        distances = {
            "bottom": abs((y + self.height) - (self.union_bottom - self.taskbar_offset)),
            "top": abs(y - (self.union_top + self.top_margin)),
            "left": abs(x - (self.union_left + self.side_margin)),
            "right": abs((x + self.width) - (self.union_right - self.side_margin)),
        }
        self.edge = min(distances, key=distances.get)

        if self.edge in ("bottom", "top"):
            self.x = max(bounds["left"], min(x, bounds["right"]))
            self.y = bounds[self.edge]
            midpoint = (bounds["left"] + bounds["right"]) / 2
            self.dir = -1 if self.x >= midpoint else 1
        else:
            self.x = bounds[self.edge]
            self.y = max(bounds["top"], min(y, bounds["bottom"]))
            midpoint = (bounds["top"] + bounds["bottom"]) / 2
            self.dir = -1 if self.y >= midpoint else 1

        self.idle_ticks = 0
        self.corner_cooldown = 25
        self.escape_deadline_monotonic = time.monotonic() + CORNER_ESCAPE_SECONDS
        self.turn_cooldown = max(self.turn_cooldown, 35)
        self.last_corner_key = None

        self.apply_edge_sprite()
        self.sync_audio_pan()
        self.window.geometry(f"{self.width}x{self.height}+{int(self.x)}+{int(self.y)}")
        force_window_above_taskbar(self.window)

    def maybe_randomize_behavior(self):
        """Apply occasional direction flips or pauses outside corner-escape windows."""
        if self.turn_cooldown > 0:
            self.turn_cooldown -= 1
        if self.corner_cooldown > 0:
            self.corner_cooldown -= 1
        if time.monotonic() < self.escape_deadline_monotonic or self.turn_cooldown > 0:
            return

        roll = random.random()
        if roll < 0.008:
            self.dir *= -1
            self.turn_cooldown = 60
        elif roll < 0.013:
            self.idle_ticks = random.randint(25, 70)
            self.turn_cooldown = 90

    def _is_oscillating(self, corner_key, now):
        """Record a corner hit and detect rapid corner ping-ponging."""
        self.recent_corners.append((now, corner_key))
        recent = [
            key
            for ts, key in self.recent_corners
            if now - ts <= OSCILLATION_WINDOW_SECONDS
        ]
        return len(recent) >= OSCILLATION_THRESHOLD

    def transition_edge(self, new_edge, new_dir, corner_key=None):
        """Transition onto an adjacent edge and push away from the corner."""
        now = time.monotonic()
        oscillating = bool(corner_key) and self._is_oscillating(corner_key, now)

        if oscillating:
            new_dir *= -1
            push = max(self.speed * 12, 48)
            escape_seconds = CORNER_ESCAPE_SECONDS + 2.0
        else:
            push = max(self.speed * 4, 16)
            escape_seconds = CORNER_ESCAPE_SECONDS

        self.edge = new_edge
        self.dir = new_dir
        self.last_corner_key = corner_key
        self.idle_ticks = 0
        self.corner_cooldown = 28
        self.escape_deadline_monotonic = now + escape_seconds
        self.turn_cooldown = max(self.turn_cooldown, 45)
        self.apply_edge_sprite()

        outer = self.get_outer_bounds()
        if self.edge in ("bottom", "top"):
            self.y = outer[self.edge]
            base_x = outer["left"] if new_dir > 0 else outer["right"]
            self.x = max(outer["left"], min(base_x + new_dir * push, outer["right"]))
        else:
            self.x = outer[self.edge]
            base_y = outer["top"] if new_dir > 0 else outer["bottom"]
            self.y = max(outer["top"], min(base_y + new_dir * push, outer["bottom"]))

    def _handle_corner(self, corner_key, next_edge, next_dir, bounce_dir):
        """Handle a corner boundary hit with corner-escape protection."""
        escaping = time.monotonic() < self.escape_deadline_monotonic
        if not (escaping and self.last_corner_key == corner_key):
            self.transition_edge(next_edge, next_dir, corner_key)
        else:
            self.dir = bounce_dir

    def step_along_edges(self):
        """Advance coordinates one patrol tick along the union display edges."""
        self.maybe_randomize_behavior()
        if self.idle_ticks > 0:
            self.idle_ticks -= 1
            return

        outer = self.get_outer_bounds()

        if self.edge == "bottom":
            self.x += self.dir * self.speed
            self.y = outer["bottom"]
            if self.corner_cooldown == 0 and self.x <= outer["left"]:
                self.x = outer["left"]
                self._handle_corner("bl", "left", -1, 1)
            elif self.corner_cooldown == 0 and self.x >= outer["right"]:
                self.x = outer["right"]
                self._handle_corner("br", "right", 1, -1)

        elif self.edge == "top":
            self.x += self.dir * self.speed
            self.y = outer["top"]
            if self.corner_cooldown == 0 and self.x <= outer["left"]:
                self.x = outer["left"]
                self._handle_corner("tl", "left", -1, 1)
            elif self.corner_cooldown == 0 and self.x >= outer["right"]:
                self.x = outer["right"]
                self._handle_corner("tr", "right", 1, -1)

        elif self.edge == "left":
            self.y += self.dir * self.speed
            self.x = outer["left"]
            if self.corner_cooldown == 0 and self.y <= outer["top"]:
                self.y = outer["top"]
                self._handle_corner("tl", "top", 1, 1)
            elif self.corner_cooldown == 0 and self.y >= outer["bottom"]:
                self.y = outer["bottom"]
                self._handle_corner("bl", "bottom", -1, -1)

        else:
            self.y += self.dir * self.speed
            self.x = outer["right"]
            if self.corner_cooldown == 0 and self.y <= outer["top"]:
                self.y = outer["top"]
                self._handle_corner("tr", "top", -1, 1)
            elif self.corner_cooldown == 0 and self.y >= outer["bottom"]:
                self.y = outer["bottom"]
                self._handle_corner("br", "bottom", 1, -1)

    def update_loop(self):
        """Run periodic movement, sprite updates, pan updates, and z-order checks."""
        if self.is_closing or self.manager.is_closing:
            return
        if not self.is_dragging and not self.manager.is_paused:
            self.step_along_edges()
            self.apply_edge_sprite()
            self.window.geometry(
                f"{self.width}x{self.height}+{int(self.x)}+{int(self.y)}"
            )
            self._audio_tick += 1
            if self._audio_tick % 5 == 0:
                self.sync_audio_pan()
            if random.random() < 0.05:
                force_window_above_taskbar(self.window)

        self._step_after_id = self.window.after(20, self.update_loop)

    def destroy(self):
        """Detach voice, cancel callbacks, and destroy this buddy window."""
        if self.is_closing:
            return
        self.is_closing = True
        self.manager.audio_engine.detach_voice(id(self))
        for timer_id in (self._anim_after_id, self._step_after_id):
            if timer_id is not None:
                try:
                    self.window.after_cancel(timer_id)
                except Exception:
                    pass
        try:
            self.window.destroy()
        except Exception:
            pass


class BuddyManager:
    """Owns the shared Tk root, tray icon, sprite cache, audio engine, and buddies."""

    def __init__(self, initial_config=None):
        """Initialize the shared application and run the main event loop."""
        cfg = initial_config or {}
        self.root = tk.Tk()
        self.root.withdraw()

        self.monitors = load_monitors_fallback(self.root)
        self.union_left = min(m.x for m in self.monitors)
        self.union_top = min(m.y for m in self.monitors)
        self.union_right = max(m.x + m.width for m in self.monitors)
        self.union_bottom = max(m.y + m.height for m in self.monitors)

        self.asset_cache = SpriteAssetCache(self.root)
        self.audio_engine = IndependentStereoEngine(master_gain=0.28)
        self.roomba_audio_buffer = load_wav_mono_float32(
            resolve_bundled_path(DEFAULT_AUDIO_FILENAME)
        )
        self.volume_win = None

        self.buddies = []
        self.is_paused = False
        self.is_closing = False
        self.tray_icon = None
        self.tray_thread = None

        initial_path = cfg.get("sprite_path") or str(
            resolve_bundled_path("femme_roomba.gif")
        )
        self.tray_icon_path = Path(initial_path)
        self.spawn_buddy(initial_path)

        self.start_tray_icon()
        self.root.protocol("WM_DELETE_WINDOW", self.close_all)
        self.root.mainloop()

    def spawn_buddy(self, sprite_path):
        """Spawn one buddy; attach an independent audio voice only for roomba."""
        if self.is_closing:
            return
        voice = None
        if is_roomba_sprite(sprite_path) and self.roomba_audio_buffer is not None:
            phase = len(self.buddies) * 6000
            voice = BuddyAudioVoice(self.roomba_audio_buffer, phase_offset=phase)
            if not self.audio_engine.enabled:
                self.audio_engine.set_enabled(True)

        buddy = FemmeRoombaBuddy(
            manager=self,
            sprite_path=sprite_path,
            asset_cache=self.asset_cache,
            spawn_index=len(self.buddies),
            audio_voice=voice,
        )
        if voice is not None:
            self.audio_engine.attach_voice(id(buddy), voice)
        self.buddies.append(buddy)

    def _request_spawn(self, filename):
        """Marshal a submenu spawn request onto the Tk main thread."""
        target_path = str(resolve_bundled_path(filename))
        self.root.after(0, lambda p=target_path: self.spawn_buddy(p))

    def open_volume_slider(self):
        """Open or focus the shared master volume slider window."""
        if self.is_closing:
            return
        if self.volume_win is not None and self.volume_win.winfo_exists():
            self.volume_win.lift()
            self.volume_win.focus_force()
            return

        win = tk.Toplevel(self.root)
        win.title("Roomba Audio Volume")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        self.volume_win = win

        ttk.Label(win, text="Shared Master Volume", font=("Segoe UI", 10, "bold")).pack(
            padx=14, pady=(12, 4), anchor="w"
        )

        var = tk.DoubleVar(value=self.audio_engine.master_gain * 100.0)

        def on_slide(val):
            self.audio_engine.set_master_gain(float(val) / 100.0)

        scale = ttk.Scale(
            win, from_=0.0, to=100.0, variable=var, command=on_slide, length=220
        )
        scale.pack(padx=14, pady=(4, 14))

        def on_close():
            self.volume_win = None
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", on_close)

    def toggle_audio_enabled(self):
        """Toggle roomba stereo audio playback on or off."""
        self.audio_engine.set_enabled(not self.audio_engine.enabled)
        if self.tray_icon is not None:
            try:
                self.tray_icon.update_menu()
            except Exception:
                pass

    def toggle_pause(self):
        """Pause or resume all buddies and audio playback."""
        self.is_paused = not self.is_paused
        self.audio_engine.set_paused(self.is_paused)
        if self.tray_icon is not None:
            try:
                self.tray_icon.update_menu()
            except Exception:
                pass

    def _build_tray_image(self):
        """Build a 64x64 RGBA tray icon from the initial sprite or fallback."""
        if str(self.tray_icon_path) and self.tray_icon_path.exists():
            try:
                with Image.open(self.tray_icon_path) as img:
                    icon = ImageOps.contain(
                        img.convert("RGBA"), (64, 64), Image.Resampling.LANCZOS
                    )
                    canvas = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
                    canvas.paste(
                        icon,
                        ((64 - icon.width) // 2, (64 - icon.height) // 2),
                        icon,
                    )
                    return canvas
            except Exception:
                pass
        return Image.new("RGBA", (64, 64), (255, 133, 192, 255))

    def start_tray_icon(self):
        """Start the single system tray icon with Add Buddy and audio controls."""
        if pystray is None:
            return

        add_buddy_menu = pystray.Menu(
            pystray.MenuItem(
                "Default",
                lambda _icon, _item: self._request_spawn("femme_roomba.gif"),
            ),
            pystray.MenuItem(
                "Bounce",
                lambda _icon, _item: self._request_spawn("femme_roomba_bounce.gif"),
            ),
            pystray.MenuItem(
                "Party",
                lambda _icon, _item: self._request_spawn("femme_roomba_party.gif"),
            ),
        )

        menu = pystray.Menu(
            pystray.MenuItem("Add Buddy", add_buddy_menu),
            pystray.MenuItem(
                lambda _item: "Mute Roomba Audio"
                if self.audio_engine.enabled
                else "Enable Roomba Audio",
                lambda _icon, _item: self.root.after(0, self.toggle_audio_enabled),
            ),
            pystray.MenuItem(
                "Audio Volume...",
                lambda _icon, _item: self.root.after(0, self.open_volume_slider),
            ),
            pystray.MenuItem(
                lambda _item: "Resume" if self.is_paused else "Pause",
                lambda _icon, _item: self.root.after(0, self.toggle_pause),
            ),
            pystray.MenuItem(
                "Close Buddy",
                lambda _icon, _item: self.root.after(0, self.close_all),
            ),
        )

        self.tray_icon = pystray.Icon(
            "FemmeRoombaBuddy",
            self._build_tray_image(),
            "Femme Roomba Buddy",
            menu,
        )
        self.tray_thread = threading.Thread(target=self.tray_icon.run, daemon=True)
        self.tray_thread.start()

    def close_all(self):
        """Stop audio, close all buddies, and exit cleanly."""
        if self.is_closing:
            return
        self.is_closing = True

        self.audio_engine.stop()

        for buddy in list(self.buddies):
            buddy.destroy()
        self.buddies.clear()

        if self.volume_win is not None:
            try:
                self.volume_win.destroy()
            except Exception:
                pass
            self.volume_win = None

        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None

        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    launcher = BuddyLauncher()
    if launcher.selected_config:
        BuddyManager(launcher.selected_config)