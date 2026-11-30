# example: kind=run; title=LED 깜박이기; pins=LED 8; about=LED를 열 번 깜박입니다. 기본은 ESP32-C3 SuperMini(GPIO 8); title_en=Blink the LED; pins_en=LED 8; about_en=Blinks the LED ten times. Default: ESP32-C3 SuperMini (GPIO 8)
# Blinks the board's LED ten times. Stop (중지) or Ctrl-C stops it at once.
#
# The built-in LED by board (LED_PIN, LED_ON):
#   ESP32-C3 SuperMini        GPIO 8,  on at LOW (LED_ON = 0)    <- the default
#   ESP32 DevKit (WROOM-32)   GPIO 2,  on at HIGH (LED_ON = 1)
#   XIAO ESP32-S3             GPIO 21, on at LOW (LED_ON = 0)
#   XIAO ESP32-C3             no user LED (put an LED on a pin)
#   ESP32-C3 DevKitM-1 (GPIO 8) and ESP32-S3 DevKitC-1 (GPIO 48, 38 on v1.1) have an RGB LED (WS2812):
#   it needs the neopixel module, plain on and off does not light it.
import time

from machine import Pin

LED_PIN = 8
LED_ON = 0  # the value that lights the LED: 0 when it is wired to 3.3 V (on at LOW), 1 when to GND

led = Pin(LED_PIN, Pin.OUT, value=1 - LED_ON)  # start off
for i in range(10):
    led.value(LED_ON)
    time.sleep_ms(250)
    led.value(1 - LED_ON)
    time.sleep_ms(250)
    print("blink", i + 1)
print("done")
