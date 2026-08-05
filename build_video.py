"""
Build a personalised branding video end to end:

    [ main video + logo watermark ]  ->  [ personalised branding outro ]

Everything happens in ONE ffmpeg pass. Staging it as three commands would
re-encode the main video twice (quality loss + double the CPU) and leave
temp files to clean up.

Usage:
    from build_video import (
        BRANDING_MASTER_PATH,
        PersonalisedVideoService,
        UserBranding,
        VideoSources,
    )

    mp4_bytes, duration = PersonalisedVideoService().render(
        sources=VideoSources(
            main_video="https://.../main.mp4",     # streamed by ffmpeg
            branding_master=BRANDING_MASTER_PATH,   # bundled template
            logo="https://.../logo.png",            # fetched in-memory
        ),
        branding=UserBranding(
            name="Pavan Kumar",
            phone="+91 98765 43210",
            arn="123456",
            address="No 12, 3rd Cross, Indiranagar, Bengaluru 560038",
            language="en",
        ),
    )
    # mp4_bytes -> upload straight to storage; never touches disk.
"""

import io
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from typing import List, Optional

import requests
from PIL import Image, ImageDraw, ImageFont

LOGO_FETCH_TIMEOUT_SECONDS = int(
    os.environ.get("LOGO_FETCH_TIMEOUT_SECONDS", 60)
)

# ==========================================================================
# Output spec. The branding master defines these -- the main video gets
# normalised to match it, not the other way round.
# ==========================================================================
OUT_W, OUT_H = 1080, 1920
OUT_FPS = 24
OUT_SR = 48000  # audio sample rate
PAD_COLOUR = "black"  # letterbox fill when the main video isn't 9:16

# --- corner watermark, overlaid on every main-video frame -----------------
# Placed on the NORMALISED 1080x1920 output canvas (not the raw source), so the
# margins are exact pixels regardless of the source's aspect ratio. The logo is
# fit inside a 4:3 box (aspect preserved, never upscaled past the box) and
# anchored top-right.
WM_BOX_W = 144  # 4:3 box width  (px on the 1080x1920 canvas)
WM_BOX_H = 108  # 4:3 box height (= WM_BOX_W * 3 / 4)
WM_MARGIN_TOP = 114  # px from the top edge
WM_MARGIN_RIGHT = 62  # px from the right edge

# --- branding outro geometry (measured off the master) --------------------
CIRCLE = {"cx": 540, "cy": 1149, "r": 194}
LOGO_FIT = 250

CENTER_X = 540
MAX_TEXT_W = 790

LAYOUT = {
    "name": {
        "y": 1385,
        "size": 84,
        "leading": 85,
        "max_lines": 2,
        "center_in": (1385, 1540),
    },
    "phone": {"y": 1592, "size": 42, "leading": 50, "max_lines": 1},
    "arn": {"y": 1652, "size": 33, "leading": 42, "max_lines": 1},
    "address": {"y": 1737, "size": 22, "leading": 40, "max_lines": 2},
}

WHITE = (255, 255, 255, 255)
SOFT = (235, 235, 240, 255)

# Bundle the TTFs with the repo and point at them. Do NOT rely on system
# fonts: slim base images ship with none, and Pillow silently falls back to
# a default face instead of raising -- you get thousands of misrendered
# videos rather than a crash. Override with VIDEO_FONT_DIR if needed.
FONT_DIR = os.environ.get(
    "VIDEO_FONT_DIR",
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "assets", "fonts"
    ),
)

# The branding master is the fixed outro template, bundled with the code and
# not passed per request -- the LAYOUT geometry is measured against this exact
# file. Override the path with BRANDING_MASTER_PATH if needed.
BRANDING_MASTER_PATH = os.environ.get(
    "BRANDING_MASTER_PATH",
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "assets",
        "videos",
        "branding_master.mp4",
    ),
)
# One font family per language. Every Noto Indic family below also covers
# Latin, so mixed lines (an ARN number, a phone number, a PIN code inside a
# translated address) render from the same file -- no fallback chain needed.
#
# NOTE: the codes here are ISO 639-1. Kannada is "kn", NOT "ka" ("ka" is
# Georgian). See LEGACY_CODES below if your DB already stores "ka".
LANG_FAMILY = {
    "en": "Poppins",  # Latin
    "hi": "Poppins",  # Devanagari
    "mr": "Poppins",  # Devanagari
    "bn": "NotoSansBengali",
    "ta": "NotoSansTamil",
    "te": "NotoSansTelugu",
    "kn": "NotoSansKannada",
    "gu": "NotoSansGujarati",
}

