import base64
import unittest

import numpy as np

import face_auth


class FaceAuthTests(unittest.TestCase):
    def test_models_are_available(self):
        self.assertTrue(face_auth.available())

    def test_feature_blob_roundtrip(self):
        feature = np.linspace(-1, 1, 128, dtype=np.float32)
        blob = face_auth.encode_features(feature)
        restored = face_auth.decode_features(blob)
        self.assertEqual(restored.shape, (1, 128))
        np.testing.assert_allclose(restored[0], feature, atol=1e-6)

    def test_identical_feature_matches_but_random_one_does_not(self):
        feature = np.random.RandomState(7).randn(128).astype(np.float32)
        other = np.random.RandomState(11).randn(128).astype(np.float32)
        blob = face_auth.encode_features(feature)
        match = face_auth.match_feature(feature, [blob])
        self.assertIsNotNone(match)
        self.assertEqual(match[0], 0)
        self.assertGreater(match[1], 0.99)
        self.assertIsNone(face_auth.match_feature(other, [blob]))

    def test_decode_data_url_and_oversize_rejection(self):
        raw = b"abc123"
        url = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
        self.assertEqual(face_auth.decode_data_url(url), raw)
        self.assertIsNone(face_auth.decode_data_url("data:image/jpeg;base64,%%%"))
        self.assertIsNone(face_auth.decode_data_url("A" * (face_auth.MAX_IMAGE_BYTES * 2)))

    def test_blank_image_has_no_face(self):
        # A 32x32 black PNG: decoding works, but no face should be enrolled.
        import cv2

        ok, encoded = cv2.imencode(".png", np.zeros((32, 32, 3), dtype=np.uint8))
        self.assertTrue(ok)
        self.assertEqual(face_auth.enroll_from_bytes(encoded.tobytes()), [])


if __name__ == "__main__":
    unittest.main()
