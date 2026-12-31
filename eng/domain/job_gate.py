"""Decide whether the team has configured a gate for hosted jobs."""


def jobs_enabled(cfg) -> bool:
    """Whether requests can be submitted to a configured wrapper."""
    meta = cfg.get("meta") if isinstance(cfg, dict) else None
    gate = meta.get("shell_gate") if isinstance(meta, dict) else None
    return (isinstance(gate, list) and bool(gate) and
            all(isinstance(arg, str) and arg.strip() and "\0" not in arg for arg in gate) and gate[0].startswith("/"))


def job_enforcement_enabled(cfg) -> bool:
    """Whether the lead opted in to requiring AEM for background work."""
    return jobs_enabled(cfg) and cfg["meta"].get("job_hosting") is True
