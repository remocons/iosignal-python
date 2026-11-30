# example: kind=main; title=전등 장치 (light.1); pins=LED 8; about=보드가 전등 장치가 되어 앱에서 켜고 끕니다. 기본은 ESP32-C3 SuperMini(GPIO 8); title_en=Light device (light.1); pins_en=LED 8; about_en=The board becomes a light you turn on and off from the apps. Default: ESP32-C3 SuperMini (GPIO 8)
# main.py for a MicroPython board: the board starts its IOSignal link and becomes a light.1 device.
# Copy it to the board as /main.py (web IDE "Run as main.py" / "main.py로 실행", iosignal-repl put, or mpremote). In apps
# (remocon.kr, IOSignal Desktop) it shows as a light with on/off; the web IDE still finds the board
# ($ui t=light.1;r=1).
#
# The built-in LED by board (LED_PIN, LED_ON):
#   ESP32-C3 SuperMini        GPIO 8,  on at LOW (LED_ON = 0)    <- the default
#   ESP32 DevKit (WROOM-32)   GPIO 2,  on at HIGH (LED_ON = 1)
#   XIAO ESP32-S3             GPIO 21, on at LOW (LED_ON = 0)
#   XIAO ESP32-C3             no user LED (put an LED on a pin)
#   ESP32-C3 DevKitM-1 (GPIO 8) and ESP32-S3 DevKitC-1 (GPIO 48, 38 on v1.1) have an RGB LED (WS2812):
#   it needs the neopixel module, plain on and off does not light it.
import iosignal.board
from machine import Pin

LED_PIN = 8
LED_ON = 0  # the value that lights the LED: 0 when it is wired to 3.3 V (on at LOW), 1 when to GND

iosignal.board.start()

led = Pin(LED_PIN, Pin.OUT, value=1 - LED_ON)  # start off


def changed(d):
    led.value(LED_ON if d.get("on") == "1" else 1 - LED_ON)  # runs in the link's timer: keep it short


lamp = iosignal.board.device(type="light.1", state="on=0", on_change=changed)

# Your own code can change the state too; apps see it at once:
#   lamp.set(on="1")
