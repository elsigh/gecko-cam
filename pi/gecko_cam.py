#!/usr/bin/env python3
"""
gecko_cam.py — Main Pi daemon for Gecko Cam.

Runs picamera2 with dual outputs:
  - main (1280x720) → FFmpeg → HLS segments in /tmp/hls/
  - lores (320x240, YUV420) → OpenCV MOG2 motion detection

On motion: flushes CircularOutput ring buffer (60s pre) then keeps recording
while motion continues, up to MAX_CLIP_SECONDS. Clip ends after POST_MOTION_HOLD
seconds of inactivity.

Clip capture is focused on the 20:00-23:00 Pacific feeding window. The live HLS
stream remains available all day, while motion analysis only starts shortly
before the feeding window so the background model is ready at 20:00. A capture
is uploaded only when its interest score clears GECKO_KEEP_SCORE; lighting
changes, twitches, and routine crawling are discarded or saved as a thumbnail.

Filters out heat-lamp thermostat false positives via two guards:
  1. Brightness-delta: skips any frame where mean Y channel deviates from
     its rolling EMA by >5 (0-255 scale) — catches lamp on/off transitions.
  2. Coverage fraction: skips any frame where >12% of pixels are flagged as
     foreground — a global light change hits the whole frame; gecko movement is local.
  Requires sustained motion before triggering.
"""

import logging
import os
import signal
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import numpy as np

import cv2
from libcamera import Transform
from picamera2 import Picamera2
from picamera2.encoders import H264Encoder
from picamera2.outputs import CircularOutput, FfmpegOutput

import requests
from capture_schedule import is_pacific_time_window
from event_classifier import MotionTracePoint, ZONE_RECTS, classify_event, zone_for_point
from motion_trigger import (
    BOWL_ACTIVITY_TRIGGER,
    GLOBAL_MOTION_TRIGGER,
    choose_trigger_reason,
    foreground_percent,
)
from upload_event import upload_event

# ── Configuration ──────────────────────────────────────────────────────────────
HLS_DIR = Path("/tmp/hls")
CLIPS_DIR = Path("/tmp/clips")
HLS_SEGMENT_TIME = 2         # seconds per HLS segment
HLS_LIST_SIZE = 10           # segments kept in playlist
MOTION_THRESHOLD = 2000      # revert closer to the prior tuning to avoid light-change captures
COOLDOWN_SECONDS = 10        # restore a less aggressive gap between clips
WARMUP_FRAMES = 60           # frames to feed MOG2 before arming motion detection
POST_MOTION_HOLD = 8         # restore the earlier tail length after motion stops
MIN_CLIP_SECONDS = 30        # don't end a capture early just because motion paused briefly
MAX_CLIP_SECONDS = 45        # still bounded, but lets interesting events run past 30s
RING_BUFFER_SECONDS = 60     # long enough to include approach and strike before delayed motion
FPS = 30
KEYFRAME_INTERVAL_FRAMES = 15  # 0.5s GOP so CircularOutput pre-roll starts close to the trigger
POLL_INTERVAL = 0.1          # motion detection poll interval (seconds)
CAMERA_ROTATION = 180        # upright source feed so browser/native controls stay upright
TRACE_HISTORY_SECONDS = 60   # matches the pre-roll window we use for behavior labeling
TRACE_MIN_CONTOUR_AREA = 80
FEEDING_WINDOW_MIN_CLIP_SECONDS = 45
FEEDING_WINDOW_MAX_CLIP_SECONDS = 120
BOWL_ACTIVITY_MOTION_PIXELS = 4
BOWL_ACTIVITY_SUSTAINED_FRAMES = 3  # 0.3s at the 10Hz analysis cadence
BOWL_ACTIVITY_COOLDOWN_SECONDS = 180
BOWL_ACTIVITY_MIN_CLIP_SECONDS = 60
BOWL_ACTIVITY_MAX_CLIP_SECONDS = 120

