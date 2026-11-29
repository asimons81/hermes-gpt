"""Private transport to Conductor V2. No legacy fallback or delivery claims.

This client is deliberately not registered as a production RunnerBackend yet.
Existing contract authorization, workspace confinement, execution observation
and evidence acceptance must be connected before routing production traffic.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import stat
from typing import Any

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}[A-Za-z0-9]", re.ASCII)
_EXECUTION = {"reserved", "queued", "placed", "done", "unanswered", "unknown"}
_MAX_BODY = 128 * 1024
_MAX_RESPONSE = 64 * 1024


class NativeRuntimeError(RuntimeError):
    def __init__(self, code: str, *, ambiguous: bool = False):
        super().__init__(code)
        self.code = code
        self.ambiguous = ambiguous


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: Path, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(os.fspath(self.path))
        except BaseException:
            sock.close()
            raise
        self.sock = sock


def _validate_id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Invalid native mission ID")
    return value


def _json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def native_mission_id(task_id: str, contract_sha256: str) -> str:
    """Bind the stable legacy task identity and immutable canonical contract."""
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 512:
        raise ValueError("Invalid task identity")
    if not isinstance(contract_sha256, str) or not re.fullmatch(
        r"[0-9a-f]{64}", contract_sha256
    ):
        raise ValueError("Invalid contract digest")
    return "cv2-" + hashlib.sha256(_json([task_id, contract_sha256])).hexdigest()[:60]


class NativeRuntimeClient:
    def __init__(self, socket_path: Path, *, timeout: float = 10):
        self.path = Path(socket_path)
        if not self.path.is_absolute() or self.path.name != "runtime.sock":
            raise ValueError("Use an absolute private runtime.sock path")
        if not 0 < timeout <= 60:
            raise ValueError("Invalid runtime request timeout")
        self.timeout = timeout

    def _check_socket(self):
        parent = self.path.parent
        if parent.resolve(strict=True) != parent:
            raise NativeRuntimeError("UNTRUSTED_SOCKET_DIRECTORY")
        ds = parent.stat()
        ss = self.path.lstat()
        if (
            not stat.S_ISDIR(ds.st_mode)
            or ds.st_uid != os.getuid()
            or ds.st_mode & 0o077
            or not stat.S_ISSOCK(ss.st_mode)
            or ss.st_uid != os.getuid()
            or ss.st_mode & 0o077
        ):
            raise NativeRuntimeError("UNTRUSTED_SOCKET")

    def _request(self, method: str, path: str, value=None):
        mutating = method == "POST"
        payload = None if value is None else _json(value)
        if payload is not None and len(payload) > _MAX_BODY:
            raise ValueError("Native mission request is too large")
        conn = _UnixConnection(self.path, self.timeout)
        sent = False
        try:
            self._check_socket()
            conn.connect()
            # From this point a lost reply may conceal a committed admission.
            sent = True
            conn.request(
                method,
                path,
                body=payload,
                headers={"Content-Type": "application/json"}
                if payload is not None
                else {},
            )
            response = conn.getresponse()
            raw = response.read(_MAX_RESPONSE + 1)
            if len(raw) > _MAX_RESPONSE:
                raise NativeRuntimeError("OVERSIZED_REPLY", ambiguous=mutating)
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise NativeRuntimeError("INVALID_REPLY", ambiguous=mutating) from exc
            if not isinstance(data, dict):
                raise NativeRuntimeError("INVALID_REPLY", ambiguous=mutating)
            return response.status, data
        except NativeRuntimeError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise NativeRuntimeError(
                "TRANSPORT_FAILURE", ambiguous=mutating and sent
            ) from exc
        finally:
            conn.close()

    @staticmethod
    def _receipt(data, mission_id, fingerprint=None, *, mutation=False):
        if (
            data.get("id") != mission_id
            or not isinstance(data.get("fingerprint"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", data["fingerprint"])
            or (fingerprint is not None and data["fingerprint"] != fingerprint)
            or type(data.get("conversationId")) is not int
            or data["conversationId"] <= 0
            or data.get("execution") not in _EXECUTION
            or data.get("acceptance") != "unverified"
            or (
                mutation
                and (
                    data.get("admitted") is not True
                    or type(data.get("submissionId")) is not int
                    or data["submissionId"] <= 0
                )
            )
        ):
            raise NativeRuntimeError("UNTRUSTED_RECEIPT", ambiguous=mutation)
        return {
            k: data.get(k)
            for k in (
                "id",
                "fingerprint",
                "conversationId",
                "submissionId",
                "execution",
                "reason",
                "acceptance",
            )
        }

    def health(self):
        status, data = self._request("GET", "/health")
        if (
            status != 200
            or data.get("ready") is not True
            or data.get("apiVersion") != 1
            or data.get("deliveryAcceptance") is not False
        ):
            raise NativeRuntimeError("UNHEALTHY_RUNTIME")
        return True

    def admit(self, mission_id: str, prompt: str, obligations: list[str]):
        _validate_id(mission_id)
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or not isinstance(obligations, list)
            or not obligations
            or any(not isinstance(x, str) or not x.strip() for x in obligations)
            or len(set(obligations)) != len(obligations)
        ):
            raise ValueError("Prompt and unique nonempty obligations required")
        fingerprint = hashlib.sha256(_json([prompt, obligations])).hexdigest()
        status, data = self._request(
            "POST",
            "/v1/missions",
            {"id": mission_id, "prompt": prompt, "obligations": obligations},
        )
        if status == 202:
            return self._receipt(data, mission_id, fingerprint, mutation=True)
        if status == 409:
            raise NativeRuntimeError("MISSION_ID_CONFLICT")
        if status == 429:
            raise NativeRuntimeError("CONDUCTOR_CAPACITY")
        raise NativeRuntimeError("ADMISSION_REJECTED", ambiguous=status >= 500)

    def observe(self, mission_id: str):
        _validate_id(mission_id)
        status, data = self._request("GET", "/v1/missions/" + mission_id)
        if status == 404 and data.get("code") == "UNKNOWN_MISSION":
            return None
        if status != 200:
            raise NativeRuntimeError("OBSERVATION_FAILED")
        return self._receipt(data, mission_id)

    @staticmethod
    def _delivery_receipt(data, mission_id, contract_sha256, *, mutation=False):
        if (
            data.get("id") != mission_id
            or data.get("contractSha256") != contract_sha256
            or type(data.get("taskId")) is not int
            or data["taskId"] <= 0
            or type(data.get("conversationId")) is not int
            or data["conversationId"] <= 0
            or data.get("execution")
            not in {
                "pending",
                "running",
                "sleeping",
                "waiting",
                "completing",
                "terminal",
                "unknown",
            }
            or data.get("verification") not in {"verified", "unverified"}
            or data.get("deliveryAcceptance") is not False
            or not isinstance(data.get("evidence"), list)
            or (mutation and data.get("admitted") is not True)
        ):
            raise NativeRuntimeError("UNTRUSTED_DELIVERY_RECEIPT", ambiguous=mutation)
        if data["verification"] == "verified" and (
            data["execution"] != "terminal"
            or data.get("outcome") != "completed"
            or not data["evidence"]
            or any(
                not isinstance(x, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", x)
                for x in data["evidence"]
            )
        ):
            raise NativeRuntimeError("UNVERIFIED_DELIVERY_EVIDENCE", ambiguous=mutation)
        for field in ("startedAt", "endedAt"):
            value = data.get(field)
            if value is not None and (
                type(value) is not int or not 0 < value < 4102444800000
            ):
                raise NativeRuntimeError(
                    "UNTRUSTED_DELIVERY_TIMESTAMP", ambiguous=mutation
                )
        return {
            k: data.get(k)
            for k in (
                "id",
                "contractSha256",
                "taskId",
                "conversationId",
                "execution",
                "outcome",
                "verification",
                "reason",
                "evidence",
                "deliveryAcceptance",
                "startedAt",
                "endedAt",
                "abortRequested",
            )
        }

    def admit_delivery(self, mission_id: str, contract_sha256: str):
        _validate_id(mission_id)
        if not isinstance(contract_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", contract_sha256
        ):
            raise ValueError("Invalid contract digest")
        status, data = self._request(
            "POST",
            "/v1/deliveries",
            {"id": mission_id, "contractSha256": contract_sha256},
        )
        if status == 202:
            return self._delivery_receipt(
                data, mission_id, contract_sha256, mutation=True
            )
        if status in (403, 409, 429):
            raise NativeRuntimeError(
                {
                    403: "DELIVERY_NOT_AUTHORIZED",
                    409: "MISSION_ID_CONFLICT",
                    429: "CONDUCTOR_CAPACITY",
                }[status]
            )
        raise NativeRuntimeError("DELIVERY_ADMISSION_REJECTED", ambiguous=status >= 500)

    def observe_delivery(self, mission_id: str, contract_sha256: str):
        _validate_id(mission_id)
        if not isinstance(contract_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", contract_sha256
        ):
            raise ValueError("Invalid contract digest")
        status, data = self._request("GET", "/v1/deliveries/" + mission_id)
        if status == 404 and data.get("code") == "UNKNOWN_DELIVERY":
            return None
        if status != 200:
            raise NativeRuntimeError("DELIVERY_OBSERVATION_FAILED")
        return self._delivery_receipt(data, mission_id, contract_sha256)

    def cancel_delivery(self, mission_id: str, contract_sha256: str):
        _validate_id(mission_id)
        if not isinstance(contract_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", contract_sha256
        ):
            raise ValueError("Invalid contract digest")
        status, data = self._request(
            "POST",
            "/v1/deliveries/" + mission_id + "/cancel",
            {"contractSha256": contract_sha256},
        )
        if status == 404 and data.get("code") == "UNKNOWN_DELIVERY":
            return None
        if status == 409:
            raise NativeRuntimeError("DELIVERY_IDENTITY_CONFLICT")
        if status != 200:
            raise NativeRuntimeError("DELIVERY_CANCEL_UNCERTAIN", ambiguous=True)
        try:
            receipt = self._delivery_receipt(data, mission_id, contract_sha256)
        except NativeRuntimeError as exc:
            raise NativeRuntimeError(exc.code, ambiguous=True) from exc
        if type(data.get("abortRequested")) is not bool or (
            receipt["execution"] != "terminal" and not data["abortRequested"]
        ):
            raise NativeRuntimeError("DELIVERY_CANCEL_UNCERTAIN", ambiguous=True)
        return {**receipt, "abortRequested": data["abortRequested"]}
