import time
import errno
import network
import socket
import uselect
from machine import Pin, SPI, reset
import ujson
import uasyncio
import ntptime
import struct
from machine import RTC
import ubinascii
import uos
from micropython import const

# ISO 8601 UTC firmware build identifier
FIRMWARE = const('2026-12-09T08:39:29Z')
# Toggles between wireless (WiFi) and wired (Ethernet) mode
# Set to true for Pico W and false for W5500-EVB-Pico
WIRELESS_MODE = const(True)
# SSID (name) and password of your WiFi network
__SSID, __PASSWORD = const('your SSID'), const('your password')
# Name the board goes by on the network, sent as its DHCP hostname and answered over mDNS as <name>.local
# Give every board its own, letters, digits and hyphens only, or leave empty to keep the default
BOARD_NAME = const('wyatt-pc-switch')
# GPIO pins used for relays and their corresponding ports used for socket communication (default 7776)
# Add or remove (GPIO, port) pairs to serve any number of relays
__RELAY_ASSIGNMENTS = ((2, 7776), (3, 7775), (4, 7774))
# Onboard LED GPIO
LED = Pin('LED', Pin.OUT)
# Enables logging to log.txt in root directory of Pico W
# For testing/debugging purposes only, will eventually fill the board's 2 MB flash memory
ENABLE_LOGGING = const(False)
# Enables a 2 second rapid blink of the Pico W's onboard LED when receiving command to turn on PC
ENABLE_BLINKING = const(False)
# Enables a daily forced reboot at REBOOT_TIME (hour 0-23) daily
ENABLE_REBOOTS = const(False)
REBOOT_TIME = const(5)
# Relay the forced reboot acts on, as an index into __RELAY_ASSIGNMENTS
__REBOOT_RELAY_INDEX = const(0)
# Time zone offset from UTC (e.g. -5 for EST)
TIME_ZONE = const(-5)
# Enables correction for NA daylight savings time
# Assumes TIME_ZONE is set to standard time
CHECK_DST = const(True)
# Max time in seconds before restarting attempt to connect to network
NETWORK_TIMEOUT = const(10)
# Attempts to reach the network before giving up and resetting the board, set to 0 to keep trying forever
CONNECTION_ATTEMPTS = const(10)
# Time in milliseconds that the relay is activated for power on command
SHORT_RELAY_TIME = const(200)
# Time in milliseconds that the relay is activated for force shutdown command
LONG_RELAY_TIME = const(7000)
# Time in milliseconds the relay stays free after a force shutdown before a queued command or the
# scheduled reboot's power on may use it
# The motherboard ignores the power button for a moment after it cuts power, so a turn on queued
# straight behind a force shutdown was being dropped
FORCE_SHUTDOWN_GAP = const(1000)
# UDP port the board announces itself on, broadcast to the LAN every BEACON_TIME seconds with its
# BOARD_NAME, relay ports and FIRMWARE, so a proxy can follow it to a new address. 0 turns it off
BEACON_PORT = const(7770)
BEACON_TIME = const(60)
# Will check for network connection drop every CHECK_TIME seconds, set to 0 to disable
CHECK_TIME = const(180)
# Max time in seconds to wait for a connected client to send its request before dropping it
RECEIVE_TIMEOUT = const(3)
# Max time in seconds to wait for a response when syncing time
NTP_TIMEOUT = const(5)
# Attempts each RTC sync makes before giving up, and seconds between them
SYNC_ATTEMPTS = const(5)
SYNC_RETRY_TIME = const(10)

# Initialize network functionality
if BOARD_NAME:
    # Has to be set before the interface comes up, DHCP sends it with the first request
    try:
        network.hostname(BOARD_NAME)
    except (AttributeError, ValueError, OSError):
        # Builds before MicroPython 1.20 have no network.hostname, the board keeps its default name
        pass

if WIRELESS_MODE:
    nic = network.WLAN(network.STA_IF)
    # Clears any association left over from a soft reset
    nic.active(False)
    time.sleep(1)
    nic.active(True)
    nic.config(pm = 0xa11140) # Disable power saving mode
