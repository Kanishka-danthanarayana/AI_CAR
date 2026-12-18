"""Incremental bench-test script to verify each wired subsystem safely."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.audio.voice import VoiceIO
from car.config import CarSettings, detect_alsa_card, detect_i2c_bus, detect_local_ip, detect_spidev
from car.display.face import FaceRenderer, ST7789Display
from car.hal.motor import DriveMotor
from car.hal.servo import LinearServo
from car.sensors.vl53l0x import DualVL53L0X
from car.vision.camera import CameraStream, analyze_free_path


def test_status(settings: CarSettings) -> None:
    print(f"I2C bus (twi0): /dev/i2c-{detect_i2c_bus()}")
    spi_bus, spi_cs = detect_spidev()
    print(f"SPI bus (spi3): /dev/spidev{spi_bus}.{spi_cs}")
    print(f"ALSA card ({settings.alsa_card_name}): {detect_alsa_card(settings.alsa_card_name)}")
    pwm_dir = Path(f"/sys/class/pwm/pwmchip{settings.pins.pwm_chip}")
    print(f"PWM chip exists ({pwm_dir}): {pwm_dir.exists()}")
    print(f"GPIO chip exists ({settings.pins.gpio_chip}): {Path(settings.pins.gpio_chip).exists()}")
    print(f"Video devices: {sorted(str(p) for p in Path('/dev').glob('video*'))}")


def test_hal(settings: CarSettings) -> None:
    from car.hal.gpio import DigitalOut
    from car.hal.pwm import HardwarePWM

    pins = settings.pins
    pwms = [HardwarePWM(pins.pwm_chip, ch, 50) for ch in (1, 2, 3, 4)]
    for p in pwms:
        p.set_pulse_us(1500)
        p.close()
    print("PWM channels 1..4 exported and updated OK")

    for offset in (
        pins.tof_front_xshut_gpio,
        pins.tof_cliff_xshut_gpio,
        pins.motor_sleep_gpio,
        pins.display_dc_gpio,
        pins.display_rst_gpio,
        pins.display_blk_gpio,
    ):
        g = DigitalOut(pins.gpio_chip, offset, initial=0)
        g.high()
        g.low()
        g.close()
    print("All 6 GPIO output lines toggled OK")


def test_tof(settings: CarSettings) -> None:
    bus = detect_i2c_bus()
    pins = settings.pins
    tof = DualVL53L0X(bus, pins.gpio_chip, pins.tof_front_xshut_gpio, pins.tof_cliff_xshut_gpio)
    try:
        for _ in range(15):
            r = tof.read()
            print(f"Front={r.front_mm} mm | Cliff={r.cliff_mm} mm")
            time.sleep(0.2)
    finally:
        tof.close()


def test_motor(settings: CarSettings) -> None:
    pins = settings.pins
    motor = DriveMotor(
        pins.gpio_chip,
        pins.pwm_chip,
        pins.motor_in1_pwm_ch,
        pins.motor_in2_pwm_ch,
        pins.motor_sleep_gpio,
        settings.motor_pwm_freq_hz,
        settings.max_throttle,
    )
    try:
        print("Forward 35% (1.0s)...")
        motor.set_speed(0.35)
        time.sleep(1.0)
        print("Brake (0.5s)...")
        motor.brake()
        time.sleep(0.5)
        print("Reverse 35% (1.0s)...")
        motor.set_speed(-0.35)
        time.sleep(1.0)
        motor.coast()
    finally:
        motor.close()


def test_servos(settings: CarSettings, which: str) -> None:
    pins = settings.pins
    if which in ("steering", "both"):
        s = LinearServo(
            pins.pwm_chip,
            pins.steering_pwm_ch,
            settings.steering_min_us,
            settings.steering_max_us,
            settings.steering_center_us,
            settings.servo_freq_hz,
        )
        try:
            for pos, label in [(-0.8, "LEFT"), (0.8, "RIGHT"), (0.0, "CENTER")]:
                print(f"Steering -> {label}")
                s.set_normalized(pos)
                time.sleep(0.7)
        finally:
            s.close()

    if which in ("door", "both"):
        d = LinearServo(
            pins.pwm_chip,
            pins.door_pwm_ch,
            settings.door_closed_us,
            settings.door_open_us,
            settings.door_closed_us,
            settings.servo_freq_hz,
        )
        try:
            print("Door -> OPEN")
            d.set_fraction(1.0)
            time.sleep(0.9)
            print("Door -> CLOSED")
            d.set_fraction(0.0)
            time.sleep(0.9)
        finally:
            d.close()


def test_display(settings: CarSettings) -> None:
    pins = settings.pins
    spi_bus, spi_cs = detect_spidev()
    disp = ST7789Display(
        spi_bus,
        spi_cs,
        pins.gpio_chip,
        pins.display_dc_gpio,
        pins.display_rst_gpio,
        pins.display_blk_gpio,
        settings.display_width,
        settings.display_height,
        settings.display_spi_hz,
    )
    face = FaceRenderer(disp)
    try:
        for mood in ["happy", "curious", "alert", "cliff_panic", "listening", "speaking"]:
            print(f"Display mood: {mood}")
            face.render(mood=mood, status_text=f"TEST: {mood}")
            time.sleep(0.8)
    finally:
        disp.close()


def test_audio(settings: CarSettings) -> None:
    v = VoiceIO(settings.alsa_card_name)
    print(f"ALSA device: {v.alsa_device}")
    if not v.available:
        print("sndi2s0 soundcard not found. Check /boot/orangepiEnv.txt overlays and reboot.")
        return
    print("Playing test tones + voice...")
    v.play_tone(660, 0.15)
    v.play_tone(880, 0.2)
    v.speak("Orange Pi AI car audio online.")
    print("Recording 2 seconds from I2S microphone (speak now)...")
    rms = v.record_wav(2.0)
    print(f"Mic RMS level: {rms}")


def test_camera(settings: CarSettings) -> None:
    cam = CameraStream(settings.camera_index, settings.camera_width, settings.camera_height, settings.camera_fps)
    if not cam.start():
        print("Camera failed to open.")
        return
    try:
        time.sleep(0.5)
        frame = cam.get_frame()
        if frame is None:
            print("No frame received.")
            return
        vis = analyze_free_path(frame)
        print(f"Frame shape: {frame.shape}, VisionEstimate: {vis}")
    finally:
        cam.close()


def test_stream(settings: CarSettings) -> None:
    from car.vision.stream import CameraStreamServer

    cam = CameraStream(settings.camera_index, settings.camera_width, settings.camera_height, settings.camera_fps)
    if not cam.start():
        print("Camera failed to open (serving placeholder frame).")
        cam = None
    srv = CameraStreamServer(cam, port=8080, status_provider=lambda: {"reason": "STREAM_TEST", "mood": "happy"})
    srv.start()
    print(f"Streaming at http://{detect_local_ip()}:8080/ (Ctrl+C to stop)")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        if cam is not None:
            cam.close()


def test_ai(settings: CarSettings) -> None:
    import numpy as np
    from car.ai.llm_brain import LocalLLMBrain
    from car.vision.detector import YoloDetector

    det = YoloDetector(settings.yolo_model_path)
    print(f"YOLO11n loaded: {det.available} ({settings.yolo_model_path})")
    if det.available:
        t0 = time.monotonic()
        _ = det.detect(np.zeros((480, 640, 3), dtype=np.uint8))
        print(f"YOLO11n dummy inference: {(time.monotonic() - t0)*1000:.1f} ms")

    v = VoiceIO(settings.alsa_card_name, piper_bin=settings.piper_bin, piper_model=settings.piper_model)
    print(f"Piper TTS available: {v.piper_available}")
    print(f"Vosk model dir exists: {settings.vosk_model_dir.exists()}")

    brain = LocalLLMBrain(settings.llm_model_path)
    print(f"Qwen2.5-1.5B loaded: {brain.available} ({settings.llm_model_path})")
    if brain.available:
        t0 = time.monotonic()
        ans = brain.respond("What do you see and what should you do?", "front_tof=600mm, camera_sees=[person(92%)]")
        print(f"Qwen2.5 reply ({time.monotonic() - t0:.2f}s): {ans}")


def test_gps(settings: CarSettings) -> None:
    from car.sensors.gps import NmeaGpsReader, QMC5883LCompass

    comp = QMC5883LCompass(detect_i2c_bus(), settings.compass_declination_deg)
    print(f"QMC5883L Compass detected: {comp.available}")
    gps = NmeaGpsReader(settings.gps_port, settings.gps_baudrate)
    print(f"GPS serial port: {gps.port}")
    if not gps.start():
        print("No GPS serial port detected (/dev/ttyACM*, ttyUSB*, ttyAS7, ttyS7).")
        comp.close()
        return
    try:
        for _ in range(10):
            fix = gps.read()
            hdg = comp.read_heading_deg()
            print(f"Fix={fix.has_fix} sats={fix.satellites} lat={fix.lat} lon={fix.lon} cog={fix.course_deg} comp={hdg}")
            time.sleep(0.5)
    finally:
        gps.close()
        comp.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Incremental hardware bench tester")
    parser.add_argument(
        "--test",
        choices=["status", "hal", "tof", "motor", "steering", "door", "servos", "display", "audio", "camera", "stream", "ai", "gps"],
        default="status",
    )
    args = parser.parse_args()
    settings = CarSettings()

    if args.test == "status":
        test_status(settings)
    elif args.test == "hal":
        test_hal(settings)
    elif args.test == "tof":
        test_tof(settings)
    elif args.test == "motor":
        test_motor(settings)
    elif args.test in ("steering", "door"):
        test_servos(settings, args.test)
    elif args.test == "servos":
        test_servos(settings, "both")
    elif args.test == "display":
        test_display(settings)
    elif args.test == "audio":
        test_audio(settings)
    elif args.test == "camera":
        test_camera(settings)
    elif args.test == "stream":
        test_stream(settings)
    elif args.test == "ai":
        test_ai(settings)
    elif args.test == "gps":
        test_gps(settings)


if __name__ == "__main__":
    main()
