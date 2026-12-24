from __future__ import annotations

import unittest

from olamyad_agent.teacher import (
    ALLOWED_MEDIA_TYPES,
    DISCLAIMERS,
    FakeChartReviewProvider,
    detect_image_type,
    review_chart,
)
from olamyad_agent.teacher.chart_review import MAX_IMAGE_BYTES, ChartReviewRefused

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_BYTES = b"RIFF" + b"\x24\x00\x00\x00" + b"WEBP" + b"\x00" * 32
TEXT_BYTES = b"this is definitely not an image of any chart" * 2


class TestChartReview(unittest.TestCase):
    def test_detect_image_type(self) -> None:
        self.assertEqual(detect_image_type(PNG_BYTES), "image/png")
        self.assertEqual(detect_image_type(JPEG_BYTES), "image/jpeg")
        self.assertEqual(detect_image_type(WEBP_BYTES), "image/webp")
        self.assertIsNone(detect_image_type(TEXT_BYTES))
        self.assertIsNone(detect_image_type(b"short"))
        self.assertIsNone(detect_image_type(b""))

    def test_review_with_provider_passes_bytes_and_disclaimers(self) -> None:
        provider = FakeChartReviewProvider(reply="Price is in an uptrend on the visible bars.")
        result = review_chart(
            PNG_BYTES,
            provider=provider,
            symbol="BTC/USDT",
            timeframe="1h",
            question="is this a breakout?",
        )
        self.assertTrue(result.ok)
        self.assertIsNone(result.refusal_reason)
        self.assertEqual(result.text, "Price is in an uptrend on the visible bars.")
        self.assertEqual(result.media_type, "image/png")
        self.assertEqual(result.image_bytes, len(PNG_BYTES))
        self.assertTrue(result.provider_called)
        self.assertEqual(len(provider.requests), 1)
        request = provider.requests[0]
        self.assertEqual(request.image, PNG_BYTES)
        self.assertEqual(request.media_type, "image/png")
        self.assertIn("BTC/USDT", request.prompt)
        self.assertIn("is this a breakout?", request.prompt)
        self.assertIn("not a signal", request.prompt)
        self.assertEqual(result.disclaimers, DISCLAIMERS)
        self.assertIn("not a trading signal", result.disclaimer)
        payload = result.to_dict()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["disclaimers"], list(DISCLAIMERS))

    def test_non_image_bytes_refused_without_calling_provider(self) -> None:
        provider = FakeChartReviewProvider()
        result = review_chart(TEXT_BYTES, provider=provider)
        self.assertFalse(result.ok)
        self.assertEqual(result.refusal_reason, "not_an_image")
        self.assertIsNone(result.text)
        self.assertFalse(result.provider_called)
        self.assertEqual(provider.requests, [])
        self.assertIn("not a PNG, JPEG or WEBP", result.detail)
        self.assertTrue(result.disclaimers)
        # refusal still carries the disclaimer text
        self.assertIn("not a trading signal", result.disclaimer)

    def test_empty_and_oversized_and_bad_media_type_refused(self) -> None:
        provider = FakeChartReviewProvider()
        empty = review_chart(b"", provider=provider)
        self.assertEqual(empty.refusal_reason, "empty_image")
        self.assertFalse(empty.provider_called)

        huge = PNG_BYTES + b"\x00" * (MAX_IMAGE_BYTES - len(PNG_BYTES) + 1)
        too_big = review_chart(huge, provider=provider)
        self.assertEqual(too_big.refusal_reason, "image_too_large")
        self.assertEqual(too_big.image_bytes, len(huge))
        self.assertFalse(too_big.provider_called)

        bad_type = review_chart(PNG_BYTES, provider=provider, media_type="image/gif")
        self.assertEqual(bad_type.refusal_reason, "unsupported_media_type")
        self.assertFalse(bad_type.provider_called)

        mismatch = review_chart(PNG_BYTES, provider=provider, media_type="image/jpeg")
        self.assertEqual(mismatch.refusal_reason, "media_type_mismatch")
        self.assertFalse(mismatch.provider_called)

        ok_jpeg = review_chart(
            JPEG_BYTES, provider=provider, media_type="image/jpg"
        )
        self.assertTrue(ok_jpeg.ok)
        self.assertEqual(ok_jpeg.media_type, "image/jpeg")
        self.assertEqual(set(ALLOWED_MEDIA_TYPES), {"image/png", "image/jpeg", "image/webp"})

    def test_provider_refusal_is_returned_as_refusal_not_analysis(self) -> None:
        provider = FakeChartReviewProvider(refusal="the image is too blurry to read")
        result = review_chart(PNG_BYTES, provider=provider)
        self.assertFalse(result.ok)
        self.assertEqual(result.refusal_reason, "provider_refused")
        self.assertIsNone(result.text)
        self.assertTrue(result.provider_called)
        self.assertIn("too blurry", result.detail)
        self.assertEqual(len(provider.requests), 1)

    def test_provider_text_refusal_sentinel(self) -> None:
        provider = FakeChartReviewProvider(reply="REFUSED: this is not a chart")
        result = review_chart(PNG_BYTES, provider=provider)
        self.assertFalse(result.ok)
        self.assertEqual(result.refusal_reason, "provider_refused")
        self.assertIn("not a chart", result.detail)

    def test_provider_error_and_empty_response(self) -> None:
        class ExplodingProvider:
            def review_chart(self, request):
                raise RuntimeError("model unavailable")

        result = review_chart(PNG_BYTES, provider=ExplodingProvider())
        self.assertFalse(result.ok)
        self.assertEqual(result.refusal_reason, "provider_error")
        self.assertIn("model unavailable", result.detail)

        empty = review_chart(PNG_BYTES, provider=FakeChartReviewProvider(reply="   "))
        self.assertFalse(empty.ok)
        self.assertEqual(empty.refusal_reason, "empty_response")

    def test_chart_review_refused_exception_has_reason(self) -> None:
        exc = ChartReviewRefused("not a chart")
        self.assertEqual(exc.reason, "not a chart")
        self.assertEqual(str(exc), "not a chart")


if __name__ == "__main__":
    unittest.main()