# Tolerate the non-standard code rather than silently rendering tofu.
LEGACY_CODES = {"ka": "kn"}

WEIGHT_FILE = {"bold": "Bold", "regular": "Regular"}

# Indic scripts carry taller ascenders and deeper descenders than Latin, so
# the same nominal point size reads larger and lines collide. Scale down.
SCRIPT_SIZE_SCALE = {
    "Poppins": 1.00,
    "NotoSansBengali": 0.88,
    "NotoSansTamil": 0.88,
    "NotoSansTelugu": 0.86,
    "NotoSansKannada": 0.86,
    "NotoSansGujarati": 0.90,
}

# Field labels per language. The ARN suffix is a regulatory string and is
# deliberately left in English.
LABELS = {
    "en": {"phone": "Phone", "address": "Address"},
    "hi": {"phone": "फ़ोन", "address": "पता"},
    "mr": {"phone": "फोन", "address": "पत्ता"},
    "bn": {"phone": "ফোন", "address": "ঠিকানা"},
    "ta": {"phone": "தொலைபேசி", "address": "முகவரி"},
    "te": {"phone": "ఫోన్", "address": "చిరునామా"},
    "kn": {"phone": "ದೂರವಾಣಿ", "address": "ವಿಳಾಸ"},
    "gu": {"phone": "ફોન", "address": "સરનામું"},
}


class VideoBuildError(RuntimeError):
    """A personalised video could not be produced -- unsupported characters,
    or an ffprobe/ffmpeg failure."""


# ==========================================================================
# request value objects
# ==========================================================================
@dataclass(frozen=True)
class VideoSources:
    """The three input files a personalised video is assembled from."""

    main_video: str  # the admin's source video
    branding_master: str  # blank branding master (defines the output spec)
    logo: Optional[str] = None  # advisor logo: corner watermark + branding circle; optional


@dataclass(frozen=True)
class UserBranding:
    """The advisor details rendered onto the branding outro."""

    name: str
    phone: Optional[str] = None
    arn: Optional[str] = None
    address: Optional[str] = None
    language: str = "en"


@dataclass(frozen=True)
class EncodeSettings:
    """libx264 knobs. A lower crf means higher quality and a larger file."""

    crf: int = 20
    preset: str = "medium"