else:
    spi = SPI(0, 2_000_000, mosi=Pin(19), miso=Pin(16), sck=Pin(18))
    nic = network.WIZNET5K(spi, Pin(17), Pin(20)) #spi, cs, reset pin
    nic.active(True)


if ENABLE_LOGGING:
    log_file = open('log.txt', 'a')

time_is_set = False
# The NTP server's address, looked up once (a blocking DNS query) and kept
ntp_address = None
in_dst = False
# One listening socket per relay, filled in by main()
sockets = []

def _logger(*args):
    data = ' '.join(str(arg) for arg in args)

    if time_is_set:
        data = _iso8601_time() + ': ' + data

    print(data)

    if ENABLE_LOGGING:
        log_file.write(data + '\n')
        log_file.flush()

def _reset():
    # Nothing after a call to this runs, the board restarts here
    if ENABLE_LOGGING:
        log_file.close()

    reset()

def _relays(*assignments):
    # Each assignment is a (GPIO, port) pair, one listening socket is opened per relay
    # Runs at import, so it stays silent and main() reports the result in order
    return tuple((Pin(gpio, Pin.OUT, value=0), port) for gpio, port in assignments)

def _relay_summary():
    return "Relays initialized: " + ', '.join("GPIO{} on port {}".format(gpio, port) for gpio, port in __RELAY_ASSIGNMENTS)

__RELAYS = _relays(*__RELAY_ASSIGNMENTS)

async def _attempt_connection():
    attempting_connection = True
    attempt = 0

    while attempting_connection:
        attempt += 1

        if WIRELESS_MODE:
            nic.connect(__SSID, __PASSWORD)
        else:
            nic.ifconfig('dhcp')
        
        _logger("Waiting for network connection...")

        network_timeout = NETWORK_TIMEOUT
        while not nic.isconnected() and network_timeout > 0:
            network_timeout -= 1
            await uasyncio.sleep(1)

        if nic.isconnected():
            network_parameters = nic.ifconfig()
            mac = ubinascii.hexlify(nic.config('mac'), ':').decode()
            _logger(f"Connection to {__SSID if WIRELESS_MODE else 'network'} successfully established!")
            _logger(f"Local IP address: {network_parameters[0]}")
            _logger(f"MAC Address: {mac}")
            attempting_connection = False
        else:
            if CONNECTION_ATTEMPTS and attempt >= CONNECTION_ATTEMPTS:
                _logger("Failed to connect after {} attempts, restarting...\n".format(attempt))
                _reset()

            if WIRELESS_MODE:
                _logger("Connection failed (status {}), reattempting...".format(nic.status()))
            else:
                _logger("Connection failed, reattempting...")
            await uasyncio.sleep(1)

async def _check_connection():
    while True:
        await uasyncio.sleep(CHECK_TIME)

        if not await _ping():
            _logger("Network connection dropped, attempting reconnection...")
            await _attempt_connection()
    
async def _ping(host='8.8.8.8', port=53, timeout=3):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        addr = socket.getaddrinfo(host, port)[0][-1]
        try:
            sock.connect(addr)
        except OSError as e:
            # A non-blocking connect reports EINPROGRESS instead of completing here
            if e.args[0] != errno.EINPROGRESS:
                return False
        poller = uselect.poll()
        poller.register(sock, uselect.POLLOUT)
        for _ in range(int(timeout * 10)):
            events = poller.poll(0)
            if events:
                return not (events[0][1] & (uselect.POLLERR | uselect.POLLHUP))
            await uasyncio.sleep_ms(100)
        return False
    except OSError:
        return False
    finally:
        sock.close()
    
def _broadcast_address():
    # The LAN's own broadcast address, worked out from the interface's address and mask
    ip, mask = nic.ifconfig()[:2]
    return '.'.join(str(int(a) | (255 ^ int(m))) for a, m in zip(ip.split('.'), mask.split('.')))

