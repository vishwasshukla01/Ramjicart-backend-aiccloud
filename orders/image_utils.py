import uuid
import warnings
from io import BytesIO

from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError


def compress_upload(uploaded, *, max_dimension=1000):
    """Normalize an uploaded image, stripping metadata and returning a UUID JPEG."""
    if getattr(uploaded, "size", None) == 0:
        return None
    try:
        uploaded.seek(0)
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(uploaded) as probe:
                width, height = probe.size
                # Limit source images to 12,000px per side and 50 megapixels before decoding.
                if width <= 0 or height <= 0 or width > 12000 or height > 12000 or width * height > 50_000_000:
                    return None
                probe.verify()
            uploaded.seek(0)
            with Image.open(uploaded) as source:
                width, height = source.size
                if width <= 0 or height <= 0 or width > 12000 or height > 12000 or width * height > 50_000_000:
                    return None
                source.load()
                image = ImageOps.exif_transpose(source)
                image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
                if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    rgb = Image.new("RGB", rgba.size, "white")
                    rgb.paste(rgba, mask=rgba.getchannel("A"))
                    image = rgb
                else:
                    image = image.convert("RGB")
                output = BytesIO()
                image.save(output, format="JPEG", quality=80, optimize=True)
        return ContentFile(output.getvalue(), name=f"{uuid.uuid4().hex}.jpg")
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        ValueError,
        EOFError,
        SyntaxError,
        OverflowError,
    ):
        return None
