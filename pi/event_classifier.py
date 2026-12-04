from __future__ import annotations

import os
from dataclasses import dataclass
from math import hypot
from statistics import median


@dataclass(frozen=True)
class MotionTracePoint:
    timestamp: float
    x: float
    y: float
    motion_score: float
    coverage_fraction: float
    zone: str
    # Foreground pixels inside the bowl rect on this frame, in 320x240 units.
    # The centroid can sit on the body at the hide while the head is in the bowl.
    bowl_motion_pixels: float = 0.0


@dataclass(frozen=True)
class EventClassification:
    event_type: str
    summary: str
    source_zone: str | None
    target_zone: str | None
    retention_category: str
    interest_score: float

    @property
    def keep_video(self) -> bool:
        return self.retention_category == "keep_video"

    def as_payload(self) -> dict[str, str | float | None]:
        return {
            "eventType": self.event_type,
            "behaviorSummary": self.summary,
            "sourceZone": self.source_zone,
            "targetZone": self.target_zone,
            "retentionCategory": self.retention_category,
            "interestScore": round(self.interest_score, 3),
        }


FRAME_WIDTH = 320
FRAME_HEIGHT = 240

ZONE_RECTS = {
    "bowl": (0.27, 0.63, 0.50, 0.96),
    "dry_hide": (0.47, 0.12, 0.75, 0.38),
    "rock_hide": (0.20, 0.42, 0.48, 0.72),
}

KEEP_VIDEO = "keep_video"
SUMMARY_ONLY = "summary_only"
REVIEW = "review"
DISCARD = "discard"

# 0..1 interest score. Raise GECKO_KEEP_SCORE to keep fewer clips.
# A clip is uploaded only at/above the keep score. Between the summary score
# and the keep score we save a thumbnail without video. Below the summary
# score nothing is uploaded.
# 0.75 keeps a feeding session or a long localized crossing, and drops the
# brief bowl visits and partial crossings that cleared 0.58.
DEFAULT_KEEP_SCORE = 0.75
DEFAULT_SUMMARY_SCORE = 0.60

MAX_USEFUL_COVERAGE = 0.07
MIN_POINT_MOTION = 80
TELEPORT_PX = 90
FEEDING_MIN_DWELL_SECONDS = 3.0
FEEDING_MIN_POINTS = 12
EXCEPTIONAL_MIN_NET_PX = 200
# Gecko-sized bowl mass, in the Pi's 320x240 foreground pixels.
# On 16 Nov 2026 the bug-catch lunge changed 81–155 pixels in the bowl on a
# 160x120 frame (about 320–620px at 320x240) while the centroid stayed at the
# moist-hide mouth. The next journal counts below that, 195 and 192, were a
# hide entry and a long crawl. Flicker triggers are 4–30px and never qualify.
SUBSTANTIAL_BOWL_PIXELS = 250
BURST_MAX_SPAN_SECONDS = 0.8
BURST_MAX_GAP_SECONDS = 0.4
# Two samples is the feeding-window global trigger. Two centroid hits with no
# bowl mass are still not a catch; the mass threshold is what changed.
BURST_MIN_SAMPLES = 2


def zone_for_point(x: float, y: float) -> str:
    nx = x / FRAME_WIDTH
    ny = y / FRAME_HEIGHT

    for zone_name, (left, top, right, bottom) in ZONE_RECTS.items():
        if left <= nx <= right and top <= ny <= bottom:
            return zone_name

    return "open"


def keep_score_threshold() -> float:
    return _env_unit("GECKO_KEEP_SCORE", DEFAULT_KEEP_SCORE)


def summary_score_threshold() -> float:
    summary = _env_unit("GECKO_SUMMARY_SCORE", DEFAULT_SUMMARY_SCORE)
    return min(summary, keep_score_threshold())


def upload_plan(retention_category: str | None) -> str:
    if retention_category == KEEP_VIDEO:
        return KEEP_VIDEO
    if retention_category == DISCARD:
        return DISCARD
    return SUMMARY_ONLY


