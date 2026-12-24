"""Local control panel for the ZTE MC801A.

Listens on all interfaces (listen_host in config.json, default 0.0.0.0), so other
devices on the Wi-Fi can open it at http://<phone-ip>:<port>/. Set listen_host to
127.0.0.1 to keep it local-only.
Works without internet: the phone only needs to be on the router's Wi-Fi.

A background sampler reads the router every few seconds and caches the result,
so the page (and any number of open tabs) never hammer the router directly.
"""
import collections
import datetime
import ipaddress
import json
import pathlib
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import zte

HERE = pathlib.Path(__file__).resolve().parent
PORT = int(zte.CONFIG.get("listen_port", 8088))
LISTEN_HOST = zte.CONFIG.get("listen_host", "0.0.0.0")
PROFILES = HERE / "profiles.json"
SCANS = HERE / "scans"

LTE_BANDS = [1, 3, 5, 7, 8, 20, 28, 32, 38, 40, 41, 42, 43]
# 5G default list, exactly as the router reported it before any 5G lock.
NR_ALL = [1, 2, 3, 5, 7, 8, 12, 13, 14, 18, 20, 25, 26, 28, 29, 30, 34, 38, 39, 40, 41, 48,
          50, 51, 65, 66, 70, 71, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86,
          257, 258, 259, 260, 261]
MODES = ["WL_AND_5G", "LTE_AND_5G", "Only_5G", "WCDMA_AND_LTE", "Only_LTE", "Only_WCDMA"]
OPERATORS = {"42001": "STC", "42003": "Mobily", "42004": "Zain"}

LIVE_FIELDS = zte.STATUS_FIELDS + ["loginfo"]
DETAIL_FIELDS = [
    "monthly_rx_bytes", "monthly_tx_bytes", "monthly_time", "realtime_rx_bytes",
    "realtime_tx_bytes", "realtime_time", "data_volume_limit_switch", "data_volume_limit_size",
    "data_volume_limit_unit", "wan_ipaddr", "ipv6_wan_ipaddr", "lan_ipaddr", "wifi_chip_temp",
    "pm_sensor_mdm", "pm_modem_5g", "system_uptime", "imei", "wa_inner_version",
    "hardware_version", "wifi_onoff_state", "wifi_chip1_ssid1_ssid",
    "wifi_chip1_ssid1_switch_onoff", "wifi_chip2_ssid1_ssid", "wifi_chip2_ssid1_switch_onoff",
    "wifi_chip1_ssid1_auth_mode", "loginfo",
]
LIVE_EVERY, DETAIL_EVERY, HISTORY_POINTS = 3, 15, 200   # 200 × 3 s = 10 min of history

router = zte.ZTE()
rlock = threading.RLock()
wake = threading.Event()
cache = {"status": None, "details": None, "error": None, "updated": 0, "details_updated": 0}
history = collections.deque(maxlen=HISTORY_POINTS)
scan = {"running": False}
scan_stop = threading.Event()


# ---------- helpers ----------
def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def hexint(x):
    try:
        return int(x, 16)
    except (TypeError, ValueError):
        return None


def decode_spn(h):
    try:
        if h and len(h) % 4 == 0:
            return bytes.fromhex(h).decode("utf-16-be")
    except ValueError:
        pass
    return h or ""


def int_list(v, allowed=None):
    if not isinstance(v, list) or not v:
        raise zte.RouterError("select at least one band")
    out = sorted({int(b) for b in v})
    if allowed is not None and any(b not in allowed for b in out):
        raise zte.RouterError("unknown band in selection")
    return out


def check(resp, what):
    if resp.get("result") != "success":
        raise zte.RouterError(f"router refused {what}: {resp}")


def read(*fields):
    """Read fields, logging in again if the session has expired (e.g. after a reboot)."""
    fields = tuple(fields) + ("loginfo",)
    with rlock:
        s = router.get(*fields)
        if s.get("loginfo") != "ok":
            router.login()
            s = router.get(*fields)
    return s


