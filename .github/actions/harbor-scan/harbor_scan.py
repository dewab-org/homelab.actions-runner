#!/usr/bin/env python3
"""Gate a build on the scan Harbor already ran, instead of scanning again.

Harbor scans every pushed image with Trivy and writes an SBOM next to it. This
waits for both, writes the HIGH/CRITICAL findings as SARIF (for GitHub's
Security tab), and exits 1 if a gated finding has a fix.

Harbor's report does not say whether a package came from the OS or from a
language runtime, so that comes from the SBOM's package URLs. A finding whose
package is not in the SBOM counts as an OS package: the gate must not pass
because two reports disagree.

Anything missing or inconsistent (no scan, a failed scan, a report for another
image) is an error, never a pass. Standard library only.

Environment: HARBOR_USER, HARBOR_PASS.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REPORT_MIME = "application/vnd.security.vulnerability.report; version=1.1"
GATED = ("Critical", "High")
OS_PURL_TYPES = {"deb", "rpm", "apk", "alpm"}
SARIF_LEVEL = {"Critical": "error", "High": "error"}
# GitHub sorts security alerts by this number, not by the level.
SARIF_SCORE = {"Critical": "9.5", "High": "8.0"}


class ScanError(Exception):
    """The scan result cannot be trusted; fail the job."""


class Harbor:
    def __init__(self, ref, user, password):
        m = re.fullmatch(r"([^/]+)/([^/]+)/(.+):([\w][\w.-]*)", ref)
        if not m:
            raise ScanError(f"not a <host>/<project>/<repository>:<tag> reference: {ref}")
        host, project, repo, self.tag = m.groups()
        # Harbor wants a slash inside a repository name encoded twice.
        repo = urllib.parse.quote(urllib.parse.quote(repo, safe=""), safe="")
        self.base = f"https://{host}/api/v2.0/projects/{project}/repositories/{repo}/artifacts"
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {token}", "Accept": "application/json"}

    def get(self, path, **headers):
        request = urllib.request.Request(self.base + path, headers={**self.headers, **headers})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    return json.load(response)
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == 3:
                    detail = e.read(300).decode(errors="replace")
                    raise ScanError(f"Harbor answered {e.code} for {path}: {detail}") from e
            except (urllib.error.URLError, TimeoutError) as e:
                if attempt == 3:
                    raise ScanError(f"Harbor is not reachable: {e}") from e
            time.sleep(5 * (attempt + 1))
        raise ScanError("unreachable")


def wait_for_scan(harbor, timeout):
    """Return (image digest, SBOM digest) once both reports are finished."""
    deadline = time.monotonic() + timeout
    last = None
    while True:
        artifact = harbor.get(f"/{harbor.tag}?with_scan_overview=true&with_sbom_overview=true")
        scan = next(iter((artifact.get("scan_overview") or {}).values()), {})
        sbom = artifact.get("sbom_overview") or {}
        state = (scan.get("scan_status", "none"), sbom.get("scan_status", "none"))
        if state != last:
            print(f"scan: {state[0]}, SBOM: {state[1]}", flush=True)
            last = state
        for name, status in zip(("scan", "SBOM"), state):
            if status in ("Error", "Stopped"):
                raise ScanError(f"Harbor's {name} of {harbor.tag} ended as {status}")
        if state == ("Success", "Success") and sbom.get("sbom_digest"):
            return artifact["digest"], sbom["sbom_digest"]
        if time.monotonic() > deadline:
            raise ScanError(f"no finished scan after {timeout}s (scan: {state[0]}, SBOM: {state[1]})")
        time.sleep(5)


def read_findings(harbor, digest):
    reports = harbor.get(f"/{digest}/additions/vulnerabilities", **{"X-Accept-Vulnerabilities": REPORT_MIME})
    if len(reports) != 1:
        raise ScanError(f"expected one vulnerability report, got {len(reports)}")
    report = next(iter(reports.values()))
    if not report or "vulnerabilities" not in report:
        raise ScanError("the vulnerability report is empty")
    return report["scanner"], report["generated_at"], report["vulnerabilities"] or []


def read_package_types(harbor, sbom_digest):
    """Map (name, version) to the package URL types it appears as."""
    types = {}
    packages = harbor.get(f"/{sbom_digest}/additions/sbom").get("packages") or []
    for package in packages:
        for ref in package.get("externalRefs") or []:
            if ref.get("referenceType") != "purl":
                continue
            kind = ref["referenceLocator"].removeprefix("pkg:").split("/", 1)[0]
            types.setdefault((package.get("name"), package.get("versionInfo")), set()).add(kind)
    if not types:
        raise ScanError("the SBOM lists no packages")
    return types


def is_os_package(finding, types):
    kinds = types.get((finding["package"], finding["version"]))
    return kinds is None or bool(kinds & OS_PURL_TYPES)


def to_sarif(findings, scanner, ref):
    rules, results = {}, []
    for f in findings:
        fix = f.get("fix_version") or ""
        rules.setdefault(
            f["id"],
            {
                "id": f["id"],
                "shortDescription": {"text": f"{f['id']}: {f['package']}"},
                "fullDescription": {"text": (f.get("description") or f["id"])[:1000]},
                "helpUri": (f.get("links") or [f"https://avd.aquasec.com/nvd/{f['id'].lower()}"])[0],
                "defaultConfiguration": {"level": SARIF_LEVEL[f["severity"]]},
                "properties": {
                    "tags": ["vulnerability", "security", f["severity"].upper()],
                    "security-severity": SARIF_SCORE[f["severity"]],
                },
            },
        )
        # Harbor gives no file path, and GitHub requires one. The image and
        # package stand in for it.
        path = "{}/{}".format(ref.rsplit(":", 1)[0].split("/", 1)[1], f["package"])
        results.append(
            {
                "ruleId": f["id"],
                "level": SARIF_LEVEL[f["severity"]],
                "message": {
                    "text": "Package: {}\nInstalled: {}\nSeverity: {}\nFixed in: {}".format(
                        f["package"], f["version"], f["severity"], fix or "no fix yet"
                    )
                },
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": urllib.parse.quote(path)},
                            "region": {"startLine": 1},
                        }
                    }
                ],
                "partialFingerprints": {"harborFinding/v1": f"{f['id']}:{f['package']}:{f['version']}"},
            }
        )
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": scanner["name"],
                        "version": scanner["version"].lstrip("v"),
                        "informationUri": "https://github.com/aquasecurity/trivy",
                        "rules": list(rules.values()),
                    }
                },
                "results": results,
            }
        ],
    }


def read_ignores(path):
    if not path:
        return set()
    with open(path, encoding="utf-8") as lines:
        return {line.split("#")[0].strip() for line in lines} - {""}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ref", help="harbor.lab.local/<project>/<repository>:<tag>")
    parser.add_argument("--packages", choices=("os", "all"), default="os")
    parser.add_argument(
        "--severity", choices=("high", "critical"), default="high", help="lowest severity that fails the build"
    )
    parser.add_argument("--unfixed", action="store_true", help="also fail on findings that have no fix")
    parser.add_argument("--ignore-file", help="CVE ids to accept, one per line, # for comments")
    parser.add_argument("--sarif", help="write the HIGH/CRITICAL findings here")
    parser.add_argument("--timeout", type=int, default=900, help="seconds to wait for the scan")
    args = parser.parse_args()

    user, password = os.environ.get("HARBOR_USER"), os.environ.get("HARBOR_PASS")
    if not user or not password:
        raise ScanError("HARBOR_USER / HARBOR_PASS are not set")

    harbor = Harbor(args.ref, user, password)
    digest, sbom_digest = wait_for_scan(harbor, args.timeout)
    scanner, generated, findings = read_findings(harbor, digest)
    types = read_package_types(harbor, sbom_digest)

    # The same package can be listed once per layer or binary.
    unique = {(f["id"], f["package"], f["version"]): f for f in findings if f["severity"] in GATED}
    serious = sorted(unique.values(), key=lambda f: (f["severity"], f["package"], f["id"]))
    ignored = read_ignores(args.ignore_file)
    gated = [
        f
        for f in serious
        if (f.get("fix_version") or args.unfixed)
        and f["id"] not in ignored
        and (args.severity == "high" or f["severity"] == "Critical")
        and (args.packages == "all" or is_os_package(f, types))
    ]

    if args.sarif:
        with open(args.sarif, "w", encoding="utf-8") as out:
            json.dump(to_sarif(serious, scanner, args.ref), out)

    what = "OS packages" if args.packages == "os" else "packages"
    level = "HIGH/CRITICAL" if args.severity == "high" else "CRITICAL"
    if not args.unfixed:
        level = f"fixable {level}"
    lines = [
        f"### Scan of `{args.ref}`",
        "",
        f"{scanner['name']} {scanner['version']} in Harbor, {generated}, `{digest}`",
        "",
        f"- HIGH/CRITICAL findings: {len(serious)}",
        f"- of those, {level} in {what} (these fail the build): **{len(gated)}**",
    ]
    if gated:
        lines += ["", "| Severity | Package | Installed | Fixed in | ID |", "| --- | --- | --- | --- | --- |"]
        lines += [
            f"| {f['severity']} | {f['package']} | {f['version']} | {f.get('fix_version') or 'none'} | {f['id']} |" for f in gated
        ]
    print("\n".join(lines))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write("\n".join(lines) + "\n")

    if gated:
        print(f"::error::{len(gated)} {level} findings in {what}")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ScanError as error:
        print(f"::error::{error}")
        sys.exit(2)
