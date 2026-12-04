import ipaddress
import socket
from pathlib import Path
from urllib.parse import urlparse

from django.core.exceptions import SuspiciousFileOperation, ValidationError
from django.utils.text import get_valid_filename

def _is_forbidden_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    # Unwrap IPv6 mapped IPv4 addresses (e.g. ::ffff:127.0.0.1) to IPv4
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )

def validate_target_url(url: str) -> str:
    # Validate URL against SSRF (public http/https hosts only)
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValidationError("Разрешены только схемы http и https.")
    if not parsed.hostname:
        raise ValidationError("URL не содержит корректного хоста.")
    try:
        addr_infos = socket.getaddrinfo(parsed.hostname, parsed.port or 80, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValidationError(f"Не удалось определить IP для хоста {parsed.hostname}.") from exc
    if not addr_infos:
        raise ValidationError("Хост не вернул IP-адресов.")
    for _, _, _, _, sockaddr in addr_infos:
        ip_str = sockaddr[0]
        if _is_forbidden_ip(ip_str):
            raise ValidationError("Доступ к локальным и приватным IP-адресам запрещён.")
    return url.strip()

def safe_filename(raw_name: str, default: str = "file.bin", max_len: int = 150) -> str:
    cleaned = get_valid_filename(raw_name or "").strip("._")
    if not cleaned:
        cleaned = default
    return cleaned[:max_len]

def safe_file_path(base_dir: Path, relative_name: str) -> Path:
    # Ensure resolved path stays within base_dir
    base_resolved = base_dir.resolve()
    target_path = (base_resolved / relative_name).resolve()
    if not target_path.is_relative_to(base_resolved):
        raise SuspiciousFileOperation("Попытка выхода за пределы директории проекта.")
    return target_path