async def _beacon():
    # Announces the board, the first time as soon as the network is up. Fire and forget: nothing
    # answers, and a missed one is covered by the next.
    message = ujson.dumps({
        'board': BOARD_NAME,
        'ports': [port for _, port in __RELAY_ASSIGNMENTS],
        'firmware': FIRMWARE,
    }).encode()

    while True:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                # lwIP drops a datagram to a broadcast address unless the socket allows it. Not every
                # port names the constants, their lwIP values are used when it does not.
                sock.setsockopt(getattr(socket, 'SOL_SOCKET', 0xfff), getattr(socket, 'SO_BROADCAST', 0x20), 1)
                sock.sendto(message, (_broadcast_address(), BEACON_PORT))
            finally:
                sock.close()
        except OSError as e:
            _logger("Failed to announce the board: {}".format(e))

        await uasyncio.sleep(BEACON_TIME)

def _get_socket(ip='0.0.0.0', port=7776):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setblocking(False)
    sock.bind((ip, port))
    sock.listen(1)
    return sock

async def blink_LED(led, seconds):
    for i in range(int(seconds * 10)):
        led.value(1)
        await uasyncio.sleep_ms(50)
        led.value(0)
        await uasyncio.sleep_ms(50)

def _check_dst():
    year, month, mday, _, _, _, _, _ = _get_localtime()

    def _weekday(year, month, day):
        if month < 3:
            month += 12
            year -= 1
        k = year % 100
        j = year // 100
        h = (day + (13 * (month + 1)) // 5 + k + k // 4 + j // 4 + 5 * j) % 7
        return (h + 5) % 7
    
    # Find second Sunday in March
    mar1_wd = _weekday(year, 3, 1)
    second_sun_mar = 1 + ((6 - mar1_wd) % 7) + 7

    # Find first Sunday in November
    nov1_wd = _weekday(year, 11, 1)
    first_sun_nov = 1 + ((6 - nov1_wd) % 7)

    # Determine if DST is active
    global in_dst
    if 3 < month < 11:
        in_dst = True
    elif month == 3 and mday >= second_sun_mar:
        in_dst = True
    elif month == 11 and mday < first_sun_nov:
        in_dst = True
    else:
        in_dst = False

def _get_localtime():
    tz = TIME_ZONE
    if in_dst:
        tz += 1

    return time.localtime(time.time() + (tz * 3600))

def _iso8601_time():
    year, month, day, hour, minute, second, _, _ = _get_localtime()
    return "{:04d}-{:02d}-{:02d}T{:02d}:{:02d}:{:02d}".format(year, month, day, hour, minute, second)

async def power_on(relay):
    _logger("Turning PC on...\n")

    relay.value(1)
    await uasyncio.sleep_ms(SHORT_RELAY_TIME)
    relay.value(0)

async def force_shutdown(relay):
    _logger("Shutting off PC...\n")

    relay.value(1)
    await uasyncio.sleep_ms(LONG_RELAY_TIME)
    relay.value(0)

async def _send(conn, response):
    # Sends one reply on a non-blocking socket, waiting in small steps when the send buffer is full.
    # A blocking send here would freeze every relay and background task until it finished.
    data = ujson.dumps({'response': response}) + '\n'
    if isinstance(data, str):
        data = data.encode()
    data = memoryview(data)
    deadline = time.ticks_add(time.ticks_ms(), RECEIVE_TIMEOUT * 1000)

    while len(data):
        try:
            sent = conn.send(data)
            data = data[sent:]
        except OSError as e:
            if e.args[0] != errno.EAGAIN:
                raise
            if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
                raise OSError(errno.ETIMEDOUT)
            await uasyncio.sleep_ms(20)

async def _notify(conn, response):
    # Returns the connection while it is still worth writing to, None once it is not
    if conn == None:
        return None

    try:
        await _send(conn, response)
        return conn
    except OSError as e:
        # A client that only wanted the first reply may already be gone, which is fine
        _logger("Failed to send {} notice: {}".format(response, e))
        conn.close()
        return None

async def _run_command(request, relay, lock, queue, conn=None, queued=False):
    # The connection stays open while the command runs so the client can follow it. A queued command
    # is told 'running' the moment its turn comes, which is the moment an ack marks for one that runs
    # at once, and every command is told 'done' once the relay lets go.
    try:
        async with lock:
            if queued:
                conn = await _notify(conn, 'running')

            if request == 'turn_pc_on':
                await power_on(relay)
            else:
                await force_shutdown(relay)

            conn = await _notify(conn, 'done')
            if conn != None:
                conn.close()
                conn = None

            # Still holding the lock, so a command queued behind a force shutdown waits out the gap
            if request == 'force_shutdown_pc':
                await uasyncio.sleep_ms(FORCE_SHUTDOWN_GAP)
    finally:
        queue[0] -= 1

        if conn != None:
            conn.close()

async def daily_task(reboot_relay=None):
    while True:
        current_time = _get_localtime()

        if (current_time[3] == REBOOT_TIME and current_time[4] == 0):
            if ENABLE_REBOOTS:
                _logger("Performing scheduled forced reboot...")

                await force_shutdown(reboot_relay)
                await uasyncio.sleep_ms(FORCE_SHUTDOWN_GAP)
                await power_on(reboot_relay)

            _logger("Syncing RTC...")

            await sync_time(SYNC_ATTEMPTS)

            await uasyncio.sleep(3600)
        else:
            await uasyncio.sleep(30)

async def receive_command(socket, relay, port):
    # Serializes relay actions on this port, at most one command waits behind the running one
    lock = uasyncio.Lock()
    # Running command plus the queued one
    queue = [0]

    while True:
        conn, addr, data, command = None, None, None, None
        # A command's connection outlives this loop pass, _run_command closes it
        keep_open = False

        try:
            conn, addr = socket.accept()
        except OSError as e:
            if e.args[0] == errno.EAGAIN:
                await uasyncio.sleep_ms(100)
            else:
                raise
        
        if conn != None:
            _logger("Connection on {} from {}".format(port, addr))

            # Kept non-blocking with an awaited deadline. A blocking recv here stalls the whole
            # event loop, so one client that connects and sends nothing freezes every other relay
            # and the background tasks for the full timeout.
            conn.setblocking(False)
            deadline = time.ticks_add(time.ticks_ms(), RECEIVE_TIMEOUT * 1000)
            # Receive a command from the client
            while True:
                if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
                    _logger("Connection timed out, closing...\n")
                    break

                try:
                    data = conn.recv(1024)
                    if data:
                        try:
                            data = data.decode()
                            command = ujson.loads(data)
                            break
                        except ValueError as e:
                            _logger("Invalid JSON received: {}".format(e))
                            break
                    else:
                        # An empty result on a non-blocking socket means the client hung up
                        _logger("Connection closed by client\n")
                        break

                except OSError as e:
                    if e.args[0] == errno.EAGAIN:
                        await uasyncio.sleep_ms(50)
                    elif e.args[0] == errno.ETIMEDOUT:
                        _logger("Connection timed out, closing...\n")
                        break
                    else:
                        raise

            # The socket stays non-blocking for the replies too, _send waits for room without freezing
            # the board

            # Excecute command to turn on PC
            if command != None:
                _logger("Command received!")

                if ENABLE_BLINKING:
                        uasyncio.create_task(blink_LED(LED, 2))

                request = command.get('request')
                if request == 'reboot_board':
                    response = 'ack'
                    _logger("Board reboot requested...")
                elif request != 'turn_pc_on' and request != 'force_shutdown_pc':
                    response = 'error'
                    _logger("Error reading command\n")
                elif queue[0] >= 2:
                    response = 'full'
                    _logger("Busy, command queue full...\n")
                elif queue[0] >= 1:
                    response = 'queued'
                    keep_open = True
                    queue[0] += 1
                    _logger("Busy, command queued...\n")
                else:
                    response = 'ack'
                    keep_open = True
                    queue[0] += 1

                # The reply goes out before the command is started, so a later notice from the command
                # can never overtake it on the same connection
                follow = conn
                try:
                    await _send(conn, response)
                except OSError as e:
                    _logger("Failed to send acknowledgement: {}".format(e))
                    follow = None

                if keep_open:
                    uasyncio.create_task(_run_command(request, relay, lock, queue, follow, response == 'queued'))
                    if follow == None:
                        conn.close()

                if request == 'reboot_board':
                    conn.close()
                    # Gives the acknowledgement time to leave before the socket dies with the board
                    await uasyncio.sleep_ms(500)
                    _logger("Restarting...\n")
                    _reset()

            if not keep_open:
                conn.close()

async def _ntp_settime():
    # ntptime.settime() blocks the whole board for up to its timeout while it waits for the reply.
    # This asks the same server over a non-blocking UDP socket and waits in small steps instead.
    global ntp_address

    if ntp_address == None:
        # Blocking, but only the first time; the address is reused after that
        ntp_address = socket.getaddrinfo(ntptime.host, 123)[0][-1]

    query = bytearray(48)
    query[0] = 0x1B
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.sendto(query, ntp_address)
        deadline = time.ticks_add(time.ticks_ms(), NTP_TIMEOUT * 1000)

        while True:
            try:
                reply = sock.recv(48)
                break
            except OSError as e:
                if e.args[0] != errno.EAGAIN:
                    raise
            if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
                # Look the server up again next time, in case the pool moved
                ntp_address = None
                raise OSError(errno.ETIMEDOUT)
            await uasyncio.sleep_ms(50)
    finally:
        sock.close()

    # Older ntptime names NTP_DELTA, newer builds work it out inside ntptime.time() from the epoch
    delta = getattr(ntptime, 'NTP_DELTA', None)
    if delta == None:
        delta = 3155673600 if time.gmtime(0)[0] == 2000 else 2208988800
    seconds = struct.unpack("!I", reply[40:44])[0] - delta
    tm = time.gmtime(seconds)
    RTC().datetime((tm[0], tm[1], tm[2], tm[6] + 1, tm[3], tm[4], tm[5], 0))

async def sync_time(attempts=0):
    # An attempts of 0 keeps retrying until the sync succeeds
    global time_is_set

    attempt = 0

    while True:
        attempt += 1

        try:
            await _ntp_settime()
            if CHECK_DST:
                _check_dst()
            time_is_set = True
            _logger("System time set!\n")
            return True
        except OSError as e:
            if attempts and attempt >= attempts:
                _logger("Failed to sync time after {} attempts: {}".format(attempt, e))
                _logger("Restarting...\n")
                _reset()

            _logger("Failed to sync time, retrying: {}".format(e))
            await uasyncio.sleep(SYNC_RETRY_TIME)

async def main():
    try:
        _logger("Beginning a new session on firmware v{}".format(FIRMWARE))
        if BOARD_NAME:
            _logger("Name: {} ({}.local)".format(BOARD_NAME, BOARD_NAME))
        _logger("Board: {} {}".format(uos.uname().machine, '(wireless)' if WIRELESS_MODE else '(wired)'))
        _logger(_relay_summary() + "\n")

        await _attempt_connection()

        if CHECK_TIME > 0:
            uasyncio.create_task(_check_connection())

        if BEACON_PORT:
            uasyncio.create_task(_beacon())

        for _, port in __RELAYS:
            sockets.append(_get_socket(port=port))

        _logger("Waiting for a socket connection...\n")

        for sock, (relay, port) in zip(sockets, __RELAYS):
            uasyncio.create_task(receive_command(sock, relay, port))
        uasyncio.create_task(daily_task(__RELAYS[__REBOOT_RELAY_INDEX][0]))
        uasyncio.create_task(sync_time(SYNC_ATTEMPTS))

        while True:
            await uasyncio.sleep(180)

    except Exception as e:
        _logger("An error occurred: " + str(e))
        _logger("Ending session and restarting...\n\n")
        if ENABLE_LOGGING:
            log_file.close()
        for sock in sockets:
            sock.close()
        reset()

if __name__ == "__main__":
    uasyncio.run(main())
