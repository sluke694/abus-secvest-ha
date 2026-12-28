import base64, datetime, json, ssl, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def make_cert(d):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "secvest")])
    now = datetime.datetime(2019, 1, 1)
    c = (x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(key.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now)
         .not_valid_after(now + datetime.timedelta(days=99)).sign(key, hashes.SHA256()))
    p = d / "c.pem"
    p.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                  serialization.NoEncryption()) + c.public_bytes(serialization.Encoding.PEM))
    return p


class Panel:
    """Nachbau des dokumentierten Verhaltens der Anlage."""
    def __init__(self, pem, tls12=False, ciphers=None):
        self.states = {"1": "unset", "2": "unset", "3": "unset", "4": "unset"}
        self.names = {"1": "Bereich 1", "2": "Bereich 2", "3": "Bereich 3", "4": "Bereich 4"}
        self.zones = {"1": {"201": "closed"}, "2": {"202": "closed", "203": "closed"}, "3": {"204": "closed"}, "4": {"205": "closed"}}
        self.faults, self.alarms, self.log = [], [], []
        self.no_inner = set(); self.delay = 0; self.connects = 0; self.hide_inner = False; self.installer = False; self.silent = False; self.drop_put = False; self.missing = set(); self.no_zones = {}; self.logs = []; self.log_delay = 0; self.zone_ids = True
        self.password = "geheim"
        panel = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def setup(self):
                super().setup(); panel.connects += 1
            def log_message(self, *a): pass
            def out(self, code, data=None):
                b = b"" if data is None else json.dumps(data, ensure_ascii=False).encode()
                self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
            def part(self, i):
                return {"id": i, "name": panel.names[i], "state": panel.states[i]} | ({"zones": list(panel.zones[i])} if panel.zone_ids else {})
            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                import time; time.sleep(panel.delay)
                panel.log.append((self.command, self.path, body.decode()))
                if self.headers["Authorization"] != "Basic " + base64.b64encode(f"grobi:{panel.password}".encode()).decode():
                    return self.out(401)
                if panel.installer: return self.out(403, {"state": "installer"})
                p = self.path
                if p in panel.missing: return self.out(404)
                if p == "/system/partitions/": return self.out(200, [self.part(i) for i in panel.states])
                if p == "/faults/": return self.out(200, panel.faults)
                if p == "/alarms/": return self.out(200, panel.alarms)
                if p.startswith("/logs/"):
                    time.sleep(panel.log_delay); return self.out(200, panel.logs)
                i = p.split("partitions-")[1][0]
                if p.endswith("/zones/"):
                    if panel.no_zones.get(i, 0) > 0:
                        panel.no_zones[i] -= 1; return self.out(200, [])
                    return self.out(200, [{"id": z, "name": f"Fenster {z}", "state": s, "omittable": True, "omitted": False} | ({} if panel.hide_inner else {"inner": i not in panel.no_inner}) for z, s in panel.zones[i].items()])
                if self.command == "PUT":
                    want, cur = json.loads(body)["state"], panel.states[i]
                    open_ = [z for z, s in panel.zones[i].items() if s != "closed"]
                    if want in ("set", "partset"):
                        if not panel.zones[i] or (want == "partset" and i in panel.no_inner): return self.out(409, [])
                        if open_ and not panel.silent:
                            return self.out(409, [{"type": "5000", "id": "1", "ui-string": f"Z{z}", "affects-zone": z} for z in open_])
                        if cur == "unset" and not open_: panel.states[i] = want
                    elif want == "acknowledged":
                        if cur.endswith("-alarm"): panel.states[i] = "acknowledged"
                    elif want == "unset" and not cur.endswith("-alarm"): panel.states[i] = "unset"
                    if panel.drop_put:
                        self.close_connection = True; return
                return self.out(200, self.part(i))
            do_GET = do_PUT = handle_any

        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if ciphers: self.ctx.maximum_version = ssl.TLSVersion.TLSv1_2; self.ctx.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED; self.ctx.set_ciphers(ciphers)
        self.ctx.load_cert_chain(pem)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H); self.srv.daemon_threads = True
        self.srv.socket = self.ctx.wrap_socket(self.srv.socket, server_side=True)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def puts(self):
        return [(p, json.loads(b)["state"]) for m, p, b in self.log if m == "PUT"]
    def stop(self):
        self.srv.shutdown(); self.srv.server_close()


@pytest.fixture(scope="session")
def pem(tmp_path_factory):
    return make_cert(tmp_path_factory.mktemp("c"))

@pytest.fixture
def panel(pem, socket_enabled):
    p = Panel(pem); yield p; p.stop()

@pytest.fixture(autouse=True)
def auto(enable_custom_integrations): yield

@pytest.fixture(scope="session", autouse=True)
def threads_ok(): yield

@pytest.fixture
def expected_lingering_tasks(): return True

@pytest.fixture(scope="session", autouse=True)
def mock_bluetooth_adapters(): yield
