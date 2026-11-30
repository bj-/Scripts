#!/usr/bin/env python3
"""Проверка TCP-портов 80 и 443 и поиск DNS-имен в одной IPv4-сети."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
import errno
from functools import partial
import ipaddress
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from tempfile import NamedTemporaryFile


OPEN = "открыт"
REFUSED = "отказ"
TIMEOUT = "таймаут"
UNREACHABLE = "недоступен"
WORKERS = 32


@dataclass(frozen=True)
class HostResult:
    ip: str
    http: str
    https: str
    hostname: str = ""


def parse_network(value):
    """Принять одну IPv4-сеть с маской и нормализовать адрес сети."""
    if "/" not in value:
        raise argparse.ArgumentTypeError("Укажите маску сети, например 192.168.10.0/24")
    try:
        return ipaddress.IPv4Network(value, strict=False)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Нужна IPv4-сеть в формате 192.168.10.0/24") from exc


def host_count(network):
    return network.num_addresses - 2 if network.prefixlen < 31 else network.num_addresses


def ask_network():
    print("Введите одну сеть IPv4 в формате адрес/маска, например 192.168.10.0/24.")
    while True:
        value = input("Сеть IPv4 > ").strip()
        try:
            return str(parse_network(value))
        except argparse.ArgumentTypeError as exc:
            print(f"{exc}. Попробуйте снова.", file=sys.stderr)


def run_windows_powershell(command):
    """Выполнить локальную команду PowerShell с ограничением времени."""
    if sys.platform != "win32":
        raise OSError("Автоопределение сетей доступно только в Windows")
    setup = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = [Console]::OutputEncoding
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", setup + command],
        capture_output=True, text=True, encoding="utf-8", errors="strict",
        timeout=10, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.stdout


def read_windows_addresses():
    """Прочитать локальные адреса подключенных интерфейсов без сетевых запросов."""
    return run_windows_powershell(r"""
$connected = @(Get-NetIPInterface -AddressFamily IPv4 -ConnectionState Connected |
    Select-Object -ExpandProperty InterfaceIndex -Unique)
$addresses = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $connected -contains $_.InterfaceIndex -and $_.AddressState -eq 'Preferred'
} | Select-Object IPAddress, PrefixLength, InterfaceAlias)
ConvertTo-Json -InputObject $addresses -Compress
""")


def connection_name(network):
    """Узнать профиль или адаптер маршрута к первому проверяемому IP, без TCP/DNS."""
    address = next(iter(network.hosts()))
    command = r"""
$route = @(Find-NetRoute -RemoteIPAddress '__ADDRESS__')
$interface = $route | Where-Object { $null -ne $_.InterfaceIndex } | Select-Object -First 1
if ($null -eq $interface) { throw 'Route interface not found' }
$profile = Get-NetConnectionProfile -InterfaceIndex $interface.InterfaceIndex -ErrorAction SilentlyContinue |
    Where-Object { -not [string]::IsNullOrWhiteSpace($_.Name) } | Select-Object -First 1
$name = if ($null -ne $profile) { $profile.Name } else { $interface.InterfaceAlias }
if ([string]::IsNullOrWhiteSpace($name)) {
    $name = (Get-NetIPInterface -AddressFamily IPv4 -InterfaceIndex $interface.InterfaceIndex |
        Select-Object -First 1).InterfaceAlias
}
ConvertTo-Json -InputObject ([string]$name) -Compress
""".replace("__ADDRESS__", str(address))
    try:
        name = json.loads(run_windows_powershell(command).lstrip("\ufeff"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""
    return name.strip() if isinstance(name, str) else ""


def sanitize_report_suffix(value):
    """Оставить суффикс частью имени Windows, сохранив Unicode и внутренние пробелы."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip().rstrip(". ")


def choose_report_path(output: Path, network: ipaddress.IPv4Network):
    """Выбрать свободное имя или получить явное согласие на перезапись файла."""
    def occupied(path):
        return path.exists() or path.is_symlink()

    def replaceable(path):
        return path.is_file() and not path.is_symlink()

    if not occupied(output):
        return output, False
    print(f"Путь отчета уже занят — {output}")
    suggested = sanitize_report_suffix(connection_name(network))
    try:
        while True:
            if replaceable(output):
                print("1. Перезаписать этот файл")
            else:
                print("Этот путь нельзя перезаписать как обычный файл.")
            if suggested:
                print(f"2. Добавить суффикс подключения «{suggested}»")
            else:
                print("Имя подключения не определилось.")
            print("3. Указать свой суффикс")
            print("0. Отмена")
            choice = input("Вариант сохранения > ").strip()
            if choice == "0":
                return None
            if choice == "1" and replaceable(output):
                return output, True
            if choice == "2" and suggested:
                candidate = output.with_name(f"{output.stem}-{suggested}.md")
                number = 2
                while occupied(candidate):
                    candidate = output.with_name(f"{output.stem}-{suggested}-{number}.md")
                    number += 1
                print(f"Выбрано имя — {candidate}")
                return candidate, False
            if choice == "3":
                suffix = sanitize_report_suffix(input("Свой суффикс > "))
                if not suffix:
                    print("Суффикс не должен быть пустым.")
                    continue
                candidate = output.with_name(f"{output.stem}-{suffix}.md")
                if not occupied(candidate):
                    return candidate, False
                if replaceable(candidate):
                    answer = input(f"Файл {candidate} уже существует. Перезаписать? [д/нет] > ")
                    if answer.strip().casefold() in ("д", "да"):
                        return candidate, True
                else:
                    print(f"Путь {candidate} занят и не может быть перезаписан.")
                continue
            print("Неверный пункт меню. Попробуйте снова.")
    except EOFError:
        return None


