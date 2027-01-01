"""A disposable loopback certificate for the gateway tests."""
import shutil
import subprocess

OPENSSL = shutil.which("openssl")


def certificate(folder, name):
    """A self-signed loopback certificate that is also its own CA. The key is readable by its owner only."""
    cert, key = folder / f"{name}.pem", folder / f"{name}.key"
    key.touch(mode=0o600)
    subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                    "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1", "-addext", "basicConstraints=critical,CA:TRUE",
                    "-addext", "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign",
                    "-addext", "extendedKeyUsage=serverAuth", "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True, timeout=15)
    key.chmod(0o600)
    return cert, key