def classify_event(
    points: list[MotionTracePoint],
    *,
    feeding_window_active: bool,
    peak_motion_score: float,
    keep_score: float | None = None,
    summary_score: float | None = None,
    bowl_samples: list[tuple[float, ...]] | None = None,
) -> EventClassification:
    """Score a finished clip.

    ``bowl_samples`` is one entry per analyzed frame, including frames that
    never became a centroid point: ``(timestamp, bowl_foreground_pixels)``
    or ``(timestamp, bowl_foreground_pixels, coverage_fraction)``. Coverage
    above the lighting cutoff is ignored. Passing None derives samples from
    each point's ``bowl_motion_pixels``.
    """
    keep = keep_score_threshold() if keep_score is None else keep_score
    summary = summary_score_threshold() if summary_score is None else summary_score
    if summary > keep:
        summary = keep

    samples = list(bowl_samples) if bowl_samples is not None else _samples_from_points(points)
    start_hide = _start_hide(points) if points else None
    # Bowl mass is decided before the lighting shortcut. A head in the bowl
    # can be a small, fragmented contour, and those points fail the
    # motion-score floor that the lighting check treats as "no animal".
    bowl_hit = _classify_bowl_mass(
        samples,
        points,
        feeding_window_active=feeding_window_active,
        peak=peak_motion_score,
        start_hide=start_hide,
    )
    if bowl_hit is not None:
        event_type, bowl_summary, score, source_zone = bowl_hit
        return _result(
            event_type=event_type,
            summary=bowl_summary,
            source_zone=source_zone,
            target_zone="bowl",
            score=score,
            wants_video=True,
            keep_score=keep,
            summary_score=summary,
        )

    if not points:
        return _result(
            event_type="unknown",
            summary="Motion detected",
            source_zone=None,
            target_zone=None,
            score=0.04,
            wants_video=False,
            keep_score=keep,
            summary_score=summary,
        )

    localized = [
        point
        for point in points
        if point.coverage_fraction <= MAX_USEFUL_COVERAGE and point.motion_score >= MIN_POINT_MOTION
    ]
    lighting_dominated = len(localized) < 8 and (
        len(localized) / len(points) < 0.4 or len(localized) == 0
    )
    if lighting_dominated:
        return _result(
            event_type="unknown",
            summary="Lighting change",
            source_zone=points[0].zone,
            target_zone=points[-1].zone,
            score=0.05,
            wants_video=False,
            keep_score=keep,
            summary_score=summary,
        )

    tracked = _smooth_points(localized)
    features = _features(tracked, peak_motion_score)
    start_hide = _start_hide(tracked)

    feeding = _feeding_score(
        tracked,
        features,
        feeding_window_active=feeding_window_active,
        start_hide=start_hide,
    )
    if feeding is not None:
        return _result(
            event_type="feeding_likely",
            summary="Likely feeding at bowl",
            source_zone=start_hide,
            target_zone="bowl",
            score=feeding,
            wants_video=True,
            keep_score=keep,
            summary_score=summary,
        )

    # A bug catch is a short, gecko-sized burst at the bowl. It does not last
    # long enough to be a feeding session, and the net movement can be tiny
    # because she strikes and stays. Earlier crawling in the pre-roll does
    # not cancel it. Bowl-pixel flicker stays under SUBSTANTIAL_BOWL_PIXELS
    # and never qualifies.
    if _is_bowl_strike(tracked) or _is_hide_mouth_strike(tracked):
        return _result(
            event_type="feeding_likely",
            summary="Quick strike at the bowl",
            source_zone=start_hide or "rock_hide",
            target_zone="bowl",
            score=0.82,
            wants_video=True,
            keep_score=keep,
            summary_score=summary,
        )

    if _is_emergence(tracked, features, start_hide):
        return _result(
            event_type="emergence",
            summary=f"Emerged from {_zone_label(start_hide or 'hide')}",
            source_zone=start_hide,
            target_zone=features["last_zone"],
            score=_emergence_score(features, feeding_window_active),
            wants_video=True,
            keep_score=keep,
            summary_score=summary,
        )

    if _is_exceptional(features):
        return _result(
            event_type="roaming",
            summary="Sustained movement across the enclosure",
            source_zone=features["first_zone"],
            target_zone=features["last_zone"],
            score=_exceptional_score(features),
            wants_video=True,
            keep_score=keep,
            summary_score=summary,
        )

    if _is_hide_entry(features, "dry_hide"):
        return _result(
            event_type="hide_entry_dry",
            summary="Entered dry hide",
            source_zone=features["first_zone"],
            target_zone="dry_hide",
            score=_hide_entry_score(features),
            wants_video=False,
            keep_score=keep,
            summary_score=summary,
        )

    if _is_hide_entry(features, "rock_hide"):
        return _result(
            event_type="hide_entry_rock",
            summary="Entered rock hide",
            source_zone=features["first_zone"],
            target_zone="rock_hide",
            score=_hide_entry_score(features),
            wants_video=False,
            keep_score=keep,
            summary_score=summary,
        )

    if _is_trivial(features):
        return _result(
            event_type="unknown",
            summary="Small twitch",
            source_zone=features["first_zone"],
            target_zone=features["last_zone"],
            score=0.12,
            wants_video=False,
            keep_score=keep,
            summary_score=summary,
        )

    return _result(
        event_type="roaming",
        summary="Crawling around enclosure",
        source_zone=features["first_zone"],
        target_zone=features["last_zone"],
        score=_routine_score(features),
        wants_video=False,
        keep_score=keep,
        summary_score=summary,
    )


