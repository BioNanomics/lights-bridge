"""Reads the bridge's config.yaml: flat `key: value` lines, no YAML library.

The same subset of YAML that remote-serial-pico-v2 reads.
"""


def parse_flat_yaml(text):
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, value = line.partition(':')
        if not sep or not key.strip():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        elif value.lstrip('-').isdigit():
            value = int(value)
        elif value in ('true', 'false'):
            value = value == 'true'
        out[key.strip()] = value
    return out


def load(path):
    with open(path) as fh:
        return parse_flat_yaml(fh.read())
