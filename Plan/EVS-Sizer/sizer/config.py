"""Loads the config files and resolves the inputs for a run.

Three files hold the fixed data:

  config/constants.json    the sizing constants, not changeable from the command line
  config/cli-defaults.json the default for every command-line input
  config/definition.json   the Regions, instance types, storage policies, management
                           footprints, and memory tiering parameters

Resolution rule: a value passed on the command line wins; when a flag is
omitted, the default from cli-defaults.json is used. Values whose appliesTo is
"job" land in the job section of the output; the rest land in cliInput.
"""

import json
import os

CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config")


def _load(name):
    with open(os.path.join(CONFIG_DIR, name), encoding="utf-8") as handle:
        return json.load(handle)


def _values(documented):
    """Pull the value field out of a documented config map, dropping comments."""
    out = {}
    for key, entry in documented.items():
        if key.startswith("_"):
            continue
        out[key] = entry["value"] if isinstance(entry, dict) and "value" in entry else entry
    return out


class Config:
    """The fixed data for a run, loaded once from disk."""

    def __init__(self, constants, cli_defaults, definition):
        self._constants_doc = constants
        self._cli_defaults_doc = cli_defaults
        self.definition = definition
        self.constants = _values(constants)

    @classmethod
    def load(cls):
        return cls(_load("constants.json"), _load("cli-defaults.json"), _load("definition.json"))

    def default_for(self, key):
        """The resolved default value for a cli-defaults key, for help text."""
        entry = self._cli_defaults_doc.get(key)
        return entry.get("value") if isinstance(entry, dict) else None

    def resolve(self, overrides):
        """Split resolved inputs into the job block and the cliInput block.

        overrides maps a cli-defaults key to the value passed on the command
        line, or None when the flag was omitted.
        """
        job, cli = {}, {}
        for key, entry in self._cli_defaults_doc.items():
            if key.startswith("_"):
                continue
            value = overrides.get(key)
            if value is None:
                value = entry["value"]
            (job if entry["appliesTo"] == "job" else cli)[key] = value
        return job, cli

    # Convenience accessors over the definition catalog.

    def instance_types(self):
        return self.definition["instanceTypes"]["values"]

    def regions(self):
        return self.definition["regions"]["values"]

    def region_instance_types(self, region):
        """Instance type ids offered in the Region: the Region's override when it
        has one, otherwise the default set. Falls back to every type if the
        catalog has no availability block or the override is empty."""
        block = self.definition.get("regionInstanceTypes")
        all_ids = [h["id"] for h in self.instance_types()]
        if not block:
            return all_ids
        return block.get("overrides", {}).get(region) or block.get("defaultTypes", all_ids)

    def vcf_versions(self):
        return self.definition["vcfVersions"]["values"]

    def vsan_policies(self):
        return self.definition["vsanStoragePolicies"]

    def management_appliances(self, version, model, size):
        by_version = self.definition["managementAppliances"]["byVersion"]
        table = by_version.get(version) or by_version[max(by_version)]
        return table.get(model, {}).get(size, [])

    def memory_tiering(self):
        return self.definition["memoryTiering"]


class UserConfigError(Exception):
    """A user cli-defaults file is present but unreadable or invalid."""


# Enum settings a user default may take, matching the command-line flags.
_USER_DEFAULT_ENUMS = {
    "clusterLayout": {"pooled", "source"},
    "managementDeploymentModel": {"none", "simple", "ha"},
    "vcfDeploymentSize": {"small", "medium", "large"},
    "storageLayout": {"local", "supplemental", "diskless"},
    "vsanStoragePolicy": {"auto", "ftt1-raid1", "ftt1-raid5", "ftt2-raid1", "ftt2-raid6"},
    "memoryTiering": {"on", "off", "all"},
}