def trace_from_gray_frames(
    frames: list[bytes],
    *,
    width: int,
    height: int,
    fps: float,
    step: int = 1,
    diff_threshold: int = 24,
) -> tuple[list[MotionTracePoint], float]:
    """Build a motion trace from grayscale frames. Returns points and peak score."""
    if width <= 0 or height <= 0 or fps <= 0 or step <= 0:
        return [], 0.0

    points: list[MotionTracePoint] = []
    previous: bytes | None = None
    peak = 0.0
    scale_x = FRAME_WIDTH / width
    scale_y = FRAME_HEIGHT / height
    sample_area = step * step
    score_scale = sample_area * scale_x * scale_y

    for index, frame in enumerate(frames):
        if len(frame) < width * height:
            continue
        if previous is None:
            previous = frame
            continue

        bowl_left, bowl_top, bowl_right, bowl_bottom = ZONE_RECTS["bowl"]
        count = 0
        bowl_count = 0
        sum_x = 0.0
        sum_y = 0.0
        for y in range(0, height, step):
            row = y * width
            for x in range(0, width, step):
                if abs(frame[row + x] - previous[row + x]) <= diff_threshold:
                    continue
                count += 1
                sum_x += x
                sum_y += y
                if (
                    bowl_left * width <= x <= bowl_right * width
                    and bowl_top * height <= y <= bowl_bottom * height
                ):
                    bowl_count += 1

        previous = frame
        if count == 0:
            continue

        coverage = (count * sample_area) / (width * height)
        motion_score = count * score_scale
        bowl_pixels = bowl_count * score_scale
        peak = max(peak, motion_score)
        if motion_score < MIN_POINT_MOTION and bowl_pixels < SUBSTANTIAL_BOWL_PIXELS:
            continue

        centroid_x = (sum_x / count) * scale_x
        centroid_y = (sum_y / count) * scale_y
        points.append(
            MotionTracePoint(
                timestamp=index / fps,
                x=centroid_x,
                y=centroid_y,
                motion_score=motion_score,
                coverage_fraction=coverage,
                zone=zone_for_point(centroid_x, centroid_y),
                bowl_motion_pixels=bowl_pixels,
            )
        )

    return points, peak


