# ESP32-D Real-Time Co-Processor ("Spinal Cord")

Offloads all deterministic 100 Hz hardware control, safety stops, servo timing,
ST7789 face rendering, and 2S LiPo battery ADC monitoring from the Orange Pi Zero 3W.

## Pinout Summary (3.3V Logic)
- **UART2 -> Orange Pi `uart7`**: `GPIO16` (RX2 <- Pi Pin 16 TX), `GPIO17` (TX2 -> Pi Pin 18 RX) @ `921600` baud
- **I2C ToF Sensors**: `GPIO21` (SDA), `GPIO22` (SCL), `GPIO25` (Front XSHUT -> `0x30`), `GPIO26` (Cliff XSHUT -> `0x31`)
- **ST7789 240x240 Display (VSPI)**: `GPIO18` (SCK), `GPIO23` (MOSI), `GPIO5` (CS), `GPIO2` (DC), `GPIO4` (RST), `GPIO15` (BLK PWM)
- **DRV8833 Motor**: `GPIO32` (IN1), `GPIO33` (IN2), `GPIO27` (EEP/nSLEEP)
- **GS-1502 Servos**: `GPIO13` (Steering), `GPIO14` (Door)
- **Battery Divider (2S 7.4V LiPo)**: `GPIO34` (`100k` to LiPo+, `47k` to GND, `0.1uF` cap across `47k`)

## Flash via PlatformIO
```bash
cd ~/car_app/esp32_firmware
pio run -t upload
```