def parse_local_networks(payload):
    """Сгруппировать адреса интерфейсов по их фактическим сетям."""
    records = json.loads(payload.lstrip("\ufeff"))
    if not isinstance(records, list):
        raise ValueError("Ожидался список локальных адресов")
    networks = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        address_text = record.get("IPAddress")
        prefix = record.get("PrefixLength")
        if not isinstance(address_text, str) or type(prefix) is not int or not 0 <= prefix <= 32:
            continue
        try:
            interface = ipaddress.IPv4Interface(f"{address_text}/{prefix}")
        except ValueError:
            continue
        address = interface.ip
        if address.is_loopback or address.is_unspecified or address.is_multicast:
            continue
        alias = record.get("InterfaceAlias")
        alias = " ".join(alias.split()) if isinstance(alias, str) else ""
        label = f"{alias or 'Интерфейс'} ({address})"
        networks.setdefault(interface.network, set()).add(label)
    return [(network, ", ".join(sorted(labels, key=str.casefold)))
            for network, labels in sorted(networks.items())]


def choose_network(options):
    """Выбрать обнаруженную сеть либо вызвать ручной ввод."""
    if not options:
        print("Активные сети IPv4 не найдены. Используйте ручной ввод.")
        return ask_network()
    print("Активные локальные сети IPv4. Проверка начнется после выбора.")
    for number, (network, label) in enumerate(options, 1):
        print(f"{number}. {network}  {network.network_address}–{network.broadcast_address} "
              f"({host_count(network)} IP для проверки) — {label}")
    print("0. Ввести сеть вручную")
    while True:
        value = input("Номер сети > ").strip()
        if value == "0":
            return ask_network()
        try:
            number = int(value)
        except ValueError:
            number = -1
        if 1 <= number <= len(options):
            return str(options[number - 1][0])
        print("Неверный пункт меню. Попробуйте снова.", file=sys.stderr)


def ask_local_network():
    """Обнаружить локальные сети и предложить выбор, при ошибке — ручной ввод."""
    try:
        options = parse_local_networks(read_windows_addresses())
    except (OSError, subprocess.SubprocessError, ValueError):
        print("Не удалось определить активные сети. Используйте ручной ввод.")
        return ask_network()
    return choose_network(options)


def parse_timeout(value):
    try:
        timeout = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Таймаут должен быть положительным числом секунд") from exc
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 3600:
        raise argparse.ArgumentTypeError("Таймаут должен быть больше 0 и не больше 3600 секунд")
    return timeout


def parse_output(value):
    path = Path(value)
    if path.suffix.lower() != ".md":
        raise argparse.ArgumentTypeError("Путь отчета должен оканчиваться на .md")
    return path


def classify_error(code):
    """Коды POSIX и Winsock, включая Windows при проверках на другой ОС."""
    if code == 0:
        return OPEN
    if code in (errno.ECONNREFUSED, 10061):
        return REFUSED
    if code in (errno.ETIMEDOUT, errno.EAGAIN, errno.EWOULDBLOCK, 10060, 10035):
        return TIMEOUT
    return UNREACHABLE


