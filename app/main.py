import argparse
import logging
import time

import cv2

from app.audio_output import AudioOutput, BridgeSpeech, LocalSpeech, Priority, SilentSpeech
from app.compute_actions import ComputeActions
from app.config import load_config
from app.control.follow_controller import describe_command, get_movement_command
from app.detection_module import PERSON_LABEL, detect_objects, load_model
from app.drone.controller import HOVER, DroneController
from app.drone.mock_controller import MockDroneController
from app.logging_setup import configure_logging
from app.mic_input import MicInput
from app.object_locator import ObjectLocator
from app.person_tracker import (
    TARGET_HEAD_RATIO,
    get_direction,
    get_distance_status,
    get_head_ratio,
    get_horizontal_error,
    is_head_cut_off,
    UserLock,
)
from app.safety.safety_manager import SafetyAction, SafetyManager, SafetyState
from app.session_logger import SessionLogger
from app.tracking_module import TrackingModule
from app.voice_commands import FakeMic, parse_script
from app.voice_control import VoiceControl
from app.webcam_source import WebcamSource

logger = logging.getLogger("dronebuddy.main")

WEIGHTS_PATH = "yolo11n.pt"
WINDOW_NAME = "Visual Buddy"

BOX_COLOR = (0, 255, 0)
USER_COLOR = (0, 0, 255)
TEXT_COLOR = (0, 255, 0)
ALERT_COLOR = (0, 0, 255)
LABEL_TEXT_COLOR = (0, 0, 0)
HUD_BACKGROUND = (0, 0, 0)

## The DJI feed only starts arriving over the bridge a moment after connecting, so
## wait for the first frame. After that there's no extra wait: DJIController stops
## returning frames once the feed has stalled for 1s, and the session ends, which
## hands the drone back to the controller. A mock camera returning no frame means
## the camera/clip has ended.
FRAME_WAIT_S = {"dji": 10.0}


def build_drone(platform: str, source=None) -> DroneController:
    config = load_config()
    if platform == "mock":
        ## Pretend drone uses the laptop camera, or a recorded clip if --source is given
        return MockDroneController(camera=WebcamSource(config.camera_index if source is None else source))
    if platform == "dji":
        from app.drone.dji_controller import DJIController

        return DJIController(config.bridge_host, config.bridge_port, max_frame_age_s=config.video_timeout_s)
    raise ValueError(f"unknown drone platform: {platform!r}")


