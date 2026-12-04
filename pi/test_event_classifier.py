import os
import unittest
from contextlib import contextmanager

from event_classifier import (
    DEFAULT_KEEP_SCORE,
    DISCARD,
    KEEP_VIDEO,
    SUBSTANTIAL_BOWL_PIXELS,
    SUMMARY_ONLY,
    MotionTracePoint,
    classify_event,
    score_logged_capture,
    trace_from_gray_frames,
    zone_for_point,
)


def point(
    timestamp: float,
    x: float,
    y: float,
    *,
    motion_score: float = 1800,
    coverage_fraction: float = 0.02,
    zone: str = "open",
    bowl_motion_pixels: float = 0,
) -> MotionTracePoint:
    return MotionTracePoint(
        timestamp=timestamp,
        x=x,
        y=y,
        motion_score=motion_score,
        coverage_fraction=coverage_fraction,
        zone=zone,
        bowl_motion_pixels=bowl_motion_pixels,
    )


def series(
    start: tuple[float, float],
    end: tuple[float, float],
    count: int,
    *,
    t0: float = 0,
    step: float = 0.1,
    motion_score: float = 1800,
    coverage_fraction: float = 0.02,
) -> list[MotionTracePoint]:
    points = []
    for index in range(count):
        blend = index / max(count - 1, 1)
        x = start[0] + (end[0] - start[0]) * blend
        y = start[1] + (end[1] - start[1]) * blend
        points.append(
            point(
                t0 + index * step,
                x,
                y,
                motion_score=motion_score,
                coverage_fraction=coverage_fraction,
                zone=zone_for_point(x, y),
            )
        )
    return points


@contextmanager
def env(**values: str):
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


