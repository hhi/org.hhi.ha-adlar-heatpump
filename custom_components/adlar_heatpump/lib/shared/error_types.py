"""Port van lib/shared/error-types.ts: indeling van fouten bij de Tuya-verbinding.

De indeling gaat op de tekst van de fout. De teksten komen hier van tinytuya ("Network Error: Unable to Connect
(901)", "Timeout Waiting for Device (902)", "Check device key or version (914)") in plaats van tuyapi; ze vallen in
dezelfde soorten (verbinding, time-out, sleutel), maar niet elke tekst valt op dezelfde plek als bij tuyapi.
"""
from __future__ import annotations

from enum import StrEnum


class TuyaErrorType(StrEnum):
    CONNECTION_FAILED = "connection_failed"
    TIMEOUT = "timeout"
    DEVICE_NOT_FOUND = "device_not_found"
    AUTHENTICATION_ERROR = "authentication_error"
    DPS_ERROR = "dps_error"
    NETWORK_ERROR = "network_error"
    DEVICE_OFFLINE = "device_offline"
    VALIDATION_ERROR = "validation_error"
    UNKNOWN_ERROR = "unknown_error"


class CategorizedError(Exception):
    """De hoofdrepo gooit dit object zelf (`throw categorizedError`); hier daarom een Exception."""

    def __init__(self, *, type: TuyaErrorType, original_error: BaseException, context: str,  # noqa: A002
                 recoverable: bool, retryable: bool, user_message: str, recovery_actions: list[str]) -> None:
        super().__init__(user_message)
        self.type = type
        self.original_error = original_error
        self.context = context
        self.recoverable = recoverable
        self.retryable = retryable
        self.user_message = user_message
        self.recovery_actions = recovery_actions


def _make(error: BaseException, context: str, type_: TuyaErrorType, recoverable: bool, retryable: bool,
          user_message: str, recovery_actions: list[str]) -> CategorizedError:
    return CategorizedError(type=type_, original_error=error, context=context, recoverable=recoverable,
                            retryable=retryable, user_message=user_message, recovery_actions=recovery_actions)


class TuyaErrorCategorizer:
    @staticmethod
    def categorize(error: BaseException, context: str) -> CategorizedError:
        # error.message en error.toString() ("Error: …")
        error_message = str(error).lower()
        error_string = f"{type(error).__name__}: {error}".lower()

        if "timeout" in error_message or "timed out" in error_message:
            return _make(error, context, TuyaErrorType.TIMEOUT, True, True,
                         "Device response timed out. The device may be busy or experiencing connectivity issues.",
                         ["Check device network connectivity", "Wait a moment and try again",
                          "Verify device is powered on"])

        if any(word in error_message for word in ("connection", "connect", "refused", "unreachable", "econnreset",
                                                  "reset")) or "socket" in error_string:
            return _make(error, context, TuyaErrorType.CONNECTION_FAILED, True, True,
                         "Unable to connect to the heat pump. Check network connectivity.",
                         ["Verify device IP address is correct", "Check network connectivity",
                          "Ensure device is on the same network", "Restart the device if necessary"])

        if any(word in error_message for word in ("not found", "no device", "device discovery failed")):
            return _make(error, context, TuyaErrorType.DEVICE_NOT_FOUND, True, True,
                         "Heat pump device not found on the network.",
                         ["Verify device is powered on", "Check device IP address",
                          "Ensure device is connected to network", "Re-pair device if necessary"])

        if any(word in error_message for word in ("device offline", "not responding", "device is offline")):
            return _make(error, context, TuyaErrorType.DEVICE_OFFLINE, True, True,
                         "Device is offline — check power supply and network connection.",
                         ["Verify device is powered on", "Check network connection", "Wait a moment and try again"])

        if any(word in error_message for word in ("auth", "credential", "key", "unauthorized")):
            return _make(error, context, TuyaErrorType.AUTHENTICATION_ERROR, False, False,
                         "Authentication failed. Device credentials may be incorrect.",
                         ["Verify local key is correct", "Check device ID is accurate",
                          "Re-pair device with correct credentials"])

        if any(word in error_message for word in ("dps", "data point", "invalid data")):
            return _make(error, context, TuyaErrorType.DPS_ERROR, True, False,
                         "Device data communication error. The device may not support this feature.",
                         ["Check device firmware version", "Verify feature is supported by this device model",
                          "Contact support if issue persists"])

        if any(word in error_message for word in ("network", "dns", "host")) or "enetwork" in error_string:
            return _make(error, context, TuyaErrorType.NETWORK_ERROR, True, True,
                         "Network connectivity issue. Check your network connection.",
                         ["Check internet connectivity", "Verify local network is working",
                          "Restart network router if necessary", "Check firewall settings"])

        if any(word in error_message for word in ("invalid", "validation", "range", "format")):
            return _make(error, context, TuyaErrorType.VALIDATION_ERROR, False, False,
                         "Invalid input provided. Please check the values and try again.",
                         ["Verify input values are within valid ranges", "Check data format is correct",
                          "Consult documentation for valid values"])

        return _make(error, context, TuyaErrorType.UNKNOWN_ERROR, True, True,
                     "An unexpected error occurred while communicating with the device.",
                     ["Try the operation again", "Check device status and connectivity",
                      "Contact support if the problem persists"])

    @staticmethod
    def format_for_logging(error: CategorizedError) -> str:
        return f"[{error.type}] {error.context}: {error.user_message} (Original: {error.original_error})"

    @staticmethod
    def should_reconnect(error: CategorizedError) -> bool:
        return error.type in (TuyaErrorType.CONNECTION_FAILED, TuyaErrorType.TIMEOUT, TuyaErrorType.DEVICE_OFFLINE,
                              TuyaErrorType.NETWORK_ERROR)