# Reduce false positives from lighting (heat-lamp thermostat cycling at 90°F)
SUSTAINED_MOTION_FRAMES = 4   # require motion for N consecutive frames (~0.13s)
FEEDING_WINDOW_START_HOUR = 20
FEEDING_WINDOW_START_MINUTE = 0
FEEDING_WINDOW_END_HOUR = 23
FEEDING_WINDOW_END_MINUTE = 0
FEEDING_WINDOW_MOTION_THRESHOLD = 1400
FEEDING_WINDOW_SUSTAINED_MOTION_FRAMES = 2
ANALYSIS_WARMUP_START_HOUR = 19
ANALYSIS_WARMUP_START_MINUTE = 55
CLIP_RECORDING_DISABLED_START_HOUR = 23
CLIP_RECORDING_DISABLED_START_MINUTE = 0
CLIP_RECORDING_DISABLED_END_HOUR = 20
CLIP_RECORDING_DISABLED_END_MINUTE = 0
# If total motion pixels exceed this fraction of the frame it's almost certainly
# a global lighting change (lamp on/off), not the gecko.
MAX_COVERAGE_FRACTION = 0.12  # reject frame if >12% of pixels are "motion"
# If mean frame brightness (Y channel, 0-255) changes by more than this between
# the current frame and the rolling average, skip — it's a lighting transition.
BRIGHTNESS_DELTA_THRESHOLD = 5
# Large brightness jump (IR mode switch or dramatic lighting change) — reset
# the background model and snap the EMA rather than waiting for slow convergence.
BRIGHTNESS_MODE_SWITCH_THRESHOLD = 20
# After a mode switch, ignore new captures briefly while the scene settles.
BRIGHTNESS_RECOVERY_SECONDS = 8
# Large lighting transitions can span several consecutive frames; only hard-reset
# the background model once per transition instead of on every bright frame.
BRIGHTNESS_MODE_SWITCH_RESET_COOLDOWN_SECONDS = 8
# Reject starting a new capture if whole-frame brightness has drifted too much
# over the recent window; this catches slow enclosure light shifts that still
# look like "motion" to MOG2 but do not resemble MauMau moving.
BRIGHTNESS_DRIFT_WINDOW_SECONDS = 12
MAX_TRIGGER_BRIGHTNESS_RANGE = 2.2
# Some real feeding/walking events happen during mild enclosure-wide brightness
# drift. Let localized, gecko-sized motion punch through the drift guard instead
# of waiting for the brightness window to settle completely.
LOCALIZED_DRIFT_OVERRIDE_MAX_BRIGHTNESS_RANGE = 4.2
LOCALIZED_DRIFT_OVERRIDE_MAX_COVERAGE_FRACTION = 0.04
LOCALIZED_DRIFT_OVERRIDE_MIN_MOTION_SCORE = 2100
LOCALIZED_DRIFT_OVERRIDE_MAX_RECENT_FILTER_BLOCKS = 1
# If every frame has been filtered out for this long (e.g. stuck in IR transition),
# auto-reset the background model so detection recovers without a manual restart.
FILTER_STALL_RESET_SECONDS = 300  # 5 minutes
# Log a warning at most this often when filters are continuously blocking.
FILTER_STALL_WARN_INTERVAL = 60   # 1 minute
MOTION_SUMMARY_INTERVAL_SECONDS = 60
NEAR_THRESHOLD_RATIO = 0.6
NOISY_WINDOW_SECONDS = 60
NOISY_WINDOW_BRIGHTNESS_BLOCKS = 8
NOISY_WINDOW_COVERAGE_BLOCKS = 2
NOISY_WINDOW_MAX_START_COVERAGE_FRACTION = 0.025
CAPTURE_START_MAX_COVERAGE_FRACTION = 0.08
SKIP_RETRY_COOLDOWN_SECONDS = 2

LORES_W, LORES_H = 320, 240
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("gecko_cam")
remote_log_cooldowns: dict[str, float] = {}


@dataclass(frozen=True)
class DetectionProfile:
    name: str
    motion_threshold: float
    sustained_motion_frames: int


@dataclass(frozen=True)
class CapturePolicy:
    name: str
    min_clip_seconds: int
    max_clip_seconds: int


DEFAULT_DETECTION_PROFILE = DetectionProfile(
    name="default",
    motion_threshold=MOTION_THRESHOLD,
    sustained_motion_frames=SUSTAINED_MOTION_FRAMES,
)

FEEDING_DETECTION_PROFILE = DetectionProfile(
    name="feeding_window",
    motion_threshold=FEEDING_WINDOW_MOTION_THRESHOLD,
    sustained_motion_frames=FEEDING_WINDOW_SUSTAINED_MOTION_FRAMES,
)

DEFAULT_CAPTURE_POLICY = CapturePolicy(
    name="default",
    min_clip_seconds=MIN_CLIP_SECONDS,
    max_clip_seconds=MAX_CLIP_SECONDS,
)

FEEDING_CAPTURE_POLICY = CapturePolicy(
    name="feeding_window",
    min_clip_seconds=FEEDING_WINDOW_MIN_CLIP_SECONDS,
    max_clip_seconds=FEEDING_WINDOW_MAX_CLIP_SECONDS,
)

BOWL_CAPTURE_POLICY = CapturePolicy(
    name="bowl_activity",
    min_clip_seconds=BOWL_ACTIVITY_MIN_CLIP_SECONDS,
    max_clip_seconds=BOWL_ACTIVITY_MAX_CLIP_SECONDS,
)


def _is_feeding_window(now: float) -> bool:
    return is_pacific_time_window(
        now,
        FEEDING_WINDOW_START_HOUR,
        FEEDING_WINDOW_START_MINUTE,
        FEEDING_WINDOW_END_HOUR,
        FEEDING_WINDOW_END_MINUTE,
    )


def _clip_recording_disabled(now: float) -> bool:
    return is_pacific_time_window(
        now,
        CLIP_RECORDING_DISABLED_START_HOUR,
        CLIP_RECORDING_DISABLED_START_MINUTE,
        CLIP_RECORDING_DISABLED_END_HOUR,
        CLIP_RECORDING_DISABLED_END_MINUTE,
    )


def _motion_analysis_active(now: float) -> bool:
    return is_pacific_time_window(
        now,
        ANALYSIS_WARMUP_START_HOUR,
        ANALYSIS_WARMUP_START_MINUTE,
        FEEDING_WINDOW_END_HOUR,
        FEEDING_WINDOW_END_MINUTE,
    )


def _detection_profile_for(now: float) -> DetectionProfile:
    if _is_feeding_window(now):
        return FEEDING_DETECTION_PROFILE
    return DEFAULT_DETECTION_PROFILE


def _capture_policy_for(now: float) -> CapturePolicy:
    if _is_feeding_window(now):
        return FEEDING_CAPTURE_POLICY
    return DEFAULT_CAPTURE_POLICY


def _is_armed() -> bool:
    """Check with Vercel whether motion capture is currently armed."""
    vercel_url = os.environ.get("VERCEL_APP_URL", "").rstrip("/")
    if not vercel_url:
        return True  # no URL configured, assume armed
    try:
        resp = requests.get(f"{vercel_url}/api/armed", timeout=5)
        return resp.json().get("armed", True)
    except Exception as exc:
        log.warning("Could not reach /api/armed (%s) — assuming armed.", exc)
        return True


