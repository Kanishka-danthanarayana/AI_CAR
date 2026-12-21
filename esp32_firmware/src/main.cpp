/*
 * ESP32-D Real-Time Co-Processor ("Spinal Cord") for Orange Pi Zero 3W AI Car
 *
 * Responsibilities (100 Hz deterministic loop):
 *  - Multi-VL53L0X ToF Array via TCA9548A 0x70 mux (CH0..CH5: Front C/L/R, Cliff, Rear L/R) or Dual XSHUT fallback (0x30/0x31)
 *  - Real-time safety supervisor (corner obstacle stop/slow, reverse stop, cliff drop, 500ms Pi watchdog)
 *  - DRV8833 20 kHz PWM drive with slew-rate ramping & auto nSLEEP power-saving
 *  - 2x GS-1502 50 Hz servos (steering + door) with auto-release to save power
 *  - 2S LiPo battery ADC monitor on GPIO34 (100k / 47k divider) + low-voltage cutoff
 *  - Expressive 240x240 ST7789 robot face over VSPI + PWM backlight auto-dimming
 *  - Framed JSON-lines protocol over UART2 (GPIO16/17 -> Pi uart7 @ 921600) + USB Serial
 */

#include <Arduino.h>
#include <Wire.h>
#include <SPI.h>
#include <VL53L0X.h>
#include <Adafruit_GFX.h>
#include <Adafruit_ST7789.h>
#include <ArduinoJson.h>

// -------------------- Pin Definitions --------------------
static constexpr int PIN_PI_RX      = 16;  // UART2 RX <- Orange Pi Pin 16 (uart7 TX)
static constexpr int PIN_PI_TX      = 17;  // UART2 TX -> Orange Pi Pin 18 (uart7 RX)

static constexpr int PIN_I2C_SDA    = 21;
static constexpr int PIN_I2C_SCL    = 22;
static constexpr int PIN_TOF_FRONT_XSHUT = 25;
static constexpr int PIN_TOF_CLIFF_XSHUT = 26;

static constexpr int PIN_TFT_SCK    = 18;
static constexpr int PIN_TFT_MOSI   = 23;
static constexpr int PIN_TFT_CS     = 5;
static constexpr int PIN_TFT_DC     = 2;
static constexpr int PIN_TFT_RST    = 4;
static constexpr int PIN_TFT_BLK    = 15;

static constexpr int PIN_MOTOR_IN1  = 32;
static constexpr int PIN_MOTOR_IN2  = 33;
static constexpr int PIN_MOTOR_SLP  = 27;  // EEP / nSLEEP (HIGH=active, LOW=sleep)

static constexpr int PIN_SERVO_STR  = 13;
static constexpr int PIN_SERVO_DOOR = 14;

static constexpr int PIN_BATT_ADC   = 34;  // 2S LiPo -> 100k -> GPIO34 -> 47k -> GND

// Car light system PWM outputs
static constexpr int PIN_LIGHT_HEAD  = 19;  // Front matrix headlights (always free)
static constexpr int PIN_LIGHT_TAIL  = 25;  // Taillights/Brake (only when hasTcaMux == true)
static constexpr int PIN_LIGHT_UNDER = 26;  // Ambient underglow (only when hasTcaMux == true)

// -------------------- PWM Channels --------------------
static constexpr int CH_MOTOR_IN1    = 0;
static constexpr int CH_MOTOR_IN2    = 1;
static constexpr int CH_SERVO_STR    = 2;
static constexpr int CH_SERVO_DOOR   = 3;
static constexpr int CH_TFT_BLK      = 4;
static constexpr int CH_LIGHT_HEAD   = 5;
static constexpr int CH_LIGHT_TAIL   = 6;
static constexpr int CH_LIGHT_UNDER  = 7;

static constexpr int MOTOR_PWM_FREQ  = 20000;
static constexpr int MOTOR_PWM_BITS  = 10;   // 0..1023
static constexpr int SERVO_PWM_FREQ  = 50;
static constexpr int SERVO_PWM_BITS  = 16;   // 0..65535 (20ms period)
static constexpr int BLK_PWM_FREQ    = 5000;
static constexpr int BLK_PWM_BITS    = 8;
static constexpr int LIGHT_PWM_FREQ  = 5000;
static constexpr int LIGHT_PWM_BITS  = 8;