def parse_status(s):
    imsi = s.get("sim_imsi", "")
    mccmnc = imsi[:5] if len(imsi) >= 5 else s.get("rmcc", "") + s.get("rmnc", "").zfill(2)
    spn = decode_spn(s.get("spn_name_data", ""))
    cid = hexint(s.get("cell_id"))
    nr_lock = [int(x) for x in s.get("nr5g_band_lock", "").split(",") if x.strip().isdigit()]
    rx, tx = num(s.get("realtime_rx_thrpt")), num(s.get("realtime_tx_thrpt"))
    return {
        "connected": s.get("ppp_status") == "ppp_connected",
        "ppp_status": s.get("ppp_status", ""),
        "network_type": s.get("network_type", ""),
        "provider": s.get("network_provider_fullname") or s.get("network_provider", ""),
        "sim": {
            "mccmnc": mccmnc,
            "home_operator": OPERATORS.get(mccmnc, "Unknown"),
            "spn": spn,
            "key": f"{mccmnc}:{spn.lower()}",
            "state": s.get("modem_main_state", ""),
        },
        "mode": s.get("net_select", ""),
        "apn": s.get("wan_apn", ""),
        "apn_profile": s.get("m_profile_name", ""),
        "lte": {
            "band": s.get("lte_band", ""),
            "earfcn": s.get("wan_active_channel", ""),
            "pci": hexint(s.get("lte_pci")),
            "enb": cid >> 8 if cid is not None else None,
            "sector": cid & 0xFF if cid is not None else None,
            "rsrp": num(s.get("lte_rsrp")),
            "rsrq": num(s.get("lte_rsrq")),
            "sinr": num(s.get("lte_snr")),
            "rssi": num(s.get("lte_rssi")),
            "ca_bands": [b for b in (s.get("lte_ca_pcell_band", ""), s.get("lte_ca_scell_band", "")) if b],
        },
        "nr": {
            "band": s.get("nr5g_action_band", ""),
            "channel": s.get("nr5g_action_channel", ""),
            "pci": s.get("nr5g_pci", ""),
            "rsrp": num(s.get("Z5g_rsrp")),
            "rsrq": num(s.get("Z5g_rsrq")),
            "sinr": num(s.get("Z5g_SINR")),
        },
        "locks": {
            "lte": zte.mask_to_bands(s.get("lte_band_lock", "")),
            "lte_raw": s.get("lte_band_lock", ""),
            "nr": nr_lock,
            "nr_all": set(NR_ALL) <= set(nr_lock),
        },
        "rx_mbps": round(rx * 8 / 1e6, 2) if rx is not None else None,
        "tx_mbps": round(tx * 8 / 1e6, 2) if tx is not None else None,
    }


def parse_details(d, stations):
    def i(k):
        v = num(d.get(k))
        return int(v) if v is not None else None
    imei = d.get("imei", "")
    devices = []
    for st in stations:
        kind = {"WIFI1": "Wi-Fi 2.4 GHz", "WIFI5": "Wi-Fi 5 GHz"}.get(st.get("interfacetype", ""), "Ethernet")
        devices.append({"name": st.get("hostname") or "", "ip": st.get("ip_addr", ""),
                        "mac": st.get("mac_addr", ""), "kind": kind,
                        "seconds": i_or_none(st.get("connect_time"))})
    devices.sort(key=lambda x: (x["seconds"] is None, -(x["seconds"] or 0)))
    return {
        "usage": {"month_rx": i("monthly_rx_bytes"), "month_tx": i("monthly_tx_bytes"),
                  "month_time": i("monthly_time"), "session_rx": i("realtime_rx_bytes"),
                  "session_tx": i("realtime_tx_bytes"), "session_time": i("realtime_time"),
                  "limit_on": d.get("data_volume_limit_switch") == "1",
                  "limit": d.get("data_volume_limit_size", ""), "limit_unit": d.get("data_volume_limit_unit", "")},
        "system": {"model": "MC801A", "firmware": d.get("wa_inner_version", ""),
                   "hardware": d.get("hardware_version", ""), "uptime": i("system_uptime"),
                   "wan_ip": d.get("wan_ipaddr", ""), "wan_ipv6": d.get("ipv6_wan_ipaddr", ""),
                   "lan_ip": d.get("lan_ipaddr", ""),
                   "imei_tail": imei[-4:] if imei else "",
                   "temps": {"Modem": i("pm_sensor_mdm"), "5G modem": i("pm_modem_5g"),
                             "Wi-Fi chip": i("wifi_chip_temp")}},
        "wifi": {"on": d.get("wifi_onoff_state") == "1",
                 "ssid_24": d.get("wifi_chip1_ssid1_ssid", ""),
                 "on_24": d.get("wifi_chip1_ssid1_switch_onoff") == "1",
                 "ssid_5": d.get("wifi_chip2_ssid1_ssid", ""),
                 "on_5": d.get("wifi_chip2_ssid1_switch_onoff") == "1",
                 "security": d.get("wifi_chip1_ssid1_auth_mode", "")},
        "devices": devices,
    }