class EventClassifierTests(unittest.TestCase):
    def test_feeding_window_no_longer_keeps_a_short_roam(self) -> None:
        points = [point(i, 220 + i * 10, 150) for i in range(5)]

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=2200,
        )

        self.assertNotEqual(classification.retention_category, KEEP_VIDEO)
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(classification.retention_category, DISCARD)

    def test_two_bowl_points_are_not_feeding(self) -> None:
        points = [
            point(0, 120, 190, zone="bowl"),
            point(0.2, 124, 194, zone="bowl"),
        ]

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=2200,
        )

        self.assertNotEqual(classification.event_type, "feeding_likely")
        self.assertEqual(classification.retention_category, DISCARD)

    def test_sustained_bowl_activity_keeps_a_feeding_clip(self) -> None:
        points = series((110, 180), (140, 200), 36, motion_score=1600)

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=1600,
        )

        self.assertEqual(classification.event_type, "feeding_likely")
        self.assertEqual(classification.retention_category, KEEP_VIDEO)
        self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(classification.as_payload()["interestScore"], round(classification.interest_score, 3))

    def test_hide_mouth_lunge_onto_the_bowl_is_kept(self) -> None:
        # Shape of the 16 Nov bug catch: the body bursts at the moist-hide
        # mouth, then the head touches the bowl. Scores stay small.
        points = [
            point(86.25, 148, 132, motion_score=528, zone="rock_hide"),
            point(90.88, 144, 139, motion_score=1408, zone="rock_hide"),
            point(91.00, 142, 143, motion_score=912, zone="rock_hide"),
            point(91.12, 145, 140, motion_score=832, zone="rock_hide"),
            point(91.25, 145, 147, motion_score=528, zone="rock_hide"),
            point(91.88, 145, 156, motion_score=208, zone="bowl"),
            point(100.0, 145, 170, motion_score=176, zone="bowl"),
        ]

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=1408,
        )

        self.assertEqual(classification.summary, "Quick strike at the bowl")
        self.assertEqual(classification.retention_category, KEEP_VIDEO)
        self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_open_floor_crawl_is_not_a_strike(self) -> None:
        points = []
        for index in range(40):
            x = 220 if index % 2 == 0 else 180
            y = 170 + (index % 5) * 6
            points.append(point(index * 0.5, x, y, motion_score=3200, zone="open"))
        points.append(point(8.0, 145, 140, motion_score=500, zone="rock_hide"))
        points.append(point(8.4, 156, 164, motion_score=400, zone="bowl"))

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=3200,
        )

        self.assertNotEqual(classification.summary, "Quick strike at the bowl")
        self.assertNotEqual(classification.summary, "Likely feeding at bowl")
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_quick_bowl_strike_is_kept(self) -> None:
        points = series((120, 190), (128, 196), 6, step=0.1, motion_score=1800)

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=1800,
        )

        self.assertEqual(classification.summary, "Quick strike at the bowl")
        self.assertEqual(classification.retention_category, KEEP_VIDEO)
        self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_head_only_peek_is_not_feeding_and_is_not_kept(self) -> None:
        # Body stays in the rock hide. A few pixels of the head cross the edge.
        points = series((100, 140), (108, 146), 8, step=0.12, motion_score=420)
        points.extend(series((112, 150), (118, 154), 3, t0=1.0, step=0.1, motion_score=380))

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=420,
        )

        self.assertNotEqual(classification.event_type, "feeding_likely")
        self.assertNotEqual(classification.event_type, "emergence")
        self.assertEqual(classification.retention_category, DISCARD)
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_brief_bowl_visit_is_not_a_feeding_session(self) -> None:
        points = series((110, 180), (140, 200), 21, motion_score=1600)

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=1600,
        )

        self.assertNotEqual(classification.event_type, "feeding_likely")
        self.assertEqual(classification.retention_category, DISCARD)
        self.assertLess(classification.interest_score, 0.40)

    def test_lighting_change_is_discarded_even_with_a_high_score(self) -> None:
        points = [
            point(i * 0.1, 160, 120, motion_score=8000, coverage_fraction=0.2)
            for i in range(12)
        ]

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=8000,
        )

        self.assertEqual(classification.summary, "Lighting change")
        self.assertEqual(classification.retention_category, DISCARD)
        self.assertLess(classification.interest_score, 0.2)

    def test_in_place_twitch_is_discarded(self) -> None:
        points = []
        for index in range(15):
            offset = 8 if index % 2 else 0
            points.append(point(index * 0.1, 180 + offset, 120 + offset, motion_score=700))

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=700,
        )

        self.assertEqual(classification.summary, "Small twitch")
        self.assertEqual(classification.retention_category, DISCARD)

    def test_emergence_across_the_enclosure_is_kept(self) -> None:
        points = series((100, 140), (100, 140), 10)
        points.extend(series((110, 130), (260, 70), 20, t0=1.0))

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=2400,
        )

        self.assertEqual(classification.event_type, "emergence")
        self.assertEqual(classification.retention_category, KEEP_VIDEO)
        self.assertEqual(classification.source_zone, "rock_hide")

    def test_long_crossing_is_kept_as_exceptional_roaming(self) -> None:
        points = series((30, 20), (280, 20), 24)

        classification = classify_event(
            points,
            feeding_window_active=False,
            peak_motion_score=2200,
        )

        self.assertEqual(classification.event_type, "roaming")
        self.assertEqual(classification.summary, "Sustained movement across the enclosure")
        self.assertEqual(classification.retention_category, KEEP_VIDEO)
        self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_partial_crossing_is_discarded(self) -> None:
        points = series((40, 20), (180, 20), 12)

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=800,
        )

        self.assertNotEqual(classification.retention_category, KEEP_VIDEO)
        self.assertEqual(classification.retention_category, DISCARD)
        self.assertLess(classification.interest_score, 0.40)

    def test_short_hide_entry_does_not_keep_video(self) -> None:
        points = series((200, 140), (200, 60), 10)

        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=1800,
        )

        self.assertEqual(classification.event_type, "hide_entry_dry")
        self.assertEqual(classification.retention_category, DISCARD)
        self.assertLess(classification.interest_score, 0.40)

    def test_empty_trace_is_discarded_inside_the_feeding_window(self) -> None:
        classification = classify_event(
            [],
            feeding_window_active=True,
            peak_motion_score=1800,
        )

        self.assertEqual(classification.retention_category, DISCARD)

    def test_keep_score_env_is_the_upload_cutoff(self) -> None:
        points = series((110, 180), (140, 200), 36, motion_score=1600)

        with env(GECKO_KEEP_SCORE="0.95"):
            classification = classify_event(
                points,
                feeding_window_active=True,
                peak_motion_score=1600,
            )

        self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)
        self.assertLess(classification.interest_score, 0.95)
        self.assertEqual(classification.retention_category, SUMMARY_ONLY)

    def test_frame_diff_keeps_sustained_bowl_motion_and_drops_a_flash(self) -> None:
        width, height = 80, 60
        dark = bytes([10]) * (width * height)
        frames = [dark]
        for index in range(36):
            frame = bytearray(dark)
            origin_x = 28 + (index % 3)
            origin_y = 46
            for y in range(origin_y, origin_y + 8):
                for x in range(origin_x, origin_x + 8):
                    frame[y * width + x] = 220
            frames.append(bytes(frame))

        points, peak = trace_from_gray_frames(
            frames, width=width, height=height, fps=8, step=1
        )
        feeding = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=peak,
        )
        self.assertEqual(feeding.event_type, "feeding_likely")
        self.assertEqual(feeding.retention_category, KEEP_VIDEO)

        flash = [dark, bytes([240]) * (width * height), dark, bytes([240]) * (width * height)]
        flash_points, flash_peak = trace_from_gray_frames(
            flash, width=width, height=height, fps=4, step=1
        )
        lighting = classify_event(
            flash_points,
            feeding_window_active=True,
            peak_motion_score=flash_peak,
        )
        self.assertEqual(lighting.retention_category, DISCARD)

    def test_hide_mouth_burst_without_a_later_bowl_centroid_is_kept(self) -> None:
        # Live MOG2 often emits only the body burst. The head is in the bowl
        # on those same frames, but the centroid stays at the hide and the
        # small follow-up frame never becomes a point.
        bare = [
            point(0.00, 144, 139, motion_score=1408, zone="rock_hide"),
            point(0.10, 142, 143, motion_score=912, zone="rock_hide"),
            point(0.20, 145, 140, motion_score=832, zone="rock_hide"),
        ]
        before = classify_event(bare, feeding_window_active=True, peak_motion_score=1408)
        self.assertLess(before.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(before.summary, "Small twitch")

        caught = [
            point(item.timestamp, item.x, item.y, motion_score=item.motion_score, zone=item.zone, bowl_motion_pixels=600)
            for item in bare
        ]
        after = classify_event(caught, feeding_window_active=True, peak_motion_score=1408)
        self.assertEqual(after.summary, "Quick strike at the bowl")
        self.assertGreaterEqual(after.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(after.retention_category, KEEP_VIDEO)

    def test_two_centroid_hits_are_still_not_a_catch(self) -> None:
        points = [
            point(0, 120, 190, zone="bowl", bowl_motion_pixels=0),
            point(0.2, 124, 194, zone="bowl", bowl_motion_pixels=0),
        ]
        classification = classify_event(points, feeding_window_active=True, peak_motion_score=2200)
        self.assertNotEqual(classification.summary, "Quick strike at the bowl")
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_two_gecko_sized_bowl_frames_are_a_catch(self) -> None:
        # Feeding-window global motion arms on two frames. A stationary
        # blob this size used to be "Small twitch" at 0.12.
        points = [
            point(0.0, 130, 190, motion_score=2228, zone="bowl", bowl_motion_pixels=1785),
            point(0.1, 132, 191, motion_score=2000, zone="bowl", bowl_motion_pixels=1785),
        ]
        before = classify_event(
            [point(item.timestamp, item.x, item.y, motion_score=item.motion_score, zone=item.zone) for item in points],
            feeding_window_active=True,
            peak_motion_score=2228,
        )
        after = classify_event(points, feeding_window_active=True, peak_motion_score=2228)
        self.assertLess(before.interest_score, 0.2)
        self.assertEqual(after.summary, "Quick strike at the bowl")
        self.assertGreaterEqual(after.interest_score, DEFAULT_KEEP_SCORE)

    def test_bowl_mass_under_the_catch_floor_is_not_a_strike(self) -> None:
        points = [
            point(i * 0.1, 144, 140, motion_score=420, zone="rock_hide", bowl_motion_pixels=40)
            for i in range(8)
        ]
        classification = classify_event(points, feeding_window_active=True, peak_motion_score=420)
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)
        self.assertNotEqual(classification.event_type, "feeding_likely")
        self.assertLess(40, SUBSTANTIAL_BOWL_PIXELS)

    def test_two_second_bowl_mass_is_still_a_brief_visit(self) -> None:
        points = [
            point(i * 0.1, 110 + i, 180, motion_score=1600, zone="bowl", bowl_motion_pixels=400)
            for i in range(21)
        ]
        classification = classify_event(points, feeding_window_active=True, peak_motion_score=1600)
        self.assertNotEqual(classification.summary, "Quick strike at the bowl")
        self.assertNotEqual(classification.summary, "Likely feeding at bowl")
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_sustained_bowl_mass_at_the_hide_mouth_is_a_feeding_session(self) -> None:
        # She can eat with her head in the bowl while the largest contour,
        # the body, stays at the moist-hide mouth for several seconds.
        bare = [point(i * 0.25, 144, 140, motion_score=800, zone="rock_hide") for i in range(16)]
        fed = [
            point(i * 0.25, 144, 140, motion_score=800, zone="rock_hide", bowl_motion_pixels=400)
            for i in range(16)
        ]
        before = classify_event(bare, feeding_window_active=True, peak_motion_score=800)
        after = classify_event(fed, feeding_window_active=True, peak_motion_score=800)
        self.assertNotEqual(before.event_type, "feeding_likely")
        self.assertLess(before.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(after.summary, "Likely feeding at bowl")
        self.assertGreaterEqual(after.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(after.retention_category, KEEP_VIDEO)

    def test_floor_crawl_bowl_spill_is_not_feeding(self) -> None:
        # 16 Nov 21:00-21:02. Her centroid stays on the open floor while part
        # of the body overlaps the bowl rect, and she dips into the bowl for
        # a fraction of a second. That is the crawl, not a feeding session.
        crawl = [
            point(
                i * 0.125,
                220,
                180,
                motion_score=3000,
                zone="open",
                bowl_motion_pixels=800,
            )
            for i in range(40)
        ]
        dip = [
            point(2.0, 140, 180, motion_score=600, zone="bowl", bowl_motion_pixels=500),
            point(2.4, 142, 182, motion_score=700, zone="bowl", bowl_motion_pixels=520),
        ]
        classification = classify_event(
            crawl + dip,
            feeding_window_active=True,
            peak_motion_score=3000,
        )
        self.assertNotEqual(classification.summary, "Likely feeding at bowl")
        self.assertNotEqual(classification.summary, "Quick strike at the bowl")
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(classification.retention_category, DISCARD)

    def test_bowl_session_is_not_diluted_by_the_approach_crawl(self) -> None:
        crawl = [point(i * 0.15, 30 + i * 2, 40, motion_score=900, zone="open") for i in range(30)]
        bowl = [point(10 + i * 0.2, 110, 180, motion_score=900, zone="bowl") for i in range(16)]
        before_shape = classify_event(crawl, feeding_window_active=True, peak_motion_score=900)
        classification = classify_event(crawl + bowl, feeding_window_active=True, peak_motion_score=900)
        self.assertLess(before_shape.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(classification.summary, "Likely feeding at bowl")
        self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(classification.retention_category, KEEP_VIDEO)

    def test_preroll_crawl_does_not_erase_a_later_hide_mouth_strike(self) -> None:
        crawl = [point(i * 0.5, 220, 80, motion_score=3000, zone="open") for i in range(8)]
        strike = [
            point(86.25, 148, 132, motion_score=528, zone="rock_hide"),
            point(90.88, 144, 139, motion_score=1408, zone="rock_hide"),
            point(91.00, 142, 143, motion_score=912, zone="rock_hide"),
            point(91.12, 145, 140, motion_score=832, zone="rock_hide"),
            point(91.25, 145, 147, motion_score=528, zone="rock_hide"),
            point(91.88, 145, 156, motion_score=208, zone="bowl"),
            point(100.0, 145, 170, motion_score=176, zone="bowl"),
        ]
        alone = classify_event(strike, feeding_window_active=True, peak_motion_score=1408)
        with_crawl = classify_event(crawl + strike, feeding_window_active=True, peak_motion_score=3000)
        self.assertEqual(alone.summary, "Quick strike at the bowl")
        self.assertEqual(with_crawl.summary, "Quick strike at the bowl")
        self.assertGreaterEqual(with_crawl.interest_score, DEFAULT_KEEP_SCORE)

    def test_two_hide_mouth_strikes_in_one_clip_are_kept(self) -> None:
        strike = [
            point(90.88, 144, 139, motion_score=1408, zone="rock_hide"),
            point(91.00, 142, 143, motion_score=912, zone="rock_hide"),
            point(91.12, 145, 140, motion_score=832, zone="rock_hide"),
            point(91.25, 145, 147, motion_score=528, zone="rock_hide"),
            point(91.88, 145, 156, motion_score=208, zone="bowl"),
        ]
        later = [
            point(item.timestamp + 10, item.x, item.y, motion_score=item.motion_score, zone=item.zone)
            for item in strike
        ]
        classification = classify_event(strike + later, feeding_window_active=True, peak_motion_score=1408)
        self.assertEqual(classification.summary, "Quick strike at the bowl")
        self.assertGreaterEqual(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_a_later_stay_is_not_hidden_by_a_shorter_one(self) -> None:
        early = [
            point(i * 0.25, 144, 140, motion_score=800, zone="rock_hide", bowl_motion_pixels=400)
            for i in range(13)
        ]
        later = [
            point(20 + i * 0.25, 144, 140, motion_score=800, zone="rock_hide", bowl_motion_pixels=400)
            for i in range(25)
        ]
        early_only = classify_event(early, feeding_window_active=True, peak_motion_score=800)
        both = classify_event(early + later, feeding_window_active=True, peak_motion_score=800)
        self.assertGreater(both.interest_score, early_only.interest_score)
        self.assertEqual(both.summary, "Likely feeding at bowl")
        with env(GECKO_KEEP_SCORE="0.90"):
            dropped = classify_event(early, feeding_window_active=True, peak_motion_score=800)
            kept = classify_event(early + later, feeding_window_active=True, peak_motion_score=800)
        self.assertNotEqual(dropped.retention_category, KEEP_VIDEO)
        self.assertEqual(kept.retention_category, KEEP_VIDEO)

    def test_empty_frames_between_bowl_hits_are_not_a_stay(self) -> None:
        samples: list[tuple[float, float]] = []
        points = []
        for index in range(12):
            stamp = index * 0.3
            samples.append((stamp, 400.0))
            samples.append((stamp + 0.1, 0.0))
            samples.append((stamp + 0.2, 0.0))
            points.append(
                point(stamp, 144, 140, motion_score=800, zone="rock_hide", bowl_motion_pixels=400)
            )
        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=800,
            bowl_samples=samples,
        )
        self.assertNotEqual(classification.summary, "Likely feeding at bowl")
        self.assertNotEqual(classification.summary, "Quick strike at the bowl")
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_broad_coverage_bowl_samples_are_not_a_strike(self) -> None:
        samples = [(0.0, 400.0, 0.10), (0.1, 400.0, 0.09)]
        classification = classify_event(
            [],
            feeding_window_active=True,
            peak_motion_score=8000,
            bowl_samples=samples,
        )
        self.assertNotEqual(classification.summary, "Quick strike at the bowl")
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)

    def test_a_rising_bowl_edge_is_not_a_catch(self) -> None:
        # The logged frame can be the third of 5px, 5px, 310px. Only 310
        # was measured. That one frame is not a burst.
        samples = [(0.0, 5.0), (0.1, 5.0), (0.2, 310.0)]
        points = [
            point(0.0, 144, 140, motion_score=200, zone="rock_hide", bowl_motion_pixels=5),
            point(0.1, 144, 140, motion_score=200, zone="rock_hide", bowl_motion_pixels=5),
            point(0.2, 144, 140, motion_score=200, zone="rock_hide", bowl_motion_pixels=310),
        ]
        classification = classify_event(
            points,
            feeding_window_active=True,
            peak_motion_score=200,
            bowl_samples=samples,
        )
        self.assertLess(classification.interest_score, DEFAULT_KEEP_SCORE)
        self.assertNotEqual(classification.retention_category, KEEP_VIDEO)

    def test_logged_trigger_mass_changes_the_keep_decision(self) -> None:
        # Nov 29 21:22, bowl=1280, was "Crawling around enclosure" at 0.22
        # because the centroid moved and the burst was shorter than the
        # old 4-point strike rule.
        before = classify_event(
            [
                point(0.0, 120, 190, motion_score=1504, zone="bowl"),
                point(0.1, 150, 170, motion_score=1400, zone="bowl"),
                point(0.2, 190, 150, motion_score=1200, zone="open"),
            ],
            feeding_window_active=True,
            peak_motion_score=1504,
        )
        after = score_logged_capture(trigger_bowl_pixels=1280, motion_score=1504)
        missed = score_logged_capture(trigger_bowl_pixels=195, motion_score=1494)
        self.assertEqual(before.summary, "Crawling around enclosure")
        self.assertGreater(before.interest_score, 0.20)
        self.assertLess(before.interest_score, 0.26)
        self.assertGreaterEqual(after.interest_score, DEFAULT_KEEP_SCORE)
        self.assertEqual(after.retention_category, KEEP_VIDEO)
        self.assertLess(missed.interest_score, DEFAULT_KEEP_SCORE)


if __name__ == "__main__":
    unittest.main()
