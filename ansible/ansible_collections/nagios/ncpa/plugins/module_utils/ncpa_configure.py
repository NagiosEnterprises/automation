from copy import deepcopy
import os
import tempfile
from ansible_collections.nagios.ncpa.plugins.module_utils.ncpa_defaults import (
    CONFIG_DEFAULTS
)

def merge_config(base, overrides):
    """Recursively merge overrides into a copy of base.
 
    dict.update() is shallow: {'listener': {'port': 5694}} would replace the
    whole [listener] section and drop every other listener default.
    """
    merged = deepcopy(base)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_config(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged

def _option_line(key, value):
    """One 'key = value' line. A value of None means "leave this option unset":
    it is written commented out, the way the stock ncpa.cfg does it, because
    some options (ssl_ciphers) stop NCPA from starting when present but empty."""
    if value is None:
        return "# {0} =".format(key)
    return "{0} = {1}".format(key, _format_value(value))

def _format_value(value):
    if isinstance(value, bool):          # check bool before int: True is an int
        return "1" if value else "0"
    return str(value)

# Where each module option lives in ncpa.cfg: option -> (section, key).
# Module options are flat for convenience, but ncpa.cfg (and CONFIG_DEFAULTS)
# is organised by section, and some keys exist in more than one section
# (logfile, delay_start), so the mapping has to be explicit.
OPTION_MAP = {
    # [general]
    'check_logging': ('general', 'check_logging'),
    'check_logging_time': ('general', 'check_logging_time'),
    'loglevel': ('general', 'loglevel'),
    'logmaxmb': ('general', 'logmaxmb'),
    'logbackups': ('general', 'logbackups'),
    'uid': ('general', 'uid'),
    'gid': ('general', 'gid'),
    'exclude_fs_types': ('general', 'exclude_fs_types'),
    'default_units': ('general', 'default_units'),
    # [listener]
    'ip': ('listener', 'ip'),
    'port': ('listener', 'port'),
    'ssl_version': ('listener', 'ssl_version'),
    'ssl_ciphers': ('listener', 'ssl_ciphers'),
    'certificate': ('listener', 'certificate'),
    'logfile': ('listener', 'logfile'),
    'delay_start': ('listener', 'delay_start'),
    'admin_gui_access': ('listener', 'admin_gui_access'),
    'admin_password': ('listener', 'admin_password'),
    'admin_only_auth': ('listener', 'admin_auth_only'),
    'allowed_hosts': ('listener', 'allowed_hosts'),
    'allowed_sources': ('listener', 'allowed_sources'),
    'max_connections': ('listener', 'max_connections'),
    'disable_gui': ('listener', 'disable_gui'),
    # [api]
    'community_string': ('api', 'community_string'),
    'backup_community_string': ('api', 'backup_community_string'),
    # [passive]
    'handlers': ('passive', 'handlers'),
    'sleep': ('passive', 'sleep'),
    # [nrdp]
    'parent': ('nrdp', 'parent'),
    'token': ('nrdp', 'token'),
    'connection_timeout': ('nrdp', 'connection_timeout'),
}

def params_to_overrides(params):
    """Turn flat module params into section-shaped overrides.
 
    Only options the user actually set (not None) are included, so every
    other setting keeps its value from CONFIG_DEFAULTS.
    """
    overrides = {}
    for option, (section, key) in OPTION_MAP.items():
        value = params.get(option)
        if value is not None:
            overrides.setdefault(section, {})[key] = value
    return overrides
 
 
def build_config(params):
    """CONFIG_DEFAULTS with the user's module options merged in."""
    return merge_config(CONFIG_DEFAULTS, params_to_overrides(params))

def render_config(config):
    """Render the config dict as ncpa.cfg (INI) text.
 
    Top-level dicts become [sections]. A dict nested inside a section (such as
    plugin_extensions) is written as plain 'key = value' lines in that same
    section, which is how ncpa.cfg lists plugin extensions.
    """
    lines = [
        "#",
        "# This file is managed by Ansible",
        "# Manual changes will be overwritten",
        "#",
    ]
    for section, options in config.items():
        if section == "path" or not isinstance(options, dict):
            continue
        lines.append("")
        lines.append("[{0}]".format(section))
        for key, value in options.items():
            if isinstance(value, dict):
                for sub_key, sub_value in value.items():
                    lines.append(_option_line(sub_key, sub_value))
            else:
                lines.append(_option_line(key, value))
    return "\n".join(lines) + "\n"

def ensure_file(module, filename, desired_content):
    """Write desired_content to filename if it differs. Returns changed."""
    try:
        with open(filename, encoding="utf-8") as fp:
            current = fp.read()
    except FileNotFoundError:
        current = None
 
    if current == desired_content:
        return False
    if module.check_mode:
        return True
 
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(filename) or ".", prefix=".ncpa.cfg.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(desired_content)
        # atomic_move keeps the existing file's owner, mode and SELinux
        # context; a raw os.replace() would leave mkstemp's 0600 root file.
        module.atomic_move(tmp, filename)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True