def i_or_none(v):
    n = num(v)
    return int(n) if n is not None else None


def score(rsrp, rsrq, sinr):
    """Higher is better. SINR matters most for speed; RSRP/RSRQ for stability."""
    if rsrp is None or sinr is None:
        return None
    return round(sinr + 0.3 * (rsrp + 100) + 0.3 * ((rsrq if rsrq is not None else -10) + 10), 1)


# ---------- sampler ----------
def sample_once():
    st = parse_status(read(*LIVE_FIELDS))
    cache["status"], cache["updated"], cache["error"] = st, time.time(), None
    history.append({"t": int(time.time() * 1000), "rx": st["rx_mbps"], "tx": st["tx_mbps"],
                    "rsrp": st["lte"]["rsrp"], "rsrq": st["lte"]["rsrq"], "sinr": st["lte"]["sinr"],
                    "band": st["lte"]["band"], "nr": st["nr"]["band"], "nr_sinr": st["nr"]["sinr"],
                    "nr_rsrp": st["nr"]["rsrp"]})
    if time.time() - cache["details_updated"] >= DETAIL_EVERY:
        d = read(*DETAIL_FIELDS)
        with rlock:
            stations = router.get("station_list").get("station_list") or []
            lan = router.get("lan_station_list").get("lan_station_list") or []
        cache["details"] = parse_details(d, list(stations) + list(lan))
        cache["details_updated"] = time.time()


def sampler():
    while True:
        try:
            sample_once()
        except Exception as e:  # keep sampling; show the error in the UI
            cache["error"] = str(e)
        wake.wait(LIVE_EVERY)
        wake.clear()


def refresh_soon(details=False):
    if details:
        cache["details_updated"] = 0
    wake.set()


# ---------- actions ----------
def apply_settings(body):
    if scan.get("running"):
        raise zte.RouterError("a band scan is running; stop it first")
    done = []
    with rlock:
        router.login()
        if body.get("mode"):
            if body["mode"] not in MODES:
                raise zte.RouterError("unknown network mode")
            check(router.set_network_mode(body["mode"]), "network mode")
            done.append("mode")
        if "lte" in body:
            bands = LTE_BANDS if body["lte"] == "all" else int_list(body["lte"])
            check(router.lock_lte(bands), "LTE band lock")
            done.append("lte")
        if "nr" in body:
            bands = NR_ALL if body["nr"] == "all" else int_list(body["nr"])
            check(router.lock_nr(bands), "5G band lock")
            done.append("nr")
    refresh_soon()
    return done


def reconnect():
    with rlock:
        router.login()
        check(router.disconnect(), "disconnect")
    for _ in range(10):
        time.sleep(1)
        if read("ppp_status").get("ppp_status") == "ppp_disconnected":
            break
    with rlock:
        router.login()
        check(router.connect(), "connect")
    refresh_soon(details=True)


def load_profiles():
    try:
        return json.loads(PROFILES.read_text())
    except (OSError, ValueError):
        return {}


def save_profile(body):
    profiles = load_profiles()
    key = str(body.get("key", ""))
    if not key:
        raise zte.RouterError("no SIM detected")
    if body.get("delete"):
        profiles.pop(key, None)
    else:
        mode = body.get("mode")
        if mode not in MODES:
            raise zte.RouterError("unknown network mode")
        profiles[key] = {
            "name": str(body.get("name", key))[:40],
            "lte": int_list(body.get("lte")),
            "nr": "all" if body.get("nr") == "all" else int_list(body.get("nr")),
            "mode": mode,
            "saved": datetime.datetime.now().isoformat(timespec="minutes"),
        }
    PROFILES.write_text(json.dumps(profiles, indent=1))
    return profiles


# ---------- band scan ----------
LTE_FIELDS = ("network_type", "ppp_status", "lte_band", "lte_rsrp", "lte_rsrq", "lte_snr",
              "lte_pci", "cell_id", "wan_active_channel")
NR_FIELDS = ("network_type", "ppp_status", "nr5g_action_band", "Z5g_rsrp", "Z5g_rsrq",
             "Z5g_SINR", "nr5g_pci", "lte_band", "lte_rsrp", "lte_snr")


