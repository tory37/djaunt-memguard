"""Numeric KEY=VALUE settings: shipped defaults, then the user's overrides."""
import os
import sys
from types import SimpleNamespace

SHIPPED_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.env")


def parse_number(text):
    try:
        return int(text)
    except ValueError:
        return float(text)


def read_settings(path):
    settings = {}
    with open(path, encoding="utf-8") as config_file:
        for line in config_file:
            assignment = line.split("#", 1)[0].strip()
            if not assignment:
                continue
            key, _, value = assignment.partition("=")
            try:
                settings[key.strip()] = parse_number(value.strip().strip("\"'"))
            except ValueError:
                print(f"memguard: ignoring invalid setting in {path}: {assignment}", file=sys.stderr)
    return settings


def load_config(state_dir):
    settings = read_settings(SHIPPED_CONFIG)
    override_path = os.path.join(state_dir, "config.env")
    if os.path.exists(override_path):
        settings.update(read_settings(override_path))
    return SimpleNamespace(**settings)
