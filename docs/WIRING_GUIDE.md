# Orange Pi Zero 3W + ESP32-D — Dual-Brain Wiring Guide

Interactive schematic: open `docs/wiring_diagram.html` in any browser.

> **Safety Rules Before Powering On**
> 1. **Common Ground:** Connect `GND` of the **`HX-2S-JH20` 2S BMS `P-`**, **`HW-411 (XL4015E1)` 5.1V Buck**, **`Mini360 #1` 5.5V Buck**, **`Mini360 #2` 4.0V Buck**, **Orange Pi Zero 3W**, **ESP32-D**, **DRV8833**, **Servos**, **MOSFETs**, and **all sensors** together.
> 2. **2S BMS Balance Order:** Wire **`B-`** (Cell1−) first, then **`BM`** (Cell1+/Cell2− midpoint), then **`B+`** (Cell2+). Always charge and power through **`P+` / `P-`**, never raw cells. Briefly plug in the USB-C charger for 1 second the first time to wake up BMS output.
> 3. **Switch, Fuse & Bulk Caps:** Put a **≥6A Main Switch + 5A–7.5A Inline Fuse** on `P+` before all three bucks and the ADC divider (zero standby drain). Fit **`1000 µF`** (10V/16V) across the **5.1V rail** (`HW-411 XL4015E1`) and **`470 µF`** (10V/16V) across the **5.5V rail** (`Mini360 #1`).
> 4. **Never Double-Power 5V:** Power the Orange Pi via **USB-C 5V IN** OR **Pin 2 + Pin 6 GND**—never both at once.
> 5. **Verify All 3 Buck Voltages Before Plugging Anything In:** Use a multimeter on `OUT+` / `OUT-` before connecting any board or servo:
>    - **`HW-411 (XL4015E1)` → `5.10V`** *(if 2-pot CV/CC board, turn `CC` clockwise to ~3–4A)*
>    - **`Mini360 #1` → `5.50V`** *(DRV8833 `VM` + `SG90/MG90S` steering servo; 1.8A cont / 3A peak)*
>    - **`Mini360 #2` → `4.00V`** *(`GS-1502` door servo ONLY — **≤4.2V max, NEVER 5V/5.5V!**)*
>    - *Tip: The Mini360's tiny trimmer screw is very sensitive (~270° total turn) — adjust gently with a multimeter, then lock it with a tiny drop of hot glue or nail polish.*
> 6. **Battery Divider Check:** `Switched VBAT+` → **`100 kΩ`** → **`GPIO34`** → **`47 kΩ`** → **`GND`** (plus `0.1 µF` ceramic cap `104` across `47 kΩ`). At `8.4V` full charge, `GPIO34` sees **`2.69V`** (safe for 3.3V ADC).

---

## 1. Power Distribution, BMS, Charger & Battery ADC