def measure_lte(band, dwell):
    start = time.time()
    samples, attached_at = [], None
    while time.time() - start < dwell and not scan_stop.is_set():
        time.sleep(3)
        s = read(*LTE_FIELDS)
        if s.get("lte_band") == str(band) and num(s.get("lte_rsrp")) is not None:
            attached_at = attached_at or round(time.time() - start)
            samples.append(s)
            scan["live"] = {"band": band, "rsrp": num(s.get("lte_rsrp")), "sinr": num(s.get("lte_snr"))}
            if len(samples) >= 4:
                break
    res = {"band": band, "found": bool(samples)}
    if samples:
        def avg(k):
            return round(sum(num(x[k]) or 0 for x in samples) / len(samples), 1)
        last = samples[-1]
        cid = hexint(last.get("cell_id"))
        res.update(rsrp=avg("lte_rsrp"), rsrq=avg("lte_rsrq"), sinr=avg("lte_snr"),
                   pci=hexint(last.get("lte_pci")), earfcn=last.get("wan_active_channel"),
                   enb=cid >> 8 if cid is not None else None,
                   data=last.get("ppp_status") == "ppp_connected", attach_s=attached_at)
        res["score"] = score(res["rsrp"], res["rsrq"], res["sinr"])
    return res


def measure_5g(wait):
    start = time.time()
    while time.time() - start < wait and not scan_stop.is_set():
        time.sleep(3)
        s = read(*NR_FIELDS)
        if s.get("nr5g_action_band") and num(s.get("Z5g_rsrp")) is not None:
            return {"found": True, "band": s.get("nr5g_action_band"), "rsrp": num(s.get("Z5g_rsrp")),
                    "rsrq": num(s.get("Z5g_rsrq")), "sinr": num(s.get("Z5g_SINR")),
                    "anchor_band": s.get("lte_band"), "network_type": s.get("network_type")}
    return {"found": False}


def scan_worker(bands, dwell, check5g, finish):
    try:
        orig = read("lte_band_lock", "net_select", "nr5g_band_lock", "sim_imsi", "spn_name_data")
        orig_lte = zte.mask_to_bands(orig.get("lte_band_lock", "")) or LTE_BANDS
        orig_mode = orig.get("net_select") or "Only_LTE"
        spn = decode_spn(orig.get("spn_name_data", ""))
        mccmnc = orig.get("sim_imsi", "")[:5]
        scan.update(original={"lte": orig_lte, "mode": orig_mode}, sim_key=f"{mccmnc}:{spn.lower()}",
                    sim_name=spn or OPERATORS.get(mccmnc, mccmnc))

        with rlock:
            router.login()
            if orig_mode != "Only_LTE":
                check(router.set_network_mode("Only_LTE"), "network mode")
        for i, b in enumerate(bands):
            if scan_stop.is_set():
                break
            scan["step"] = f"Testing B{b}"
            scan["live"] = None
            with rlock:
                router.login()
                check(router.lock_lte([b]), f"lock B{b}")
            scan["results"].append(measure_lte(b, dwell))
            scan["done"] = i + 1

        if check5g and not scan_stop.is_set():
            scan["step"] = "Checking for 5G"
            with rlock:
                router.login()
                check(router.lock_lte(LTE_BANDS), "LTE unlock")
                check(router.lock_nr(NR_ALL), "5G unlock")
                check(router.set_network_mode("WL_AND_5G"), "network mode")
            scan["nr"] = measure_5g(max(dwell, 45))

        found = sorted((r for r in scan["results"] if r.get("score") is not None),
                       key=lambda r: r["score"], reverse=True)
        scan["best"] = [r["band"] for r in found[:2]]
        scan["step"] = "Applying result"
        with rlock:
            router.login()
            check(router.set_network_mode(orig_mode), "network mode")
            if finish == "best" and found:
                check(router.lock_lte([found[0]["band"]]), "lock best band")
                scan["applied"] = f"B{found[0]['band']}"
            else:
                check(router.lock_lte(orig_lte), "restore lock")
                scan["applied"] = "previous settings"
        scan["step"] = "Stopped" if scan_stop.is_set() else "Finished"
    except Exception as e:  # report to the UI instead of dying silently
        scan["error"] = str(e)
        scan["step"] = "Failed"
    finally:
        scan["running"] = False
        scan["live"] = None
        scan["finished"] = datetime.datetime.now().isoformat(timespec="seconds")
        SCANS.mkdir(exist_ok=True)
        (SCANS / f"{scan['finished'].replace(':', '')}.json").write_text(json.dumps(scan, indent=1))
        refresh_soon()


