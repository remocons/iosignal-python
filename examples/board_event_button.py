# example: kind=main; title=버튼 사건 (@event); pins=버튼 9, LED 8; about=BOOT 버튼을 누르면 사건 press=b1을, 1초 넘게 누르고 있으면 hold=b1을 보냅니다. 다른 장치와 앱이 받아 씁니다. LED는 앱에서 켜고 끄는 전등입니다. 기본은 ESP32-C3 SuperMini(버튼 GPIO 9, LED GPIO 8). 사건을 지원하는 보드 패키지(2026-12-07 이후)가 필요합니다; title_en=Button events (@event); pins_en=button 9, LED 8; about_en=A press of the BOOT button sends the event press=b1, holding it for a second sends hold=b1, for other devices and apps to use. The LED is a light you turn on and off from the apps. Default: ESP32-C3 SuperMini (button GPIO 9, LED GPIO 8). Needs a board package with events (2026-12-07 or later)
# main.py for a MicroPython board: a button that sends momentary events on <cid>@event.
#   a short press        press=b1;n=0
#   held for a second    hold=b1;n=1
# The number n goes up with every event, so two presses in a row are told apart. The server does not keep events:
# only those subscribed at that moment get them (examples/event_listen.py on a computer prints them and can send
# a command to another device). An event does not change the state: the light here goes on and off by commands.
#
# BOOT button: GPIO 9 on an ESP32-C3, GPIO 0 on an ESP32 and ESP32-S3. The LED by board is in board_light.py.
import time

from machine import Pin, Timer

import iosignal.board as board

BUTTON_PIN = 9
LED_PIN = 8
LED_ON = 0  # the value that lights the LED: 0 when it is wired to 3.3 V (on at LOW), 1 when to GND
HOLD_MS = 1000

board.start()

led = Pin(LED_PIN, Pin.OUT, value=1 - LED_ON)
button = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_UP)  # pressed = LOW


def changed(d):
    led.value(LED_ON if d.get("on") == "1" else 1 - LED_ON)


# events=True puts e=1 into $ui: apps and other devices then know to subscribe to <cid>@event
device = board.device(type="light.1", state="on=0", on_change=changed, events=True)

stable = 1      # the debounced level
count = 0       # samples that differ from it
since = 0       # ticks_ms of the press
held = False    # this press was already sent as hold


def send(name):
    print(name, "sent" if device.event(name, "b1") else "not sent (offline)")


def poll(_t):
    """Every 10 ms: a level counts after 40 ms. A short press is sent on release, a hold after HOLD_MS."""
    global stable, count, since, held
    count = count + 1 if button.value() != stable else 0
    if count >= 4:
        count = 0
        stable ^= 1
        if stable == 0:
            since = time.ticks_ms()
            held = False
        elif not held:
            send("press")
    if stable == 0 and not held and time.ticks_diff(time.ticks_ms(), since) >= HOLD_MS:
        held = True
        send("hold")


timer = Timer(board.free_timer())  # a global: the USB setup page stops it before it resets the board
timer.init(period=10, mode=Timer.PERIODIC, callback=poll)
