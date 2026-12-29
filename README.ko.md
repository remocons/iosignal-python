# iosignal (Python)

[English](README.md) | [한국어](README.ko.md)

웹 앱, 장치, 보드를 잇는 실시간 시그널 브로커 [IOSignal](https://iosignal.net)의 Python 클라이언트입니다.
같은 패키지가 CPython 3.10 이상(asyncio 또는 동기)과 MicroPython 보드(ESP32, ESP32-C3, ESP32-S3)에서 돕니다.

- 시그널, 구독, RPC 호출, 서버 ping. [JS 클라이언트](https://github.com/remocons/iosignal)와 바이트 단위로 같음
- Boho 로그인과 암호화(표준 Ascon, NIST SP 800-232), 종단 간(E2E) 봉한 시그널
- WebSocket(`ws://`, `wss://`)과 TCP(`cong://`, 아두이노 보드와 같은 연결)
- [장치 규칙](https://docs.iosignal.net/docs/devices/types): IOSignal 앱에 나타나는 장치 만들기, 찾기, 명령 보내기
- MicroPython: 보드를 장치로, 봉한 원격 REPL과 파일 전송(`iosignal-repl`)
- [웹 IDE](https://python.iosignal.net/ide.html): USB로 보드를 준비하고, 어디서나 브라우저로 파일 편집·실행과 전송

> **0.2.0부터 Boho 3(Ascon)를 씁니다.** 로그인은 IOSignal 서버 10.0.0 이상에서만 됩니다(익명 연결은 어느 서버나
> 됩니다). 9.x 서버용으로 만든 장치 키는 다시 발급·등록해야 하고, 보드에는 0.2.0 패키지를 USB로 다시 설치해야
> 합니다. [CHANGELOG.md](CHANGELOG.md)를 보세요.

## 설치

```sh
pip install iosignal
```

의존성은 `websockets` 하나입니다.

## 동기 (스크립트)

```python
from iosignal.sync import IOSignal

with IOSignal("wss://io.iosignal.net/ws") as io:
    io.ready()                              # CID를 돌려줌
    inbox = io.listen("room#t")             # 핸들러를 안 주면 queue.Queue
    io.signal("room#t", "안녕")
    print(inbox.get(timeout=3).text)
    print(io.ping_server(), "ms")
```

핸들러는 백그라운드 스레드에서 돕니다. 핸들러 안에서 `signal()` 등은 부를 수 있지만 `ready()`, `call()`처럼 기다리는 것은 부르지 않습니다.

## asyncio

```python
import asyncio
from iosignal import IOSignal

async def main():
    io = IOSignal("wss://io.iosignal.net/ws")
    io.auth("dev1", "key")                  # 또는 io.auth("dev1.key"), 생략하면 익명
    io.listen("room#t", lambda s: print(s.tag, s.args))
    io.on_event("state", print)
    async with io:
        await io.ready()
        io.signal("room#t", "값", b"\x01")
        print(await io.ping_server(), "ms")
        await asyncio.sleep(10)

asyncio.run(main())
```

- 보내기(`signal`, `subscribe`, `unsubscribe`, `iam`)는 동기이며 연결이 없으면 False입니다.
- 핸들러는 함수나 코루틴이고 `Signal`(`tag`, `type`, `data`, `text`, `args`, `is_direct`)을 받습니다.
- 이벤트: `state`, `ready`, `message`, `direct`, `server_signal`, `iam`, `pong`, `over_size`, `rx_skipped`, `error`.
- 구독은 기억했다가 재접속 때 다시 보냅니다. 로그인한 `ws://` 연결은 Boho(Ascon)로 암호화합니다.
- `await io.call(target, topic, *args)`는 서버 서비스를 부릅니다(실패하면 `RpcError`).
- `await io.deliver(tag, *values)`는 서버의 답을 받는 `signal()`입니다. 서버가 메시지를 넘겨준 연결 수를 돌려줍니다(`cid@topic`은 1, 채널은 닿은 구독자 수. 장치가 처리했다는 뜻은 아닙니다). 실패하면 `DeliverError`, `code`는 `NO_TARGET`(그 CID가 접속해 있지 않음), `NO_SUBSCRIBER`, `TOO_BIG`, `RATE_LIMITED`, `DENIED`, `BAD_TAG`, `TIMEOUT`, `CONNECTION_CLOSED`, `UNSUPPORTED`(서버에 이 기능이 없음).
- `room = io.presence("room", handler)`는 채널에 누가 있는지 알려 줍니다. `<채널>$who`를 구독해(채널 자체는 구독하지 않음) 그 채널을 구독한 CID를 `room.members`(set), `room.count`, `room.complete`에 유지합니다. 핸들러는 바뀔 때마다 `change.members`, `change.joined`, `change.left`(이번에 들어오고 나간 CID), `change.count`, `change.complete`를 받습니다. `complete`는 목록을 받기 전과 서버가 수만 알려 줄 때(구성원이 서버가 나열하는 수보다 많음) False입니다. 다시 접속하면 목록이 다시 오고, `room.stop()`으로 끝냅니다. presence 기능이 있는 서버(iosignal 10.16.0 이상)가 필요합니다.
- 직접 메시지(`@topic`)는 서버가 알려 줄 때 보낸 쪽 CID가 `signal.from_cid`에 옵니다(아니면 None). 그 핸들러 안에서는 `io.from_cid`로도 읽습니다(함수 핸들러는 도는 동안, 코루틴 핸들러는 `await` 뒤에도). 핸들러 밖이나 큐로 받은 신호는 `signal.from_cid`를 씁니다.
- 기능 협상: 접속할 때 `io.want_caps`(`iosignal.Caps` 비트, 기본 `SIGNAL_RESULT | SENDER | RX_SKIP_NOTICE | RESUME`)를 서버에 묻고, 합의된 것은 `io.caps`, `io.can("SIGNAL_RESULT")`로 봅니다. 이전 서버에서는 0이고 나머지는 그대로 동작합니다. `want_caps = 0`이면 예전 클라이언트와 같은 CID 요청을 보냅니다. 이벤트 `rx_skipped(size)`는 서버가 이 연결의 수신 한도보다 큰 메시지를 보내지 않았을 때 옵니다. MicroPython 보드 쪽에는 이 기능이 없습니다.
- `await io.ping_server(timeout=3.0)`은 서버 왕복 시간을 밀리초로 돌려줍니다. 실패하면 `PingError`, `code`는 `NOT_READY`, `BUSY`(한 번에 하나), `TIMEOUT`, `CONNECTION_CLOSED`, `INVALID_ARGUMENT`.

### 보내는 값과 페이로드 형식 (JS `signal()`과 같음)

| `signal(tag, ...)` | 형식 | 받는 쪽 `args` |
|---|---|---|
| 없음 | EMPTY | `[]` |
| `"글자"`, `42`, `3.5` | TEXT | `["글자"]`, `["42"]` |
| `b"..."` | BINARY | `[b"..."]` |
| `{...}`, `[...]`, `None` | OBJECT | `[값]` |
| 값 여러 개, bytes 없음 | MJSON | `[값, ...]` |
| 값 여러 개, bytes 있음 | MBA | `[값, ...]` |

## TCP와 E2E 시그널

- 주소가 `cong://host:port`면 TCP로 붙습니다. 로그인하면 Boho(Ascon)로 암호화하고, TCP 스위처의 redirect도 따라갑니다: `IOSignal("cong://io.iosignal.net:55488")`.
- `io.signal_e2e(tag, data, key)`는 서버가 모르는 키로 봉해 보냅니다(0.3.1까지는 로그인한 연결에서만. 익명 연결에 TLS가 없으면 태그는 보입니다). 받은 `Signal.e2e`가 True면 `io.decrypt_e2e(sig.data, key)`로 엽니다(다른 키나 위조면 None).

## 장치

```python
from iosignal.sync import IOSignal

with IOSignal("wss://io.iosignal.net/ws") as io:
    lamp = io.device("파이썬 전등:거실", type="dimmer.1", state={"on": "0", "level": "60"})
    io.ready()
    io.run(lambda: lamp.set(level=80))      # 장치 상태는 클라이언트 스레드에서 바꿈

    for d in io.discover():                 # 같은 홈채널(같은 공인 IP)의 장치
        print(d.id, d.name, d.category, d.ui.type, d.fields)
    io.command(d, "toggle")
```

`Device`는 `#search`에 답하고 `$panel`·`$view`·`$name`·`$ui`·`$state`·`#notify` 순서로 알리며, 명령마다 `$state`로 답합니다. `on_command(cmd, device)`가 True를 돌려주면 직접 처리한 것이고, 아니면 표준 처리(`on`, `off`, `toggle`, `all=`, `key=value`)를 합니다. `Device(..., events=True)`는 `device.event("press", "b1")`로 순간 사건을 보냅니다(`<cid>@event`, `press=b1;n=17`).

장치가 접속해 있는지 바로 알려면 `ok = await devices.deliver_command(io, d, "toggle")`(동기 클라이언트는 `io.deliver_command(d, "toggle")`)를 씁니다. True는 서버가 장치에 명령을 넘겨준 것, False는 그 CID가 접속해 있지 않은 것(수신 정책으로 막힌 장치도 같게 보임), None은 알 수 없는 것입니다(서버에 `SIGNAL_RESULT`가 없어 보통 명령으로 보냈거나, 그룹이라 공유 상태를 씀). 그 밖의 실패는 `DeliverError`입니다. 장치의 답은 여전히 `$state`입니다.

예: [examples/virtual_lamp.py](examples/virtual_lamp.py), [examples/virtual_home.py](examples/virtual_home.py)(장치 다섯 개, `--minutes`로 멈출 시간), [examples/event_button.py](examples/event_button.py)(사건을 보내는 버튼), [examples/event_listen.py](examples/event_listen.py)(주변 장치의 사건을 보여 주고, 사건이 오면 다른 장치에 명령).

## MicroPython 보드

### 보드에 설치

가장 쉬운 방법은 데스크톱 Chrome·Edge에서 [USB 설정 페이지](https://python.iosignal.net/setup.html)를 여는 것입니다. MicroPython 굽기, 이 패키지, Wi-Fi, 서버·로그인, REPL 키를 차례로 넣습니다. 자세한 순서는 [안내](https://python.iosignal.net/guide.html)에 있습니다.

보드가 네트워크에 붙어 있으면(MicroPython 1.28 이상):

```python
import mip
mip.install("github:remocons/iosignal-python")
```

컴퓨터에서는 `mpremote mip install github:remocons/iosignal-python`. 둘 다 미리 컴파일한 `.mpy`를 설치합니다(0.3.1부터). 전에 `mip`으로 이전 버전을 설치한 보드는 `/lib/iosignal`의 파일을 먼저 지우세요. 그대로 두면 MicroPython이 예전 `.py`를 계속 실행합니다. 작은 ESP32-C3 보드가 받는 도중에 멈추면 Wi-Fi 송신 세기를 낮추고 다시 해 보세요: `network.WLAN(network.STA_IF).config(txpower=15)`. [tools/mpy_board_setup.py](tools/mpy_board_setup.py)는 USB로 미리 컴파일한 `.mpy`와 보드 설정을 넣고, [tools/mpy_wifi_setup.py](tools/mpy_wifi_setup.py)는 Wi-Fi 설정을 씁니다.

> **주의: REPL 키가 없는 보드는 누구나 열 수 있습니다(0.4.0부터).** 보드를 찾은 사람(같은 네트워크에서 찾기, 또는 CID를
> 아는 사람)은 누구나 원격 REPL을 열어 파일을 읽고 바꾸고 코드를 실행할 수 있고, 보드에 저장된 Wi-Fi 비밀번호와 장치 키도
> 읽을 수 있습니다. 0.3.2까지는 키가 없으면 원격 REPL이 꺼져 있었으므로, **키 없는 보드는 업데이트하면 열립니다.**
> 업데이트하기 전에 키를 넣거나 원격 REPL을 끄세요([방법](#누가-보드를-열-수-있나)).

### 보드를 장치로

```python
import iosignal.board
from machine import Pin

iosignal.board.start()
led = Pin(2, Pin.OUT)
lamp = iosignal.board.device(type="light.1", state="on=0",
                             on_change=lambda d: led.value(d.get("on") == "1"))
lamp.set(on="1")   # 내 코드에서 바꿔도 앱에 바로 보임
```

- 보드 하나가 CID 하나, 장치 하나입니다. 옵션: `name`, `type`, `state`(`"on=0;level=50"`, 키 순서 유지), `buttons`, `panel`, `view`, `on_command(cmd, device)`, `on_change(device)`, `events=True`.
- 순간 사건(버튼 누름, 움직임 감지): `events=True`이면 `$ui`에 `e=1`이 붙고, `btn.event("press", "b1")`이 `<cid>@event`로 `press=b1;n=17`을 보냅니다(보관되지 않음, 번호는 보낼 때마다 1씩 0~255). 이름은 소문자·숫자 1~15바이트, 값은 `;`와 제어 문자 없이 23바이트까지입니다. 보내지 못하면 False를 돌려줍니다(온라인이 아님, `events=True` 없음, 이름·값이 규칙에 어긋남). 사건은 상태를 바꾸지 않습니다.
- 콜백은 링크의 타이머 안에서 돌므로 짧게 씁니다. 콜백 오류는 `board.status()`에 남고 링크는 계속 돕니다.
- 링크는 칩의 가장 큰 하드웨어 타이머를 씁니다(ESP32·ESP32-S3 `Timer(3)`, ESP32-C3 `Timer(1)`, `/iosignal.json`의 `"timer"`로 바꿈). 내 코드는 `Timer(board.free_timer())`(보통 0)를 씁니다. 링크의 타이머를 다시 `init`하거나 `deinit`하면 리셋할 때까지 링크가 조용히 멈춥니다.
- 다른 장치: `board.subscribe("abc-123@$state", fn)`, `board.signal("abc-123@", "r1=1")`. 예: [examples/board_relay_buttons.py](examples/board_relay_buttons.py).
- 코드 없이: `/iosignal.json`에 `"device"` 항목(예: `{"type": "relay4.1", "pins": [16, 17, 18, 19], "invert": true}`)을 두면 핀 장치가 됩니다(light.1, dimmer.1 PWM, relay4.1, switch2.1~8.1).
- 다른 예: [examples/board_iris.py](examples/board_iris.py)(RGB LED 4개의 iris.2 조명, 버튼 2를 누르고 있으면 LED로 Wi-Fi 신호와 연결 상태 표시), [examples/board_light.py](examples/board_light.py), [examples/board_event_button.py](examples/board_event_button.py)(사건을 보내는 버튼), 한 번 실행하는 짧은 예 [blink.py](examples/blink.py), [button_read.py](examples/button_read.py), [board_info.py](examples/board_info.py). [board_default.py](examples/board_default.py)는 기본 `main.py`(연결만)입니다.
- 로그인한 보드에 `name`이 없으면 CID에 등록된 이름이 그대로 보입니다. 명령이 몰리면(슬라이더 끌기) `$state`는 300 ms에 한 번까지만 보내고, 마지막에는 항상 최신 상태로 답합니다.

### 작은 보드의 Wi-Fi

- `"wifi_mode": "b"`는 802.11b만 씁니다. 약한 신호에서 버티지만 느려서, 큰 파일을 보내는 동안 송신이 멈춰 끊기기 쉽습니다(같은 자리에서 b는 100 kB 16번 중 1번 끊김, 기본 b/g/n은 22번 모두 성공). 신호가 웬만하면 기본(b/g/n, 항목을 빼면 됨)이 낫습니다. 공유기가 802.11b를 허용해야 합니다.
- 보내기가 멈추면(핑에 PONG이 없거나 10초 동안 한 바이트도 못 보냄) 명령이 계속 들어오는 중에도 링크가 스스로 다시 연결합니다. 끊김과 재연결은 UTC 시각, 이유, 신호 세기와 함께 `/linklog.txt`에 남습니다(약 4 KB 유지, `"linklog": false`로 끔).
- 보드가 한꺼번에 많이 보내는 것(파일 읽기와 REPL 출력)은 처음 8 kB 뒤로 초당 12 kB, 초당 8개 프레임으로 보냅니다(보드의 `"bulk_rate"`, `"msg_rate"`). 서버가 접속 하나에 두는 전송 한도에 걸려 빠지는 것이 없게 하고 다른 접속에 지장을 주지 않기 위해서이며, 기다리는 출력은 더 큰 프레임으로 모아 보냅니다. 짧은 파일과 출력은 그대로 바로 갑니다. `"bulk_rate": 0`이면 늦추지 않습니다. 웹 IDE는 자기 접속의 한도에 맞춰 보내고, `iosignal-repl`은 10 kB가 넘는 파일을 초당 16 kB로 보냅니다.

### 원격 REPL `iosignal-repl`

REPL 키가 있는 보드는 어디서나 IOSignal을 거쳐 `mpremote`처럼 다룰 수 있습니다. 세션은 REPL 키와 일회용 X25519 키로 봉하므로(forward secrecy) 브로커는 봉한 바이트만 전달합니다.

```sh
# REPL 키(XXXXXXXXXXXXXXXXXXXXXXXXX, 32자리 이상 hex(예전 키는 64자리), 또는 10자 이상 비밀 문구): 묻는 칸에 붙여 넣거나(화면에 안 보임), export REPL_KEY=<키>, -k <키>, 또는 키 파일 ~/.iosignal/repl-<보드>.key
iosignal-repl find                    # 같은 네트워크의 보드
iosignal-repl repl                    # 대화형 (Ctrl-] 나가기, Ctrl-C는 보드로)
iosignal-repl exec "print(1+1)"       # 출력이 오는 대로, 예외면 종료 코드 1
iosignal-repl run app.py              # 로컬 파일을 복사하지 않고 실행
iosignal-repl ls / | cat /main.py | get /log.txt | put main.py | rm /x | mkdir /d | rmdir /d | mv /a /b
iosignal-repl info | reset
```

#### 누가 보드를 열 수 있나

| 보드의 설정 | 원격 REPL을 열 수 있는 사람 |
| --- | --- |
| `/repl.json`에 키가 있음 | 그 키를 아는 사람만(형식이 틀린 키면 아무도 못 엶) |
| 키가 없음 | **누구나**: `iosignal-repl --open`, 또는 웹 IDE에서 REPL 키 칸을 비움 |
| `/iosignal.json`에 `"repl": false` | 아무도. 장치로만 동작 |

실습이나 시험에만 키 없이 쓰세요. 잠그려면 [tools/mpy_repl_key.py](tools/mpy_repl_key.py)를 실행하거나 USB 설정 페이지에서 키를 만들고, 끄려면 `/iosignal.json`에 `"repl": false`를 넣은 뒤 보드를 다시 시작합니다. 열려 있던 보드라면 그 보드에 있던 Wi-Fi 비밀번호와 장치 키도 바꾸세요.

서버는 `-s` 또는 `IOSIGNAL_SERVER`(기본 `wss://io.iosignal.net/ws`), 보드는 `-b` 또는 `IOSIGNAL_BOARD`이고, 안 주면 같은 네트워크에 하나뿐인 보드를 씁니다. REPL 키는 [tools/mpy_repl_key.py](tools/mpy_repl_key.py)나 USB 설정 페이지로 만듭니다.

[웹 IDE](https://python.iosignal.net/ide.html)는 같은 봉한 세션을 브라우저에서 엽니다. 보드의 파일, 편집기와 REPL, 예제가 있고 컴퓨터의 파일을 끌어다 놓으면 보드에 올라갑니다.

## 지원하지 않는 것

JS의 `echo`, `link`.

## 시험

```sh
python3 -m unittest discover -s tests          # 서버 없이
micropython tests/mpy_vectors.py               # MicroPython unix 포트에서 바이트 계층
```

## 라이선스

MIT