def start_scan(body):
    if scan.get("running"):
        raise zte.RouterError("scan already running")
    bands = int_list(body.get("bands") or LTE_BANDS, allowed=LTE_BANDS)
    dwell = max(15, min(90, int(body.get("dwell", 30))))
    finish = "best" if body.get("finish") == "best" else "restore"
    scan_stop.clear()
    scan.clear()
    scan.update(running=True, step="Starting", done=0, total=len(bands), results=[], live=None,
                dwell=dwell, finish=finish, nr=None, best=[], error=None, check5g=bool(body.get("check5g")),
                started=datetime.datetime.now().isoformat(timespec="seconds"))
    threading.Thread(target=scan_worker, args=(bands, dwell, scan["check5g"], finish),
                     daemon=True).start()


def past_scans():
    out = []
    for f in sorted(SCANS.glob("*.json"), reverse=True)[:20]:
        try:
            d = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        out.append({k: d.get(k) for k in ("started", "finished", "sim_key", "sim_name", "results",
                                          "best", "applied", "nr", "error", "dwell")})
    return out


def lan_ip():
    # The address this phone uses to reach the router (no packet is actually sent).
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect((zte.CONFIG.get("host", "192.168.0.1"), 80))
            return sk.getsockname()[0]
    except OSError:
        return None


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, payload, ctype="application/json"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _host_ok(host):
        # Only "localhost" or a bare IP address is accepted as the Host header. A DNS
        # rebinding attack always arrives with the attacker's domain name, so it is refused.
        name, _, port = (host or "").rpartition(":")
        if port != str(PORT):
            return False
        name = name.strip("[]")
        if name == "localhost":
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return False

    def _guard(self):
        # Blocks other websites (DNS rebinding / cross-site POSTs) from driving the router.
        if not self._host_ok(self.headers.get("Host")):
            self._send(403, {"ok": False, "error": "forbidden host"})
            return False
        return True

    def do_GET(self):
        if not self._guard():
            return
        url = urlparse(self.path)
        try:
            if url.path in ("/", "/index.html"):
                self._send(200, (HERE / "ui.html").read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/live":
                since = int(parse_qs(url.query).get("since", ["0"])[0] or 0)
                self._send(200, {
                    "ok": True, "status": cache["status"], "details": cache["details"],
                    "error": cache["error"], "updated": cache["updated"],
                    "history": [p for p in list(history) if p["t"] > since],
                    "scan": dict(scan), "profiles": load_profiles(),
                    "lte_bands": LTE_BANDS, "modes": MODES,
                })
            elif url.path == "/api/scans":
                self._send(200, {"ok": True, "scans": past_scans()})
            else:
                self._send(404, {"ok": False, "error": "not found"})
        except (zte.RouterError, ValueError) as e:
            self._send(200, {"ok": False, "error": str(e)})

    def do_POST(self):
        if not self._guard():
            return
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._send(415, {"ok": False, "error": "JSON only"})
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/api/apply":
                self._send(200, {"ok": True, "applied": apply_settings(body)})
            elif self.path == "/api/profile":
                self._send(200, {"ok": True, "profiles": save_profile(body)})
            elif self.path == "/api/scan":
                start_scan(body)
                self._send(200, {"ok": True})
            elif self.path == "/api/scan/stop":
                scan_stop.set()
                self._send(200, {"ok": True})
            elif self.path == "/api/reconnect":
                reconnect()
                self._send(200, {"ok": True})
            elif self.path == "/api/reboot":
                with rlock:
                    router.login()
                    router.reboot()
                self._send(200, {"ok": True})
            else:
                self._send(404, {"ok": False, "error": "not found"})
        except (zte.RouterError, ValueError, TypeError) as e:
            self._send(200, {"ok": False, "error": str(e)})


if __name__ == "__main__":
    threading.Thread(target=sampler, daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN_HOST, PORT), Handler)
    print(f"Router panel: http://127.0.0.1:{PORT}/  (Ctrl+C to stop)")
    if LISTEN_HOST != "127.0.0.1":
        lan = lan_ip()
        if lan:
            print(f"On the local network: http://{lan}:{PORT}/")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