# ==========================================================================
# probing
# ==========================================================================
def probe(path):
    """Return {'has_audio': bool, 'duration': float} for a media file."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            path,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        hint = ""
        if not is_remote(path) and not os.path.exists(path):
            # A scheme-less url ('dcdn.wlthy.in/...') is read as a file path,
            # so ffprobe reports a missing file rather than a bad url.
            hint = (
                "\nThis is not an existing local file and has no http(s) "
                "scheme -- if it is meant to be a url, its scheme is missing."
            )
        raise VideoBuildError(
            f"ffprobe failed on {path}:\n{result.stderr}{hint}"
        )
    info = json.loads(result.stdout)
    stream_kinds = {stream["codec_type"] for stream in info.get("streams", [])}
    return {
        "has_audio": "audio" in stream_kinds,
        "duration": float(info["format"]["duration"]),
    }


# ==========================================================================
# fonts and language resolution
# ==========================================================================
def normalise_lang(lang):
    lang = (lang or "en").lower()
    lang = LEGACY_CODES.get(lang, lang)
    if lang not in LANG_FAMILY:
        raise ValueError(
            f"Unsupported language {lang!r}. Supported: "
            f"{', '.join(sorted(LANG_FAMILY))}"
        )
    return lang


def font_path(lang, weight):
    family = LANG_FAMILY[lang]
    return os.path.join(FONT_DIR, f"{family}-{WEIGHT_FILE[weight]}.ttf")


def check_fonts(lang):
    """Fail fast and loudly if a font for this language is missing."""
    missing = [
        font_path(lang, weight)
        for weight in WEIGHT_FILE
        if not os.path.exists(font_path(lang, weight))
    ]
    if missing:
        raise FileNotFoundError(
            f"Missing font(s) for {lang!r}: {', '.join(missing)}\n"
            "Bundle the TTFs under assets/fonts or set VIDEO_FONT_DIR. "
            "Pillow would otherwise fall back to a default face and "
            "silently misrender every video."
        )


def check_coverage(lang, text):
    """Return characters this language's font cannot draw.

    Without this an unsupported character renders as a .notdef box with no
    error at all -- the video ships with visible tofu.
    """
    if not text:
        return []
    try:
        from fontTools.ttLib import TTFont
    except ImportError:
        return []
    covered_codepoints = set()
    for table in TTFont(font_path(lang, "regular"))["cmap"].tables:
        covered_codepoints |= set(table.cmap.keys())
    return sorted(
        {
            character
            for character in text
            if not character.isspace()
            and ord(character) not in covered_codepoints
        }
    )


def font(lang, weight, size):
    scale = SCRIPT_SIZE_SCALE.get(LANG_FAMILY[lang], 1.0)
    return ImageFont.truetype(
        font_path(lang, weight),
        max(8, int(round(size * scale))),
        layout_engine=ImageFont.Layout.RAQM,
    )


# ==========================================================================
# branding overlay (Pillow)
# ==========================================================================
def wrap(draw, text, font_face, max_width):
    words, lines, current = text.split(), [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if (
            draw.textlength(candidate, font=font_face) <= max_width
            or not current
        ):
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def fit_text(draw, lang, text, weight, size, max_width, max_lines):
    """Shrink until the text fits in max_lines AND no single line overflows.

    The width check is not redundant: one unbreakable word (a long surname,
    a long domain) stays on a single line while still being wider than the
    frame, and would run off both edges.
    """
    while size > 12:
        font_face = font(lang, weight, size)
        lines = wrap(draw, text, font_face, max_width)
        widest = max(
            (draw.textlength(line, font=font_face) for line in lines),
            default=0,
        )
        if len(lines) <= max_lines and widest <= max_width:
            return font_face, lines, size
        size -= 2
    smallest = font(lang, weight, 12)
    return smallest, wrap(draw, text, smallest, max_width)[:max_lines], 12


def draw_block(draw, lang, text, spec, weight, colour):
    if not text:
        return
    font_face, lines, size = fit_text(
        draw, lang, text, weight, spec["size"], MAX_TEXT_W, spec["max_lines"]
    )
    leading = int(spec["leading"] * size / spec["size"])

    y_position = spec["y"]
    band = spec.get("center_in")
    if band:
        block_height = leading * (len(lines) - 1) + size
        y_position = band[0] + max(0, (band[1] - band[0] - block_height) // 2)

    for line in lines:
        draw.text(
            (CENTER_X, y_position),
            line,
            font=font_face,
            fill=colour,
            anchor="ma",
        )
        y_position += leading


def open_logo_image(logo):
    """Open the logo as an RGBA image.

    A remote (http/https) logo -- e.g. a presigned URL -- is fetched **into
    memory** and never written to disk; a local path or file-like is opened in
    place.
    """
    if isinstance(logo, str) and logo.startswith(("http://", "https://")):
        response = requests.get(logo, timeout=LOGO_FETCH_TIMEOUT_SECONDS)
        response.raise_for_status()
        return Image.open(io.BytesIO(response.content)).convert("RGBA")
    return Image.open(logo).convert("RGBA")


def place_logo_in_circle(canvas, logo_path):
    """Fit the logo inside the circle, clipped so it can never spill out."""
    logo = open_logo_image(logo_path)
    scale = min(LOGO_FIT / logo.width, LOGO_FIT / logo.height)
    logo = logo.resize(
        (max(1, int(logo.width * scale)), max(1, int(logo.height * scale))),
        Image.LANCZOS,
    )

    radius = CIRCLE["r"]
    disc = Image.new("RGBA", (2 * radius, 2 * radius), (0, 0, 0, 0))
    disc.alpha_composite(
        logo, (radius - logo.width // 2, radius - logo.height // 2)
    )

    mask = Image.new("L", (2 * radius, 2 * radius), 0)
    ImageDraw.Draw(mask).ellipse(
        [0, 0, 2 * radius - 1, 2 * radius - 1], fill=255
    )
    disc.putalpha(Image.composite(disc.getchannel("A"), mask, mask))

    canvas.alpha_composite(
        disc, (CIRCLE["cx"] - radius, CIRCLE["cy"] - radius)
    )


def render_branding_overlay(branding: UserBranding, logo_path=None):
    lang = normalise_lang(branding.language)
    check_fonts(lang)
    labels = LABELS[lang]

    canvas = Image.new("RGBA", (OUT_W, OUT_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    if logo_path:
        place_logo_in_circle(canvas, logo_path)

    draw_block(draw, lang, branding.name, LAYOUT["name"], "bold", WHITE)

    if branding.phone:
        draw_block(
            draw,
            lang,
            f"{labels['phone']}: {branding.phone}",
            LAYOUT["phone"],
            "regular",
            WHITE,
        )

    if branding.arn:
        arn_line = (
            f"ARN:{branding.arn} | AMFI Registered Mutual Fund Distributor"
        )
        draw_block(draw, lang, arn_line, LAYOUT["arn"], "regular", SOFT)

    if branding.address:
        draw_block(
            draw,
            lang,
            f"{labels['address']} : {branding.address}",
            LAYOUT["address"],
            "regular",
            SOFT,
        )

    return canvas


# ==========================================================================
# the single ffmpeg pass
# ==========================================================================
@dataclass(frozen=True)
class InputSlots:
    """ffmpeg input slot numbers. The logo input is optional, so every slot
    after it shifts down by one when there is no logo -- keeping these in one
    place means the filter graph never carries a hardcoded index."""

    main: int
    master: int
    overlay: int
    filler_base: int  # first anullsrc (silence) slot, if any
    logo: Optional[int]  # None when the advisor has no logo


def plan_input_slots(has_logo) -> InputSlots:
    main = 0
    next_slot = 1
    logo = None
    if has_logo:
        logo = next_slot
        next_slot += 1
    master = next_slot
    overlay = master + 1
    filler_base = overlay + 1
    return InputSlots(
        main=main,
        master=master,
        overlay=overlay,
        filler_base=filler_base,
        logo=logo,
    )


def build_audio_chains(slots: InputSlots, main_has_audio, brand_has_audio):
    """Segment audio chains for concat.

    Both segments must present an audio stream with identical parameters,
    otherwise concat refuses. Missing tracks are filled with silence sourced
    from the anullsrc slots that `silent_filler_inputs` appends in the same
    order relied on here.
    """
    audio_format = f"aformat=sample_rates={OUT_SR}:channel_layouts=stereo"

    main_slot = (
        f"[{slots.main}:a]" if main_has_audio else f"[{slots.filler_base}:a]"
    )
    if brand_has_audio:
        brand_slot = f"[{slots.master}:a]"
    else:
        brand_slot = (
            f"[{slots.filler_base}:a]"
            if main_has_audio
            else f"[{slots.filler_base + 1}:a]"
        )

    return [
        f"{main_slot}{audio_format},asetpts=N/SR/TB[a0]",
        f"{brand_slot}{audio_format},asetpts=N/SR/TB[a1]",
    ]


def build_filter(slots: InputSlots, main_has_audio, brand_has_audio):
    """Assemble the filter_complex. Slot numbers come from `slots` so the
    graph stays correct whether or not the optional logo input is present."""
    normalise = (
        f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease,"
        f"pad={OUT_W}:{OUT_H}:(ow-iw)/2:(oh-ih)/2:color={PAD_COLOUR},"
        f"setsar=1,fps={OUT_FPS},format=yuv420p"
    )

    # --- segment 1: main video normalised, then watermarked (if a logo) ----
    # The watermark goes on the normalised 1080x1920 frame so its top/right
    # margins are exact pixels. The logo is fit inside the 4:3 box (aspect
    # preserved, never upscaled past it) and anchored top-right.
    if slots.logo is not None:
        video_chains = [
            f"[{slots.main}:v]{normalise}[base]",
            f"[{slots.logo}:v]scale={WM_BOX_W}:{WM_BOX_H}:"
            f"force_original_aspect_ratio=decrease[wm]",
            f"[base][wm]overlay=W-w-{WM_MARGIN_RIGHT}:{WM_MARGIN_TOP}:"
            f"format=auto[v0]",
        ]
    else:
        video_chains = [f"[{slots.main}:v]{normalise}[v0]"]

    # --- segment 2: branding master + personalised overlay ----------------
    # Normalise first here: the overlay PNG is authored against the master's
    # exact 1080x1920 geometry, so it must be applied after.
    video_chains += [
        f"[{slots.master}:v]{normalise}[brand]",
        f"[brand][{slots.overlay}:v]overlay=0:0:format=auto[v1]",
    ]

    if not (main_has_audio or brand_has_audio):
        video_chains.append("[v0][v1]concat=n=2:v=1:a=0[outv]")
        return ";".join(video_chains), False

    audio_chains = build_audio_chains(slots, main_has_audio, brand_has_audio)
    audio_chains.append("[v0][a0][v1][a1]concat=n=2:v=1:a=1[outv][outa]")
    return ";".join(video_chains + audio_chains), True


def silent_filler_inputs(main_info, branding_info) -> List[str]:
    """anullsrc inputs sized to whichever segment lacks audio, so concat sees
    a matching audio stream on both sides.

    Order matters: main's filler is appended first (slot 4), branding's next
    -- `build_audio_chains` addresses the slots in exactly this order.
    """
    if not (main_info["has_audio"] or branding_info["has_audio"]):
        return []

    inputs = []
    if not main_info["has_audio"]:
        inputs += [
            "-f",
            "lavfi",
            "-t",
            str(main_info["duration"]),
            "-i",
            f"anullsrc=r={OUT_SR}:cl=stereo",
        ]
    if not branding_info["has_audio"]:
        inputs += [
            "-f",
            "lavfi",
            "-t",
            str(branding_info["duration"]),
            "-i",
            f"anullsrc=r={OUT_SR}:cl=stereo",
        ]
    return inputs


def is_remote(source) -> bool:
    return source.startswith(("http://", "https://"))


def input_args(source) -> List[str]:
    """ffmpeg input args for one source.

    Remote (http/https) sources -- e.g. presigned URLs -- are streamed
    directly, never downloaded to disk, and get reconnect options so a
    transient network blip mid-encode does not fail the pass. Local sources
    pass through.
    """
    if is_remote(source):
        return [
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
            "-i",
            source,
        ]
    return ["-i", source]


# ==========================================================================
# service
# ==========================================================================
class PersonalisedVideoService:
    """Assemble a personalised branding video from an admin source video, a
    branding master, and advisor details -- in a single ffmpeg pass."""

    def render(
        self,
        sources: VideoSources,
        branding: UserBranding,
        encode: Optional[EncodeSettings] = None,
    ) -> "tuple[bytes, float]":
        """Render the video and return ``(mp4_bytes, duration_seconds)``.

        The encoded video is streamed from ffmpeg into memory and never
        written to disk, so the caller can upload it straight to storage.

        Raises ValueError on an unknown language, FileNotFoundError on a
        missing font, and VideoBuildError on unsupported characters or an
        ffprobe/ffmpeg failure.
        """
        encode = encode or EncodeSettings()
        self.reject_unsupported_characters(branding)
        overlay = render_branding_overlay(branding, sources.logo)

        with tempfile.TemporaryDirectory() as workdir:
            overlay_png = os.path.join(workdir, "overlay.png")
            overlay.save(overlay_png)
            return self.encode_single_pass(sources, overlay_png, encode)

    def reject_unsupported_characters(self, branding: UserBranding) -> None:
        lang = normalise_lang(branding.language)
        check_fonts(lang)
        fields = [
            branding.name,
            branding.phone,
            branding.arn,
            branding.address,
        ]
        blob = " ".join(field for field in fields if field)
        unsupported = check_coverage(lang, blob)
        if unsupported:
            raise VideoBuildError(
                f"Characters not in the {lang!r} font: "
                f"{' '.join(unsupported)}\n"
                "These would render as blank boxes. Check the language code "
                "matches the script the text is actually written in."
            )

    def encode_single_pass(
        self,
        sources: VideoSources,
        overlay_png: str,
        encode: EncodeSettings,
    ) -> "tuple[bytes, float]":
        main_info = probe(sources.main_video)
        branding_info = probe(sources.branding_master)

        command = self.build_command(
            sources, overlay_png, encode, main_info, branding_info
        )
        # Binary stdout is the video; stderr is the ffmpeg log for errors.
        result = subprocess.run(command, capture_output=True)
        if result.returncode != 0:
            stderr = result.stderr[-3000:].decode("utf-8", "replace")
            raise VideoBuildError(f"ffmpeg failed:\n{stderr}")

        duration = main_info["duration"] + branding_info["duration"]
        return result.stdout, duration

    def build_command(
        self,
        sources: VideoSources,
        overlay_png: str,
        encode: EncodeSettings,
        main_info: dict,
        branding_info: dict,
    ) -> List[str]:
        slots = plan_input_slots(has_logo=bool(sources.logo))
        command = ["ffmpeg", "-y", "-hide_banner"]
        command += input_args(sources.main_video)  # slot: main
        if sources.logo:
            command += input_args(sources.logo)  # slot: logo (optional)
        command += input_args(sources.branding_master)  # slot: master
        command += ["-i", overlay_png]  # slot: overlay (local temp PNG)
        command += silent_filler_inputs(main_info, branding_info)

        filter_complex, has_audio = build_filter(
            slots, main_info["has_audio"], branding_info["has_audio"]
        )
        command += ["-filter_complex", filter_complex, "-map", "[outv]"]
        if has_audio:
            command += [
                "-map",
                "[outa]",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-ar",
                str(OUT_SR),
            ]

        command += [
            "-c:v",
            "libx264",
            "-preset",
            encode.preset,
            "-crf",
            str(encode.crf),
            "-pix_fmt",
            "yuv420p",
            # Fragmented MP4 so the muxer can write to a non-seekable pipe --
            # a regular/faststart moov needs a seekable file. The video is
            # streamed to stdout and never written to disk.
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "pipe:1",
        ]
        return command