// -------------------- Calibration & Thresholds --------------------
static constexpr float MAX_THROTTLE      = 0.75f;
static constexpr float SLEW_RATE_PER_S   = 2.8f;   // smooth ramp avoids 2S voltage sag
static constexpr int   STEER_MIN_US      = 1050;
static constexpr int   STEER_CENTER_US   = 1500;
static constexpr int   STEER_MAX_US      = 1950;
static constexpr int   DOOR_CLOSED_US    = 1100;
static constexpr int   DOOR_OPEN_US      = 1900;

static constexpr int   OBSTACLE_STOP_MM  = 160;
static constexpr int   OBSTACLE_SLOW_MM  = 320;
static constexpr int   CLIFF_DROP_MM     = 115;
static constexpr int   CENTER_DROP_MM    = 145;  // tilted-down front/rear center stairs threshold
static constexpr int   CENTER_OBS_MM     = 45;   // tilted-down front/rear center close wall stop

// 100k + 47k voltage divider ratio = (100 + 47) / 47
static constexpr float BATT_DIV_RATIO    = 147.0f / 47.0f;
static constexpr float BATT_CUTOFF_V     = 6.40f;  // hard motor cutoff to protect 2S LiPo
static constexpr float BATT_LOW_V        = 6.80f;

static constexpr uint32_t PI_WATCHDOG_MS   = 550;
static constexpr uint32_t SERVO_HOLD_MS    = 650;
static constexpr uint32_t TELEMETRY_HZ_MS  = 25;   // 40 Hz telemetry to Pi

// -------------------- Globals --------------------
HardwareSerial PiSerial(2);
enum TofSlot : uint8_t {
  TOF_FRONT_C = 0,  // CH0: Front-Center (tilted ~35-45 deg down: stairs + close wall)
  TOF_REAR_C  = 1,  // CH1: Rear-Center (tilted ~35-45 deg down: rev stairs + close wall); legacy Cliff in direct XSHUT mode
  TOF_CLIFF   = 1,  // Alias for legacy 2-sensor direct XSHUT fallback
  TOF_FRONT_L = 2,  // CH2: Front-Left corner (level)
  TOF_FRONT_R = 3,  // CH3: Front-Right corner (level)
  TOF_REAR_L  = 4,  // CH4: Rear-Left corner (level)
  TOF_REAR_R  = 5,  // CH5: Rear-Right corner (level)
  TOF_COUNT   = 6
};
static constexpr uint8_t TCA9548A_ADDR = 0x70;
VL53L0X  tofSensors[TOF_COUNT];
bool     tofOk[TOF_COUNT]     = {false};
int      tofMm[TOF_COUNT]     = {-1, -1, -1, -1, -1, -1};
uint32_t tofLastMs[TOF_COUNT] = {0};
bool     hasTcaMux            = false;

SPIClass vspi(VSPI);
Adafruit_ST7789 tft(&vspi, PIN_TFT_CS, PIN_TFT_DC, PIN_TFT_RST);

// Command state from Orange Pi
float targetThrottle = 0.0f;
float targetSteer    = 0.0f;
bool  targetDoorOpen = false;
bool  bypassSafety   = false;
bool  ecoMode        = false;
uint8_t targetBlk    = 200;
uint8_t targetHeadlight = 0;
uint8_t targetTaillight = 0;
uint8_t targetUnderglow = 0;
bool    targetHazard    = false;
bool    lightsRearAttached = false;
String targetMood    = "sleeping";
float targetGaze     = 0.0f;
String statusBanner  = "BOOT";
uint32_t lastPiCmdMs = 0;

// Real-time actuator & sensor state
float actualThrottle = 0.0f;
float lastSteerSent  = -99.0f;
int   lastDoorSent   = -1;
uint32_t steerMovedMs = 0;
uint32_t doorMovedMs  = 0;
bool steerReleased    = false;
bool doorReleased     = false;

float battV = 7.8f;
int battPct = 80;
bool lowBattLockout = false;
String safetyReason = "WAIT_PI";

// Face render cache
String drawnMood = "";
float drawnGaze  = -99.0f;
bool drawnBlink  = false;
String drawnBar  = "";
uint8_t currentBlk = 200;

static char piBuf[256];
static size_t piBufLen = 0;
static char usbBuf[256];
static size_t usbBufLen = 0;

// -------------------- Helpers --------------------
static uint32_t usToDuty16(float us) {
  float frac = constrain(us, 500.0f, 2500.0f) / 20000.0f;
  return (uint32_t)(frac * 65535.0f + 0.5f);
}

