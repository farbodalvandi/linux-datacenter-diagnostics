#!/usr/bin/env python3
"""Collect HPE iLO health, firmware, and IML with read-only Redfish requests."""

import argparse
import base64
from datetime import datetime, timezone
from getpass import getpass
import http.client
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile
from urllib.parse import urljoin, urlsplit, urlunsplit


ROOT = "/redfish/v1/"
RESPONSE_LIMIT = 16 * 1024 * 1024
MAX_PAGES = 100


class ApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Redfish:
    def __init__(self, target, username, password, context, timeout):
        self.target = target
        self.origin = f"https://{target.netloc}"
        self.connection = http.client.HTTPSConnection(
            target.hostname, target.port or 443, context=context, timeout=timeout
        )
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        self.headers = {"Accept": "application/json", "Authorization": f"Basic {credentials}"}

    def path(self, reference, base=ROOT):
        try:
            base_url = urljoin(self.origin + ROOT, base)
            url = urlsplit(urljoin(base_url, reference))
            same_origin = (
                url.scheme == "https"
                and url.hostname == self.target.hostname
                and (url.port or 443) == (self.target.port or 443)
                and url.username is None
            )
        except ValueError:
            raise ApiError("Invalid Redfish resource link") from None
        if not same_origin or not url.path.lower().startswith(ROOT):
            raise ApiError("Refusing a link outside the target's Redfish API")
        return urlunsplit(("", "", url.path, url.query, ""))

    def get(self, reference, base=ROOT):
        path = self.path(reference, base)
        for _ in range(4):
            try:
                self.connection.request("GET", path, headers=self.headers)
                with self.connection.getresponse() as response:
                    if response.status in (301, 302, 307, 308) and response.getheader("Location"):
                        path = self.path(response.getheader("Location"), path)
                        self.connection.close()
                        continue
                    if response.status != 200:
                        self.connection.close()
                        raise ApiError(f"HTTP {response.status} for {path}", response.status)
                    payload = response.read(RESPONSE_LIMIT + 1)
            except ssl.SSLCertVerificationError:
                raise ApiError("TLS verification failed. Check the target name and --ca-file.") from None
            except (OSError, http.client.HTTPException):
                self.connection.close()
                raise ApiError(f"Connection failed while reading {path}") from None
            if len(payload) > RESPONSE_LIMIT:
                self.connection.close()
                raise ApiError(f"Response is too large for {path}")
            try:
                data = json.loads(payload)
            except (UnicodeError, ValueError):
                raise ApiError(f"Invalid JSON for {path}") from None
            if not isinstance(data, dict):
                raise ApiError(f"Expected a Redfish object for {path}")
            return data
        raise ApiError("Too many Redfish redirects")


def link(resource, name):
    value = resource.get(name)
    if isinstance(value, dict) and isinstance(value.get("@odata.id"), str):
        return value["@odata.id"]
    return None


def resource_path(resource):
    uri = resource.get("@odata.id")
    return uri if isinstance(uri, str) else ROOT


def fields(resource, *keys):
    return {key: resource[key] for key in keys if key in resource}


def get_link(client, resource, name, issues, missing_ok=False):
    uri = link(resource, name)
    if uri is None:
        return None
    try:
        return client.get(uri, resource_path(resource))
    except ApiError as error:
        if not (missing_ok and error.status in (404, 501)):
            issues.append(f"{name}: {error}")
        return None


def collection(client, uri, label, issues):
    if not uri:
        return None
    members = []
    visited = set()
    base = ROOT
    try:
        while uri:
            path = client.path(uri, base)
            if path in visited or len(visited) >= MAX_PAGES:
                raise ApiError("Collection pagination did not complete")
            visited.add(path)
            page = client.get(path)
            rows = page.get("Members")
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ApiError("Invalid Redfish Members list")
            for row in rows:
                if any(not key.startswith("@odata.") for key in row):
                    members.append(row)
                    continue
                try:
                    uri_value = row.get("@odata.id")
                    if not isinstance(uri_value, str):
                        raise ApiError("Missing or invalid @odata.id")
                    members.append(client.get(uri_value, path))
                except ApiError as error:
                    issues.append(f"{label} member: {error}")
            base = path
            uri = page.get("Members@odata.nextLink") or page.get("@odata.nextLink")
            if uri is not None and not isinstance(uri, str):
                raise ApiError("Invalid Redfish pagination link")
    except ApiError as error:
        issues.append(f"{label}: {error}")
        return members or None
    return members


def chassis_report(client, chassis, issues):
    thermal = get_link(client, chassis, "Thermal", issues, missing_ok=True) or {}
    power = get_link(client, chassis, "Power", issues, missing_ok=True) or {}
    fans = thermal.get("Fans")
    temperatures = thermal.get("Temperatures")
    supplies = power.get("PowerSupplies")

    if fans is None:
        subsystem = get_link(client, chassis, "ThermalSubsystem", issues) or {}
        fans = collection(client, link(subsystem, "Fans"), "Fans", issues)
    if temperatures is None:
        sensors = collection(client, link(chassis, "Sensors"), "Sensors", issues)
        if sensors is not None:
            temperatures = [sensor for sensor in sensors if sensor.get("ReadingType") == "Temperature"]
    if supplies is None:
        subsystem = get_link(client, chassis, "PowerSubsystem", issues) or {}
        supplies = collection(client, link(subsystem, "PowerSupplies"), "Power supplies", issues)

    report = fields(chassis, "Id", "Name", "ChassisType", "Model", "SerialNumber", "Status")
    for name, rows, keys in (
        ("fans", fans, ("Reading", "ReadingUnits", "SpeedPercent")),
        ("temperatures", temperatures, ("ReadingCelsius", "Reading", "ReadingUnits")),
        ("power_supplies", supplies, ("Model", "SerialNumber", "PowerCapacityWatts", "LastPowerOutputWatts")),
    ):
        report[name] = None
        if rows is not None:
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                issues.append(f"{name}: invalid list for chassis {chassis.get('Id', 'unknown')}")
                continue
            report[name] = [fields(row, "Id", "Name", "MemberId", "Status", *keys) for row in rows]
    return report


