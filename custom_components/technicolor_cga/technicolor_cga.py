import requests
import hashlib
import time

# Connect and read inactivity timeouts in seconds (not a total request deadline).
REQUEST_TIMEOUT = (5, 15)

class RouterLoginError(RuntimeError):
    poll_status = "login_failed"


class RouterSessionBusy(RouterLoginError):
    poll_status = "waiting_for_session"


class TechnicolorCGA:
    def __init__(self, username, password, router="192.168.0.1", *, force_logout=False):
        self.server = f"http://{router}"
        self.username = username
        self.password = password
        self.force_logout = force_logout

        self.logged = False

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/105.0.0.0 Safari/537.36"})
        self.session.headers.update({"X-Requested-With": "XMLHttpRequest"})

    def endpoint(self, target, options):
        opts = ",".join(options)
        now = int(time.time())

        if len(options) == 0:
            return f"{self.server}/api/v1/{target}?_={now}"

        return f"{self.server}/api/v1/{target}/{opts}?_={now}"

    def call(self, endpoint):
        response = self.session.get(endpoint, timeout=REQUEST_TIMEOUT).json()

        # The modem drops idle sessions (and only allows one at a time), after
        # which requests come back as {"error": "error", "message":
        # "Unauthorized!"} with no "data" key. Re-authenticate once and retry
        # so the integration recovers on its own instead of going stale until
        # Home Assistant is restarted.
        if "data" not in response:
            self.login()
            response = self.session.get(endpoint, timeout=REQUEST_TIMEOUT).json()

        return response["data"]

    def challenge(self, password, salt):
        bpass = password.encode('utf-8')
        bsalt = salt.encode('utf-8')

        return hashlib.pbkdf2_hmac('sha256', bpass, bsalt, 1000).hex()[:32]

    def _request_salt(self, *, logout=False):
        data = {
            "username": self.username,
            "password": "seeksalthash",
            "logout": "true" if logout else "false",
        }
        endpoint = self.endpoint("session", ["login"])
        return self.session.post(endpoint, data=data, timeout=REQUEST_TIMEOUT).json()

    def login(self):
        self.logged = False
        # Seed a session cookie (PHPSESSID) first: the modem's own web UI does
        # a GET on session/menu before logging in. Without it the salt request
        # comes back as MSG_LOGIN_150 ("already logged in") with no salt.
        self.session.get(self.endpoint("session", ["menu"]), timeout=REQUEST_TIMEOUT)

        response = self._request_salt()
        if (
            self.force_logout
            and "MSG_LOGIN_150" in (response.get("message"), response.get("error"), response.get("code"))
        ):
            # Explicit opt-in: take over an occupied session once, never loop.
            response = self._request_salt(logout=True)
        if not response.get("salt") or not response.get("saltwebui"):
            # No usable challenge: setup/polling will retry later. Other errors
            # must not trigger an unsolicited session takeover.
            error_type = (
                RouterSessionBusy
                if "MSG_LOGIN_150" in (response.get("message"), response.get("error"), response.get("code"))
                else RouterLoginError
            )
            raise error_type(
                "Router did not grant a login challenge; session may be occupied. "
                + ("Will retry later." if self.force_logout else
                   "Existing session left untouched; will retry later.")
            )

        challenge = self.challenge(self.password, response["salt"])
        challenge = self.challenge(challenge, response["saltwebui"])

        data = {
            "username": self.username,
            "password": challenge,
            "logout": "false",
        }

        endpoint = self.endpoint("session", ["login"])
        response = self.session.post(endpoint, data=data, timeout=REQUEST_TIMEOUT).json()

        if response.get("error") == "ok":
            self.session.headers.update({'X-CSRF-TOKEN': self.session.cookies['auth']})

            endpoint = self.endpoint("session", ["menu"])
            self.session.get(endpoint, timeout=REQUEST_TIMEOUT)

            self.logged = True

            return True

        raise RouterLoginError("Router rejected the login")

    def system(self):
        options = [
            "HardwareVersion",
            "FirmwareName",
            "CMMACAddress",
            "MACAddressRT",
            "UpTime",
            "LocalTime",
            "LanMode",
            "ModelName",
            "CMStatus",
            "ModelName",
            "Manufacturer",
            "SerialNumber",
            "SoftwareVersion",
            "BootloaderVersion",
            "CoreVersion",
            "FirmwareBuildTime",
            "ProcessorSpeed",
            "CMMACAddress",
            "Hardware",
            "MemTotal",
            "MemFree"
        ]

        endpoint = self.endpoint("system", options)
        return self.call(endpoint)

    def levels(self):
        """Fetch fresh DOCSIS tables; the poller shares them across sensors."""
        options = [
            "exUSTbl",
            "exDSTbl",
            "USTbl",
            "DSTbl",
            "ErrTbl"
        ]

        endpoint = self.endpoint("modem", options)
        return self.call(endpoint)

    def interfaces(self):
        """Fetch fresh interface statistics once per central polling round."""
        endpoint = self.endpoint("dig_interface", [])
        return self.call(endpoint)

    def throughput(self):
        """Fetch 64-bit WAN traffic totals and current rates from overview/devStat.

        Returns ``None`` when the firmware does not expose ``overview/devStat``
        so callers can treat this endpoint as optional without triggering a
        re-login or failing the polling round.
        """
        endpoint = self.endpoint("overview", ["devStat"])
        request = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)
        if request.status_code == 404:
            return None
        try:
            response = request.json()
        except ValueError:
            return None
        message = response.get("message", "") if isinstance(response, dict) else ""
        if request.status_code == 401 or (
            isinstance(message, str) and "unauthorized" in message.lower()
        ):
            self.login()
            request = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)
            if request.status_code == 404:
                return None
            try:
                response = request.json()
            except ValueError:
                return None
        data = response.get("data") if isinstance(response, dict) else None
        dev_stat = data.get("devStat") if isinstance(data, dict) else None
        return dev_stat if isinstance(dev_stat, dict) and dev_stat else None

    def wifi(self):
        """Fetch both radios; this endpoint has one envelope per radio."""
        fields = [
            "RadioEnable", "OperatingStandards", "Channel",
            "OperatingChannelBandwidth", "AutoChannelEnable", "SSIDEnable",
            "SSID", "BSSID", "ModeEnabled", "EncryptionMethod",
            "SSIDAdvertisementEnabled", "RegulatoryDomain",
        ]
        endpoint = (
            f"{self.server}/api/v1/wifi/1,2/{','.join(fields)}"
            f"?_={int(time.time() * 1000)}"
        )
        request = self.session.get(endpoint, timeout=REQUEST_TIMEOUT)
        response = request.json()
        if request.status_code == 401 or (
            isinstance(response, dict) and response.get("message") == "Unauthorized!"
        ):
            self.login()
            response = self.session.get(endpoint, timeout=REQUEST_TIMEOUT).json()
        if not isinstance(response, dict):
            raise ValueError("Invalid WiFi response")
        radios = {}
        for radio_id in ("1", "2"):
            envelope = response.get(radio_id)
            data = envelope.get("data") if isinstance(envelope, dict) else None
            radios[radio_id] = (
                data if isinstance(envelope, dict) and envelope.get("error") == "ok"
                and isinstance(data, dict) and data else None
            )
        if not any(radios.values()):
            raise ValueError("No WiFi radio data available")
        return radios

    def dhcp(self):
        options = [
            "IPAddressRT",
            "SubnetMaskRT",
            "IPAddressGW",
            "DNSTblRT",
            "PoolEnable",
            "WanAddressMode"
        ]

        endpoint = self.endpoint("dhcp/v4/1", options)
        return self.call(endpoint)

    def aDev(self):
        options = [ "hostTbl", "LanMode" , "MixedMode" , "LanPortMode" ]

        endpoint = self.endpoint("host", options)
        return self.call(endpoint)

    def reboot(self):
        endpoint = self.endpoint("reset", [])

        data = {"reboot": "Router,Wifi,VoIP,Dect,MoCA"}
        request = self.session.post(endpoint, data=data, timeout=REQUEST_TIMEOUT)
        response = request.json()

        return response['error'] == 'ok'

