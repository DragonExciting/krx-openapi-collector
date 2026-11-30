import base64
import ctypes
import sys

_PREFIX = "dpapi:"


if sys.platform == "win32":
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _CRYPTPROTECT_UI_FORBIDDEN = 0x01

    def _call(fn, data: bytes) -> bytes:
        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _Blob()
        # CryptProtectData / CryptUnprotectData 는 인자 배치가 같다
        ok = fn(ctypes.byref(blob_in), None, None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
        if not ok:
            raise OSError(ctypes.GetLastError(), "DPAPI 호출 실패")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            _kernel32.LocalFree(blob_out.pbData)

    def encrypt(text: str) -> str:
        if not text:
            return ""
        return _PREFIX + base64.b64encode(_call(_crypt32.CryptProtectData, text.encode("utf-8"))).decode()

    def decrypt(value: str) -> str:
        """암호문이 아니거나 복호화할 수 없으면(다른 계정/PC) 빈 문자열."""
        if not value or not value.startswith(_PREFIX):
            return ""
        try:
            return _call(_crypt32.CryptUnprotectData, base64.b64decode(value[len(_PREFIX):])).decode("utf-8")
        except (OSError, ValueError):
            return ""

else:  # pragma: no cover - 이 프로그램은 Windows 전용으로 배포
    def encrypt(text: str) -> str:
        return ""

    def decrypt(value: str) -> str:
        return ""
