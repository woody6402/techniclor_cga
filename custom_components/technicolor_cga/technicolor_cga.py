import requests
import hashlib
import time
import logging

_LOGGER = logging.getLogger(__name__)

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

    def close(self):
        """Release local HTTP connections; never send a router logout request.

        The caller must stop and drain polling before closing this session.
        """
        self.session.close()
        self.logged = False

    def endpoint(self, target, options):
        opts = ",".join(options)
        now = int(time.time())

        if len(options) == 0:
            return f"{self.server}/api/v1/{target}?_={now}"

        return f"{self.server}/api/v1/{target}/{opts}?_={now}"

    @staticmethod
    def _response_shape(value, depth=0):
        """Describe JSON without recording response values or credentials."""
        if depth >= 3:
            return type(value).__name__
        if isinstance(value, dict):
            return {str(key)[:64]: TechnicolorCGA._response_shape(item, depth + 1)
                    for key, item in list(value.items())[:20]}
        if isinstance(value, list):
            return {"type": "list", "length": len(value)}
        return type(value).__name__

    @staticmethod
    def _missing_requested_fields(path, payload):
        """Return requested system/DHCP fields absent from a JSON response.

        Only field names are returned. Response values, error strings and
        credentials are deliberately never included in diagnostic logging.
        """
        prefixes = ("/api/v1/system/", "/api/v1/dhcp/v4/1/")
        if not path.startswith(prefixes):
            return []

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return []

        requested = path.rsplit("/", 1)[-1].split(",")
        return list(dict.fromkeys(
            field for field in requested if field and field not in data
        ))

    def _request(self, method, endpoint, **kwargs):
        """One DEBUG line per HTTP attempt, without bodies, headers or query values.

        Diagnostics never change request/retry behaviour. Application-level
        validation here is only a logging hint; callers still validate the data.
        """
        started = time.monotonic()
        response = None
        hint = "Response not inspected"
        ok = False
        path = endpoint.split("?", 1)[0].removeprefix(self.server)
        try:
            response = getattr(self.session, method.lower())(
                endpoint, timeout=REQUEST_TIMEOUT, **kwargs)
            if _LOGGER.isEnabledFor(logging.DEBUG):
                try:
                    payload = response.json()
                except ValueError:
                    hint = "Response is not valid JSON"
                else:
                    ok, hint = self._response_hint(path, payload, kwargs.get("data"))
                if isinstance(response.status_code, int) and not 200 <= response.status_code < 300:
                    ok = False
                    hint = "HTTP request failed; " + hint
            return response
        except requests.RequestException as err:
            hint = type(err).__name__
            raise
        finally:
            names = {
                "system": "System info", "modem": "DOCSIS levels",
                "dig_interface": "WAN/LAN interfaces", "overview": "WAN throughput",
                "wifi": "WLAN status", "dhcp": "DHCP info", "host": "Connected devices",
                "reset": "Reboot", "session": "Session menu",
            }
            name = names.get(path.removeprefix("/api/v1/").split("/", 1)[0], "Router API")
            if path.endswith("/session/login"):
                name = ("Login challenge" if kwargs.get("data", {}).get("password")
                        == "seeksalthash" else "Login")
            detail = "" if ok and hint == "Response received" else ": " + hint
            _LOGGER.debug(
                "%s %s (HTTP %s, %.0f ms)%s",
                name, "OK" if ok else "NOK",
                response.status_code if response is not None else "no response",
                (time.monotonic() - started) * 1000, detail,
            )

    def _response_hint(self, path, payload, request_data):
        """Classify expected envelopes; include structure only for invalid data."""
        if not isinstance(payload, dict):
            return False, "Invalid response type: " + type(payload).__name__
        message = payload.get("message", "")
        if "MSG_LOGIN_150" in (message, payload.get("error"), payload.get("code")):
            return False, "Router session is occupied"
        if isinstance(message, str) and "unauthorized" in message.lower():
            return False, "Unauthorized"
        if path.endswith("/session/login"):
            if request_data and request_data.get("password") == "seeksalthash":
                ok = bool(payload.get("salt") and payload.get("saltwebui"))
                return ok, "Login challenge received" if ok else "Missing login challenge"
            ok = payload.get("error") == "ok"
            return ok, "Login accepted" if ok else "Login rejected"
        if path.endswith("/overview/devStat"):
            data = payload.get("data")
            devstat = data.get("devStat") if isinstance(data, dict) else None
            if not isinstance(devstat, dict) or not devstat:
                return False, "Optional devStat data missing; response structure: " + repr(self._response_shape(payload))
            return True, "devStat data received"
        if "/wifi/" in path:
            valid = [radio for radio in ("1", "2")
                     if isinstance(payload.get(radio), dict)
                     and payload[radio].get("error") == "ok"
                     and isinstance(payload[radio].get("data"), dict)
                     and payload[radio]["data"]]
            return len(valid) == 2, "Valid Wi-Fi radios: " + str(len(valid)) + "/2"
        if payload.get("error") not in (None, "ok"):
            missing = self._missing_requested_fields(path, payload)
            if missing:
                return False, "Router API reported an error; missing fields: " + ", ".join(missing)
            return False, "Router API reported an error; response structure: " + repr(self._response_shape(payload))
        if path.endswith(("/session/menu", "/reset")) or payload.get("data"):
            return True, "Response received"
        return False, "Missing data; response structure: " + repr(self._response_shape(payload))

    def call(self, endpoint):
        response = self._request("GET", endpoint).json()

        # The modem drops idle sessions (and only allows one at a time), after
        # which requests come back as {"error": "error", "message":
        # "Unauthorized!"} with no "data" key. Re-authenticate once and retry
        # so the integration recovers on its own instead of going stale until
        # Home Assistant is restarted.
        if "data" not in response:
            self.login()
            response = self._request("GET", endpoint).json()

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
        return self._request("POST", endpoint, data=data).json()

    def login(self):
        self.logged = False
        # Seed a session cookie (PHPSESSID) first: the modem's own web UI does
        # a GET on session/menu before logging in. Without it the salt request
        # comes back as MSG_LOGIN_150 ("already logged in") with no salt.
        self._request("GET", self.endpoint("session", ["menu"]))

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
        response = self._request("POST", endpoint, data=data).json()

        if response.get("error") == "ok":
            self.session.headers.update({'X-CSRF-TOKEN': self.session.cookies['auth']})

            endpoint = self.endpoint("session", ["menu"])
            self._request("GET", endpoint)

            self.logged = True

            return True

        raise RouterLoginError("Router rejected the login")

    def system(self):
        options = [
            "HardwareVersion",
            "FirmwareName",
            "CMMACAddress",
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
        request = self._request("GET", endpoint)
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
            request = self._request("GET", endpoint)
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
        request = self._request("GET", endpoint)
        response = request.json()
        if request.status_code == 401 or (
            isinstance(response, dict) and response.get("message") == "Unauthorized!"
        ):
            self.login()
            response = self._request("GET", endpoint).json()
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
            "PoolEnable"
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
        request = self._request("POST", endpoint, data=data)
        response = request.json()

        return response['error'] == 'ok'