static void setMotorHardware(float thr) {
  float clamped = constrain(thr, -1.0f, 1.0f);
  if (fabsf(clamped) < 0.02f) {
    ledcWrite(CH_MOTOR_IN1, 0);
    ledcWrite(CH_MOTOR_IN2, 0);
    digitalWrite(PIN_MOTOR_SLP, LOW);  // sleep DRV8833 when idle to save power
    return;
  }
  digitalWrite(PIN_MOTOR_SLP, HIGH);
  uint32_t duty = (uint32_t)(fabsf(clamped) * MAX_THROTTLE * 1023.0f);
  if (clamped > 0.0f) {
    ledcWrite(CH_MOTOR_IN1, duty);
    ledcWrite(CH_MOTOR_IN2, 0);
  } else {
    ledcWrite(CH_MOTOR_IN1, 0);
    ledcWrite(CH_MOTOR_IN2, duty);
  }
}

static void updateServos(uint32_t now) {
  if (fabsf(targetSteer - lastSteerSent) > 0.02f) {
    float s = constrain(targetSteer, -1.0f, 1.0f);
    float pulse = (s >= 0.0f)
      ? (STEER_CENTER_US + s * (STEER_MAX_US - STEER_CENTER_US))
      : (STEER_CENTER_US + s * (STEER_CENTER_US - STEER_MIN_US));
    ledcWrite(CH_SERVO_STR, usToDuty16(pulse));
    lastSteerSent = targetSteer;
    steerMovedMs = now;
    steerReleased = false;
  } else if (!steerReleased && fabsf(targetSteer) < 0.03f && (now - steerMovedMs > SERVO_HOLD_MS)) {
    ledcWrite(CH_SERVO_STR, 0);  // release center holding current
    steerReleased = true;
  }

  int doorInt = targetDoorOpen ? 1 : 0;
  if (doorInt != lastDoorSent) {
    ledcWrite(CH_SERVO_DOOR, usToDuty16(targetDoorOpen ? DOOR_OPEN_US : DOOR_CLOSED_US));
    lastDoorSent = doorInt;
    doorMovedMs = now;
    doorReleased = false;
  } else if (!doorReleased && (now - doorMovedMs > SERVO_HOLD_MS)) {
    ledcWrite(CH_SERVO_DOOR, 0);  // stop pulses once door reaches endstop
    doorReleased = true;
  }
}

static void tcaSelect(int8_t ch) {
  Wire.beginTransmission(TCA9548A_ADDR);
  Wire.write((ch >= 0 && ch < 8) ? (uint8_t)(1u << ch) : 0u);
  Wire.endTransmission();
}

static bool initLegacyTofSlot(int pin, uint8_t idx, uint8_t addr) {
  digitalWrite(pin, HIGH);
  delay(15);
  tofSensors[idx].setTimeout(35);
  if (tofSensors[idx].init()) {
    tofSensors[idx].setAddress(addr);
    tofSensors[idx].startContinuous(20);
    tofOk[idx] = true;
    return true;
  }
  digitalWrite(pin, LOW);
  return false;
}

static void initTofSensors() {
  pinMode(PIN_TOF_FRONT_XSHUT, OUTPUT);
  pinMode(PIN_TOF_CLIFF_XSHUT, OUTPUT);
  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL, 400000);

  Wire.beginTransmission(TCA9548A_ADDR);
  hasTcaMux = (Wire.endTransmission() == 0);

  if (hasTcaMux) {
    // Keep any directly wired XSHUT pins enabled when using TCA9548A channels CH0..CH5
    digitalWrite(PIN_TOF_FRONT_XSHUT, HIGH);
    digitalWrite(PIN_TOF_CLIFF_XSHUT, HIGH);
    delay(15);
    for (uint8_t ch = 0; ch < TOF_COUNT; ++ch) {
      tcaSelect((int8_t)ch);
      delay(4);
      tofSensors[ch].setTimeout(35);
      if (tofSensors[ch].init()) {
        tofSensors[ch].startContinuous(20);
        tofOk[ch] = true;
      }
    }
    tcaSelect(-1);
    return;
  }

  // Legacy 2-sensor direct I2C fallback (XSHUT GPIO25 -> 0x30, GPIO26 -> 0x31)
  digitalWrite(PIN_TOF_FRONT_XSHUT, LOW);
  digitalWrite(PIN_TOF_CLIFF_XSHUT, LOW);
  delay(15);
  initLegacyTofSlot(PIN_TOF_FRONT_XSHUT, TOF_FRONT_C, 0x30);
  initLegacyTofSlot(PIN_TOF_CLIFF_XSHUT, TOF_CLIFF,   0x31);
}