def check_port(ip, port, timeout):
    """Один TCP connect к числовому IPv4 без DNS, HTTP и TLS."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            return classify_error(connection.connect_ex((str(ip), port)))
    except (socket.timeout, TimeoutError):
        return TIMEOUT
    except OSError as exc:
        return classify_error(getattr(exc, "winerror", None) or exc.errno)


def reverse_dns(ip):
    """Попытаться получить имя через системный резолвер."""
    try:
        name = socket.gethostbyaddr(ip)[0].rstrip(".")
    except OSError:
        return ""
    if name != ip and all(character.isalnum() or character in ".-_" for character in name):
        return name
    return ""


def scan_host(ip, timeout, resolve_dns=True):
    address = str(ip)
    # Обе проверки выполняются независимо от результата первой.
    http = check_port(address, 80, timeout)
    https = check_port(address, 443, timeout)
    hostname = reverse_dns(address) if resolve_dns else ""
    return HostResult(address, http, https, hostname)


def scan_network(network, timeout=1.0, resolve_dns=True):
    """Проверять адреса по порядку, не ставя всю сеть в очередь сразу."""
    probe = partial(scan_host, timeout=timeout, resolve_dns=resolve_dns)
    addresses = iter(network.hosts())
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        while batch := tuple(islice(addresses, 2 * WORKERS)):
            yield from pool.map(probe, batch)


def markdown_lines(network, results, resolve_dns=True):
    dns_note = (
        "DNS-имена ищутся через системный резолвер. Прочерк означает, что имя не определилось."
        if resolve_dns else "Поиск DNS-имен отключен."
    )
    count_note = f"Проверено адресов — **{host_count(network)}**."
    if network.prefixlen < 31:
        count_note += " Адрес сети и широковещательный адрес не проверяются."
    header = [
        f"# Доступность Web в сети `{network}`", "",
        count_note, "",
        "Открытый порт означает, что удалось установить TCP-соединение. "
        "HTTP-ответ и TLS-рукопожатие не проверяются. "
        "«Нет» означает, что подключиться не удалось ни к одному порту.", "",
        dns_note, "",
        "| IP | DNS-имя | TCP 80 (HTTP) | TCP 443 (HTTPS) | Web | Ссылки |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    yield "\n".join(header) + "\n"
    open_hosts = 0
    for result in results:
        links = []
        if result.http == OPEN:
            links.append(f"[http://{result.ip}/](http://{result.ip}/)")
        if result.https == OPEN:
            links.append(f"[https://{result.ip}/](https://{result.ip}/)")
        if links:
            open_hosts += 1
        web = "да" if links else "нет"
        hostname = f"`{result.hostname}`" if result.hostname else "—"
        urls = " ".join(links) or "—"
        yield f"| {result.ip} | {hostname} | {result.http} | {result.https} | {web} | {urls} |\n"
    yield f"\nХотя бы один порт открыт у **{open_hosts}**.\n"


def report_filename(network):
    first, last = network.network_address, network.broadcast_address
    if first == last:
        return f"{first}.md"
    end = last.packed[-1] if first.packed[:3] == last.packed[:3] else last
    return f"{first}-{end}.md"


def publish_report(temporary, output, overwrite):
    """Опубликовать отчет, не затирая еще не подтвержденный путь."""
    if overwrite:
        temporary.replace(output)
    elif os.name == "nt":
        temporary.rename(output)
    else:
        os.link(temporary, output)


def save_report(output, network, timeout, resolve_dns, overwrite=False):
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output.parent, prefix=".web-", suffix=".tmp", delete=False
        ) as report:
            temporary = Path(report.name)
            with closing(scan_network(network, timeout, resolve_dns=resolve_dns)) as results:
                report.writelines(markdown_lines(network, results, resolve_dns=resolve_dns))
        while True:
            try:
                publish_report(temporary, output, overwrite)
                return output
            except FileExistsError:
                print("Имя отчета заняли во время проверки.")
                choice = choose_report_path(output, network)
                if choice is None:
                    return None
                output, overwrite = choice
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Без аргументов открывается меню активных сетей Windows."
    )
    parser.add_argument("--network", "-n", required=True, type=parse_network,
                        help="IPv4-сеть с маской, например 192.168.10.0/24")
    parser.add_argument("--timeout", type=parse_timeout, default=1.0,
                        help="таймаут каждого TCP-подключения в секундах (по умолчанию 1)")
    parser.add_argument("--no-dns", action="store_true",
                        help="отключить обратный DNS, у которого свой системный таймаут")
    parser.add_argument("--output", type=parse_output,
                        help="путь отчета .md (например, по умолчанию 192.168.10.0-255.md "
                        "в текущей папке)")
    argv = sys.argv[1:] if argv is None else argv
    try:
        if not argv:
            argv = ["--network", ask_local_network()]
        args = parser.parse_args(argv)
        output = (args.output or Path(report_filename(args.network))).absolute()
        choice = choose_report_path(output, args.network)
        if choice is None:
            print("Сохранение отменено. Существующие файлы не изменены.")
            return 2
        output, overwrite = choice
        print(f"Проверка сети {args.network}, адресов для проверки — {host_count(args.network)}.")
        output = save_report(output, args.network, args.timeout, not args.no_dns, overwrite=overwrite)
        if output is None:
            print("Сохранение отменено. Существующие файлы не изменены.")
            return 2
    except EOFError:
        print("Сеть не указана. Передайте --network 192.168.10.0/24 или повторите ввод.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Проверка прервана.", file=sys.stderr)
        return 130
    except (OSError, ValueError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    print(f"Отчет сохранен: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