def _result(
    *,
    event_type: str,
    summary: str,
    source_zone: str | None,
    target_zone: str | None,
    score: float,
    wants_video: bool,
    keep_score: float,
    summary_score: float,
) -> EventClassification:
    bounded = max(0.0, min(1.0, score))
    if wants_video and bounded >= keep_score:
        retention = KEEP_VIDEO
    elif bounded >= summary_score:
        retention = SUMMARY_ONLY
    else:
        retention = DISCARD

    return EventClassification(
        event_type=event_type,
        summary=summary,
        source_zone=source_zone,
        target_zone=target_zone,
        retention_category=retention,
        interest_score=bounded,
    )


def _smooth_points(points: list[MotionTracePoint]) -> list[MotionTracePoint]:
    if len(points) < 3:
        return list(points)

    kept = [points[0]]
    for index in range(1, len(points) - 1):
        current = points[index]
        previous = kept[-1]
        nxt = points[index + 1]
        jump = hypot(current.x - previous.x, current.y - previous.y)
        return_distance = hypot(nxt.x - previous.x, nxt.y - previous.y)
        if jump > TELEPORT_PX and return_distance + 15 < jump:
            continue
        kept.append(current)
    kept.append(points[-1])
    return kept


def _features(points: list[MotionTracePoint], peak_motion_score: float) -> dict[str, float | str | None]:
    path = _travel_distance(points)
    net = hypot(points[-1].x - points[0].x, points[-1].y - points[0].y)
    span = max(0.0, points[-1].timestamp - points[0].timestamp)
    efficiency = net / path if path > 1 else 0.0
    coverages = [point.coverage_fraction for point in points]
    peak = max([peak_motion_score, *(point.motion_score for point in points)])
    return {
        "count": float(len(points)),
        "path": path,
        "net": net,
        "span": span,
        "efficiency": efficiency,
        "median_coverage": float(median(coverages)) if coverages else 1.0,
        "peak": peak,
        "bowl_dwell": _dwell_seconds(points, "bowl"),
        "bowl_points": float(sum(point.zone == "bowl" for point in points)),
        "first_zone": points[0].zone,
        "last_zone": _dominant_zone(points[-4:]),
    }


def _feeding_score(
    points: list[MotionTracePoint],
    features: dict[str, float | str | None],
    *,
    feeding_window_active: bool,
    start_hide: str | None,
) -> float | None:
    # Score each stay at the bowl on its own. A crawl in the 60s pre-roll
    # used to drop the bowl fraction of the whole clip under 0.50, so a real
    # 3s session was labeled as ordinary crawling and capped at 0.26.
    best: float | None = None
    for episode in _point_runs([point for point in points if point.zone == "bowl"], 1.5):
        if len(episode) < FEEDING_MIN_POINTS:
            continue
        dwell = _dwell_seconds(episode, "bowl")
        if dwell < FEEDING_MIN_DWELL_SECONDS:
            continue
        coverages = [point.coverage_fraction for point in episode]
        if coverages and float(median(coverages)) > 0.055:
            continue
        score = _session_score(
            dwell,
            feeding_window_active=feeding_window_active,
            peak=float(features["peak"]),
            start_hide=start_hide,
        )
        best = score if best is None else max(best, score)
    return best


def _session_score(
    dwell: float,
    *,
    feeding_window_active: bool,
    peak: float,
    start_hide: str | None,
) -> float:
    # A 3s bowl session during the feeding window clears the default keep
    # score. The episode is entirely at the bowl, which is the old +0.04
    # for a stay that was at least 70% bowl. Anything shorter never reaches
    # this function.
    score = 0.66 + min(0.18, max(0.0, dwell - FEEDING_MIN_DWELL_SECONDS) / 12)
    score += 0.04
    if feeding_window_active:
        score += 0.08
    if peak >= 2500:
        score += 0.04
    if start_hide is not None:
        score += 0.04
    return min(score, 1.0)