static void readBattery() {
  uint32_t sumMv = 0;
  constexpr int SAMPLES = 8;
  for (int i = 0; i < SAMPLES; ++i) {
    sumMv += analogReadMilliVolts(PIN_BATT_ADC);
  }
  float adcV = (sumMv / (float)SAMPLES) / 1000.0f;
  float measured = adcV * BATT_DIV_RATIO;
  if (measured < 1.5f) {
    // Divider likely not connected yet during bench USB testing
    return;
  }
  battV = battV * 0.85f + measured * 0.15f;
  float pct = (battV - BATT_CUTOFF_V) / (8.40f - BATT_CUTOFF_V) * 100.0f;
  battPct = (int)constrain(pct + 0.5f, 0.0f, 100.0f);
  lowBattLockout = (battV < BATT_CUTOFF_V);
}

static int minTofValues(int a, int b, int c = -1) {
  int best = -1;
  int vals[3] = {a, b, c};
  for (int v : vals) {
    if (v >= 0 && (best < 0 || v < best)) best = v;
  }
  return best;
}

static void readTof() {
  uint32_t now = millis();
  for (uint8_t i = 0; i < TOF_COUNT; ++i) {
    if (!tofOk[i]) continue;
    if (hasTcaMux) tcaSelect((int8_t)i);
    if ((tofSensors[i].readReg(VL53L0X::RESULT_INTERRUPT_STATUS) & 0x07) != 0) {
      uint16_t d = tofSensors[i].readRangeContinuousMillimeters();
      if (tofSensors[i].timeoutOccurred()) {
        tofMm[i] = -1;
      } else {
        tofMm[i] = (d > 2200) ? 2200 : (int)d;
        tofLastMs[i] = now;
      }
    } else if (tofLastMs[i] > 0 && (now - tofLastMs[i] > 200)) {
      tofMm[i] = -1;
    }
  }
  if (hasTcaMux) tcaSelect(-1);
}

