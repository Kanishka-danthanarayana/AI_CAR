# Orange Pi Zero 3W — Offline AI Autonomous Toy Car

Modular hardware abstraction, safety supervisor, animated ST7789 face, I2S voice I/O, USB camera vision, and autonomous controller for an Orange Pi Zero 3W (`sun60i-a733`, Debian 12 Bookworm).

## Project Layout

- [docs/WIRING_GUIDE.md](docs/WIRING_GUIDE.md) — Power distribution & exact 40-pin header wiring table
- [docs/wiring_diagram.html](docs/wiring_diagram.html) — Interactive HTML schematic & wire-by-wire checklist
- [config/smarthome.json](config/smarthome.json) — Wi-Fi lights & fan configuration (HTTP / Home Assistant)
- [setup/install_and_configure.sh](setup/install_and_configure.sh) — Installs apt/Python dependencies, compiles I2S0 overlay, enables I2C0/SPI3/PWM1-4/UART7 in `/boot/orangepiEnv.txt`
- [setup/download_models.sh](setup/download_models.sh) — Downloads offline AI models (`YOLO11n`, `Qwen2.5-1.5B-Instruct`, `Vosk`, `Piper`)
- [setup/sun60i-a733-i2s0-generic.dts](setup/sun60i-a733-i2s0-generic.dts) — Custom device tree overlay for INMP441 I2S mic + MAX98357A amplifier (`sndi2s0`)
- `car/config.py` — Pinout, PWM channels, servo pulse calibration, model paths, and safety thresholds
- `car/hal/` — `gpiod` digital outputs, sysfs `HardwarePWM`, DRV8833 `DriveMotor`, GS-1502 `LinearServo`
- `car/sensors/vl53l0x.py` & `car/sensors/gps.py` — Dual VL53L0X ToF + NMEA GPS receiver + optional QMC5883L compass
- `car/nav/gps_nav.py` — Outdoor phone-GPS waypoint homing fused with ToF/camera obstacle avoidance
- `car/display/face.py` — 240×240 ST7789 SPI driver + expressive robot face & telemetry HUD
- `car/audio/` — I2S audio, **Piper** neural TTS (`espeak-ng` fallback), **Vosk** offline STT, and **yt-dlp + mpv** internet music player
- `car/vision/` — Threaded USB camera capture, **YOLO11n ONNX** detection & person following, and live MJPEG Mission Control server
- `car/ai/` — Offline **Qwen2.5-1.5B-Instruct** brain, live DuckDuckGo/Wikipedia web search, and interactive tutor/assistant router
- `car/smarthome/devices.py` — Wi-Fi smart home light/fan controller
- `car/health.py` — CPU/NPU thermal, RAM, disk, Wi-Fi, and uptime telemetry
- `car/safety.py` — Hard-stop cliff/obstacle & watchdog supervisor
- `pc_app/Car_Control.bat` & `pc_app/CarControl.pyw` — Standalone Windows desktop launcher (auto-discovers the Pi across any Wi-Fi, switches Wi-Fi networks, starts/stops `car.brain`, opens the Mission Control UI & wiring diagram, shuts down the Pi cleanly)
- `pc_app/find_pi.ps1` — Auto-finds the Pi's current IP across any Wi-Fi (UDP beacon, `.last_pi_ip`, mDNS `orangepizero3w.local`, MAC lookup, and subnet probe)
- `pc_app/Open_Car_App.bat` — Auto-finds the Pi and opens the Mission Control UI full-window in Edge (`https://<ip>:8443/` or `:8080`)
- `pc_app/Start_Car_And_Open_App.bat` — Auto-finds the Pi, starts `car.brain`, and opens the Mission Control UI
- `pc_app/Sync_From_Pi.bat` — Pulls the latest complete codebase from the Orange Pi (`~/car_app`) onto any laptop so all laptops stay 100% synced
- `pc_app/Update_And_Open_App.bat` — Deploys PC edits to the Pi, restarts `car.brain`, and opens the updated UI
- `setup/enable_autostart_and_mdns.sh` — Installs `avahi-daemon` (`orangepizero3w.local`) and ensures boot autostart on the Orange Pi
- `car/brain.py` — Autonomous, face-demo, and SSH teleop modes
- `scripts/test_hardware.py` — Incremental bench tester for each subsystem

## Quickstart on Orange Pi

1. Run setup & reboot (enables `i2c0`, `spi3`, `pwm1..4`, `i2s0-generic`):
   ```bash
   bash ~/car_app/setup/install_and_configure.sh
   sudo reboot
   ```
2. Verify buses after reboot:
   ```bash
   cd ~/car_app
   .venv/bin/python scripts/test_hardware.py --test status
   ```
3. Wire components one subsystem at a time following [docs/WIRING_GUIDE.md](docs/WIRING_GUIDE.md) and bench-test:
   ```bash
   .venv/bin/python scripts/test_hardware.py --test tof
   .venv/bin/python scripts/test_hardware.py --test display
   .venv/bin/python scripts/test_hardware.py --test audio
   .venv/bin/python scripts/test_hardware.py --test servos
   .venv/bin/python scripts/test_hardware.py --test motor
   .venv/bin/python scripts/test_hardware.py --test camera
   .venv/bin/python scripts/test_hardware.py --test stream   # Open http://192.168.137.17:8080/ on your PC
   .venv/bin/python scripts/test_hardware.py --test ai       # Verify YOLO11n + Qwen2.5 + Vosk + Piper
   .venv/bin/python scripts/test_hardware.py --test gps      # Check NMEA GPS & optional compass
   ```
4. Run the car controller & open the **PC App** (`pc_app\Start_Car_And_Open_App.bat` or `pc_app\Open_Car_App.bat` on Windows) or open **`https://<car-ip>:8443/phone`** on your smartphone for outdoor GPS follow:
   ```bash
   .venv/bin/python -m car.brain --mode idle
   .venv/bin/python -m car.brain --mode gps_follow
   .venv/bin/python -m car.brain --mode follow
   .venv/bin/python -m car.brain --mode autonomous
   .venv/bin/python -m car.brain --mode face-demo
   .venv/bin/python -m car.brain --mode teleop
   ```
