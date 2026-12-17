"""
Makes a correctly sized thumbnail / cover for each platform from an image.

Sizes used:
  YouTube   1280 x 720  (16:9), JPG under 2 MB
  Facebook  1280 x 720  for horizontal videos, 1080 x 1920 for vertical videos
  Instagram 1080 x 1920 (9:16 Reels cover)
  TikTok    the API cannot take an image — a frame of the video is the cover.
            We only make a PREVIEW of how that frame will look (1080 x 1920).

The image is NEVER stretched:
  - shapes are close  -> fill the frame and crop a little from the edges ("crop")
  - shapes very different (e.g. wide picture -> tall cover) -> the whole picture is
    kept in the middle and the empty space is filled with a blurred copy ("blur")
Each result also says whether it is a good fit, so the page can suggest
using a video frame instead for that platform.
"""
import os
from PIL import Image, ImageFilter, ImageOps

YOUTUBE_MAX_BYTES = 2 * 1024 * 1024
HORIZONTAL = (1280, 720)
VERTICAL   = (1080, 1920)

FILES = {"yt": "youtube.jpg", "fb": "facebook.jpg", "ig": "instagram.jpg", "tt": "tiktok_preview.jpg", "x": "x.jpg"}
NAMES = {"yt": "YouTube", "fb": "Facebook", "ig": "Instagram", "x": "X"}


def _fill_crop(img, w, h):
    """Fill the whole frame, cropping the overflow equally from both sides."""
    return ImageOps.fit(img, (w, h), method=Image.LANCZOS, centering=(0.5, 0.5))


def _fit_blur(img, w, h):
    """Keep the whole picture; fill the rest with a blurred, darkened copy."""
    background = ImageOps.fit(img, (w, h), method=Image.LANCZOS)
    background = background.filter(ImageFilter.GaussianBlur(radius=max(w, h) // 30))
    background = Image.blend(background, Image.new("RGB", (w, h), (0, 0, 0)), 0.35)
    picture = ImageOps.contain(img, (w, h), method=Image.LANCZOS)
    background.paste(picture, ((w - picture.width) // 2, (h - picture.height) // 2))
    return background


def _fit_black(img, w, h):
    """How TikTok shows a video that isn't 9:16: the frame in the middle, black bars around."""
    canvas  = Image.new("RGB", (w, h), (0, 0, 0))
    picture = ImageOps.contain(img, (w, h), method=Image.LANCZOS)
    canvas.paste(picture, ((w - picture.width) // 2, (h - picture.height) // 2))
    return canvas


def make_cover(img, w, h):
    """
    Returns (image, info). info = {"fit": "crop" | "blur", "soft": bool}
    "blur" means the picture's shape doesn't really suit this platform.
    "soft" means the picture had to be enlarged a lot and may look blurry.
    """
    src_ratio = img.width / img.height
    dst_ratio = w / h
    change = max(src_ratio, dst_ratio) / min(src_ratio, dst_ratio)
    if change <= 1.55:                       # cropping at most ~35% -> looks fine
        scale = max(w / img.width, h / img.height)
        return _fill_crop(img, w, h), {"fit": "crop", "soft": scale > 1.6}
    scale = min(w / img.width, h / img.height)
    return _fit_blur(img, w, h), {"fit": "blur", "soft": scale > 1.6}


def _save_jpeg(img, path, max_bytes=None):
    """Save as high-quality JPG; lower quality step by step only if a size limit needs it."""
    quality = 92
    while True:
        img.save(path, "JPEG", quality=quality, optimize=True, progressive=True)
        if not max_bytes or os.path.getsize(path) <= max_bytes or quality <= 60:
            return
        quality -= 6


def _open(src_path):
    img = Image.open(src_path)
    img = ImageOps.exif_transpose(img)       # respect phone photo rotation
    return img.convert("RGB")


def make_variants(src_path, out_dir, vertical_video, platforms=("yt", "fb", "ig"), tiktok_preview=False):
    """
    Makes the thumbnails for the given platforms (only those are replaced).
    Returns {"files": {p: path}, "info": {p: {"fit", "soft", "size"}}, "warnings": [...]}
    vertical_video: True if the video is taller than wide (Reels/Shorts style).
    tiktok_preview: also make a preview of how TikTok will show this frame.
    """
    os.makedirs(out_dir, exist_ok=True)
    img = _open(src_path)
    files, info, warnings = {}, {}, []

    for p in platforms:
        if p == "yt":
            size, limit = HORIZONTAL, YOUTUBE_MAX_BYTES
        elif p == "fb":
            size, limit = (VERTICAL if vertical_video else HORIZONTAL), None
        elif p == "x":
            # X: same shape as the video (X advises matching the video's aspect ratio)
            size, limit = (VERTICAL if vertical_video else HORIZONTAL), 5 * 1024 * 1024
        elif p == "ig":
            size, limit = VERTICAL, None
        else:
            continue
        cover, i = make_cover(img, *size)
        files[p] = os.path.join(out_dir, FILES[p])
        _save_jpeg(cover, files[p], limit)
        i["size"] = f"{size[0]}×{size[1]}"
        info[p] = i
        if i["fit"] == "blur":
            warnings.append(f"{NAMES[p]}: the picture's shape doesn't suit {i['size']}, so blurred edges were added")
        elif i["soft"]:
            warnings.append(f"{NAMES[p]}: the picture is small ({img.width}×{img.height}) and may look soft")

    if tiktok_preview:
        files["tt"] = os.path.join(out_dir, FILES["tt"])
        _save_jpeg(_fit_black(img, *VERTICAL), files["tt"])
        info["tt"] = {"fit": "frame", "soft": False, "size": "video frame"}

    return {"files": files, "info": info, "warnings": warnings}