def _log_remote_motion(kind: str, min_interval: float = 30.0, **payload) -> None:
    """Ship rate-limited motion decisions to Vercel logs for tuning."""
    vercel_url = os.environ.get("VERCEL_APP_URL", "").rstrip("/")
    api_secret = os.environ.get("API_SECRET", "")
    if not vercel_url or not api_secret:
        return

    now = time.time()
    cooldown_key = f"{kind}:{payload.get('reason', '')}"
    if now - remote_log_cooldowns.get(cooldown_key, 0.0) < min_interval:
        return
    remote_log_cooldowns[cooldown_key] = now

    body = {
        "kind": kind,
        "timestamp": int(now * 1000),
        **payload,
    }
    try:
        requests.post(
            f"{vercel_url}/api/motion-log",
            headers={
                "x-api-secret": api_secret,
                "Content-Type": "application/json",
            },
            json=body,
            timeout=5,
        ).raise_for_status()
    except Exception as exc:
        log.debug("Could not post motion log (%s): %s", kind, exc)


def _empty_motion_summary() -> dict[str, float | int]:
    return {
        "frames": 0,
        "brightnessBlocks": 0,
        "coverageBlocks": 0,
        "brightnessRecoverySkips": 0,
        "brightnessDriftSkips": 0,
        "brightnessDriftOverrides": 0,
        "noisyWindowSkips": 0,
        "startCoverageSkips": 0,
        "nearThresholdFrames": 0,
        "aboveThresholdFrames": 0,
        "bowlNearThresholdFrames": 0,
        "bowlAboveThresholdFrames": 0,
        "bowlTriggersStarted": 0,
        "bowlCooldownSkips": 0,
        "capturesStarted": 0,
        "cooldownSkips": 0,
        "snoozedSkips": 0,
        "maxMotionScore": 0.0,
        "maxBowlMotionPixels": 0,
        "maxBrightnessDelta": 0.0,
        "maxBrightnessWindowRange": 0.0,
        "maxCoverageFraction": 0.0,
        "motionFrameWidth": 0,
        "motionFrameHeight": 0,
    }


def ensure_dirs() -> None:
    HLS_DIR.mkdir(parents=True, exist_ok=True)
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)


def _camera_transform(rotation: int) -> Transform:
    if rotation == 0:
        return Transform()
    if rotation == 180:
        return Transform(hflip=True, vflip=True)
    raise ValueError(f"Unsupported camera rotation: {rotation}")