static float evaluateSafety(uint32_t now, float reqThr) {
  if (lowBattLockout) {
    safetyReason = "LOW_BATT";
    return 0.0f;
  }
  if (now - lastPiCmdMs > PI_WATCHDOG_MS && fabsf(reqThr) > 0.02f) {
    safetyReason = "WATCHDOG_STOP";
    return 0.0f;
  }
  if (bypassSafety) {
    safetyReason = (fabsf(reqThr) > 0.02f) ? "SAFETY_BYPASS" : "MANUAL_IDLE";
    return reqThr;
  }
  if (hasTcaMux) {
    // 6-ToF tilted-center layout: CH0=FC tilted ↓, CH1=RC tilted ↓, CH2..CH5=4 level corners
    bool anyFrontCornerOk = tofOk[TOF_FRONT_L] || tofOk[TOF_FRONT_R];
    int frontCornerMin = minTofValues(tofMm[TOF_FRONT_L], tofMm[TOF_FRONT_R]);
    bool anyRearCornerOk = tofOk[TOF_REAR_L] || tofOk[TOF_REAR_R];
    int rearCornerMin = minTofValues(tofMm[TOF_REAR_L], tofMm[TOF_REAR_R]);

    if (reqThr > 0.02f) {
      if (tofOk[TOF_FRONT_C]) {
        if (tofMm[TOF_FRONT_C] < 0) {
          safetyReason = "TOF_FAULT_FRONT";
          return 0.0f;
        }
        if (tofMm[TOF_FRONT_C] > CENTER_DROP_MM) {
          safetyReason = "CLIFF_DROP";
          return 0.0f;
        }
        if (tofMm[TOF_FRONT_C] < CENTER_OBS_MM) {
          safetyReason = "OBSTACLE_STOP";
          return 0.0f;
        }
      }
      if (anyFrontCornerOk && frontCornerMin < 0) {
        safetyReason = "TOF_FAULT_FRONT";
        return 0.0f;
      }
      if (frontCornerMin >= 0 && frontCornerMin < OBSTACLE_STOP_MM) {
        safetyReason = "OBSTACLE_STOP";
        return 0.0f;
      }
      if (frontCornerMin >= 0 && frontCornerMin < OBSTACLE_SLOW_MM) {
        float span = (float)(OBSTACLE_SLOW_MM - OBSTACLE_STOP_MM);
        float scale = max(0.30f, (frontCornerMin - OBSTACLE_STOP_MM) / span);
        safetyReason = "OBSTACLE_SLOW";
        return reqThr * scale;
      }
    } else if (reqThr < -0.02f) {
      if (tofOk[TOF_REAR_C]) {
        if (tofMm[TOF_REAR_C] < 0) {
          safetyReason = "TOF_FAULT_REAR";
          return 0.0f;
        }
        if (tofMm[TOF_REAR_C] > CENTER_DROP_MM) {
          safetyReason = "REAR_CLIFF";
          return 0.0f;
        }
        if (tofMm[TOF_REAR_C] < CENTER_OBS_MM) {
          safetyReason = "REAR_STOP";
          return 0.0f;
        }
      }
      if (anyRearCornerOk && rearCornerMin < 0) {
        safetyReason = "TOF_FAULT_REAR";
        return 0.0f;
      }
      if (rearCornerMin >= 0 && rearCornerMin < OBSTACLE_STOP_MM) {
        safetyReason = "REAR_STOP";
        return 0.0f;
      }
      if (rearCornerMin >= 0 && rearCornerMin < OBSTACLE_SLOW_MM) {
        float span = (float)(OBSTACLE_SLOW_MM - OBSTACLE_STOP_MM);
        float scale = max(0.35f, (rearCornerMin - OBSTACLE_STOP_MM) / span);
        safetyReason = "REAR_SLOW";
        return reqThr * scale;
      }
    }
  } else {
    // Legacy 2-sensor direct XSHUT fallback (TOF_FRONT_C level, TOF_CLIFF straight down)
    bool anyFrontOk = tofOk[TOF_FRONT_C] || tofOk[TOF_FRONT_L] || tofOk[TOF_FRONT_R];
    int frontMin = minTofValues(tofMm[TOF_FRONT_C], tofMm[TOF_FRONT_L], tofMm[TOF_FRONT_R]);
    bool anyRearOk = tofOk[TOF_REAR_L] || tofOk[TOF_REAR_R];
    int rearMin = minTofValues(tofMm[TOF_REAR_L], tofMm[TOF_REAR_R]);

    if (reqThr > 0.02f) {
      if (tofOk[TOF_CLIFF] && tofMm[TOF_CLIFF] < 0) {
        safetyReason = "TOF_FAULT_CLIFF";
        return 0.0f;
      }
      if (tofOk[TOF_CLIFF] && tofMm[TOF_CLIFF] > CLIFF_DROP_MM) {
        safetyReason = "CLIFF_DROP";
        return 0.0f;
      }
      if (anyFrontOk && frontMin < 0) {
        safetyReason = "TOF_FAULT_FRONT";
        return 0.0f;
      }
      if (frontMin >= 0 && frontMin < OBSTACLE_STOP_MM) {
        safetyReason = "OBSTACLE_STOP";
        return 0.0f;
      }
      if (frontMin >= 0 && frontMin < OBSTACLE_SLOW_MM) {
        float span = (float)(OBSTACLE_SLOW_MM - OBSTACLE_STOP_MM);
        float scale = max(0.30f, (frontMin - OBSTACLE_STOP_MM) / span);
        safetyReason = "OBSTACLE_SLOW";
        return reqThr * scale;
      }
    } else if (reqThr < -0.02f && anyRearOk) {
      if (rearMin < 0) {
        safetyReason = "TOF_FAULT_REAR";
        return 0.0f;
      }
      if (rearMin < OBSTACLE_STOP_MM) {
        safetyReason = "REAR_STOP";
        return 0.0f;
      }
      if (rearMin < OBSTACLE_SLOW_MM) {
        float span = (float)(OBSTACLE_SLOW_MM - OBSTACLE_STOP_MM);
        float scale = max(0.35f, (rearMin - OBSTACLE_STOP_MM) / span);
        safetyReason = "REAR_SLOW";
        return reqThr * scale;
      }
    }
  }
  if (now - lastPiCmdMs > PI_WATCHDOG_MS) {
    safetyReason = "WAIT_PI";
  } else {
    safetyReason = (fabsf(reqThr) > 0.02f) ? "OK" : "IDLE";
  }
  return reqThr;
}

// -------------------- ST7789 Face Renderer --------------------
static void setBacklight(uint8_t lvl) {
  if (lvl != currentBlk) {
    currentBlk = lvl;
    ledcWrite(CH_TFT_BLK, lvl);
  }
}

static uint16_t moodBgColor(const String &m) {
  if (m == "alert" || m == "cliff_panic") return tft.color565(35, 10, 12);
  if (m == "listening") return tft.color565(12, 22, 42);
  if (m == "speaking")  return tft.color565(10, 26, 36);
  if (m == "sleeping")  return tft.color565(8, 10, 16);
  return tft.color565(10, 16, 26);
}

