#!/usr/bin/env python3
"""Collect Dell PowerStore hardware, active alerts, and host-to-volume mappings."""

import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
from getpass import getpass
import http.client
from http.cookies import CookieError, SimpleCookie
import json
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
from urllib.parse import urlencode, urlsplit


API = "/api/rest"
RESPONSE_LIMIT = 16 * 1024 * 1024
PAGE_SIZE = 200
CONTENT_RANGE = re.compile(r"(?:[a-zA-Z]+ )?(\d+)-(\d+)/(\d+)")


class ApiError(Exception):
    pass


class PowerStore:
    def __init__(self, target, context, timeout):
        self.origin = f"https://{target.netloc}"
        self.connection = http.client.HTTPSConnection(
            target.hostname, target.port or 443, context=context, timeout=timeout
        )
        self.cookie = None
        self.token = None

    def request(self, method, resource, query=None, authorization=None):
        path = f"{API}/{resource}"
        if query:
            path += "?" + urlencode(query)
        headers = {"Accept": "application/json"}
        if authorization:
            headers["Authorization"] = authorization
        if self.cookie:
            headers["Cookie"] = self.cookie
        if method == "POST" and self.token:
            headers["DELL-EMC-TOKEN"] = self.token
        try:
            self.connection.request(method, path, headers=headers)
            with self.connection.getresponse() as response:
                if response.status not in (200, 204, 206):
                    self.connection.close()
                    raise ApiError(f"HTTP {response.status} for {resource}")
                status = response.status
                response_headers = response.headers
                payload = response.read(RESPONSE_LIMIT + 1)
        except ssl.SSLCertVerificationError:
            raise ApiError("TLS verification failed. Check the target name and --ca-file.") from None
        except (OSError, http.client.HTTPException):
            self.connection.close()
            raise ApiError(f"Connection failed while requesting {resource}") from None
        if len(payload) > RESPONSE_LIMIT:
            self.connection.close()
            raise ApiError(f"Response is too large for {resource}")
        if status == 204:
            return status, response_headers, None
        try:
            return status, response_headers, json.loads(payload)
        except (UnicodeError, ValueError):
            raise ApiError(f"Invalid JSON for {resource}") from None

    def login(self, username, password):
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        _, headers, _ = self.request("GET", "login_session", authorization=f"Basic {credentials}")
        cookies = SimpleCookie()
        try:
            for header in headers.get_all("Set-Cookie", []):
                cookies.load(header)
        except CookieError:
            raise ApiError("PowerStore returned an invalid session cookie") from None
        if "auth_cookie" not in cookies:
            raise ApiError("PowerStore did not return an auth_cookie for the session")
        self.cookie = cookies["auth_cookie"].OutputString(attrs=[])
        self.token = headers.get("DELL-EMC-TOKEN") or headers.get("DELL-EMCTOKEN")

    def logout(self):
        if self.cookie:
            try:
                status, _, _ = self.request("POST", "logout")
                if status != 204:
                    raise ApiError(f"Unexpected HTTP {status} while closing the session")
            finally:
                self.cookie = None
                self.token = None

    def collection(self, resource, select, max_pages, issues, filters=None):
        rows = []
        ids = set()
        offset = 0
        query = {"select": select, "order": "id", "limit": PAGE_SIZE}
        query.update(filters or {})
        try:
            for _ in range(max_pages):
                query["offset"] = offset
                status, headers, page = self.request("GET", resource, query)
                if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
                    raise ApiError("Expected a PowerStore resource collection")
                for row in page:
                    row_id = row.get("id")
                    if not isinstance(row_id, str) or not row_id or row_id in ids:
                        raise ApiError("Missing or repeated ID while paginating")
                    ids.add(row_id)
                    rows.append(row)
                range_header = headers.get("Content-Range")
                if not range_header and status == 200:
                    return rows
                match = CONTENT_RANGE.fullmatch((range_header or "").strip())
                if not match:
                    raise ApiError("Missing or invalid pagination range")
                start, end, total = map(int, match.groups())
                if start != offset or end - start + 1 != len(page) or end >= total or not page:
                    raise ApiError("Inconsistent pagination range")
                offset = end + 1
                if offset == total:
                    return rows
            issues.append(f"{resource}: limited to {max_pages} pages")
        except ApiError as error:
            issues.append(f"{resource}: {error}")
        return rows or None