def run() -> None:
    ensure_dirs()

    tuning = Picamera2.load_tuning_file("imx708_wide_noir.json")
    picam2 = Picamera2(tuning=tuning)
    config = picam2.create_video_configuration(
        main={"size": (1280, 720), "format": "RGB888"},
        lores={"size": (320, 240), "format": "YUV420"},
        controls={"FrameRate": FPS},
        transform=_camera_transform(CAMERA_ROTATION),
    )
    picam2.configure(config)

    encoder = H264Encoder(
        bitrate=4_000_000,
        repeat=True,
        iperiod=KEYFRAME_INTERVAL_FRAMES,
    )

    hls_output = FfmpegOutput(
        f"-f hls "
        f"-hls_time {HLS_SEGMENT_TIME} "
        f"-hls_list_size {HLS_LIST_SIZE} "
        f"-hls_flags delete_segments+append_list "
        f"{HLS_DIR}/stream.m3u8"
    )
    circular = CircularOutput(buffersize=RING_BUFFER_SECONDS * FPS)

    picam2.start_recording(encoder, [hls_output, circular])
    log.info("Recording started. HLS → %s", HLS_DIR / "stream.m3u8")

    bg_sub = cv2.createBackgroundSubtractorMOG2(history=500, varThreshold=50)
    motion_cooldown = 0.0
    capturing = False
    capture_start_time = 0.0
    last_motion_during_capture = 0.0
    clip_upload_path: str | None = None
    capture_motion_score = 0.0
    capture_peak_motion_score = 0.0
    capture_trace_points: list[MotionTracePoint] = []
    capture_bowl_samples: list[tuple[float, float, float]] = []
    capture_trigger_reason = GLOBAL_MOTION_TRIGGER
    capture_trigger_bowl_motion_pixels = 0
    capture_triggered_at_ms = 0
    recent_trace_points: deque[MotionTracePoint] = deque()
    recent_bowl_samples: deque[tuple[float, float, float]] = deque()
    capture_started_in_feeding_window = False
    warmup_remaining = WARMUP_FRAMES
    consecutive_high_motion = 0
    consecutive_bowl_activity = 0
    bowl_trigger_cooldown_until = 0.0
    rolling_brightness: float | None = None  # EMA of mean Y channel
    last_frame_passed_filters = time.time()  # tracks when a frame last cleared all filters
    last_stall_warn = 0.0                    # rate-limits stall warning logs
    motion_summary_started = time.time()
    motion_summary = _empty_motion_summary()
    recent_brightness_block_times: deque[float] = deque()
    recent_coverage_block_times: deque[float] = deque()
    recent_brightness_samples: deque[tuple[float, float]] = deque()
    last_brightness_mode_switch = 0.0
    last_brightness_mode_switch_reset = 0.0
    active_detection_profile = DEFAULT_DETECTION_PROFILE
    active_capture_policy = DEFAULT_CAPTURE_POLICY
    active_clip_recording_enabled: bool | None = None
    active_motion_analysis_enabled: bool | None = None

    def flush_motion_summary(force: bool = False) -> None:
        nonlocal motion_summary_started, motion_summary

        now = time.time()
        elapsed = now - motion_summary_started
        if not force and elapsed < MOTION_SUMMARY_INTERVAL_SECONDS:
            return

        if not any(motion_summary.values()):
            motion_summary_started = now
            return

        _log_remote_motion(
            "motion_summary",
            min_interval=0,
            windowSeconds=round(elapsed, 1),
            **motion_summary,
        )
        motion_summary_started = now
        motion_summary = _empty_motion_summary()

    def trim_recent_events(event_times: deque[float], now: float) -> None:
        cutoff = now - NOISY_WINDOW_SECONDS
        while event_times and event_times[0] < cutoff:
            event_times.popleft()

    def trim_recent_brightness_samples(now: float) -> None:
        cutoff = now - BRIGHTNESS_DRIFT_WINDOW_SECONDS
        while recent_brightness_samples and recent_brightness_samples[0][0] < cutoff:
            recent_brightness_samples.popleft()

    def trim_recent_trace_points(now: float) -> None:
        cutoff = now - TRACE_HISTORY_SECONDS
        while recent_trace_points and recent_trace_points[0].timestamp < cutoff:
            recent_trace_points.popleft()

    def trim_recent_bowl_samples(now: float) -> None:
        cutoff = now - TRACE_HISTORY_SECONDS
        while recent_bowl_samples and recent_bowl_samples[0][0] < cutoff:
            recent_bowl_samples.popleft()

    def build_trace_point(
        contours: list[np.ndarray],
        motion_score: float,
        coverage_fraction: float,
        timestamp: float,
        frame_width: int,
        frame_height: int,
        bowl_motion_pixels: float,
    ) -> MotionTracePoint | None:
        if motion_score <= 0:
            return None

        largest_contour = max(contours, key=cv2.contourArea, default=None)
        if largest_contour is None:
            return None

        contour_area = cv2.contourArea(largest_contour)
        if contour_area < TRACE_MIN_CONTOUR_AREA:
            return None

        moments = cv2.moments(largest_contour)
        if moments["m00"] == 0:
            return None

        x = moments["m10"] / moments["m00"]
        y = moments["m01"] / moments["m00"]
        normalized_x = x * LORES_W / frame_width
        normalized_y = y * LORES_H / frame_height
        return MotionTracePoint(
            timestamp=timestamp,
            x=float(normalized_x),
            y=float(normalized_y),
            motion_score=float(motion_score),
            coverage_fraction=float(coverage_fraction),
            zone=zone_for_point(float(normalized_x), float(normalized_y)),
            bowl_motion_pixels=float(bowl_motion_pixels),
        )

    def handle_signal(signum, frame):
        log.info("Signal %s received — stopping.", signum)
        picam2.stop_recording()
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        while True:
            now = time.time()
            motion_analysis_enabled = _motion_analysis_active(now)
            if motion_analysis_enabled != active_motion_analysis_enabled:
                active_motion_analysis_enabled = motion_analysis_enabled
                if motion_analysis_enabled:
                    log.info("Motion analysis enabled for feeding-window warmup.")
                else:
                    log.info("Motion analysis paused outside the feeding window.")
                _log_remote_motion(
                    "motion_analysis_schedule_changed",
                    min_interval=0,
                    enabled=motion_analysis_enabled,
                )

            clip_recording_enabled = not _clip_recording_disabled(now)
            if clip_recording_enabled != active_clip_recording_enabled:
                active_clip_recording_enabled = clip_recording_enabled
                disabled_start = (
                    f"{CLIP_RECORDING_DISABLED_START_HOUR:02d}:"
                    f"{CLIP_RECORDING_DISABLED_START_MINUTE:02d}"
                )
                disabled_end = (
                    f"{CLIP_RECORDING_DISABLED_END_HOUR:02d}:"
                    f"{CLIP_RECORDING_DISABLED_END_MINUTE:02d}"
                )
                if clip_recording_enabled:
                    log.info("Clip recording enabled by schedule.")
                else:
                    log.info(
                        "Clip recording disabled by schedule (%s-%s Pacific time).",
                        disabled_start,
                        disabled_end,
                    )
                _log_remote_motion(
                    "clip_recording_schedule_changed",
                    min_interval=0,
                    enabled=clip_recording_enabled,
                    disabledStart=disabled_start,
                    disabledEnd=disabled_end,
                )

            # ── End active capture if idle or at max duration ──────────────────
            if capturing:
                elapsed = now - capture_start_time
                idle = now - last_motion_during_capture
                finish_reason: str | None = None
                if not clip_recording_enabled:
                    finish_reason = "schedule_disabled"
                elif elapsed >= active_capture_policy.max_clip_seconds:
                    finish_reason = "duration_limit"
                elif elapsed >= active_capture_policy.min_clip_seconds and idle >= POST_MOTION_HOLD:
                    finish_reason = "idle"

                if finish_reason is not None:
                    circular.stop()
                    capturing = False
                    classification = classify_event(
                        capture_trace_points,
                        feeding_window_active=capture_started_in_feeding_window,
                        peak_motion_score=capture_peak_motion_score,
                        bowl_samples=capture_bowl_samples,
                    )
                    log.info(
                        "Clip saved (%.0fs total, %.0fs idle, %s): %s",
                        elapsed, idle, classification.event_type, clip_upload_path,
                    )
                    _log_remote_motion(
                        "capture_finished",
                        min_interval=0,
                        clipPath=clip_upload_path,
                        elapsedSeconds=round(elapsed, 1),
                        idleSeconds=round(idle, 1),
                        initialMotionScore=round(capture_motion_score, 1),
                        peakMotionScore=round(capture_peak_motion_score, 1),
                        finishReason=finish_reason,
                        eventType=classification.event_type,
                        summary=classification.summary,
                        retentionCategory=classification.retention_category,
                        interestScore=round(classification.interest_score, 3),
                        triggerReason=capture_trigger_reason,
                        triggerBowlMotionPixels=capture_trigger_bowl_motion_pixels,
                        triggeredAt=capture_triggered_at_ms,
                        preRollSeconds=RING_BUFFER_SECONDS,
                    )
                    event_payload: dict[str, str | float | int | None] = {
                        **classification.as_payload(),
                        "triggerReason": capture_trigger_reason,
                        "triggerBowlMotionPixels": capture_trigger_bowl_motion_pixels,
                        "triggeredAt": capture_triggered_at_ms,
                        "preRollSeconds": RING_BUFFER_SECONDS,
                    }
                    threading.Thread(
                        target=_upload_worker,
                        args=(clip_upload_path, capture_motion_score, event_payload),
                        daemon=True,
                    ).start()
                    clip_upload_path = None
                    capture_peak_motion_score = 0.0
                    capture_trace_points = []
                    capture_bowl_samples = []
                    motion_cooldown = COOLDOWN_SECONDS

            if not motion_analysis_enabled and not capturing:
                consecutive_high_motion = 0
                consecutive_bowl_activity = 0
                motion_cooldown = max(0.0, motion_cooldown - 1.0)
                flush_motion_summary()
                time.sleep(1.0)
                continue

            lores = picam2.capture_array("lores")
            motion_summary["frames"] += 1
            detection_profile = _detection_profile_for(now)
            if detection_profile != active_detection_profile:
                active_detection_profile = detection_profile
                log.info(
                    "Detection profile → %s (threshold=%.0f, sustained=%d)",
                    detection_profile.name,
                    detection_profile.motion_threshold,
                    detection_profile.sustained_motion_frames,
                )
                _log_remote_motion(
                    "detection_profile_changed",
                    min_interval=0,
                    profile=detection_profile.name,
                    motionThreshold=detection_profile.motion_threshold,
                    sustainedMotionFrames=detection_profile.sustained_motion_frames,
                )

            capture_policy = _capture_policy_for(now)
            if capture_policy != active_capture_policy and not capturing:
                active_capture_policy = capture_policy
                log.info(
                    "Capture policy → %s (min=%ds, max=%ds)",
                    capture_policy.name,
                    capture_policy.min_clip_seconds,
                    capture_policy.max_clip_seconds,
                )

            # ── Brightness-delta filter (catches lamp thermostat transitions) ──
            # YUV420 layout: Y plane occupies the first LORES_H rows.
            y_mean = float(np.mean(lores[:LORES_H]))
            if rolling_brightness is None:
                rolling_brightness = y_mean
            brightness_delta = abs(y_mean - rolling_brightness)
            # Slow EMA so it tracks the settled level, not fast transients
            rolling_brightness = rolling_brightness * 0.92 + y_mean * 0.08
            recent_brightness_samples.append((now, y_mean))
            trim_recent_brightness_samples(now)
            brightness_window_range = 0.0
            if recent_brightness_samples:
                brightness_values = [sample for _, sample in recent_brightness_samples]
                brightness_window_range = max(brightness_values) - min(brightness_values)
                motion_summary["maxBrightnessWindowRange"] = max(
                    float(motion_summary["maxBrightnessWindowRange"]),
                    brightness_window_range,
                )

            if brightness_delta > BRIGHTNESS_DELTA_THRESHOLD:
                motion_summary["brightnessBlocks"] += 1
                recent_brightness_block_times.append(now)
                trim_recent_events(recent_brightness_block_times, now)
                motion_summary["maxBrightnessDelta"] = max(
                    float(motion_summary["maxBrightnessDelta"]),
                    brightness_delta,
                )
                if brightness_delta > BRIGHTNESS_MODE_SWITCH_THRESHOLD:
                    # Large jump = camera mode switch (IR↔color) — reset immediately
                    # so detection recovers in seconds rather than minutes.
                    last_brightness_mode_switch = now
                    if (
                        now - last_brightness_mode_switch_reset
                        >= BRIGHTNESS_MODE_SWITCH_RESET_COOLDOWN_SECONDS
                    ):
                        log.info(
                            "Camera mode switch detected (brightness delta %.1f) — "
                            "resetting background model and EMA.",
                            brightness_delta,
                        )
                        _log_remote_motion(
                            "filter_blocked",
                            reason="brightness_mode_switch",
                            brightnessDelta=round(brightness_delta, 2),
                            min_interval=60,
                        )
                        bg_sub = cv2.createBackgroundSubtractorMOG2(history=500, varThreshold=50)
                        last_brightness_mode_switch_reset = now
                    rolling_brightness = y_mean  # snap EMA to current level
                    last_frame_passed_filters = now
                else:
                    log.debug("Brightness delta %.1f > %d — skipping (lighting change)",
                              brightness_delta, BRIGHTNESS_DELTA_THRESHOLD)
                consecutive_high_motion = 0
                consecutive_bowl_activity = 0
                motion_cooldown = max(0.0, motion_cooldown - POLL_INTERVAL)
                time.sleep(POLL_INTERVAL)
                continue

            frame_bgr = cv2.cvtColor(lores, cv2.COLOR_YUV2BGR_I420)
            # Picamera2 exposes the lores stream's padded row stride (384px on
            # this camera) in the array. Analyze only the configured 320x240
            # image so normalized zones line up with the visible video.
            frame_bgr = frame_bgr[:LORES_H, :LORES_W]
            fg_mask = bg_sub.apply(frame_bgr)
            motion_frame_height, motion_frame_width = fg_mask.shape
            motion_frame_pixels = fg_mask.size
            motion_summary["motionFrameWidth"] = motion_frame_width
            motion_summary["motionFrameHeight"] = motion_frame_height

            # ── Coverage filter (catches lamp changes MOG2 has partially adapted to) ──
            total_fg_pixels = cv2.countNonZero(fg_mask)
            if total_fg_pixels > motion_frame_pixels * MAX_COVERAGE_FRACTION:
                # >12% of frame in motion → global event (lighting), not gecko
                coverage_fraction = total_fg_pixels / motion_frame_pixels
                motion_summary["coverageBlocks"] += 1
                recent_coverage_block_times.append(now)
                trim_recent_events(recent_coverage_block_times, now)
                motion_summary["maxCoverageFraction"] = max(
                    float(motion_summary["maxCoverageFraction"]),
                    coverage_fraction,
                )
                consecutive_high_motion = 0
                consecutive_bowl_activity = 0
                stall_seconds = now - last_frame_passed_filters
                if stall_seconds > FILTER_STALL_RESET_SECONDS:
                    # Stuck for too long — bg_sub never adapted. Reset it.
                    log.info(
                        "Coverage filter blocking for %.0fs (%.1f%% fg) — "
                        "resetting background model.",
                        stall_seconds,
                        foreground_percent(total_fg_pixels, motion_frame_pixels),
                    )
                    bg_sub = cv2.createBackgroundSubtractorMOG2(history=500, varThreshold=50)
                    last_frame_passed_filters = now
                elif stall_seconds > FILTER_STALL_WARN_INTERVAL and now - last_stall_warn > FILTER_STALL_WARN_INTERVAL:
                    log.info(
                        "Coverage filter blocking (%.1f%% fg pixels, stalled %.0fs) — "
                        "background model adapting…",
                        100.0 * coverage_fraction,
                        stall_seconds,
                    )
                    _log_remote_motion(
                        "filter_blocked",
                        reason="coverage_filter",
                        coverageFraction=round(coverage_fraction, 4),
                        stalledSeconds=round(stall_seconds, 1),
                        min_interval=60,
                    )
                    last_stall_warn = now
                motion_cooldown = max(0.0, motion_cooldown - POLL_INTERVAL)
                time.sleep(POLL_INTERVAL)
                continue

            last_frame_passed_filters = now  # frame cleared all filters
            trim_recent_events(recent_brightness_block_times, now)
            trim_recent_events(recent_coverage_block_times, now)

            if not clip_recording_enabled and not capturing:
                if warmup_remaining > 0:
                    warmup_remaining -= 1
                trim_recent_trace_points(now)
                consecutive_high_motion = 0
                consecutive_bowl_activity = 0
                motion_cooldown = max(0.0, motion_cooldown - POLL_INTERVAL)
                flush_motion_summary()
                time.sleep(POLL_INTERVAL)
                continue

            contours, _ = cv2.findContours(
                fg_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
            )
            motion_score = sum(cv2.contourArea(c) for c in contours)
            coverage_fraction = total_fg_pixels / motion_frame_pixels
            bowl_left, bowl_top, bowl_right, bowl_bottom = ZONE_RECTS["bowl"]
            bowl_mask = fg_mask[
                int(bowl_top * motion_frame_height):int(bowl_bottom * motion_frame_height),
                int(bowl_left * motion_frame_width):int(bowl_right * motion_frame_width),
            ]
            bowl_motion_pixels = cv2.countNonZero(bowl_mask)
            recent_bowl_samples.append((now, float(bowl_motion_pixels), float(coverage_fraction)))
            trim_recent_bowl_samples(now)
            if capturing:
                capture_bowl_samples.append((now, float(bowl_motion_pixels), float(coverage_fraction)))
            motion_summary["maxMotionScore"] = max(
                float(motion_summary["maxMotionScore"]),
                motion_score,
            )
            motion_summary["maxBowlMotionPixels"] = max(
                int(motion_summary["maxBowlMotionPixels"]),
                bowl_motion_pixels,
            )

            trace_point = build_trace_point(
                contours,
                motion_score,
                coverage_fraction,
                now,
                motion_frame_width,
                motion_frame_height,
                bowl_motion_pixels,
            )
            if trace_point is not None:
                recent_trace_points.append(trace_point)
                trim_recent_trace_points(now)
                if capturing:
                    capture_trace_points.append(trace_point)

            if warmup_remaining > 0:
                warmup_remaining -= 1
                motion_cooldown = max(0.0, motion_cooldown - POLL_INTERVAL)
                consecutive_high_motion = 0
                consecutive_bowl_activity = 0
                time.sleep(POLL_INTERVAL)
                continue

            # ── Sustained-motion gate (avoids single-frame flicker) ────────────
            if motion_score > detection_profile.motion_threshold * NEAR_THRESHOLD_RATIO:
                motion_summary["nearThresholdFrames"] += 1

            if motion_score > detection_profile.motion_threshold:
                motion_summary["aboveThresholdFrames"] += 1
                consecutive_high_motion += 1
                if capturing:
                    last_motion_during_capture = now
                    capture_peak_motion_score = max(capture_peak_motion_score, motion_score)
                    log.debug(
                        "Motion continuing during capture (score=%.0f, elapsed=%.0fs)",
                        motion_score, now - capture_start_time,
                    )
            else:
                consecutive_high_motion = 0

            feeding_window_active = _is_feeding_window(now)
            if (
                feeding_window_active
                and bowl_motion_pixels > BOWL_ACTIVITY_MOTION_PIXELS * NEAR_THRESHOLD_RATIO
            ):
                motion_summary["bowlNearThresholdFrames"] += 1

            if (
                feeding_window_active
                and bowl_motion_pixels > BOWL_ACTIVITY_MOTION_PIXELS
            ):
                motion_summary["bowlAboveThresholdFrames"] += 1
                consecutive_bowl_activity += 1
                if capturing:
                    last_motion_during_capture = now
            else:
                consecutive_bowl_activity = 0

            # ── Trigger new capture ────────────────────────────────────────────
            bowl_cooldown_remaining = max(0.0, bowl_trigger_cooldown_until - now)
            if (
                feeding_window_active
                and consecutive_bowl_activity == BOWL_ACTIVITY_SUSTAINED_FRAMES
                and bowl_cooldown_remaining > 0
            ):
                motion_summary["bowlCooldownSkips"] += 1
                _log_remote_motion(
                    "motion_skipped",
                    reason="bowl_cooldown",
                    bowlMotionPixels=bowl_motion_pixels,
                    bowlCooldownRemainingSeconds=round(bowl_cooldown_remaining, 1),
                    min_interval=30,
                )

            trigger_reason = choose_trigger_reason(
                global_motion_frames=consecutive_high_motion,
                global_motion_frames_required=detection_profile.sustained_motion_frames,
                bowl_activity_frames=consecutive_bowl_activity,
                bowl_activity_frames_required=BOWL_ACTIVITY_SUSTAINED_FRAMES,
                feeding_window_active=feeding_window_active,
                bowl_cooldown_remaining=bowl_cooldown_remaining,
            )
            if trigger_reason is not None and not capturing:
                trigger_frames = (
                    consecutive_bowl_activity
                    if trigger_reason == BOWL_ACTIVITY_TRIGGER
                    else consecutive_high_motion
                )
                recent_brightness_blocks = len(recent_brightness_block_times)
                recent_coverage_blocks = len(recent_coverage_block_times)
                recent_filter_blocks = recent_brightness_blocks + recent_coverage_blocks
                if motion_cooldown > 0:
                    motion_summary["cooldownSkips"] += 1
                    _log_remote_motion(
                        "motion_skipped",
                        reason="cooldown",
                        motionScore=round(motion_score, 1),
                        triggerReason=trigger_reason,
                        bowlMotionPixels=bowl_motion_pixels,
                        cooldownRemainingSeconds=round(motion_cooldown, 1),
                        consecutiveFrames=trigger_frames,
                        min_interval=10,
                    )
                    motion_cooldown = max(0.0, motion_cooldown - POLL_INTERVAL)
                    time.sleep(POLL_INTERVAL)
                    continue

                if not _is_armed():
                    log.info("Motion detected (score=%.0f) but snoozed — skipping.", motion_score)
                    motion_summary["snoozedSkips"] += 1
                    _log_remote_motion(
                        "motion_skipped",
                        reason="snoozed",
                        motionScore=round(motion_score, 1),
                        triggerReason=trigger_reason,
                        bowlMotionPixels=bowl_motion_pixels,
                        consecutiveFrames=trigger_frames,
                        min_interval=10,
                    )
                    motion_cooldown = COOLDOWN_SECONDS
                    motion_cooldown = max(0.0, motion_cooldown - POLL_INTERVAL)
                    time.sleep(POLL_INTERVAL)
                    continue

                if last_brightness_mode_switch and now - last_brightness_mode_switch < BRIGHTNESS_RECOVERY_SECONDS:
                    motion_summary["brightnessRecoverySkips"] += 1
                    consecutive_high_motion = 0
                    motion_cooldown = max(motion_cooldown, SKIP_RETRY_COOLDOWN_SECONDS)
                    _log_remote_motion(
                        "motion_skipped",
                        reason="brightness_recovery",
                        motionScore=round(motion_score, 1),
                        triggerReason=trigger_reason,
                        bowlMotionPixels=bowl_motion_pixels,
                        coverageFraction=round(coverage_fraction, 4),
                        secondsSinceBrightnessModeSwitch=round(
                            now - last_brightness_mode_switch, 1
                        ),
                        recentBrightnessBlocks=recent_brightness_blocks,
                        recentCoverageBlocks=recent_coverage_blocks,
                        consecutiveFrames=trigger_frames,
                        min_interval=10,
                    )
                    consecutive_high_motion = 0
                    time.sleep(POLL_INTERVAL)
                    continue

                if coverage_fraction > CAPTURE_START_MAX_COVERAGE_FRACTION:
                    motion_summary["startCoverageSkips"] += 1
                    motion_cooldown = max(motion_cooldown, SKIP_RETRY_COOLDOWN_SECONDS)
                    _log_remote_motion(
                        "motion_skipped",
                        reason="start_coverage_filter",
                        motionScore=round(motion_score, 1),
                        triggerReason=trigger_reason,
                        bowlMotionPixels=bowl_motion_pixels,
                        coverageFraction=round(coverage_fraction, 4),
                        recentBrightnessBlocks=recent_brightness_blocks,
                        recentCoverageBlocks=recent_coverage_blocks,
                        consecutiveFrames=trigger_frames,
                        min_interval=10,
                    )
                    consecutive_high_motion = 0
                    time.sleep(POLL_INTERVAL)
                    continue

                allow_localized_brightness_drift_override = (
                    brightness_window_range <= LOCALIZED_DRIFT_OVERRIDE_MAX_BRIGHTNESS_RANGE
                    and coverage_fraction <= LOCALIZED_DRIFT_OVERRIDE_MAX_COVERAGE_FRACTION
                    and (
                        motion_score >= LOCALIZED_DRIFT_OVERRIDE_MIN_MOTION_SCORE
                        or trigger_reason == BOWL_ACTIVITY_TRIGGER
                    )
                    and recent_filter_blocks <= LOCALIZED_DRIFT_OVERRIDE_MAX_RECENT_FILTER_BLOCKS
                )

                if brightness_window_range > MAX_TRIGGER_BRIGHTNESS_RANGE:
                    if allow_localized_brightness_drift_override:
                        motion_summary["brightnessDriftOverrides"] += 1
                        _log_remote_motion(
                            "trigger_override",
                            reason="localized_motion_after_brightness_drift",
                            motionScore=round(motion_score, 1),
                            triggerReason=trigger_reason,
                            bowlMotionPixels=bowl_motion_pixels,
                            coverageFraction=round(coverage_fraction, 4),
                            brightnessWindowRange=round(brightness_window_range, 3),
                            recentBrightnessBlocks=recent_brightness_blocks,
                            recentCoverageBlocks=recent_coverage_blocks,
                            consecutiveFrames=trigger_frames,
                            min_interval=10,
                        )
                    else:
                        motion_summary["brightnessDriftSkips"] += 1
                        motion_cooldown = max(motion_cooldown, SKIP_RETRY_COOLDOWN_SECONDS)
                        _log_remote_motion(
                            "motion_skipped",
                            reason="brightness_drift_window",
                            motionScore=round(motion_score, 1),
                            triggerReason=trigger_reason,
                            bowlMotionPixels=bowl_motion_pixels,
                            coverageFraction=round(coverage_fraction, 4),
                            brightnessWindowRange=round(brightness_window_range, 3),
                            recentBrightnessBlocks=recent_brightness_blocks,
                            recentCoverageBlocks=recent_coverage_blocks,
                            consecutiveFrames=trigger_frames,
                            min_interval=10,
                        )
                        consecutive_high_motion = 0
                        time.sleep(POLL_INTERVAL)
                        continue

                if (
                    (
                        recent_brightness_blocks >= NOISY_WINDOW_BRIGHTNESS_BLOCKS
                        or recent_coverage_blocks >= NOISY_WINDOW_COVERAGE_BLOCKS
                    )
                    and coverage_fraction > NOISY_WINDOW_MAX_START_COVERAGE_FRACTION
                ):
                    motion_summary["noisyWindowSkips"] += 1
                    motion_cooldown = max(motion_cooldown, SKIP_RETRY_COOLDOWN_SECONDS)
                    _log_remote_motion(
                        "motion_skipped",
                        reason="noisy_window",
                        motionScore=round(motion_score, 1),
                        triggerReason=trigger_reason,
                        bowlMotionPixels=bowl_motion_pixels,
                        coverageFraction=round(coverage_fraction, 4),
                        recentBrightnessBlocks=recent_brightness_blocks,
                        recentCoverageBlocks=recent_coverage_blocks,
                        consecutiveFrames=trigger_frames,
                        min_interval=10,
                    )
                    consecutive_high_motion = 0
                    time.sleep(POLL_INTERVAL)
                    continue

                clip_path = CLIPS_DIR / f"{uuid4()}.mp4"
                log.info(
                    "Motion detected (%s, score=%.0f, bowl=%dpx) → capturing %s",
                    trigger_reason,
                    motion_score,
                    bowl_motion_pixels,
                    clip_path,
                )
                consecutive_high_motion = 0
                consecutive_bowl_activity = 0
                active_capture_policy = (
                    BOWL_CAPTURE_POLICY
                    if trigger_reason == BOWL_ACTIVITY_TRIGGER
                    else capture_policy
                )
                capture_start_time = now
                last_motion_during_capture = now
                clip_upload_path = str(clip_path)
                capture_motion_score = motion_score
                capture_peak_motion_score = motion_score
                capture_started_in_feeding_window = feeding_window_active
                capture_trigger_reason = trigger_reason
                capture_trigger_bowl_motion_pixels = bowl_motion_pixels
                capture_triggered_at_ms = int(now * 1000)
                capture_trace_points = [
                    point
                    for point in recent_trace_points
                    if point.timestamp >= now - RING_BUFFER_SECONDS
                ]
                capture_bowl_samples = [
                    sample
                    for sample in recent_bowl_samples
                    if sample[0] >= now - RING_BUFFER_SECONDS
                ]
                capturing = True
                motion_summary["capturesStarted"] += 1
                if trigger_reason == BOWL_ACTIVITY_TRIGGER:
                    motion_summary["bowlTriggersStarted"] += 1
                    bowl_trigger_cooldown_until = (
                        now + BOWL_ACTIVITY_COOLDOWN_SECONDS
                    )

                _log_remote_motion(
                    "capture_started",
                    min_interval=0,
                    clipPath=str(clip_path),
                    detectionProfile=detection_profile.name,
                    triggerReason=trigger_reason,
                    motionScore=round(motion_score, 1),
                    motionThreshold=detection_profile.motion_threshold,
                    consecutiveFrames=trigger_frames,
                    sustainedMotionFrames=detection_profile.sustained_motion_frames,
                    bowlMotionPixels=bowl_motion_pixels,
                    bowlMotionThreshold=BOWL_ACTIVITY_MOTION_PIXELS,
                    bowlSustainedFrames=BOWL_ACTIVITY_SUSTAINED_FRAMES,
                    preRollSeconds=RING_BUFFER_SECONDS,
                    capturePolicy=active_capture_policy.name,
                    minClipSeconds=active_capture_policy.min_clip_seconds,
                    maxClipSeconds=active_capture_policy.max_clip_seconds,
                    brightnessDelta=round(brightness_delta, 2),
                    coverageFraction=round(coverage_fraction, 4),
                )

                circular.fileoutput = str(clip_path)
                circular.start()  # flush pre-event ring buffer

            flush_motion_summary()
            motion_cooldown = max(0.0, motion_cooldown - POLL_INTERVAL)
            time.sleep(POLL_INTERVAL)

    finally:
        flush_motion_summary(force=True)
        picam2.stop_recording()
        log.info("Stopped.")


def _upload_worker(
    clip_path: str,
    motion_score: float,
    classification: dict[str, str | float | int | None],
) -> None:
    try:
        upload_event(clip_path, motion_score, classification)
    except Exception as exc:
        log.error("Upload failed for %s: %s", clip_path, exc)
        _log_remote_motion(
            "capture_upload_failed",
            min_interval=0,
            clipPath=clip_path,
            motionScore=round(motion_score, 1),
            eventType=classification.get("eventType"),
            error=str(exc),
        )


if __name__ == "__main__":
    run()
