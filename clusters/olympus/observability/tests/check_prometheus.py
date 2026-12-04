#!/usr/bin/env python3
"""Validate the Prometheus scrape jobs and alert rules embedded in prometheus-helmrelease.yaml.

  promtool check config   extraScrapeConfigs, wrapped in a minimal prometheus.yml
  promtool check rules    serverFiles.alerting_rules.yml
  promtool test rules     tests/*.test.yaml (e.g. the memory gateway alerts), one promtool process per file, in
                          parallel: promtool runs the files of one invocation one after the other and a few of
                          them take minutes, so one invocation over all of them took 6-10 minutes in CI

Needs promtool (Prometheus 3.x) on PATH and PyYAML. Run from anywhere:
  python3 clusters/olympus/observability/tests/check_prometheus.py
"""
import concurrent.futures
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time

import yaml

here = os.path.dirname(os.path.abspath(__file__))
release = yaml.safe_load(open(os.path.join(here, "..", "prometheus-helmrelease.yaml")))
values = release["spec"]["values"]

with tempfile.TemporaryDirectory() as work:
    scrape_configs = yaml.safe_load(values["extraScrapeConfigs"])
    # Credential files are mounted Secrets in the pod (server.extraSecretMounts); promtool checks that they
    # exist, so point them at a placeholder here.
    placeholder = os.path.join(work, "credentials-placeholder")
    with open(placeholder, "w") as out:
        out.write("placeholder\n")
    for job in scrape_configs:
        auth = job.get("authorization") or {}
        if "credentials_file" in auth:
            auth["credentials_file"] = placeholder
    with open(os.path.join(work, "prometheus.yml"), "w") as out:
        yaml.safe_dump(
            {"global": {"scrape_interval": "1m"}, "scrape_configs": scrape_configs},
            out,
            sort_keys=False,
        )
    with open(os.path.join(work, "alerting_rules.yml"), "w") as out:
        yaml.safe_dump(values["serverFiles"]["alerting_rules.yml"], out, sort_keys=False)
    tests = sorted(glob.glob(os.path.join(here, "*.test.yaml")))
    for test in tests:
        shutil.copy(test, work)

    for step in (
        ["promtool", "check", "config", "prometheus.yml"],
        ["promtool", "check", "rules", "alerting_rules.yml"],
    ):
        print("+", " ".join(step), flush=True)
        if subprocess.run(step, cwd=work).returncode != 0:
            sys.exit(1)

    def run_test(test):
        name = os.path.basename(test)
        started = time.monotonic()
        done = subprocess.run(
            ["promtool", "test", "rules", name],
            cwd=work,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        return name, done.returncode, done.stdout, time.monotonic() - started

    workers = min(len(tests), os.cpu_count() or 2)
    print(f"+ promtool test rules, {len(tests)} files, {workers} at a time", flush=True)
    failed = False
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for name, code, output, seconds in pool.map(run_test, tests):
            print(f"::group::{name} ({seconds:.0f}s, {'ok' if code == 0 else 'FAILED'})")
            print(output, end="")
            print("::endgroup::", flush=True)
            failed = failed or code != 0
    if failed:
        sys.exit(1)