def _samples_from_points(points: list[MotionTracePoint]) -> list[tuple[float, float, float]]:
    return [
        (point.timestamp, point.bowl_motion_pixels, point.coverage_fraction)
        for point in points
        if point.bowl_motion_pixels > 0 and point.coverage_fraction <= MAX_USEFUL_COVERAGE
    ]


def _iter_samples(
    samples: list[tuple[float, ...]],
) -> list[tuple[float, float, float | None]]:
    parsed: list[tuple[float, float, float | None]] = []
    for sample in samples:
        coverage = float(sample[2]) if len(sample) > 2 else None
        parsed.append((float(sample[0]), float(sample[1]), coverage))
    return parsed


def _sample_is_substantial(pixels: float, coverage: float | None) -> bool:
    if pixels < SUBSTANTIAL_BOWL_PIXELS:
        return False
    # Unknown coverage is a centroid point that was already filtered.
    # A carried coverage above the lighting cutoff is a broad change.
    return coverage is None or coverage <= MAX_USEFUL_COVERAGE


# Bowl pixels count only when the animal is at the bowl or the moist-hide
# mouth. A floor crawl's centroid stays in the open while part of the body
# overlaps the bowl rect; that spill is not a feeding session.
_BOWL_MASS_ZONES = frozenset({"bowl", "rock_hide"})


def _classify_bowl_mass(
    samples: list[tuple[float, ...]],
    points: list[MotionTracePoint],
    *,
    feeding_window_active: bool,
    peak: float,
    start_hide: str | None,
) -> tuple[str, str, float, str | None] | None:
    """Classify gecko-sized bowl mass that the centroid never entered.

    Returns event type, summary, score, and source zone. When several
    stays qualify, the highest score wins. An earlier 3s stay must not
    hide a later longer one.
    """
    parsed = _iter_samples(samples)
    high = _bowl_mass_times(points, parsed)
    if len(high) < BURST_MIN_SAMPLES:
        return None

    best_feeding: tuple[str, str, float, str | None] | None = None
    for run in _mass_runs(high, parsed, 1.5):
        if len(run) < FEEDING_MIN_POINTS:
            continue
        dwell = _timestamp_dwell(run, 1.5)
        if dwell < FEEDING_MIN_DWELL_SECONDS:
            continue
        score = _session_score(
            dwell,
            feeding_window_active=feeding_window_active,
            peak=peak,
            start_hide=start_hide,
        )
        if best_feeding is None or score > best_feeding[2]:
            best_feeding = ("feeding_likely", "Likely feeding at bowl", score, start_hide)
    if best_feeding is not None:
        return best_feeding

    for run in _mass_runs(high, parsed, BURST_MAX_GAP_SECONDS):
        if len(run) < BURST_MIN_SAMPLES:
            continue
        if run[-1] - run[0] > BURST_MAX_SPAN_SECONDS + 1e-6:
            continue
        # A half-second dip into the bowl in the middle of a floor crawl
        # is the same animal still crawling. The 16 Nov catch has no
        # open-floor motion beside it.
        if _open_crawl_beside(points, run[0], run[-1]):
            continue
        return (
            "feeding_likely",
            "Quick strike at the bowl",
            0.82,
            start_hide or "rock_hide",
        )
    return None


def _bowl_mass_times(
    points: list[MotionTracePoint],
    samples: list[tuple[float, float, float | None]],
) -> list[float]:
    times = []
    for stamp, pixels, coverage in samples:
        if not _sample_is_substantial(pixels, coverage):
            continue
        zone = _centroid_zone_near(points, stamp)
        # No centroid at all: a fragmented head in the bowl, with no body
        # blob to steal the zone. An open-floor centroid means the pixels
        # are spill from a crawl.
        if zone is None or zone in _BOWL_MASS_ZONES:
            times.append(stamp)
    return sorted(times)