def run(platform: str, source=None, muted=False, voice_script=None):
    config = load_config()
    model = load_model(WEIGHTS_PATH)
    safety = SafetyManager(config)

    drone = build_drone(platform, source)

    tracking = TrackingModule()
    actions = ComputeActions()
    locator = ObjectLocator()
    audio = AudioOutput(backend=build_speech(platform, drone, muted))
    session_log = SessionLogger()
    voice = VoiceControl(audio, locator, session_log)
    ## Created before connect() so no command sent right after connecting is lost
    mic = build_mic(platform, drone, voice_script)

    drone.connect()
    drone.start_video_stream()

    ## Released at the same moment the safety manager lands for a lost user
    user_lock = UserLock(config.lost_person_land_timeout_s)
    landing = False

    session_log.log("session_start", platform=platform, source=source)
    audio.say("Visual Buddy ready")
    if mic is not None:
        mic.start()

    got_first_frame = False
    try:
        while True:
            frame = wait_for_frame(drone, 0.0 if got_first_frame else FRAME_WAIT_S.get(platform, 0.0))

            if frame is None:
                if platform != "dji":
                    logger.warning("no frame available from %s", platform)
                elif got_first_frame:
                    stats = drone.video_stats()
                    logger.error("video from the drone stopped - ending the session so the phone "
                                 "hovers the drone and hands it back to the controller")
                    logger.error("video so far: %s", describe_video_stats(stats))
                    session_log.log("video_lost", **stats)
                    audio.say("Video lost", Priority.URGENT)
                else:
                    logger.error("no video from the DJI bridge after %.0fs - is the aircraft connected "
                                 "in the phone app, and is its camera feed on?", FRAME_WAIT_S["dji"])
                break
            got_first_frame = True

            telemetry = drone.get_telemetry()
            safety.note_telemetry(telemetry)

            frame_height, frame_width = frame.shape[:2]

            ## Detection Module: every object in the frame, with ByteTrack IDs
            detections = detect_objects(model, frame)
            people = [d for d in detections if d.label == PERSON_LABEL]

            ## The user is the person kept at the bottom-middle of the frame;
            ## stay locked on the same track ID, and while they're out of view don't
            ## switch to anyone else (no user = the drone hovers)
            user = user_lock.pick(people, frame_width, frame_height)

            ## Tracking Module -> Compute Actions -> Audio Output (other people only -
            ## the user doesn't need to be told about themselves)
            others = [p for p in people if p is not user]
            events = tracking.update(others, frame_width, frame_height)
            for event in events:
                session_log.log("activity", track_id=event.track_id, activity=event.activity,
                                horizontal_error=round(event.horizontal_error, 2),
                                height_ratio=round(event.height_ratio, 2))

            for alert in actions.compute(events):
                session_log.log("person_alert", message=alert.text, priority=alert.priority.name)
                audio.say(alert.text, alert.priority, alert.pan)

            ## Someone already announced as approaching is still coming: a short tone
            ## from their side every few seconds, instead of repeating the words
            for pan in actions.reminders(tracking.approaching()):
                if audio.tone(pan):
                    session_log.log("warning_tone", pan=round(pan, 2))

            ## Object Locator -> Audio Output: objects in the user's path ("chair ahead on your left")
            for label, position, message, pan in locator.locate(detections, user, frame_width, frame_height):
                session_log.log("object_alert", label=label, position=position)
                audio.say(message, pan=pan)

            ## Voice commands: answered out loud; STOP_SESSION ends the session like 'q'
            stop_requested = False
            if mic is not None:
                for voice_command in mic.poll():
                    if not voice.handle(voice_command):
                        stop_requested = True
            if stop_requested:
                break

            ## Drone follow: keep the user at the bottom-middle of the frame.
            ## Every command goes through the safety manager before it can reach the drone
            safety.note_person_visible(user is not None)
            command = compute_follow_command(user, frame_width, frame_height, config)
            decision = safety.decide(command if command is not None else HOVER)
            was_landing = landing
            landing = apply_safety_decision(drone, safety, decision, landing)
            if landing and not was_landing:
                session_log.log("land", reason=decision.state.value)
                audio.say("Landing")

            draw_overlay(frame, detections, user, tracking, decision.command, decision.state)
            cv2.imshow(WINDOW_NAME, frame)

            key = cv2.waitKey(1)
            ## 'q' ends the session, SPACE triggers the emergency stop
            if key == ord("q"):
                break
            if key == ord(" ") and safety.evaluate() != SafetyState.EMERGENCY_STOP:
                safety.trigger_emergency_stop()
                session_log.log("emergency_stop")
                audio.say("Emergency stop", Priority.URGENT)
    finally:
        if mic is not None:
            mic.stop()

        ## Confirm to the user first: on --drone dji the phone speaks it, so it has to
        ## go out before the bridge disconnects
        audio.say("Session ended")
        audio.close()

        ## Release camera, close windows, save the log
        drone.stop_video_stream()
        drone.disconnect()
        cv2.destroyAllWindows()

        log_path = session_log.close()
        logger.info("session log saved to %s", log_path)


def build_speech(platform, drone, muted):
    """Where alerts are spoken: the user's phone on --drone dji (over the bridge), the
    laptop speakers on --drone mock, nowhere with --mute (logged only)."""
    if muted:
        return SilentSpeech()
    if platform == "dji":
        return BridgeSpeech(drone.send_message)
    return LocalSpeech()