static uint16_t moodFgColor(const String &m) {
  if (m == "cliff_panic") return tft.color565(255, 70, 70);
  if (m == "alert")       return tft.color565(255, 180, 40);
  if (m == "listening")   return tft.color565(96, 175, 255);
  if (m == "speaking")    return tft.color565(64, 235, 175);
  if (m == "sleeping")    return tft.color565(120, 140, 165);
  return tft.color565(75, 210, 255);
}

static void renderFace(uint32_t now) {
  bool blink = ((now % 4200) < 130);
  String bar = String(battPct) + "% " + String(battV, 1) + "V | " + safetyReason;
  bool moodChanged = (targetMood != drawnMood);
  bool faceChanged = moodChanged || (fabsf(targetGaze - drawnGaze) > 0.08f) || (blink != drawnBlink);

  if (faceChanged) {
    uint16_t bg = moodBgColor(targetMood);
    uint16_t fg = moodFgColor(targetMood);
    if (moodChanged) {
      tft.fillRect(0, 0, 240, 206, bg);
    } else {
      tft.fillRect(28, 44, 184, 150, bg);
    }

    int gx = (int)(constrain(targetGaze, -1.0f, 1.0f) * 10.0f);
    if (targetMood == "sleeping" || blink) {
      tft.fillRoundRect(46, 86, 52, 6, 3, fg);
      tft.fillRoundRect(142, 86, 52, 6, 3, fg);
    } else if (targetMood == "cliff_panic" || targetMood == "alert") {
      tft.fillCircle(72 + gx, 88, 22, fg);
      tft.fillCircle(168 + gx, 88, 22, fg);
      tft.fillCircle(72 + gx, 88, 7, bg);
      tft.fillCircle(168 + gx, 88, 7, bg);
    } else {
      tft.fillRoundRect(46, 58, 52, 60, 18, fg);
      tft.fillRoundRect(142, 58, 52, 60, 18, fg);
      tft.fillCircle(72 + gx, 88, 9, bg);
      tft.fillCircle(168 + gx, 88, 9, bg);
    }

    // Mouth
    if (targetMood == "speaking") {
      int h = ((now / 120) % 2) ? 18 : 8;
      tft.fillRoundRect(92, 154 - h / 2, 56, h, 4, fg);
    } else if (targetMood == "happy") {
      tft.fillRoundRect(94, 154, 52, 8, 4, fg);
    } else if (targetMood == "listening") {
      tft.drawCircle(120, 156, 12, fg);
    } else if (targetMood == "alert" || targetMood == "cliff_panic") {
      tft.fillRect(96, 158, 48, 6, fg);
    } else {
      tft.fillRect(98, 156, 44, 4, fg);
    }

    drawnMood = targetMood;
    drawnGaze = targetGaze;
    drawnBlink = blink;
  }

  if (bar != drawnBar) {
    tft.fillRect(0, 206, 240, 34, tft.color565(18, 24, 34));
    tft.setTextSize(1);
    tft.setTextColor(tft.color565(210, 225, 240));
    tft.setCursor(10, 219);
    tft.print(bar.substring(0, 36));
    drawnBar = bar;
  }
}

// -------------------- JSON Command Parser --------------------
static void handleJsonLine(const char *line) {
  JsonDocument doc;
  DeserializationError err = deserializeJson(doc, line);
  if (err) return;

  lastPiCmdMs = millis();
  if (doc["estop"] | false) {
    targetThrottle = 0.0f;
    targetSteer = 0.0f;
    actualThrottle = 0.0f;
    setMotorHardware(0.0f);
  }
  if (!doc["t"].isNull())      targetThrottle = constrain((float)doc["t"], -1.0f, 1.0f);
  if (!doc["s"].isNull())      targetSteer    = constrain((float)doc["s"], -1.0f, 1.0f);
  if (!doc["d"].isNull())      targetDoorOpen = ((int)doc["d"] != 0);
  if (!doc["b"].isNull())      bypassSafety   = ((int)doc["b"] != 0);
  if (!doc["g"].isNull())      targetGaze     = constrain((float)doc["g"], -1.0f, 1.0f);
  if (!doc["l"].isNull())      targetBlk      = (uint8_t)constrain((int)doc["l"], 0, 255);
  if (!doc["hl"].isNull())     targetHeadlight = (uint8_t)constrain((int)doc["hl"], 0, 255);
  if (!doc["tl"].isNull())     targetTaillight = (uint8_t)constrain((int)doc["tl"], 0, 255);
  if (!doc["ug"].isNull())     targetUnderglow = (uint8_t)constrain((int)doc["ug"], 0, 255);
  if (!doc["hz"].isNull())     targetHazard    = ((int)doc["hz"] != 0);
  if (!doc["p"].isNull())      ecoMode        = (String((const char *)doc["p"]) == "eco");
  if (!doc["m"].isNull())      targetMood     = String((const char *)doc["m"]);
}