def _mass_runs(
    high: list[float],
    samples: list[tuple[float, float, float | None]],
    max_gap: float,
) -> list[list[float]]:
    """Group high samples, but do not bridge a frame we know was empty.

    Sparse traces have no sample between two hits, and a short gap there
    can still be one stay. An explicit below-threshold sample between them
    means the bowl was empty, so the hits are separate.
    """
    if not high:
        return []
    runs = [[high[0]]]
    for stamp in high[1:]:
        previous = runs[-1][-1]
        if stamp - previous <= max_gap and not _empty_sample_between(samples, previous, stamp):
            runs[-1].append(stamp)
        else:
            runs.append([stamp])
    return runs


def _empty_sample_between(
    samples: list[tuple[float, float, float | None]],
    start: float,
    end: float,
) -> bool:
    return any(
        start < stamp < end and not _sample_is_substantial(pixels, coverage)
        for stamp, pixels, coverage in samples
    )


def _centroid_zone_near(points: list[MotionTracePoint], stamp: float) -> str | None:
    if not points:
        return None
    best_delta = min(abs(point.timestamp - stamp) for point in points)
    if best_delta > 0.15:
        return None
    nearest = [
        point
        for point in points
        if abs(abs(point.timestamp - stamp) - best_delta) < 1e-6
    ]
    for zone in ("bowl", "rock_hide"):
        if any(point.zone == zone for point in nearest):
            return zone
    return nearest[0].zone


def _open_crawl_beside(
    points: list[MotionTracePoint],
    burst_start: float,
    burst_end: float,
) -> bool:
    for point in points:
        if point.zone != "open" or point.motion_score < 500:
            continue
        if point.coverage_fraction > MAX_USEFUL_COVERAGE:
            continue
        if burst_start - 4 <= point.timestamp <= burst_end + 4:
            return True
    return False


def score_logged_capture(
    *,
    trigger_bowl_pixels: float,
    motion_score: float,
    feeding_window_active: bool = True,
) -> EventClassification:
    """What-if score for one discarded capture from the Pi journal.

    The clip file is gone. The journal stored the bowl pixel count on the
    trigger frame only. The bowl trigger completes when three frames are
    above 4 pixels, and the global trigger does not require bowl mass at
    all, so the earlier frames may have been flicker (5, 5, then 310).
    This rebuilds three samples at the logged count. That is the burst
    the clip would be if every frame had matched the logged one. It is
    not a measurement of those frames. One high frame does not keep a clip.
    The centroid is left at the moist hide. A smaller logged count is the
    flicker and ordinary crawling the centroid scorer already discarded.
    """
    if trigger_bowl_pixels < SUBSTANTIAL_BOWL_PIXELS:
        return classify_event(
            [],
            feeding_window_active=feeding_window_active,
            peak_motion_score=motion_score,
        )

    samples = [(index * 0.1, float(trigger_bowl_pixels)) for index in range(3)]
    points = [
        MotionTracePoint(
            timestamp=index * 0.1,
            x=144,
            y=140,
            motion_score=float(motion_score),
            coverage_fraction=0.02,
            zone="rock_hide",
            bowl_motion_pixels=float(trigger_bowl_pixels),
        )
        for index in range(3)
    ]
    return classify_event(
        points,
        feeding_window_active=feeding_window_active,
        peak_motion_score=float(motion_score),
        bowl_samples=samples,
    )


def _point_runs(points: list[MotionTracePoint], max_gap: float) -> list[list[MotionTracePoint]]:
    ordered = sorted(points, key=lambda point: point.timestamp)
    if not ordered:
        return []
    runs = [[ordered[0]]]
    for point in ordered[1:]:
        if point.timestamp - runs[-1][-1].timestamp <= max_gap:
            runs[-1].append(point)
        else:
            runs.append([point])
    return runs


def _timestamp_dwell(stamps: list[float], max_gap: float) -> float:
    total = 0.0
    for previous, stamp in zip(stamps, stamps[1:]):
        delta = stamp - previous
        if 0 < delta <= max_gap:
            total += delta
    return total


