"""Minimal client for the ZTE MC801A web API (goform endpoints).

Login and request signing are copied from the router's own web UI code:
  login password = SHA256(SHA256(password) + LD), uppercase hex  (WEB_ATTR_IF_SUPPORT_SHA256 = 2)
  AD             = md5(md5(wa_inner_version + cr_version) + RD), lowercase hex
"""
import hashlib
import http.cookiejar
import json
import pathlib
import time
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
CONFIG = json.loads((HERE / "config.json").read_text())

# Fields the status view reads. Empty values mean the firmware doesn't report them.
STATUS_FIELDS = [
    # connection
    "network_type", "network_provider", "network_provider_fullname", "ppp_status",
    "modem_main_state", "signalbar", "simcard_roam", "sim_imsi", "sim_spn", "spn_name_data",
    "rmcc", "rmnc", "current_network_mode", "net_select", "net_select_mode",
    "wan_apn", "apn_mode", "default_wan_name", "profile_name", "m_profile_name",
    "realtime_rx_thrpt", "realtime_tx_thrpt",
    # 4G
    "lte_band", "lte_rsrp", "lte_rsrq", "lte_snr", "lte_rssi", "lte_pci", "cell_id",
    "wan_lte_ca", "lte_ca_pcell_band", "lte_ca_pcell_bandwidth", "lte_ca_pcell_arfcn",
    "lte_ca_scell_band", "lte_ca_scell_bandwidth", "lte_ca_scell_arfcn",
    "lte_multi_ca_scell_info", "wan_active_band", "wan_active_channel",
    # 5G
    "nr5g_action_band", "nr5g_action_channel", "nr5g_pci", "nr5g_cell_id",
    "Z5g_rsrp", "Z5g_rsrq", "Z5g_SINR", "Z5g_rssi",
    # locks
    "lte_band_lock", "lte_freq_lock", "lte_pci_lock", "lte_earfcn_lock",
    "nr5g_band_lock", "nr5g_band_mask", "nr5g_sa_band_lock", "nr5g_nsa_band_lock",
]


class RouterError(Exception):
    pass


def _sha256_upper(s):
    return hashlib.sha256(s.encode()).hexdigest().upper()


def _md5_lower(s):
    return hashlib.md5(s.encode()).hexdigest()


class ZTE:
    def __init__(self, host=None, password=None, timeout=8):
        self.base = "http://" + (host or CONFIG["host"])
        self.password = password if password is not None else CONFIG["password"]
        self.timeout = timeout
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._version = None

    # ---- transport ----
    def _request(self, path, params=None, data=None):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, headers={
            "Referer": self.base + "/index.html",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        })
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                text = r.read().decode("utf-8", "replace")
        except OSError as e:
            raise RouterError(f"cannot reach router at {self.base}: {e}") from e
        try:
            return json.loads(text)
        except ValueError:
            return {"_raw": text[:500]}

    def get(self, *fields):
        """Read fields. Long lists are split so the router doesn't truncate them."""
        fields = list(dict.fromkeys(fields))  # drop duplicates, keep order
        chunks = [fields[i:i + 20] for i in range(0, len(fields), 20)]
        if len(chunks) > 1 and len(chunks[-1]) == 1:
            # A one-field query has different semantics (e.g. "loginfo" goes global).
            chunks[-1].insert(0, chunks[-2].pop())
        out = {}
        for chunk in chunks:
            params = {"isTest": "false", "cmd": ",".join(chunk),
                      "_": str(int(time.time() * 1000))}
            if len(chunk) > 1:
                params["multi_data"] = "1"
            out.update(self._request("/goform/goform_get_cmd_process", params=params))
        return out

    def _ad(self):
        if self._version is None:
            v = self.get("wa_inner_version", "cr_version")
            self._version = v.get("wa_inner_version", "") + v.get("cr_version", "")
        rd = self.get("RD").get("RD", "")
        return _md5_lower(_md5_lower(self._version) + rd)

    def set(self, goform_id, **params):
        data = {"isTest": "false", "goformId": goform_id, **params, "AD": self._ad()}
        return self._request("/goform/goform_set_cmd_process", data=data)

    # ---- session ----
    def logged_in(self):
        # A single-field "loginfo" query reports whether *anyone* is logged in;
        # a multi-field query reports this session's own state.
        return self.get("loginfo", "ppp_status").get("loginfo") == "ok"

    def login(self):
        if self.logged_in():
            return
        guard = self.get("psw_fail_num_str", "login_lock_time")
        left = guard.get("psw_fail_num_str", "")
        if left.isdigit() and int(left) < 3:
            raise RouterError(
                f"only {left} login attempts left before lockout; not trying automatically. "
                "Log in once from the router page to reset the counter.")
        ld = self.get("LD").get("LD", "")
        if not ld:
            raise RouterError("router did not return a login challenge (LD)")
        pw = _sha256_upper(_sha256_upper(self.password) + ld)
        r = self._request("/goform/goform_set_cmd_process",
                          data={"isTest": "false", "goformId": "LOGIN", "password": pw})
        res = str(r.get("result"))
        if res in ("0", "4"):
            return
        reasons = {"1": "login failed", "2": "another user is logged in",
                   "3": "wrong password", "5": "login locked, wait and retry"}
        raise RouterError(f"{reasons.get(res, 'login error')} (result={res})")

    # ---- reads ----
    def status(self):
        self.login()
        return self.get(*STATUS_FIELDS)

    # ---- writes ----
    def lock_lte(self, bands):
        """bands: non-empty list of LTE band numbers."""
        return self.set("BAND_SELECT", is_gw_band="0", gw_band_mask="0",
                        is_lte_band="1", lte_band_mask=lte_mask(bands))

    def lock_nr(self, bands):
        """bands: list of 5G NR band numbers like [78] or [1, 78]."""
        return self.set("WAN_PERFORM_NR5G_BAND_LOCK",
                        nr5g_band_mask=",".join(str(b) for b in bands))

    def lock_lte_cell(self, pci, earfcn):
        return self.set("LTE_LOCK_CELL_SET", lte_pci_lock=str(pci), lte_earfcn_lock=str(earfcn))

    def set_network_mode(self, mode):
        return self.set("SET_BEARER_PREFERENCE", BearerPreference=mode)

    def reboot(self):
        return self.set("REBOOT_DEVICE")

    def disconnect(self):
        return self.set("DISCONNECT_NETWORK", notCallback="true")

    def connect(self):
        return self.set("CONNECT_NETWORK", notCallback="true")


def lte_mask(bands):
    """Band list -> mask in the router's own format (B1 only reads back as 0x000000001)."""
    if not bands:
        raise RouterError("select at least one LTE band")
    m = 0
    for b in bands:
        m |= 1 << (int(b) - 1)
    return f"0x{m:09X}"


def mask_to_bands(mask):
    try:
        v = int(mask, 16)
    except (TypeError, ValueError):
        return []
    return [i + 1 for i in range(v.bit_length()) if v >> i & 1]


if __name__ == "__main__":
    import sys
    z = ZTE()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        s = z.status()
        print(json.dumps({k: v for k, v in s.items() if v not in ("", None)}, indent=1))
        print("empty:", ", ".join(k for k, v in s.items() if v in ("", None)))
    elif cmd == "get":
        z.login()
        print(json.dumps(z.get(*sys.argv[2:]), indent=1))
    else:
        sys.exit(f"unknown command {cmd}")
