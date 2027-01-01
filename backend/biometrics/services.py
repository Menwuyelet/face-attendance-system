"""Image validation and lazy face recognition service helpers for biometrics enrollment."""

from __future__ import annotations

import struct
import threading

from django.conf import settings

MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_WIDTH = 4096
MAX_IMAGE_HEIGHT = 4096
MAX_IMAGE_PIXELS = 16_000_000

_PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
_JPEG_SOI = b'\xff\xd8'
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})
_JPEG_STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8})

_service_lock = threading.Lock()
_service_instance = None
_service_key: str | None = None


class ImageTooLargeError(Exception):
    """Raised when an uploaded image exceeds MAX_IMAGE_BYTES."""


class InvalidImageError(Exception):
    """Raised when an uploaded image is empty, non-JPEG/PNG, corrupt, or exceeds dimension limits."""


class NoFaceDetectedError(Exception):
    """Raised when face extraction finds zero faces."""


class MultipleFacesError(Exception):
    """Raised when face extraction detects more than one face."""


class BiometricConfigError(Exception):
    """Raised when biometric encryption key or service configuration is missing or invalid."""


def _validate_dimensions(width: int, height: int) -> None:
    """Reject zero, negative, or excessively large image dimensions."""
    if width <= 0 or height <= 0:
        raise InvalidImageError('Image dimensions are invalid.')
    if width > MAX_IMAGE_WIDTH or height > MAX_IMAGE_HEIGHT or width * height > MAX_IMAGE_PIXELS:
        raise InvalidImageError(
            f'Image dimensions exceed the maximum allowed size ({MAX_IMAGE_WIDTH}x{MAX_IMAGE_HEIGHT}, {MAX_IMAGE_PIXELS} pixels).'
        )


def _read_png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from a PNG IHDR chunk without decoding pixels."""
    if len(data) < 24 or data[12:16] != b'IHDR':
        return None
    width, height = struct.unpack('>II', data[16:24])
    return width, height


def _read_jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from JPEG SOF marker headers without decoding pixels."""
    length = len(data)
    pos = 2
    while pos < length:
        if data[pos] != 0xFF:
            return None
        while pos < length and data[pos] == 0xFF:
            pos += 1
        if pos >= length:
            return None
        marker = data[pos]
        pos += 1
        if marker in (0xD9, 0xDA):
            return None
        if marker in _JPEG_STANDALONE_MARKERS:
            continue
        if pos + 2 > length:
            return None
        segment_len = struct.unpack('>H', data[pos:pos + 2])[0]
        if segment_len < 2 or pos + segment_len > length:
            return None
        if marker in _JPEG_SOF_MARKERS:
            if segment_len < 7:
                return None
            height, width = struct.unpack('>HH', data[pos + 3:pos + 7])
            return width, height
        pos += segment_len
    return None


def _parse_header_dimensions(data: bytes) -> tuple[int, int]:
    """Identify JPEG or PNG from magic bytes and return header (width, height)."""
    if data.startswith(_PNG_SIGNATURE):
        dims = _read_png_dimensions(data)
        if dims is None:
            raise InvalidImageError('Invalid or corrupted PNG image.')
        return dims
    if data.startswith(_JPEG_SOI):
        dims = _read_jpeg_dimensions(data)
        if dims is None:
            raise InvalidImageError('Invalid or corrupted JPEG image.')
        return dims
    raise InvalidImageError('Only JPEG and PNG images are accepted.')


def _decode_image_dimensions(image_bytes: bytes) -> tuple[int, int]:
    """Fully decode image bytes with OpenCV to confirm readability and actual (width, height)."""
    import cv2
    import numpy as np

    buf = np.frombuffer(image_bytes, dtype=np.uint8)
    decoded = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if decoded is None or decoded.size == 0:
        raise InvalidImageError('Image file is unreadable or corrupted.')
    height, width = decoded.shape[:2]
    return int(width), int(height)


def validate_and_read_image(uploaded_file) -> bytes:
    """Validate uploaded image size, format, header dimensions, and full decodeability."""
    declared_size = getattr(uploaded_file, 'size', None)
    if declared_size is not None and declared_size > MAX_IMAGE_BYTES:
        raise ImageTooLargeError('Image file exceeds the 5 MB limit.')

    image_bytes = uploaded_file.read(MAX_IMAGE_BYTES + 1)
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ImageTooLargeError('Image file exceeds the 5 MB limit.')
    if not image_bytes:
        raise InvalidImageError('Image file is empty.')

    header_width, header_height = _parse_header_dimensions(image_bytes)
    _validate_dimensions(header_width, header_height)

    decoded_width, decoded_height = _decode_image_dimensions(image_bytes)
    _validate_dimensions(decoded_width, decoded_height)
    return image_bytes


def get_face_service():
    """Return the process-wide lazy FaceRecognitionService singleton, validating config lazily."""
    global _service_instance, _service_key

    configured_key = (getattr(settings, 'BIOMETRIC_SECRET_KEY', '') or '').strip()
    if not configured_key:
        raise BiometricConfigError('BIOMETRIC_SECRET_KEY is not configured.')

    if _service_instance is not None and _service_key == configured_key:
        return _service_instance

    with _service_lock:
        if _service_instance is not None and _service_key == configured_key:
            return _service_instance
        try:
            from face_recognition_service import FaceRecognitionService

            det_size = int(settings.FACE_DET_SIZE)
            service = FaceRecognitionService(
                encryption_key=configured_key,
                model_name=settings.FACE_MODEL_NAME,
                ctx_id=int(settings.FACE_CTX_ID),
                det_size=(det_size, det_size),
            )
        except Exception as exc:
            raise BiometricConfigError('Invalid biometric service configuration.') from exc
        _service_instance = service
        _service_key = configured_key
        return _service_instance


def reset_face_service() -> None:
    """Clear the cached FaceRecognitionService singleton (intended for tests)."""
    global _service_instance, _service_key
    with _service_lock:
        _service_instance = None
        _service_key = None


def extract_and_encrypt_embedding(image_bytes: bytes) -> bytes:
    """Extract a single face embedding from validated image bytes and return Fernet ciphertext."""
    service = get_face_service()
    embedding, face_count = service.extract_embedding_with_count(image_bytes)
    if face_count == 0 or embedding is None:
        raise NoFaceDetectedError('No face detected in image.')
    if face_count > 1:
        raise MultipleFacesError('Multiple faces detected in image.')
    return service.encrypt_embedding(embedding)
