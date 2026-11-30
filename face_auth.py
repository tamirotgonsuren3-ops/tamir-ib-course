"""Face enrollment and verification helpers.

Uses OpenCV's YuNet face detector and SFace recognizer. The ONNX models live in
``models/`` so no external service or cloud API is required. Face login is a
convenience supplement to the normal password login, not a replacement for it.
"""

import base64
import os
import threading

import cv2
import numpy as np

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.path.join(BASE_DIR, "models")
DETECTOR_MODEL = os.path.join(MODEL_DIR, "face_detection_yunet_2023mar.onnx")
RECOGNIZER_MODEL = os.path.join(MODEL_DIR, "face_recognition_sface_2021dec.onnx")

# SFace cosine similarity threshold recommended by OpenCV Zoo. Higher is stricter.
COSINE_THRESHOLD = 0.363
DETECTION_CONFIDENCE = 0.6
MAX_IMAGE_BYTES = 4 * 1024 * 1024

_lock = threading.Lock()
_recognizer = None


def available() -> bool:
    """True when both ONNX models and the OpenCV APIs are present."""
    return (
        os.path.isfile(DETECTOR_MODEL)
        and os.path.isfile(RECOGNIZER_MODEL)
        and hasattr(cv2, "FaceDetectorYN_create")
        and hasattr(cv2, "FaceRecognizerSF_create")
    )


def _recognizer_singleton():
    global _recognizer
    if _recognizer is None:
        _recognizer = cv2.FaceRecognizerSF_create(RECOGNIZER_MODEL, "")
    return _recognizer


def _detector(width: int, height: int):
    detector = cv2.FaceDetectorYN_create(
        DETECTOR_MODEL, "", (width, height), DETECTION_CONFIDENCE, 0.3, 5000
    )
    detector.setInputSize((width, height))
    return detector


def decode_image(data: bytes):
    """Decode JPEG/PNG bytes to a BGR OpenCV image, or return None."""
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    try:
        image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    except Exception:
        return None
    return image if image is not None and image.size else None


def decode_data_url(value: str) -> bytes | None:
    """Accept a data URL (or raw base64) from the camera canvas."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.startswith("data:"):
        if "," not in text:
            return None
        text = text.split(",", 1)[1]
    try:
        raw = base64.b64decode(text, validate=False)
    except Exception:
        return None
    return raw if raw and len(raw) <= MAX_IMAGE_BYTES else None


def detect_faces(image):
    """Return detected faces (OpenCV YuNet 15-value rows), filtered by score."""
    if image is None or not available():
        return []
    height, width = image.shape[:2]
    with _lock:
        _, faces = _detector(width, height).detect(image)
    if faces is None:
        return []
    return [face for face in faces if float(face[14]) >= DETECTION_CONFIDENCE]


def encode_features(feature) -> bytes:
    """Serialize one 128-d SFace feature as bytes for SQLite storage."""
    return np.asarray(feature, dtype=np.float32).reshape(1, -1).tobytes()


def decode_features(blob: bytes):
    return np.frombuffer(blob, dtype=np.float32).reshape(1, -1)


def features_from_image(image) -> list:
    """Return one feature vector per detected face in the image."""
    if not available() or image is None:
        return []
    faces = detect_faces(image)
    if not faces:
        return []
    with _lock:
        recognizer = _recognizer_singleton()
        result = []
        for face in faces:
            aligned = recognizer.alignCrop(image, face)
            result.append(recognizer.feature(aligned)[0])
    return result


def enroll_from_bytes(data: bytes) -> list[bytes]:
    """Extract face feature blobs from a profile-photo upload."""
    return [encode_features(f) for f in features_from_image(decode_image(data))]


def match_feature(feature, stored_blobs, threshold: float = COSINE_THRESHOLD):
    """Return (index, similarity) of the best stored face, or None."""
    if not stored_blobs or not available():
        return None
    candidate = np.asarray(feature, dtype=np.float32).reshape(1, -1)
    with _lock:
        recognizer = _recognizer_singleton()
        best_index, best_score = None, -1.0
        for index, blob in enumerate(stored_blobs):
            score = float(recognizer.match(candidate, decode_features(blob),
                                           cv2.FaceRecognizerSF_FR_COSINE))
            if score > best_score:
                best_index, best_score = index, score
    if best_index is None or best_score < threshold:
        return None
    return best_index, best_score


def verify_image(data: bytes, stored_blobs, threshold: float = COSINE_THRESHOLD):
    """Verify a camera frame against stored features; return (index, score)."""
    image = decode_image(data)
    if image is None:
        return None
    features = features_from_image(image)
    if not features:
        return None
    # With multiple faces in frame, use the one that matches best.
    best = None
    for feature in features:
        match = match_feature(feature, stored_blobs, threshold)
        if match and (best is None or match[1] > best[1]):
            best = match
    return best