def _is_bowl_strike(points: list[MotionTracePoint]) -> bool:
    if len(points) < 4:
        return False

    peak = max(point.motion_score for point in points)
    if peak < 500:
        return False

    hot_floor = max(500.0, peak * 0.6)
    hot = [
        point
        for point in points
        if point.motion_score >= hot_floor and point.coverage_fraction <= 0.04
    ]
    # A second strike, or a strike after the approach crawl, used to be
    # merged into one span and rejected because the whole clip was longer
    # than 0.8s. Each isolated burst is judged on its own. A continuous
    # visit longer than that is still not a strike.
    for run in _point_runs(hot, 0.35):
        if len(run) < 4:
            continue
        if run[-1].timestamp - run[0].timestamp > BURST_MAX_SPAN_SECONDS:
            continue
        bowl_hits = sum(point.zone == "bowl" for point in run)
        if bowl_hits < 4 or bowl_hits / len(run) < 0.75:
            continue
        if float(median(point.coverage_fraction for point in run)) > 0.035:
            continue
        return True
    return False


def _is_hide_mouth_strike(points: list[MotionTracePoint]) -> bool:
    """Lunge from the moist-hide mouth onto the bowl.

    On 16 Nov 2026 the bug catch was a half-second burst at the rock-hide
    entrance (the body), then the head touched the bowl. The centroid never
    sat inside the bowl rect, and the scores were far below a floor crawl.
    The burst does not have to be the loudest motion in the clip. Approach
    crawling in the pre-roll is a different episode.
    """
    if len(points) < 4:
        return False

    candidates = [
        point
        for point in points
        if point.motion_score >= 800 and point.coverage_fraction <= 0.03 and point.zone == "rock_hide"
    ]
    candidates.sort(key=lambda point: point.motion_score, reverse=True)
    tried: list[float] = []
    for peak_point in candidates:
        if any(abs(peak_point.timestamp - seen) <= 0.6 for seen in tried):
            continue
        tried.append(peak_point.timestamp)
        if _hide_mouth_cluster(points, peak_point):
            return True
    return False


def _hide_mouth_cluster(points: list[MotionTracePoint], peak_point: MotionTracePoint) -> bool:
    peak = peak_point.motion_score
    cluster = [
        point
        for point in points
        if abs(point.timestamp - peak_point.timestamp) <= 0.6
        and point.motion_score >= peak * 0.35
        and point.coverage_fraction <= 0.03
    ]
    if len(cluster) < 3:
        return False
    cluster.sort(key=lambda point: point.timestamp)
    if cluster[-1].timestamp - cluster[0].timestamp > 1.0:
        return False
    hide_hits = sum(point.zone == "rock_hide" for point in cluster)
    if hide_hits / len(cluster) < 0.6:
        return False

    reached_bowl = any(
        point.zone == "bowl" and 0 <= point.timestamp - cluster[-1].timestamp <= 1.5
        for point in points
    ) or any(point.bowl_motion_pixels >= SUBSTANTIAL_BOWL_PIXELS for point in cluster)
    if not reached_bowl:
        return False

    # Motion beside the lunge means she was already crawling through the
    # mouth. Motion a minute earlier, in the pre-roll, does not.
    burst_start = cluster[0].timestamp
    burst_end = cluster[-1].timestamp
    near = [
        point.motion_score
        for point in points
        if burst_start - 4 <= point.timestamp <= burst_end + 4
        and not (
            burst_start <= point.timestamp <= burst_end + 1.5
            and (
                point.zone in {"rock_hide", "bowl"}
                or point.bowl_motion_pixels >= SUBSTANTIAL_BOWL_PIXELS
            )
        )
    ]
    if near and max(near) >= peak * 0.7:
        return False
    return True


def _is_emergence(
    points: list[MotionTracePoint],
    features: dict[str, float | str | None],
    start_hide: str | None,
) -> bool:
    if start_hide is None:
        return False
    if features["last_zone"] == start_hide:
        return False
    if float(features["net"]) < 100 or float(features["efficiency"]) < 0.45:
        return False
    if float(features["span"]) < 1.5 or int(features["count"]) < 8:
        return False
    if float(features["median_coverage"]) > 0.045:
        return False

    outside = [
        point
        for point in points
        if point.zone != start_hide and point.timestamp >= points[0].timestamp + 0.4
    ]
    return len(outside) >= 4


