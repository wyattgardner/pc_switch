# Sends a command to a pc_switch board, defaults to the reboot_board command that applies a main.py pushed over WebREPL

import argparse
import json
import socket

# Port to send to when one is not given, the first relay's port
DEFAULT_PORT = 7776
# Seconds to wait for the board to acknowledge
TIMEOUT = 5
# Seconds to wait for each later response, a queued command only starts once the command ahead of
# it has released the relay, and a force shutdown holds it for seconds
QUEUED_TIMEOUT = 30

def send_command(host, command='reboot_board', port=DEFAULT_PORT, timeout=TIMEOUT):
    """
    Sends a single request to a board and returns its responses as a string.

    A command that runs keeps the connection open until the relay lets go, so every object the
    board sends is returned, separated by arrows.
    """
    sock = socket.socket()
    sock.settimeout(timeout)

    try:
        sock.connect((host, port))
        sock.sendall(json.dumps({'request': command}).encode())
        reader = sock.makefile('r')
        responses = []

        while True:
            line = reader.readline().strip()
            if not line:
                # The board closed, older firmware does so without sending done
                break

            responses.append(line)

            try:
                response = json.loads(line).get('response')
            except ValueError:
                # Anything unparseable is passed straight back to the caller to look at
                break

            if response not in ('ack', 'queued', 'running'):
                break

            print(f"{line} -> waiting for the board...")
            # Later objects only come once the relay moves or lets go, seconds later
            sock.settimeout(QUEUED_TIMEOUT)

        return ' -> '.join(responses)
    finally:
        sock.close()

def main():
    parser = argparse.ArgumentParser(description="Send a command to a pc_switch board.")
    parser.add_argument('host', help="LAN address of the board")
    parser.add_argument('command', nargs='?', default='reboot_board',
                        help="'reboot_board' to restart the board, 'turn_pc_on' to power on, 'force_shutdown_pc' to force shutdown (default: reboot_board)")
    parser.add_argument('-p', '--port', type=int, default=DEFAULT_PORT,
                        help="port the target relay listens on (default: {})".format(DEFAULT_PORT))
    args = parser.parse_args()

    print(f"Sending '{args.command}' to {args.host}:{args.port}...")

    try:
        print(send_command(args.host, args.command, args.port))
    except OSError as e:
        raise SystemExit(f"Failed to reach the board: {e}")

if __name__ == "__main__":
    main()
