// CyberTwin-AGV ESP32 firmware
//
// Talks to the Raspberry Pi over UART at 115200 baud, one JSON object per line.
//   In:  {"command":"FORWARD","linear_velocity":0.5,"angular_velocity":0.0}
//   Out: {"agv_id":"AGV_ESP32","x":..,"y":..,"theta":..,"speed":..,"left_rpm":..,
//         "right_rpm":..,"battery":..,"obstacle":..,"distance_cm":..,"estop":..}
//
// Phase 2: real motor drive (L298N, PWM + direction), wheel encoders for
// odometry, an HC-SR04 that stops forward motion near an obstacle, and a
// watchdog that stops the motors when commands stop arriving.
// Build with -DSIMULATE_ODOMETRY=1 (env esp32dev-sim) to run without wheels.

#include <Arduino.h>
#include <ArduinoJson.h>
#include <math.h>

#ifndef SIMULATE_ODOMETRY
#define SIMULATE_ODOMETRY 0
#endif

// ---- Timing ----
#define BAUD_RATE 115200
const unsigned long TELEMETRY_INTERVAL_MS = 200;   // 5 Hz telemetry
const unsigned long CONTROL_INTERVAL_MS = 20;      // 50 Hz control loop
const unsigned long COMMAND_TIMEOUT_MS = 1000;     // stop if the Pi goes quiet
const unsigned long ULTRASONIC_INTERVAL_MS = 100;

// ---- Pins ----
const int PIN_MOTOR_L_PWM = 32;
const int PIN_MOTOR_L_DIR = 33;
const int PIN_MOTOR_R_PWM = 25;
const int PIN_MOTOR_R_DIR = 26;

// Note: GPIO12 is a boot strapping pin. If the right encoder holds it HIGH while
// the ESP32 resets, the board can fail to boot. Move it (for example to GPIO 34)
// on the next wiring revision.
const int PIN_ENC_L_A = 27;
const int PIN_ENC_L_B = 14;
const int PIN_ENC_R_A = 12;
const int PIN_ENC_R_B = 13;

const int PIN_US_TRIG = 5;
const int PIN_US_ECHO = 18;

// ---- Robot geometry (measure and adjust for your chassis) ----
const float WHEEL_DIAMETER_M = 0.065f;
const float WHEEL_BASE_M = 0.16f;          // distance between the two wheels
const float TICKS_PER_WHEEL_REV = 360.0f;  // encoder ticks per wheel turn
const float MAX_WHEEL_SPEED_MS = 1.0f;     // wheel speed at full PWM
const float OBSTACLE_STOP_CM = 25.0f;

// ---- PWM ----
const int PWM_FREQ_HZ = 20000;
const int PWM_BITS = 8;
const int PWM_MAX = (1 << PWM_BITS) - 1;
const int PWM_CH_L = 0;
const int PWM_CH_R = 1;

// ---- State ----
volatile long encLeft = 0;
volatile long encRight = 0;
long lastEncLeft = 0;
long lastEncRight = 0;

float currentX = 0.0f;
float currentY = 0.0f;
float currentTheta = 90.0f;  // degrees
float currentSpeed = 0.0f;   // m/s
float leftRpm = 0.0f;
float rightRpm = 0.0f;

float targetLinear = 0.0f;   // m/s
float targetAngular = 0.0f;  // rad/s
bool estopLatched = false;
bool obstacle = false;
float distanceCm = -1.0f;

unsigned long lastCommandMs = 0;
unsigned long lastTelemetryMs = 0;
unsigned long lastControlMs = 0;
unsigned long lastUltrasonicMs = 0;

// ---- Encoders ----
void IRAM_ATTR onLeftEncoder() { encLeft += (digitalRead(PIN_ENC_L_B) == HIGH) ? 1 : -1; }
void IRAM_ATTR onRightEncoder() { encRight += (digitalRead(PIN_ENC_R_B) == HIGH) ? -1 : 1; }

// ---- Motors ----
void pwmAttach(int pin, int channel) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  (void)channel;
  ledcAttach(pin, PWM_FREQ_HZ, PWM_BITS);