static void pollStream(Stream &st, char *buf, size_t &len, size_t maxLen) {
  while (st.available()) {
    char ch = (char)st.read();
    if (ch == '\r') continue;
    if (ch == '\n') {
      buf[len] = '\0';
      if (len > 0) handleJsonLine(buf);
      len = 0;
    } else if (len + 1 < maxLen) {
      buf[len++] = ch;
    } else {
      len = 0;
    }
  }
}

// -------------------- Setup & Loop --------------------
void setup() {
  Serial.begin(115200);
  PiSerial.begin(921600, SERIAL_8N1, PIN_PI_RX, PIN_PI_TX);

  pinMode(PIN_MOTOR_SLP, OUTPUT);
  digitalWrite(PIN_MOTOR_SLP, LOW);

  ledcSetup(CH_MOTOR_IN1, MOTOR_PWM_FREQ, MOTOR_PWM_BITS);
  ledcSetup(CH_MOTOR_IN2, MOTOR_PWM_FREQ, MOTOR_PWM_BITS);
  ledcAttachPin(PIN_MOTOR_IN1, CH_MOTOR_IN1);
  ledcAttachPin(PIN_MOTOR_IN2, CH_MOTOR_IN2);
  setMotorHardware(0.0f);

  ledcSetup(CH_SERVO_STR, SERVO_PWM_FREQ, SERVO_PWM_BITS);
  ledcSetup(CH_SERVO_DOOR, SERVO_PWM_FREQ, SERVO_PWM_BITS);
  ledcAttachPin(PIN_SERVO_STR, CH_SERVO_STR);
  ledcAttachPin(PIN_SERVO_DOOR, CH_SERVO_DOOR);
  ledcWrite(CH_SERVO_STR, usToDuty16(STEER_CENTER_US));
  ledcWrite(CH_SERVO_DOOR, usToDuty16(DOOR_CLOSED_US));
  steerMovedMs = doorMovedMs = millis();

  ledcSetup(CH_TFT_BLK, BLK_PWM_FREQ, BLK_PWM_BITS);
  ledcAttachPin(PIN_TFT_BLK, CH_TFT_BLK);
  setBacklight(180);

  ledcSetup(CH_LIGHT_HEAD, LIGHT_PWM_FREQ, LIGHT_PWM_BITS);
  ledcAttachPin(PIN_LIGHT_HEAD, CH_LIGHT_HEAD);
  ledcWrite(CH_LIGHT_HEAD, 0);

  analogReadResolution(12);
  analogSetPinAttenuation(PIN_BATT_ADC, ADC_11db);

  vspi.begin(PIN_TFT_SCK, -1, PIN_TFT_MOSI, PIN_TFT_CS);
  tft.init(240, 240, SPI_MODE3);
  tft.setRotation(0);
  tft.setSPISpeed(40000000);
  tft.fillScreen(tft.color565(8, 10, 16));

  initTofSensors();
  // Only repurpose GPIO25/26 as taillight/underglow PWM when TCA9548A mux is detected
  if (hasTcaMux) {
    ledcSetup(CH_LIGHT_TAIL, LIGHT_PWM_FREQ, LIGHT_PWM_BITS);
    ledcAttachPin(PIN_LIGHT_TAIL, CH_LIGHT_TAIL);
    ledcWrite(CH_LIGHT_TAIL, 0);
    ledcSetup(CH_LIGHT_UNDER, LIGHT_PWM_FREQ, LIGHT_PWM_BITS);
    ledcAttachPin(PIN_LIGHT_UNDER, CH_LIGHT_UNDER);
    ledcWrite(CH_LIGHT_UNDER, 0);
    lightsRearAttached = true;
  }
  lastPiCmdMs = 0;
}