def build_mic(platform, drone, voice_script):
    """Where voice commands come from: --voice-script if given (scripted, for testing
    without the phone), else push-to-talk on the phone over the bridge on --drone dji.
    --drone mock has no phone, so no voice commands unless scripted."""
    if voice_script:
        return FakeMic(parse_script(voice_script))
    if platform == "dji":
        return MicInput(drone)
    return None


def describe_video_stats(stats) -> str:
    """One line saying why the video stopped, for the log."""
    line = (f"{stats['frames']} frames in {stats['seconds']:.1f}s ({stats['fps']:.1f} fps), "
            f"about {stats['avg_kb']:.0f} KB each (largest {stats['largest_kb']:.0f} KB, "
            f"{stats['width']}x{stats['height']}), longest gap {stats['longest_gap_s']:.1f}s, "
            f"last frame {stats['last_frame_age_s']:.1f}s ago")
    if not stats["connected"]:
        return line + ". The connection to the phone closed: check the phone app is still running."
    if stats["fps"] < 5:
        return line + (". Frames are arriving slowly: the link is probably too slow (same Wi-Fi "
                       "instead of a VPN helps), or raise VIDEO_TIMEOUT_S.")
    return line + ". The phone stopped sending frames: check its Logs screen and camera."


def wait_for_frame(drone: DroneController, timeout_s: float, clock=time.monotonic, sleep=time.sleep):
    """Latest video frame, polling for up to timeout_s while there is none yet."""
    deadline = clock() + timeout_s
    while True:
        frame = drone.get_video_frame()
        if frame is not None or clock() >= deadline:
            return frame
        sleep(0.05)


def apply_safety_decision(drone: DroneController, safety: SafetyManager, decision, landing=False) -> bool:
    """Returns whether a landing has been requested. Once it has, nothing but
    an emergency stop goes out for the rest of the session, so the user
    coming back into view can't pull the drone out of its landing."""
    if decision.state.name != "NOMINAL":
        logger.info("safety state=%s action=%s", decision.state.value, decision.action.value)

    if decision.action == SafetyAction.EMERGENCY_STOP:
        drone.emergency_stop()
        return landing

    if landing:
        return True

    if decision.action in (SafetyAction.EXECUTE, SafetyAction.HOVER):
        ## A hover is a command too: without noting it, STALE_COMMAND would take
        ## over 1s into any hover and mask LOST_PERSON's land timeout
        drone.move(decision.command)
        safety.note_command_issued()
    elif decision.action == SafetyAction.LAND:
        try:
            drone.land()
        except Exception:
            ## Not landing yet - try again next frame
            logger.exception("land request failed")
            return False
        return True
    return False


def compute_follow_command(user, frame_width, frame_height, config):
    """Movement command that keeps the user at the bottom-middle of the frame,
    or None if the user isn't visible."""
    if user is None:
        return None

    return get_movement_command(
        get_horizontal_error(user.box, frame_width),
        get_head_ratio(user.box, frame_height),
        config,
        head_cut_off=is_head_cut_off(user.box, frame_height),
    )