def _emergence_score(features: dict[str, float | str | None], feeding_window_active: bool) -> float:
    net = float(features["net"])
    score = 0.62 + min(0.22, max(0.0, net - 100) / 350)
    if feeding_window_active:
        score += 0.06
    if float(features["efficiency"]) >= 0.55:
        score += 0.04
    return min(score, 1.0)


def _is_exceptional(features: dict[str, float | str | None]) -> bool:
    return (
        float(features["net"]) >= EXCEPTIONAL_MIN_NET_PX
        and float(features["efficiency"]) >= 0.60
        and float(features["span"]) >= 2.0
        and float(features["median_coverage"]) <= 0.04
        and int(features["count"]) >= 12
        and float(features["peak"]) >= 1500
    )


def _exceptional_score(features: dict[str, float | str | None]) -> float:
    net = float(features["net"])
    score = 0.72 + min(0.20, max(0.0, net - EXCEPTIONAL_MIN_NET_PX) / 400)
    if float(features["peak"]) >= 3500:
        score += 0.04
    return min(score, 1.0)


def _is_hide_entry(features: dict[str, float | str | None], zone: str) -> bool:
    return (
        features["last_zone"] == zone
        and features["first_zone"] != zone
        and float(features["net"]) >= 40
        and int(features["count"]) >= 4
    )


def _hide_entry_score(features: dict[str, float | str | None]) -> float:
    return min(0.28, 0.10 + min(0.10, float(features["net"]) / 800))


def _is_trivial(features: dict[str, float | str | None]) -> bool:
    net = float(features["net"])
    path = float(features["path"])
    if net >= 32:
        return False
    if path <= 1:
        return True
    return net / path < 0.4 or path < 80


def _routine_score(features: dict[str, float | str | None]) -> float:
    score = 0.12 + min(0.10, float(features["net"]) / 800)
    if float(features["span"]) >= 3 and float(features["net"]) >= 60:
        score += 0.04
    return min(score, 0.32)


def _start_hide(points: list[MotionTracePoint]) -> str | None:
    if not points:
        return None
    early_cutoff = points[0].timestamp + 1.0
    early = [point for point in points if point.timestamp <= early_cutoff] or points[:8]
    counts: dict[str, int] = {}
    for point in early:
        if point.zone in {"dry_hide", "rock_hide"}:
            counts[point.zone] = counts.get(point.zone, 0) + 1
    if not counts:
        return None
    zone = max(counts, key=counts.get)
    if counts[zone] < 3:
        return None
    return zone


def _dwell_seconds(points: list[MotionTracePoint], zone: str) -> float:
    zone_points = [point for point in points if point.zone == zone]
    if len(zone_points) < 2:
        return 0.0

    total = 0.0
    for previous, point in zip(zone_points, zone_points[1:]):
        delta = point.timestamp - previous.timestamp
        if 0 < delta <= 1.5:
            total += delta
    return total


def _dominant_zone(points: list[MotionTracePoint]) -> str:
    counts: dict[str, int] = {}
    for point in points:
        counts[point.zone] = counts.get(point.zone, 0) + 1
    return max(counts, key=counts.get)


def _travel_distance(points: list[MotionTracePoint]) -> float:
    total = 0.0
    previous = points[0]
    for point in points[1:]:
        total += hypot(point.x - previous.x, point.y - previous.y)
        previous = point
    return total


def _zone_label(zone: str) -> str:
    if zone == "dry_hide":
        return "dry hide"
    if zone == "rock_hide":
        return "rock hide"
    if zone == "bowl":
        return "feeding bowl"
    return "hide"


def _env_unit(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value < 0 or value > 1:
        return default
    return value
