"""P05.1 regressions through provider-native SDK calls and the SQLite Case journal."""

CONFIG_READ = {
    "device": "CE",
    "operation": "READ_DEVICE_CONFIG",
    "args": {"section": "bgp"},
    "purpose": "Identify the applicable BGP configuration.",
}
