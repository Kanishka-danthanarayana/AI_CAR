# Orange Pi Zero 3W + ESP32-D — Dual-Brain Wiring Guide

Interactive schematic: open `docs/wiring_diagram.html` in any browser.

> **Safety Rules Before Powering On**
> 1. **Common Ground:** Connect `GND` of the **2S 7.4V LiPo**, **5V Buck**, **Mini360 4.2V Buck**, **Orange Pi Zero 3W**, **ESP32-D**, **DRV8833**, **Servos**, and **all sensors** together.
> 2. **Never Double-Power 5V:** Power the Orange Pi via **USB-C 5V IN** OR **Pin 2 + Pin 6 GND**—never both at once.
> 3. **Verify 4.2V Before Plugging Servos:** Set the Mini360 Buck to **4.2V** with a multimeter before wiring the DRV8833 or GS-1502 servos.
> 4. **Battery Divider Check:** `LiPo+` → **`100 kΩ`** → **`GPIO34`** → **`47 kΩ`** → **`GND`** (plus optional `0.1 µF` ceramic cap across `47 kΩ`). At `8.4V` full charge, `GPIO34` sees **`2.69V`** (safe for 3.3V ADC).

---

## 1. Power Distribution & Battery ADC

```text
2S 7.4V LiPo Battery (6.4V Cutoff – 8.4V Full)
  ├──► Fixed 5V Buck (≥3A) ──► Orange Pi Zero 3W (USB-C 5V IN)
  │                         ├─► ESP32-D VIN (5V)
  │                         └─► MAX98357A VIN (via Pi Pin 4 5V)
  ├──► Mini360 Buck (4.2V)  ──► DRV8833 VCC/VM + Steering Servo (+) + Door Servo (+)
  └──► 100kΩ / 47kΩ Divider ──► ESP32-D GPIO34 (ADC1_CH6)
```

---

## 2. Orange Pi Zero 3W ↔ ESP32-D Bridge (3.3V UART7 @ 921600)

| Orange Pi Pin | SoC Name | ESP32-D Pin | Notes |
|---|---|---|---|
| **Pin 16** | `PL2` (`uart7` TX) | **GPIO16** (`RX2`) | Pi → ESP32 commands |
| **Pin 18** | `PL3` (`uart7` RX) | **GPIO17** (`TX2`) | ESP32 → Pi 40 Hz telemetry |
| **Pin 20** | `GND` | **GND** | UART reference ground |

*(Enable `uart7` in `/boot/orangepiEnv.txt` and reboot so `/dev/ttyAS7` / `/dev/ttyS7` activates.)*

---

## 3. ESP32-D Real-Time Peripherals

### A. Dual VL53L0X ToF Sensors (I2C @ 400 kHz)
| Module Pin | ESP32-D Pin | Notes |
|---|---|---|
| Both `VCC` | **3V3** | 3.3V only |
| Both `GND` | **GND** | Common ground |
| Both `SDA` | **GPIO21** | Shared I2C SDA |
| Both `SCL` | **GPIO22** | Shared I2C SCL |
| **Front** `XSHUT` | **GPIO25** | Assigned `0x30` at boot |
| **Cliff** `XSHUT` | **GPIO26** | Assigned `0x31` at boot |

### B. 1.3" ST7789 IPS Display (VSPI + PWM Backlight)
| ST7789 Pin | ESP32-D Pin | Notes |
|---|---|---|
| `VCC` / `GND` | **3V3** / **GND** | 3.3V power |
| `SCL` / `SCK` | **GPIO18** | VSPI SCK (40 MHz) |
| `SDA` / `MOSI` | **GPIO23** | VSPI MOSI |
| `CS` *(if present)* | **GPIO5** | VSPI CS |
| `DC` | **GPIO2** | Data / Command |
| `RES` / `RST` | **GPIO4** | Hardware reset |
| `BLK` | **GPIO15** | PWM backlight (auto-dims in Eco sleep) |

### C. DRV8833 Motor + 2× GS-1502 Servos
| Signal | ESP32-D Pin | Notes |
|---|---|---|
| DRV8833 `IN1` / `IN2` | **GPIO32** / **GPIO33** | 20 kHz LEDC PWM |
| DRV8833 `EEP` / `nSLEEP` | **GPIO27** | Auto-sleep (`LOW`) when idle |
| Steering Servo Signal | **GPIO13** | 50 Hz PWM (auto-released at center) |
| Door Servo Signal | **GPIO14** | 50 Hz PWM (auto-released after move) |

---

## 4. Orange Pi Zero 3W Audio & Vision (Unchanged)
- **I2S0 Audio (`sndi2s0`)**: INMP441 Mic (`Pin 1` 3.3V, `Pin 14` GND + L/R, `Pin 12` SCK, `Pin 35` WS, `Pin 38` SD) & MAX98357A (`Pin 4` 5V, `Pin 39` GND, `Pin 12` BCLK, `Pin 35` LRC, `Pin 40` DIN).
- **1080P USB Camera**: Orange Pi USB-C Host/OTG port via `5.1 kΩ` OTG adapter (`/dev/video0`).
- **Newly Freed Orange Pi Pins**: Pins `3, 5, 11, 13, 15, 19, 22, 23, 24, 29, 31, 32, 33, 36, 37` are now completely free!
