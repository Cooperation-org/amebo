"""stdio <-> unix socket. Claude Code starts this as its MCP server; the other
end of the socket is the terminal amebo (max_model.py), where the tools run and
the person can be asked. Standalone: imports nothing from amebo."""
import os
import socket
import sys
import threading


def main(path: str) -> None:
    sock = socket.socket(socket.AF_UNIX)
    sock.connect(path)

    def replies():
        while data := sock.recv(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        os._exit(0)

    threading.Thread(target=replies, daemon=True).start()
    while data := os.read(sys.stdin.fileno(), 65536):
        sock.sendall(data)


if __name__ == "__main__":
    main(sys.argv[1])
