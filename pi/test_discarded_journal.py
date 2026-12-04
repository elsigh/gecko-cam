"""Which discarded clips from 17 Nov–4 Dec 2026 the fixed scorer would keep.

The mp4s were deleted from /tmp. The journal still has the trigger frame's
bowl pixel count, and that is the only bowl measurement we can replay.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from event_classifier import DEFAULT_KEEP_SCORE, KEEP_VIDEO, score_logged_capture

JOURNAL_PATH = Path(__file__).with_name("ground_truth") / "discarded_nov17_dec4.json"

# Trigger-frame bowl mass in the same range as the 16 Nov bug catch.
KEPT_IDS = {
    "16048e2b-4af0-4dc6-be91-870953b85a6e",  # Nov 29 21:22 bowl=1280, was 0.22 crawl
    "7f5d29d1-385c-473d-b439-dd67832a4a52",  # Nov 29 22:09 bowl=1785, was 0.12 twitch
    "4f76f2f6-22c2-43f6-b518-46b8e4c5d3ce",  # Nov 30 22:37 bowl=310, was 0.26 crawl
    "14e1a54e-a1f3-48bd-83e2-d96855ec250b",  # Dec 3 21:04 bowl=619, was 0.26 crawl
    "99b8b244-07fa-4470-b473-39bceda1e082",  # Dec 3 21:09 bowl=353, was 0.26 crawl
}


class DiscardedJournalTests(unittest.TestCase):
    def test_five_of_the_216_discards_would_be_kept(self) -> None:
        clips = json.loads(JOURNAL_PATH.read_text())["clips"]
        self.assertEqual(len(clips), 216)

        kept = []
        for clip in clips:
            classification = score_logged_capture(
                trigger_bowl_pixels=clip["bowlPixels"],
                motion_score=clip["motionScore"],
            )
            keeps = classification.interest_score >= DEFAULT_KEEP_SCORE
            self.assertEqual(keeps, classification.retention_category == KEEP_VIDEO)
            if keeps:
                kept.append(clip["id"])
                self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)
                self.assertLess(clip["interest"], DEFAULT_KEEP_SCORE)
            else:
                self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)

        self.assertEqual(set(kept), KEPT_IDS)


if __name__ == "__main__":
    unittest.main()
