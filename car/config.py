"""Hardware pinout, bus discovery, and tuning configuration for the AI Toy Car.

All GPIO line numbers are offsets on /dev/gpiochip0 (Allwinner sun60i-a733 pio)
verified against `gpio readall` on Orange Pi Zero 3W:
  - Pin 3  (PB3 / SDA.0) -> GPIO 35  (i2c0 SDA)
  - Pin 5  (PB2 / SCL.0) -> GPIO 34  (i2c0 SCL)
  - Pin 11 (PB0)         -> GPIO 32  (VL53L0X Front XSHUT)
  - Pin 13 (PB1)         -> GPIO 33  (VL53L0X Cliff XSHUT)
  - Pin 12 (PB5)         -> GPIO 37  (i2s0 BCLK)
  - Pin 35 (PB6)         -> GPIO 38  (i2s0 LRCK)
  - Pin 38 (PB8)         -> GPIO 40  (i2s0 DIN  <- I2S Mic SD)
  - Pin 40 (PB7)         -> GPIO 39  (i2s0 DOUT -> MAX98357A DIN)
  - Pin 15 (PE11)        -> GPIO 139 (ST7789 RST)
  - Pin 19 (PE2 / MOSI3) -> GPIO 130 (spi3 MOSI -> ST7789 SDA)
  - Pin 22 (PD0)         -> GPIO 96  (ST7789 DC)
  - Pin 23 (PE1 / SCLK3) -> GPIO 129 (spi3 SCLK -> ST7789 SCL)
  - Pin 24 (PE0 / CE.0)  -> GPIO 128 (spi3 CS0  -> ST7789 CS)
  - Pin 29 (PE12)        -> GPIO 140 (ST7789 BLK)
  - Pin 31 (PE13)        -> GPIO 141 (DRV8833 EEP / nSLEEP)
  - Pin 32 (PD1)         -> pwmchip0 ch 1 (DRV8833 IN1)
  - Pin 36 (PD2)         -> pwmchip0 ch 2 (DRV8833 IN2)
  - Pin 33 (PD3)         -> pwmchip0 ch 3 (GS-1502 Steering Servo)
  - Pin 37 (PD4)         -> pwmchip0 ch 4 (GS-1502 Door Servo)
"""

from __future__ import annotations