```text
2S 7.4V LiPo / 2×18650 (2200–3000 mAh, 6.4V Cutoff – 8.4V Full)
  └── B+ / BM / B- ──► HX-2S-JH20 2S Balance BMS (10A)
                          ├── P+ / P- ◄──► USB-C 2S 8.4V 1.5A Boost Charger (B+ / B-)
                          └── P+ ──► Main Switch (≥6A) ──► Inline Fuse (5A–7.5A)
                                        ├──► HW-411 (XL4015E1, 5.10V, 5A) + 1000 µF  ──► Orange Pi (USB-C 5V IN), ESP32 VIN, MAX98357A VIN, Car Lights 5V
                                        ├──► Mini360 #1 (5.50V) + 470 µF Cap         ──► DRV8833 VM (N30 dual-shaft motor) + SG90/MG90S Steering Servo (+)
                                        ├──► Mini360 #2 (4.00V)                      ──► GS-1502 Door Servo (+) ONLY (4.2V max!)
                                        └──► 100 kΩ / 47 kΩ + 0.1 µF Divider          ──► ESP32-D GPIO34 (ADC1_CH6, ≤2.69V)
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

### A. 6× VL53L0X ToF Array via PCA9548 / TCA9548A (`0x70`) *(I2C @ 400 kHz)*
| Module / Channel | Pin / Address | Notes |
|---|---|---|
| TCA9548A `VIN` / `GND` | **3V3** / **GND** | 3.3V only |
| TCA9548A `SDA` / `SCL` | **GPIO21** / **GPIO22** | Master I2C bus (`0x70`) |
| `CH0` (`SD0/SC0`) | VL53L0X #1 (`0x29`) | Front-Center (tilted ~35–45° ↓: front stairs `>145 mm` + close wall `<45 mm`) |
| `CH1` (`SD1/SC1`) | VL53L0X #2 (`0x29`) | Rear-Center (tilted ~35–45° ↓: rear stairs `>145 mm` + close wall `<45 mm`) |
| `CH2` (`SD2/SC2`) | VL53L0X #3 (`0x29`) | Front-Left (level, `~28°`) |
| `CH3` (`SD3/SC3`) | VL53L0X #4 (`0x29`) | Front-Right (level, `~28°`) |
| `CH4` (`SD4/SC4`) | VL53L0X #5 (`0x29`) | Rear-Left (level, `~22°`, rev safety) |
| `CH5` (`SD5/SC5`) | VL53L0X #6 (`0x29`) | Rear-Right (level, `~22°`, rev safety) |

*(All 6 sensors keep default `0x29` behind the mux. Legacy dual-ToF fallback still uses `GPIO25`/`GPIO26` XSHUT if no TCA9548A is detected.)*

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

### C. DRV8833 + N30 Dual-Shaft Motor + SG90/MG90S Steering + GS-1502 Door
| Signal | ESP32-D Pin | Power Rail & Notes |
|---|---|---|
| DRV8833 `IN1` / `IN2` | **GPIO32** / **GPIO33** | 20 kHz LEDC PWM; `VM` from **`Mini360 #1` (`5.50V`)** |
| DRV8833 `EEP` / `nSLEEP` | **GPIO27** | Auto-sleep (`LOW`) when idle |
| N30 Dual-Shaft Worm Motor (`G`) | DRV8833 `OUT1` / `OUT2` | `~190 RPM` @ `5.5–6V`, 3 mm D-shaft couplers to rear wheels |
| Steering Servo (`SG90` / `MG90S 180°`) | **GPIO13** | 50 Hz PWM, powered from **`Mini360 #1` (`5.50V`)**, auto-released at center |
| Door Servo (`GS-1502` 1.5g Linear) | **GPIO14** | 50 Hz PWM, powered from **`Mini360 #2` (`4.00V` ONLY — ≤4.2V max!)**, auto-released after move |

### D. 3-Channel Car Lights PWM via 3× N-MOSFET Driver *(5 kHz LEDC)*
| Light Channel | ESP32-D Pin | MOSFET Terminals (`AO3400 / IRLZ44N`) |
|---|---|---|
| Headlights | **GPIO19** | `Q1 Gate` ← `GPIO19` (+ `10kΩ` → `GND`), `Drain` ← `HEAD LED−`, `Source` → `GND` |
| Taillights / Brake | **GPIO25** | `Q2 Gate` ← `GPIO25` (+ `10kΩ` → `GND`), `Drain` ← `TAIL LED−`, `Source` → `GND` |
| Ambient Underglow | **GPIO26** | `Q3 Gate` ← `GPIO26` (+ `10kΩ` → `GND`), `Drain` ← `GLOW LED−`, `Source` → `GND` |

*(Feed each LED strip `+` from the **`HW-411 XL4015E1` 5.1V rail** through a **100–220 Ω** current-limiting series resistor. `GPIO25`/`GPIO26` are free whenever the TCA9548A mux is fitted.)*

---

## 4. Orange Pi Zero 3W Audio, Vision & Wireless Links
- **I2S0 Audio (`sndi2s0`)**: INMP441 Mic (`Pin 1` 3.3V, `Pin 14` GND + L/R, `Pin 12` SCK, `Pin 35` WS, `Pin 38` SD) & MAX98357A (`Pin 4` 5V, `Pin 14` shared GND, `Pin 12` BCLK, `Pin 35` LRC, `Pin 40` DIN) + `4Ω 3W` cavity speaker.
- **1080P USB Camera**: Orange Pi USB-C Host/OTG port via `5.1 kΩ` OTG adapter/cable (`/dev/video0`).
- **Direct Car Wi-Fi (`Bee-Car-WiFi`) + Optional Home Wi-Fi**: Always-on WPA2 car hotspot (`ap0` @ `10.42.0.1`, ch 6) handles the phone app, live camera, joystick, Come-to-Me Wi-Fi RSSI homing, and offline AI with zero Bluetooth needed; optional Home Wi-Fi on `wlan0` adds internet (YouTube music, web search, and 1-click GitHub OTA updates).
- **Newly Freed Orange Pi Pins**: Pins `3, 5, 11, 13, 15, 19, 22, 23, 24, 29, 31, 32, 33, 36, 37, 39` are completely free!