#else
  ledcSetup(channel, PWM_FREQ_HZ, PWM_BITS);
  ledcAttachPin(pin, channel);
#endif
}

void pwmWrite(int pin, int channel, int duty) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  (void)channel;
  ledcWrite(pin, duty);
#else
  (void)pin;
  ledcWrite(channel, duty);
#endif
}

// speed in m/s, positive is forward
void driveWheel(int pwmPin, int channel, int dirPin, float speed) {
  float level = constrain(fabsf(speed) / MAX_WHEEL_SPEED_MS, 0.0f, 1.0f);
  digitalWrite(dirPin, speed >= 0 ? HIGH : LOW);
  pwmWrite(pwmPin, channel, (int)(level * PWM_MAX));
}

void stopMotors() {
  targetLinear = 0.0f;
  targetAngular = 0.0f;
  pwmWrite(PIN_MOTOR_L_PWM, PWM_CH_L, 0);
  pwmWrite(PIN_MOTOR_R_PWM, PWM_CH_R, 0);
}

// Differential drive: turn the wanted body motion into two wheel speeds.
void applyMotion() {
  float linear = targetLinear;
  if (obstacle && linear > 0) linear = 0.0f;  // never drive forward into something
  float left = linear - targetAngular * WHEEL_BASE_M / 2.0f;
  float right = linear + targetAngular * WHEEL_BASE_M / 2.0f;
  driveWheel(PIN_MOTOR_L_PWM, PWM_CH_L, PIN_MOTOR_L_DIR, left);
  driveWheel(PIN_MOTOR_R_PWM, PWM_CH_R, PIN_MOTOR_R_DIR, right);
}

// ---- Commands ----
void handleCommand(const char* line) {
  StaticJsonDocument<256> doc;
  if (deserializeJson(doc, line)) return;  // not JSON: ignore

  const char* cmd = doc["command"] | "";
  float linear = doc["linear_velocity"] | 0.0f;
  float angular = doc["angular_velocity"] | 0.0f;
  lastCommandMs = millis();

  if (strcmp(cmd, "ESTOP") == 0) {
    estopLatched = true;
    stopMotors();
    return;
  }
  if (strcmp(cmd, "STOP") == 0) {
    // A plain STOP after an E-stop clears it, so the operator re-arms on purpose.
    estopLatched = false;
    stopMotors();
    return;
  }
  bool known = strcmp(cmd, "FORWARD") == 0 || strcmp(cmd, "BACKWARD") == 0 ||
               strcmp(cmd, "LEFT") == 0 || strcmp(cmd, "RIGHT") == 0;
  if (!known || estopLatched) return;

  targetLinear = constrain(linear, -MAX_WHEEL_SPEED_MS, MAX_WHEEL_SPEED_MS);
  targetAngular = constrain(angular, -6.0f, 6.0f);
}

// ---- Sensors ----
void readUltrasonic() {
  digitalWrite(PIN_US_TRIG, LOW);
  delayMicroseconds(2);
  digitalWrite(PIN_US_TRIG, HIGH);
  delayMicroseconds(10);
  digitalWrite(PIN_US_TRIG, LOW);
  unsigned long echoUs = pulseIn(PIN_US_ECHO, HIGH, 25000UL);  // about 4 m max
  if (echoUs == 0) {
    distanceCm = -1.0f;  // nothing in range
    obstacle = false;
    return;
  }
  distanceCm = echoUs / 58.0f;
  obstacle = distanceCm < OBSTACLE_STOP_CM;
}

