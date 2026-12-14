"""邮箱管家（capalayer-mail / MailHub）恢复邮箱收码后端（proofs 的 MailHub 版）。

通过本地/内网 HTTP 接口对接自建邮箱管家（默认 http://127.0.0.1:18731）：
  - 建址：POST {base}/api/mailboxes {name, note, tags} -> {mailbox: {address}}
  - 等码：POST {base}/api/wait {mailbox, timeout} -> {code, codes, message}

环境变量：
  OUTLOOK_RECOVERY_BACKEND=mailhub
  OUTLOOK_MAILHUB_URL=http://127.0.0.1:18731
  OUTLOOK_MAILHUB_RECOVERY_PLACEHOLDER=mailhub
"""
from __future__ import annotations

import logging
import os
import random
import re
import string
import time
from typing import Optional

import requests

logger = logging.getLogger(__name__)

_MS_CODE_RE = re.compile(
    r"(?:security\s+code|verification\s+code|single[- ]use\s+code|安全代码|安全码|验证码|一次性代码)"
    r"(?:为|is)?\s*[:：]?\s*(\d{6,8})",
    re.IGNORECASE,
)
_DIGIT_6_8_RE = re.compile(r"(?<!\d)(\d{6,8})(?!\d)")


def mailhub_url() -> str:
    return (os.environ.get("OUTLOOK_MAILHUB_URL") or "").strip().rstrip("/")


def mailhub_configured() -> bool:
    return bool(mailhub_url())


def mailhub_backend_active() -> bool:
    raw = (os.environ.get("OUTLOOK_RECOVERY_BACKEND") or "").strip().lower()
    return raw in ("mailhub", "capalayer", "mailbox_manager")


def recovery_placeholder() -> str:
    return (os.environ.get("OUTLOOK_MAILHUB_RECOVERY_PLACEHOLDER") or "mailhub").strip() or "mailhub"


def _random_prefix(length: int = 10) -> str:
    first = random.choice(string.ascii_lowercase)
    rest = "".join(random.choice(string.ascii_lowercase + string.digits) for _ in range(max(4, length - 1)))
    return f"ol{first}{rest}"


def _extract_ms_code_from_wait_payload(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
    subject = str(msg.get("subject") or "")
    text = str(msg.get("text") or msg.get("preview") or "")
    combined = f"{subject}\n{text}"
    m = _MS_CODE_RE.search(combined)
    if m:
        return m.group(1)
    code = str(data.get("code") or "").strip()
    if re.fullmatch(r"\d{6,8}", code):
        return code
    for item in data.get("codes") or []:
        s = str(item or "").strip()
        if re.fullmatch(r"\d{6,8}", s):
            return s
    m2 = _DIGIT_6_8_RE.search(subject)
    if m2:
        return m2.group(1)
    return ""


class MailHubRecoveryClient:
    """Loopback-safe HTTP client for 邮箱管家 (bypasses system proxy env vars)."""

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = (base_url or mailhub_url()).strip().rstrip("/")
        if not self.base_url:
            raise ValueError("未配置 OUTLOOK_MAILHUB_URL（如 http://127.0.0.1:18731）")
        self._sess = requests.Session()
        self._sess.trust_env = False

    def health_check(self) -> tuple[bool, str]:
        try:
            r = self._sess.get(f"{self.base_url}/api/status", timeout=8)
            r.raise_for_status()
            d = r.json()
            return True, f"邮箱管家可达（域名 {d.get('domain') or '-'}，现有邮箱 {d.get('mailboxes', 0)}）"
        except Exception as exc:  # noqa: BLE001
            return False, f"邮箱管家不可达 ({self.base_url}): {exc}"

    def allocate_address(self, note: str = "outlook-proofs-recovery") -> str:
        prefix = _random_prefix(10)
        r = self._sess.post(
            f"{self.base_url}/api/mailboxes",
            json={"name": prefix, "note": note, "tags": ["outlook", "recovery"]},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json() if r.text else {}
        mb = data.get("mailbox") if isinstance(data.get("mailbox"), dict) else data
        addr = str((mb or {}).get("address") or data.get("address") or "").strip()
        if not addr or "@" not in addr:
            raise RuntimeError(f"邮箱管家未返回有效邮箱地址: {data!r}")
        return addr

    def drain_stale(self, address: str) -> None:
        try:
            self._sess.post(
                f"{self.base_url}/api/wait",
                json={"mailbox": address, "timeout": 1},
                timeout=5,
            )
        except Exception:  # noqa: BLE001
            pass

    def read_security_code(self, address: str, *, timeout: int = 150) -> str:
        deadline = time.time() + max(15, int(timeout))
        while time.time() < deadline:
            remaining = max(5, int(deadline - time.time()))
            wait_sec = min(25, remaining)
            try:
                r = self._sess.post(
                    f"{self.base_url}/api/wait",
                    json={"mailbox": address, "timeout": wait_sec},
                    timeout=wait_sec + 10,
                )
                if r.status_code == 200:
                    data = r.json() if r.text else {}
                    code = _extract_ms_code_from_wait_payload(data)
                    if code:
                        logger.info("邮箱管家恢复邮箱 %s 读到微软 OTT=%s", address, code)
                        return code
            except Exception as exc:  # noqa: BLE001
                logger.warning("邮箱管家轮询 %s 异常: %s", address, exc)
                time.sleep(2.0)
        logger.error("邮箱管家恢复邮箱 %s 等待微软 OTT 超时(%ss)", address, timeout)
        return ""