void loop() {
  static uint32_t lastControlMs = 0;
  static uint32_t lastTelemMs = 0;
  static uint32_t lastFaceMs = 0;
  static uint32_t lastBattMs = 0;

  pollStream(PiSerial, piBuf, piBufLen, sizeof(piBuf));
  pollStream(Serial, usbBuf, usbBufLen, sizeof(usbBuf));

  uint32_t now = millis();

  if (now - lastBattMs >= 250) {
    lastBattMs = now;
    readBattery();
  }

  // 100 Hz deterministic safety + motor/servo control
  if (now - lastControlMs >= 10) {
    float dt = (now - lastControlMs) / 1000.0f;
    lastControlMs = now;

    readTof();
    float safeTarget = evaluateSafety(now, targetThrottle);
    if (safeTarget == 0.0f && (safetyReason == "CLIFF_DROP" || safetyReason == "REAR_CLIFF" || safetyReason == "OBSTACLE_STOP" || safetyReason == "REAR_STOP" || safetyReason == "WATCHDOG_STOP")) {
      actualThrottle = 0.0f;  // instant emergency stop
    } else {
      float maxStep = SLEW_RATE_PER_S * dt;
      float diff = safeTarget - actualThrottle;
      actualThrottle += constrain(diff, -maxStep, maxStep);
    }
    setMotorHardware(actualThrottle);
    updateServos(now);

    uint8_t blk = ecoMode ? min((uint8_t)65, targetBlk) : targetBlk;
    if (lowBattLockout) blk = min((uint8_t)40, blk);
    setBacklight(blk);

    // Drive car lighting system (hazard blinks @ 2 Hz; brake/reverse auto-boosts taillights)
    bool hzOn = ((now / 250) % 2) == 0;
    uint8_t hlOut = targetHazard ? (hzOn ? max((uint8_t)180, targetHeadlight) : (uint8_t)0) : targetHeadlight;
    bool braking = (actualThrottle < -0.04f) || (safetyReason == "OBSTACLE_STOP") || (safetyReason == "CLIFF_DROP") || (safetyReason == "REAR_CLIFF") || (safetyReason == "REAR_STOP");
    uint8_t tlOut = braking ? (uint8_t)255 : (targetHazard ? (hzOn ? (uint8_t)220 : (uint8_t)0) : targetTaillight);
    uint8_t ugOut = ecoMode ? (uint8_t)0 : targetUnderglow;
    ledcWrite(CH_LIGHT_HEAD, hlOut);
    if (lightsRearAttached) {
      ledcWrite(CH_LIGHT_TAIL, tlOut);
      ledcWrite(CH_LIGHT_UNDER, ugOut);
    }
  }

  // ~15 Hz expressive ST7789 face update (only redraws on changes)
  if (now - lastFaceMs >= 66) {
    lastFaceMs = now;
    renderFace(now);
  }

  // 40 Hz telemetry back to Orange Pi
  if (now - lastTelemMs >= TELEMETRY_HZ_MS) {
    lastTelemMs = now;
    bool anyFrontOk = tofOk[TOF_FRONT_C] || tofOk[TOF_FRONT_L] || tofOk[TOF_FRONT_R];
    bool anyRearOk  = tofOk[TOF_REAR_C] || tofOk[TOF_REAR_L] || tofOk[TOF_REAR_R];
    int  fMin       = hasTcaMux
      ? minTofValues(tofMm[TOF_FRONT_L], tofMm[TOF_FRONT_R])
      : minTofValues(tofMm[TOF_FRONT_C], tofMm[TOF_FRONT_L], tofMm[TOF_FRONT_R]);
    int  cVal       = hasTcaMux ? tofMm[TOF_FRONT_C] : tofMm[TOF_CLIFF];
    char out[288];
    snprintf(
      out, sizeof(out),
      "{\"f\":%d,\"c\":%d,\"fc\":%d,\"fl\":%d,\"fr\":%d,\"rc\":%d,\"rl\":%d,\"rr\":%d,"
      "\"bv\":%.2f,\"bp\":%d,\"st\":\"%s\",\"thr\":%.2f,\"fo\":%d,\"co\":%d,\"ro\":%d,\"rco\":%d,\"tc\":%d}\n",
      fMin, cVal, tofMm[TOF_FRONT_C], tofMm[TOF_FRONT_L], tofMm[TOF_FRONT_R],
      tofMm[TOF_REAR_C], tofMm[TOF_REAR_L], tofMm[TOF_REAR_R],
      battV, battPct, safetyReason.c_str(), actualThrottle,
      anyFrontOk ? 1 : 0, tofOk[TOF_FRONT_C] ? 1 : 0, anyRearOk ? 1 : 0,
      tofOk[TOF_REAR_C] ? 1 : 0, hasTcaMux ? 1 : 0
    );
    PiSerial.print(out);
  }
}