// ---- Odometry ----
void updateOdometry(float dt) {
  if (dt <= 0) return;
  float dLeft, dRight;
#if SIMULATE_ODOMETRY
  float linear = (obstacle && targetLinear > 0) ? 0.0f : targetLinear;
  dLeft = (linear - targetAngular * WHEEL_BASE_M / 2.0f) * dt;
  dRight = (linear + targetAngular * WHEEL_BASE_M / 2.0f) * dt;
#else
  noInterrupts();
  long l = encLeft, r = encRight;
  interrupts();
  const float metresPerTick = (PI * WHEEL_DIAMETER_M) / TICKS_PER_WHEEL_REV;
  dLeft = (l - lastEncLeft) * metresPerTick;
  dRight = (r - lastEncRight) * metresPerTick;
  lastEncLeft = l;
  lastEncRight = r;
#endif
  float dCentre = (dLeft + dRight) / 2.0f;
  float dTheta = (dRight - dLeft) / WHEEL_BASE_M;  // radians

  float heading = currentTheta * DEG_TO_RAD + dTheta / 2.0f;
  currentX += dCentre * cosf(heading);
  currentY += dCentre * sinf(heading);
  currentTheta = fmodf(currentTheta + dTheta * RAD_TO_DEG + 360.0f, 360.0f);

  currentSpeed = dCentre / dt;
  const float wheelCircumference = PI * WHEEL_DIAMETER_M;
  leftRpm = (dLeft / dt) / wheelCircumference * 60.0f;
  rightRpm = (dRight / dt) / wheelCircumference * 60.0f;
}

void sendTelemetry() {
  StaticJsonDocument<384> doc;
  doc["agv_id"] = "AGV_ESP32";
  doc["timestamp"] = millis();
  doc["x"] = currentX;
  doc["y"] = currentY;
  doc["theta"] = currentTheta;
  doc["speed"] = currentSpeed;
  doc["left_rpm"] = (int)lroundf(leftRpm);
  doc["right_rpm"] = (int)lroundf(rightRpm);
  doc["battery"] = 12.1;  // fixed until the INA219 is wired in
  doc["obstacle"] = obstacle;
  doc["distance_cm"] = distanceCm;
  doc["estop"] = estopLatched;
  serializeJson(doc, Serial);
  Serial.println();
}

void setup() {
  Serial.begin(BAUD_RATE);
  Serial.setTimeout(20);  // readStringUntil must not stall the control loop

  pinMode(PIN_MOTOR_L_DIR, OUTPUT);
  pinMode(PIN_MOTOR_R_DIR, OUTPUT);
  pwmAttach(PIN_MOTOR_L_PWM, PWM_CH_L);
  pwmAttach(PIN_MOTOR_R_PWM, PWM_CH_R);
  stopMotors();

  pinMode(PIN_ENC_L_A, INPUT_PULLUP);
  pinMode(PIN_ENC_L_B, INPUT_PULLUP);
  pinMode(PIN_ENC_R_A, INPUT);  // see the GPIO12 note above
  pinMode(PIN_ENC_R_B, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_ENC_L_A), onLeftEncoder, RISING);
  attachInterrupt(digitalPinToInterrupt(PIN_ENC_R_A), onRightEncoder, RISING);

  pinMode(PIN_US_TRIG, OUTPUT);
  pinMode(PIN_US_ECHO, INPUT);

  unsigned long now = millis();
  lastCommandMs = lastTelemetryMs = lastControlMs = lastUltrasonicMs = now;
}

void loop() {
  unsigned long now = millis();

  if (Serial.available()) {
    String line = Serial.readStringUntil('\n');
    line.trim();
    if (line.length() > 0) handleCommand(line.c_str());
  }

  // Watchdog: if the Pi stops sending commands, stop rather than drive on.
  if ((targetLinear != 0.0f || targetAngular != 0.0f) && now - lastCommandMs > COMMAND_TIMEOUT_MS) {
    stopMotors();
  }

  if (now - lastUltrasonicMs >= ULTRASONIC_INTERVAL_MS) {
    readUltrasonic();
    lastUltrasonicMs = now;
  }

  if (now - lastControlMs >= CONTROL_INTERVAL_MS) {
    if (estopLatched) stopMotors();
    else applyMotion();
    updateOdometry((now - lastControlMs) / 1000.0f);
    lastControlMs = now;
  }

  if (now - lastTelemetryMs >= TELEMETRY_INTERVAL_MS) {
    sendTelemetry();
    lastTelemetryMs = now;
  }

  delay(1);
}