def user_defaults_path(env=None):
    """Resolve the external cli-defaults file, or None if none is configured.

    Search order: $EVS_SIZER_CONFIG (a file, or a directory holding
    cli-defaults.json), then the OS config dir (%APPDATA%\\evs-sizer on Windows,
    else $XDG_CONFIG_HOME or ~/.config, under evs-sizer). This is the only config
    file a customer can override; constants.json and definition.json stay
    embedded and are never read from here, so they cannot be changed this way
    (so the methodology and catalog stay fixed and are not customer-overridable).
    """
    env = os.environ if env is None else env
    explicit = env.get("EVS_SIZER_CONFIG")
    if explicit:
        return os.path.join(explicit, "cli-defaults.json") if os.path.isdir(explicit) else explicit
    if os.name == "nt":
        base = env.get("APPDATA")
        return os.path.join(base, "evs-sizer", "cli-defaults.json") if base else None
    base = env.get("XDG_CONFIG_HOME") or (os.path.join(env["HOME"], ".config") if env.get("HOME") else None)
    return os.path.join(base, "evs-sizer", "cli-defaults.json") if base else None


def apply_user_defaults(config, env=None):
    """Overlay an external cli-defaults file onto the loaded config, in place.

    Reads the file resolved by user_defaults_path (if any), validates it, and
    sets each overridden value as the new default, so a later resolve() uses it.
    A missing file is a no-op (returns None); a present-but-invalid file raises
    UserConfigError. Only cli-defaults keys are accepted, so this path can never
    change a sizing constant or the catalog.
    """
    path = user_defaults_path(env)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError) as error:
        raise UserConfigError("could not read cli-defaults file {}: {}".format(path, error))
    if not isinstance(doc, dict):
        raise UserConfigError("cli-defaults file {} must be a JSON object".format(path))

    known = {k for k in config._cli_defaults_doc if not k.startswith("_")}
    for key, value in doc.items():
        if key.startswith("_"):
            continue
        if key not in known:
            raise UserConfigError(
                "cli-defaults file {}: unknown setting '{}'. Only command-line defaults "
                "can be set here; the sizing constants and catalog cannot.".format(path, key))
        config._cli_defaults_doc[key]["value"] = _checked_user_default(key, value, config, path)
    return path


def _checked_user_default(key, value, config, path):
    """Validate one user default against the same rules the flags enforce; return
    the possibly normalized value. Raises UserConfigError on a bad value."""
    def bad(why):
        raise UserConfigError("cli-defaults file {}: '{}' {}".format(path, key, why))

    if key == "region":
        if value not in config.regions():
            bad("is not a cataloged Region")
    elif key == "vcfVersion":
        if value not in config.vcf_versions():
            bad("is not a cataloged VCF version")
    elif key in _USER_DEFAULT_ENUMS:
        if value not in _USER_DEFAULT_ENUMS[key]:
            bad("must be one of: {}".format(", ".join(sorted(_USER_DEFAULT_ENUMS[key]))))
        if key == "memoryTiering" and value == "all":
            return "on"
    elif key == "includeInactive":
        if not isinstance(value, bool):
            bad("must be true or false")
    elif key in ("cpuOvercommit", "memoryOvercommit", "diskOvercommit"):
        if key == "cpuOvercommit" and str(value).strip().lower() == "measured":
            return value
        from .engine import parse_ratio
        try:
            if parse_ratio(value) <= 0:
                raise ValueError
        except (ValueError, ZeroDivisionError, TypeError):
            bad("must be 'measured' or a positive ratio such as 1.25:1" if key == "cpuOvercommit"
                else "must be a positive ratio such as 1.25:1")
    elif key == "externalSharePct":
        if value is not None and not (isinstance(value, (int, float)) and not isinstance(value, bool)
                                      and 0 <= value <= 100):
            bad("must be null or a number between 0 and 100")
    elif key == "maxClusterSize":
        hi = config.constants["maxHostsPerEnvironment"]
        if not (isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= hi):
            bad("must be an integer between 1 and {}".format(hi))
    elif key == "maxOptions":
        if value is not None and not (isinstance(value, int) and not isinstance(value, bool) and value >= 1):
            bad("must be null or an integer of 1 or more")
    # managementCluster accepts any string or null; an unknown cluster name is
    # caught at run time against the actual inventory.
    return value
