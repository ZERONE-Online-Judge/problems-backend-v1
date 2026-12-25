"""One bounded process per upload. Input is a seekable upload descriptor, never a user URL."""
import os
import resource
import sys
import warnings
from pathlib import Path


def photo(source, target):
    from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError
    from io import BytesIO
    from pillow_heif import register_heif_opener

    register_heif_opener()
    Image.MAX_IMAGE_PIXELS = 100_000_000
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    try:
        image = Image.open(source)
    except UnidentifiedImageError:
        return False
    # Never invoke external document renderers for vector/PostScript files.
    if image.format == "MPEG":
        return False
    if image.format in ("EPS", "PDF"):
        raise ValueError("Unsupported image")
    animated = image.format in ("GIF", "WEBP", "PNG", "AVIF") and getattr(image, "is_animated", False)
    profile = image.info.get("icc_profile")
    def frame():
        if image.mode in ("P", "1") or "transparency" in image.info:
            result = image.convert("RGBA")
        else:
            result = image.copy()
        result.thumbnail((2560, 2560), Image.Resampling.LANCZOS)
        result = ImageOps.exif_transpose(result)
        if profile:
            try:
                result = ImageCms.profileToProfile(
                    result, BytesIO(profile), ImageCms.createProfile("sRGB"),
                    outputMode="RGBA" if "A" in result.getbands() else "RGB")
            except (ImageCms.PyCMSError, OSError, ValueError):
                pass
        result = result.convert("RGBA" if "A" in result.getbands() else "RGB")
        result.info.clear()
        return result

    if animated:
        frames, durations = [], []
        start = 1 if image.info.get("default_image") else 0
        loop = image.info.get("loop", 1)
        for i in range(start, image.n_frames):
            image.seek(i)
            item = frame()
            if (i-start+1) * item.width * item.height > 100_000_000:
                raise ValueError("Animation too large")
            frames.append(item)
            durations.append(round(image.info.get("duration", 100)))
        frames[0].save(target, format="WEBP", save_all=True, append_images=frames[1:],
                       duration=durations, loop=loop, quality=91, method=4)
    else:
        original = image.format
        if original == "JPEG":
            image.draft("RGB", (2560, 2560))
        result = frame()
        # Keep sharp edges in screen captures, diagrams, and transparent images.
        result.save(target, format="WEBP", quality=92, method=4,
                    lossless=original in ("PNG", "BMP", "GIF") or result.mode == "RGBA")
    return True


def main():
    resource.setrlimit(resource.RLIMIT_AS, (1536 * 2**20, 1536 * 2**20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (200 * 2**20, 200 * 2**20))
    resource.setrlimit(resource.RLIMIT_CPU, (180, 180))
    target = Path(sys.argv[1])
    source = sys.stdin.buffer
    if photo(source, target.with_suffix(".webp")):
        return
    source.seek(0)
    os.lseek(0, 0, os.SEEK_SET)
    scale = ("scale=w='min(iw,1920)':h='min(ih,1920)':force_original_aspect_ratio=decrease:"
             "force_divisible_by=2:reset_sar=1:flags=lanczos")
    # Replace this worker so the parent deadline also covers decoding and encoding.
    ffmpeg = sys.argv[2]
    os.execv(ffmpeg, [
        ffmpeg, "-v", "error", "-xerror", "-nostdin", "-threads", "2", "-filter_threads", "2",
        "-protocol_whitelist", "fd", "-fd", "0", "-i", "fd:", "-map", "0:V:0", "-map", "0:a:0?",
        "-map_metadata", "-1", "-map_chapters", "-1", "-vf", scale, "-fpsmax", "60",
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "19",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-ac", "2",
        "-movflags", "+faststart", str(target.with_suffix(".mp4")),
    ])


if __name__ == "__main__":
    main()