def draw_overlay(frame, detections, user, tracking, command, safety_state):
    frame_height, frame_width = frame.shape[:2]

    ## Guide mark: where the user's head should be (center, TARGET_HEAD_RATIO down the frame)
    guide_y = int(frame_height * TARGET_HEAD_RATIO)
    cv2.line(frame, (int(frame_width * 0.45), guide_y), (int(frame_width * 0.55), guide_y), USER_COLOR, 2)

    for detection in detections:
        is_user = user is not None and detection is user

        ## One label per box, e.g. "person #2 APPROACHING" or "USER #1"
        if is_user:
            label = "USER" + (f" #{detection.track_id}" if detection.track_id is not None else "")
        else:
            label = detection.label
            if detection.track_id is not None:
                label += f" #{detection.track_id}"
                activity = tracking.activity_of(detection.track_id)
                if activity:
                    label += f" {activity}"

        draw_box(frame, detection.box, label, USER_COLOR if is_user else BOX_COLOR)

    ## Status panel in the top-left corner
    lines = []
    if user is not None:
        horizontal_error = get_horizontal_error(user.box, frame_width)
        head_ratio = get_head_ratio(user.box, frame_height)

        lines.append((f"User: {get_direction(horizontal_error)}", TEXT_COLOR))
        if is_head_cut_off(user.box, frame_height):
            lines.append(("Distance: UNKNOWN (head cut off)", ALERT_COLOR))
        else:
            lines.append((f"Distance: {get_distance_status(head_ratio)} (head at {head_ratio:.2f})", TEXT_COLOR))
    else:
        lines.append(("User not in view", ALERT_COLOR))

    lines.append((f"Command: {describe_command(command)}", TEXT_COLOR))
    lines.append((f"Safety: {safety_state.value}",
                  TEXT_COLOR if safety_state == SafetyState.NOMINAL else ALERT_COLOR))

    draw_panel(frame, lines, (20, 20))


def draw_box(frame, box, label, color):
    x1, y1, x2, y2 = (int(v) for v in box)

    ## Draw bounding box around the object
    cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)

    ## Label on a filled tag in the box color so it stays readable on any background
    font_scale = 0.6
    (text_width, text_height), baseline = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, font_scale, 2)
    tag_top = max(y1 - text_height - baseline - 4, 0)
    cv2.rectangle(frame, (x1, tag_top), (x1 + text_width + 6, tag_top + text_height + baseline + 4), color, -1)
    draw_text(frame, label, (x1 + 3, tag_top + text_height + 2), font_scale=font_scale, color=LABEL_TEXT_COLOR)


def draw_panel(frame, lines, origin, font_scale=0.8):
    """Draws lines of (text, color) on a dark semi-transparent panel."""
    line_height = int(40 * font_scale)
    width = max(cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, font_scale, 2)[0][0] for text, _ in lines)
    x, y = origin

    overlay = frame.copy()
    cv2.rectangle(overlay, (x, y), (x + width + 20, y + line_height * len(lines) + 10), HUD_BACKGROUND, -1)
    cv2.addWeighted(overlay, 0.6, frame, 0.4, 0, dst=frame)

    for i, (text, color) in enumerate(lines):
        draw_text(frame, text, (x + 10, y + line_height * (i + 1)), font_scale=font_scale, color=color)


def draw_text(frame, text, position, font_scale=1.0, color=TEXT_COLOR):
    cv2.putText(
        frame,
        text,
        position,
        cv2.FONT_HERSHEY_SIMPLEX,
        font_scale,
        color,
        2
    )


def parse_source(source):
    ## A plain number means a local camera, anything else is a file path / stream URL
    if source is None or not source.isdigit():
        return source
    return int(source)


def parse_args():
    parser = argparse.ArgumentParser(description="DroneBuddy Visual Buddy: follow the user and announce what's around them")
    parser.add_argument(
        "--drone",
        choices=["mock", "dji"],
        default=load_config().drone_platform,
        help="Drone backend to drive (default: $DRONE_PLATFORM or 'mock'). "
        "Tello support is archived — see archive/tello/README.md.",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="--drone mock only: camera index (e.g. 0), path to a recorded DJI clip, "
        "or a stream URL. Default: $CAMERA_INDEX or 0",
    )
    parser.add_argument(
        "--mute",
        action="store_true",
        help="Log spoken alerts instead of saying them out loud.",
    )
    parser.add_argument(
        "--voice-script",
        default=None,
        help="Scripted voice commands until the phone mic is connected: "
        "comma-separated seconds:COMMAND[:argument], e.g. \"4:WHERE_IS:car, 9:REPEAT, 15:STOP_SESSION\".",
    )
    return parser.parse_args()


if __name__ == "__main__":
    configure_logging()
    args = parse_args()
    run(args.drone, parse_source(args.source), args.mute, args.voice_script)
