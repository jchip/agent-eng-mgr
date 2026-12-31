"""Give a private `sshd -i` one end of a loopback connection. The door closes before the server starts, so nobody else can come in."""
import os
import select
import socket
import subprocess
import sys

with socket.create_server(("127.0.0.1", 0)) as door:
    near = socket.create_connection(door.getsockname())
    far, peer = door.accept()
if peer != near.getsockname():
    sys.exit("another process took the connection")
server = subprocess.Popen(sys.argv[1:], stdin=far, stdout=far)
far.close()
while True:
    ready = select.select([0, near], [], [])[0]
    if 0 in ready:
        if not (data := os.read(0, 65536)):
            break
        near.sendall(data)
    if near in ready:
        if not (data := near.recv(65536)):
            break
        os.write(1, data)
near.close()
server.wait(5)