import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def detect_local_ip(fallback: str = "127.0.0.1") -> str:
    """Return the board's active outbound IPv4 address (e.g. wlan0)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return s.getsockname()[0]
    except OSError:
        return fallback


def detect_i2c_bus(target_device_type: str = "twi0", fallback: int = 0) -> int:
    """Find the Linux /dev/i2c-N bus index matching Allwinner `twi0`."""
    for adapter in sorted(Path("/sys/class/i2c-adapter").glob("i2c-*")):
        dev_type = adapter / "device" / "of_node" / "device_type"
        if dev_type.exists():
            raw = dev_type.read_bytes().rstrip(b"\x00").decode(errors="ignore")
            if raw == target_device_type:
                return int(adapter.name.split("-")[1])
    return fallback


def detect_spidev(target_device_type: str = "spi3", cs: int = 0) -> tuple[int, int]:
    """Find the Linux /dev/spidevB.C bus and chip-select matching `spi3`."""
    for master in sorted(Path("/sys/class/spi_master").glob("spi*")):
        dev_type = master / "device" / "of_node" / "device_type"
        if dev_type.exists():
            raw = dev_type.read_bytes().rstrip(b"\x00").decode(errors="ignore")
            if raw == target_device_type:
                return int(master.name.replace("spi", "")), cs
    devs = sorted(Path("/dev").glob(f"spidev*.{cs}"))
    if devs:
        bus_str = devs[0].name.replace("spidev", "").split(".")[0]
        return int(bus_str), cs
    return 0, cs


def detect_alsa_card(card_name: str = "sndi2s0") -> Optional[str]:
    """Return ALSA `plughw:<idx>,0` device string for `sndi2s0` if present."""
    cards_file = Path("/proc/asound/cards")
    if not cards_file.exists():
        return None
    for line in cards_file.read_text(errors="ignore").splitlines():
        if card_name in line:
            parts = line.strip().split()
            if parts and parts[0].isdigit():
                return f"plughw:{parts[0]},0"
    return None


@dataclass(frozen=True)
class PinConfig:
    gpio_chip: str = "/dev/gpiochip0"
    pwm_chip: int = 0

    # Dual VL53L0X ToF (I2C0: Pin 3 SDA, Pin 5 SCL)
    tof_front_xshut_gpio: int = 32   # Pin 11 (PB0)
    tof_cliff_xshut_gpio: int = 33   # Pin 13 (PB1)
    tof_front_addr: int = 0x30
    tof_cliff_addr: int = 0x31

    # DRV8833 Motor Driver + 614 Coreless Motor
    motor_in1_pwm_ch: int = 1        # Pin 32 (PD1 / pwm0_1)
    motor_in2_pwm_ch: int = 2        # Pin 36 (PD2 / pwm0_2)
    motor_sleep_gpio: int = 141      # Pin 31 (PE13) - HIGH=active, LOW=sleep

    # 2x GS-1502 Micro Linear Servos (50 Hz PWM)
    steering_pwm_ch: int = 3         # Pin 33 (PD3 / pwm0_3)
    door_pwm_ch: int = 4             # Pin 37 (PD4 / pwm0_4)

    # 1.3" ST7789 IPS Display (SPI3: Pin 19 MOSI, Pin 23 SCLK, Pin 24 CS0)
    display_dc_gpio: int = 96        # Pin 22 (PD0)
    display_rst_gpio: int = 139      # Pin 15 (PE11)
    display_blk_gpio: int = 140      # Pin 29 (PE12)


@dataclass(frozen=True)
class CarSettings:
    pins: PinConfig = PinConfig()

    # Drive & Servo Calibration
    motor_pwm_freq_hz: int = 20000
    max_throttle: float = 0.75       # Cap 614 coreless motor speed (0..1)
    servo_freq_hz: int = 50
    steering_min_us: int = 1050
    steering_center_us: int = 1500
    steering_max_us: int = 1950
    door_closed_us: int = 1100
    door_open_us: int = 1900

    # VL53L0X Safety Thresholds (millimeters)
    # Note: Cliff sensor points downward at the floor. Normal floor ~35-70 mm.
    # If distance exceeds cliff_drop_mm, a table edge/stair drop-off is detected.
    obstacle_stop_mm: int = 160
    obstacle_slow_mm: int = 320
    cliff_drop_mm: int = 115
    center_drop_mm: int = 145
    center_obs_mm: int = 45
    safety_poll_hz: float = 25.0
    watchdog_timeout_s: float = 0.6

    # Thermal guard (SoC temperature, C): pause YOLO above `thermal_hot_c`, resume below `thermal_resume_c`
    thermal_hot_c: float = 80.0
    thermal_resume_c: float = 72.0

    # ST7789 Display
    display_width: int = 240
    display_height: int = 240
    display_spi_hz: int = 40_000_000

    # Camera & Audio
    camera_index: int = 0
    camera_width: int = 640
    camera_height: int = 480
    camera_fps: int = 30
    camera_rotation_deg: int = 0
    camera_flip_h: bool = False
    alsa_card_name: str = "sndi2s0"
    voice_style: str = "kitt"        # "kitt" (Knight Rider style voice + personality) or "default"
    kitt_outro: bool = True          # Scanner hum after each spoken reply in KITT style

    # ESP32-D Real-Time Co-Processor (uart7 Pins 16/18 <-> GPIO16/17, or USB-serial)
    esp32_enabled: bool = True
    esp32_port: Optional[str] = None # Auto-detect /dev/ttyAS7, /dev/ttyS7, ttyUSB*, ttyACM*
    esp32_baud: int = 921600

    # Power Saving & Thermal Intelligence
    power_profile: str = "auto"      # "auto", "eco", or "performance"
    idle_sleep_delay_s: float = 12.0 # Pause YOLO & dim display after idle grace period

    # Outdoor GPS & Optional Compass
    gps_port: Optional[str] = None   # Auto-detect ttyACM*/ttyUSB*/ttyAS7/ttyS7
    gps_baudrate: int = 9600
    gps_arrival_m: float = 2.5
    compass_declination_deg: float = 0.0

    # Offline AI Models + Optional LAN PC AI Offload
    models_dir: Path = Path(__file__).resolve().parent.parent / "models"
    smarthome_enabled: bool = False  # Wi-Fi lights/fans from config/smarthome.json (voice + dashboard)
    whisper_model: str = "base.en"  # "tiny.en" (fast), "base.en" (balanced), or "small.en" (if downloaded); "" = Vosk only
    llm_size: str = "smart"           # "fast" = Qwen2.5-0.5B (about 3x quicker), "smart" = Qwen2.5-1.5B
    lan_llm_url: Optional[str] = None   # Optional OpenAI-compatible LAN URL (e.g. Ollama on PC)
    lan_llm_model: str = "qwen2.5:7b"
    yolo_conf: float = 0.34
    follow_target_class: str = "person"

    @property
    def yolo_model_path(self) -> Path:
        return self.models_dir / "yolo11n.onnx"

    @property
    def vosk_model_dir(self) -> Path:
        return self.models_dir / "vosk-model-small-en-us-0.15"

    @property
    def whisper_model_dir(self) -> Optional[Path]:
        if not self.whisper_model:
            return None
        preferred = self.models_dir / f"whisper-{self.whisper_model}"
        if (preferred / "model.bin").exists():
            return preferred
        for fallback in ("small.en", "base.en", "tiny.en"):
            cand = self.models_dir / f"whisper-{fallback}"
            if (cand / "model.bin").exists():
                return cand
        return preferred

    @property
    def piper_bin(self) -> Path:
        return self.models_dir / "piper" / "piper"

    @property
    def piper_model(self) -> Path:
        kitt = self.models_dir / "piper" / "en_US-ryan-medium.onnx"
        if self.voice_style == "kitt" and kitt.exists():
            return kitt
        return self.models_dir / "piper" / "en_US-lessac-medium.onnx"

    @property
    def llm_model_path(self) -> Path:
        fast = self.models_dir / "qwen2.5-0.5b-instruct-q4_k_m.gguf"
        if self.llm_size == "fast" and fast.exists():
            return fast
        return self.models_dir / "qwen2.5-1.5b-instruct-q4_k_m.gguf"

    @property
    def smarthome_config_path(self) -> Path:
        return Path(__file__).resolve().parent.parent / "config" / "smarthome.json"

    @property
    def camera_config_path(self) -> Path:
        return Path(__file__).resolve().parent.parent / "config" / "camera.json"

    @property
    def ai_config_path(self) -> Path:
        return Path(__file__).resolve().parent.parent / "config" / "ai.json"

    @property
    def memory_path(self) -> Path:
        return Path(__file__).resolve().parent.parent / "config" / "bee_memory.json"

    @property
    def yt_dlp_bin(self) -> str:
        venv_bin = Path(__file__).resolve().parent.parent / ".venv" / "bin" / "yt-dlp"
        return str(venv_bin) if venv_bin.exists() else "yt-dlp"