def collect(client, max_pages, with_mappings):
    issues = []
    appliances = client.collection("appliance", "id,name,model,service_tag", max_pages, issues)
    if not appliances:
        raise ApiError("No readable appliances: " + ("; ".join(issues) or "empty collection"))
    hardware = client.collection(
        "hardware", "id,name,type,lifecycle_state,appliance_id,parent_id,slot,serial_number",
        max_pages, issues,
    )
    alerts = client.collection(
        "alert", "id,event_code,severity,state,raised_timestamp,description_l10n",
        max_pages, issues, {"state": "eq.Active"},
    )
    report = {
        "schema_version": 1,
        "source": client.origin,
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "appliances": appliances,
        "hardware": hardware,
        "hardware_by_type": dict(Counter(row.get("type") or "Unknown" for row in hardware))
        if hardware is not None else None,
        "active_alerts": alerts,
        "issues": issues,
    }
    if with_mappings:
        report.update(mapping_report(client, max_pages, issues))
    return report


def mapping_report(client, max_pages, issues):
    hosts = client.collection("host", "id,name,host_group_id,os_type,host_initiators", max_pages, issues)
    groups = client.collection("host_group", "id,name", max_pages, issues)
    volumes = client.collection("volume", "id,name,wwn,size,type", max_pages, issues)
    mappings = client.collection(
        "host_volume_mapping", "id,host_id,host_group_id,volume_id,logical_unit_number",
        max_pages, issues,
    )
    if hosts is not None:
        sanitized_hosts = []
        for host in hosts:
            initiators = host.get("host_initiators")
            sanitized = None
            if isinstance(initiators, list):
                sanitized = [
                    {key: entry[key] for key in ("port_name", "port_type") if key in entry}
                    for entry in initiators if isinstance(entry, dict)
                ]
            sanitized_hosts.append({
                **{key: host.get(key) for key in ("id", "name", "host_group_id", "os_type")},
                "host_initiators": sanitized,
            })
        hosts = sanitized_hosts

    host_index = {host["id"]: host for host in hosts or []}
    group_index = {group["id"]: group for group in groups or []}
    volume_index = {volume["id"]: volume for volume in volumes or []}
    if mappings is not None:
        for mapping in mappings:
            host = host_index.get(mapping.get("host_id"), {})
            group = group_index.get(mapping.get("host_group_id"), {})
            volume = volume_index.get(mapping.get("volume_id"), {})
            mapping.update(
                host_name=host.get("name"),
                host_group_name=group.get("name"),
                volume_name=volume.get("name"),
                volume_wwn=volume.get("wwn"),
            )
    return {"hosts": hosts, "host_groups": groups, "volumes": volumes, "mappings": mappings}


def write_report(report, destination):
    data = json.dumps(report, indent=2, ensure_ascii=True) + "\n"
    if destination is None:
        sys.stdout.write(data)
        return
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=destination.parent, prefix=".powerstore-report-"
    ) as output:
        output.write(data)
        output.flush()
        os.link(output.name, destination)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Exits 0 for a complete report, 2 for a partial report, and 1 on failure. "
               "Set POWERSTORE_PASSWORD for unattended runs.",
    )
    parser.add_argument("target", help="PowerStore cluster management hostname, IP or HTTPS origin")
    parser.add_argument("-u", "--username", required=True, help="PowerStore account")
    parser.add_argument("--ca-file", type=Path, help="Additional trusted PEM CA or array certificate")
    parser.add_argument("--timeout", type=int, default=15, help="Per-request timeout in seconds")
    parser.add_argument("--max-pages", type=int, default=100, help="Maximum pages per collection")
    parser.add_argument("--health-only", action="store_true", help="Skip hosts, volumes and mappings")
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
        if not 1 <= args.timeout <= 300 or not 1 <= args.max_pages <= 1000:
            raise ValueError("Use --timeout 1–300 and --max-pages 1–1000")
        password = os.environ.get("POWERSTORE_PASSWORD")
        if password is None and sys.stdin.isatty():
            password = getpass("PowerStore password: ")
        if not args.username or ":" in args.username or not password:
            raise ValueError("A valid username and password are required; set POWERSTORE_PASSWORD for automation")
        context = ssl.create_default_context()
        if args.ca_file:
            context.load_verify_locations(cafile=str(args.ca_file))
        client = PowerStore(target, context, args.timeout)
        client.login(args.username, password)
        try:
            report = collect(client, args.max_pages, not args.health_only)
        finally:
            try:
                client.logout()
            except ApiError as error:
                print(f"PowerStore session cleanup: {error}", file=sys.stderr)
        report["status"] = "partial" if report["issues"] else "complete"
        write_report(report, args.output)
        return 2 if report["issues"] else 0
    except (ApiError, OSError, ValueError) as error:
        print(f"PowerStore: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if client:
            client.connection.close()


if __name__ == "__main__":
    sys.exit(main())