def event_time(event):
    created = event.get("Created")
    if isinstance(created, str):
        try:
            timestamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
            return timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


def iml_report(client, system, limit, issues):
    if not limit:
        return None
    services = collection(client, link(system, "LogServices"), "System log services", issues)
    if services is not None:
        for service in services:
            if str(service.get("Id", "")).casefold() == "iml":
                entries = collection(client, link(service, "Entries"), "IML", issues)
                if entries is not None:
                    entries.sort(key=event_time, reverse=True)
                    return {
                        "entries_seen": len(entries),
                        "entries": [
                            fields(row, "Id", "Created", "Severity", "Message", "MessageId")
                            for row in entries[:limit]
                        ],
                    }
                break
    issues.append(f"IML entries unavailable for system {system.get('Id', 'unknown')}")
    return None


def collect(client, log_limit):
    issues = []
    root = client.get(ROOT)
    if not link(root, "Systems"):
        raise ApiError("The Redfish service root does not expose a Systems collection")
    systems = collection(client, link(root, "Systems"), "Systems", issues)
    if not systems:
        raise ApiError("No readable computer systems: " + ("; ".join(issues) or "empty collection"))
    managers = collection(client, link(root, "Managers"), "Managers", issues)
    chassis = collection(client, link(root, "Chassis"), "Chassis", issues)
    if not managers:
        issues.append("Manager inventory unavailable")
    if not chassis:
        issues.append("Chassis inventory unavailable")
    update_service = get_link(client, root, "UpdateService", issues)
    if update_service is None and managers:
        update_service = get_link(client, managers[0], "UpdateService", issues)
    firmware = collection(
        client, link(update_service or {}, "FirmwareInventory"), "Firmware inventory", issues
    )
    if firmware is None:
        issues.append("Firmware inventory unavailable")
    report = {
        "schema_version": 1,
        "source": client.origin,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "systems": [
            {
                **fields(row, "Id", "Name", "Model", "SerialNumber", "PowerState", "Status",
                         "BiosVersion", "ProcessorSummary", "MemorySummary"),
                "iml": iml_report(client, row, log_limit, issues),
            }
            for row in systems
        ],
        "managers": [fields(row, "Id", "Model", "FirmwareVersion", "Status") for row in managers or []],
        "chassis": [chassis_report(client, row, issues) for row in chassis or []],
        "firmware": [
            fields(row, "Id", "Name", "Version", "Manufacturer", "Status")
            for row in firmware
        ] if firmware is not None else None,
        "issues": issues,
    }
    report["status"] = "partial" if issues else "complete"
    return report


def write_report(report, destination):
    data = json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    if destination is None:
        sys.stdout.write(data)
        return
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=destination.parent, prefix=".ilo-report-"
    ) as output:
        output.write(data)
        output.flush()
        os.link(output.name, destination)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Exits 0 for a complete report, 2 for a partial report, and 1 on failure. "
               "Set ILO_PASSWORD for unattended runs.",
    )
    parser.add_argument("target", help="iLO hostname, IP address, or HTTPS origin")
    parser.add_argument("-u", "--username", required=True, help="iLO account")
    parser.add_argument("--ca-file", type=Path, help="Additional trusted PEM CA or iLO certificate")
    parser.add_argument("--timeout", type=int, default=15, help="Per-request timeout in seconds")
    parser.add_argument("--log-limit", type=int, default=50, help="Recent IML records to keep; 0 skips IML")
    parser.add_argument("-o", "--output", type=Path, help="New JSON report file; default is stdout")
    args = parser.parse_args()
    client = None
    try:
        raw = args.target if "://" in args.target else f"https://{args.target}"
        target = urlsplit(raw)
        if (
            target.scheme != "https" or not target.hostname or target.username is not None
            or target.path not in ("", "/") or target.query or target.fragment
            or any(character.isspace() or ord(character) < 32 for character in raw)
            or (target.port is not None and target.port < 1)
        ):
            raise ValueError("Provide an HTTPS origin without a path or credentials")
        if not 1 <= args.timeout <= 300 or not 0 <= args.log_limit <= 1000:
            raise ValueError("Use --timeout 1–300 and --log-limit 0–1000")
        password = os.environ.get("ILO_PASSWORD")
        if password is None and sys.stdin.isatty():
            password = getpass("iLO password: ")
        if not args.username or ":" in args.username or not password:
            raise ValueError("A valid username and password are required; set ILO_PASSWORD for automation")
        context = ssl.create_default_context()
        if args.ca_file:
            context.load_verify_locations(cafile=str(args.ca_file))
        client = Redfish(target, args.username, password, context, args.timeout)
        report = collect(client, args.log_limit)
        write_report(report, args.output)
        return 2 if report["issues"] else 0
    except (ApiError, OSError, ValueError) as error:
        print(f"iLO: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if client:
            client.connection.close()


if __name__ == "__main__":
    sys.exit(main())
