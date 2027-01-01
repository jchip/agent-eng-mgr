"""Validate settings before installing them or using them in a round."""
from .assistants import PROFILES, profile
from .errors import No
from .member import SENIORITY
from .model_roles import FAMILY_NAME, MODEL_ID, UNKNOWN, VENDORS, blocked
from .clock import quiet_window
from .terminal import selection
from .values import PLAIN, PANE

NAMES = {dict: "an object", list: "a list", str: "a text, not empty", int: "a whole number, 0 or more",
         bool: "true or false"}


class ConfigValidator:
    def __init__(self):
        self.errors = []

    @classmethod
    def validate(cls, raw):
        return cls()._validate(raw)

    def check(self, place, value, kind, words=None):
        """True when value is of this kind (and one of the words)."""
        good = isinstance(value, kind)
        if kind is int:
            good = good and not isinstance(value, bool) and value >= 0
        if kind is str:
            good = good and value.strip()
        if not good:
            self.errors.append(f"{place}: must be {NAMES[kind]}")
        elif words is not None and value not in words:
            self.errors.append(f"{place}: unknown: {value}. Known: {', '.join(words)}")
        else:
            return True
        return False

    def fields(self, place, value, must, may):
        """The object's fields that are there and of the right kind."""
        if not self.check(place or "team.json", value, dict):
            return {}
        dot = place + "." if place else ""
        known = {**must, **may}
        self.errors.extend(f"{dot}{k}: is missing" for k in must if k not in value)
        self.errors.extend(f"{dot}{k}: unknown field" for k in value if k not in known)
        return {k: v for k, v in value.items() if k in known and self.check(dot + k, v, known[k])}

    def each(self, place, value, must, may):
        return {k: self.fields(f"{place}.{k}", v, must, may) for k, v in value.items()}

    def words(self, place, value, known=None):
        for n, w in enumerate(value):
            self.check(f"{place}[{n}]", w, str, known)

    def _validate(self, cfg):
        c = self.fields("", cfg, {"meta": dict, "levels": list, "kinds": dict, "members": dict},
                   {"machines": dict, "limits": dict, "machines_db": str, "queues": list, "checks": list, "machine_plugins": list,
                    "model_roles": dict, "remotes": dict})
        self.words("queues", c.get("queues", []))
        self._checks(c)
        self._machine_plugins(c)
        meta = self._meta(c)
        self._members(c, meta)
        self._remotes(c, meta)
        self._limits(c, meta)
        self._model_roles(c.get("model_roles", {}))
        return self.errors

    def _remotes(self, c, meta):
        bindings = c.get("remotes", {})
        owners = {}
        for name, b in self.each("remotes", bindings, {"host": str, "members": dict}, {}).items():
            if not PLAIN.fullmatch(name) or not PLAIN.fullmatch(b.get("host", "")):
                self.errors.append("remotes: expected a plain connector name and host label")
            if not b.get("members"):
                self.errors.append(f"remotes.{name}: bind at least one member")
            for who, actions in b.get("members", {}).items():
                place = f"remotes.{name}.members.{who}"
                if owners.setdefault(who, name) != name:
                    self.errors.append(f"{place}: already bound to {owners[who]}")
                m = c.get("members", {}).get(who)
                if not isinstance(m, dict) or who in meta.get("lead", ()) or who in (".", ".."):
                    self.errors.append(f"{place}: expected a member, never a lead")
                elif any(k in m for k in (
                        "pane", "window", "state", "send", "answer_send", "restart", "manage_context")):
                    self.errors.append(f"{place}: requires a prestarted member without local controls")
                if self.check(place, actions, list) and actions not in (["next"], ["next", "inbox"], ["inbox", "next"]):
                    self.errors.append(f"{place}: expected next and optionally inbox")

    def _machine_plugins(self, c):
        items = c.get("machine_plugins", [])
        if len(items) > 8:
            self.errors.append("machine_plugins: at most 8")
        names = set()
        for i, item in enumerate(items):
            place = f"machine_plugins[{i}]"
            plugin = self.fields(place, item, {"name": str}, {"enabled": bool, "every": int, "timeout": int})
            name = plugin.get("name")
            if name:
                if not PLAIN.fullmatch(name):
                    self.errors.append(f"{place}.name: invalid plugin name")
                if name in names:
                    self.errors.append(f"{place}.name: already used")
                names.add(name)
            for key, low, high in (("every", 15, 300), ("timeout", 1, 5)):
                if key in plugin and not low <= plugin[key] <= high:
                    self.errors.append(f"{place}.{key}: must be between {low} and {high}")

    def _checks(self, c):
        check_names = set()
        for n, item in enumerate(c.get("checks", [])):
            place = f"checks[{n}]"
            ck = self.fields(place, item, {"name": str, "run": list}, {"every": int, "timeout": int, "enabled": bool})
            if "name" in ck:
                if ck["name"] in check_names:
                    self.errors.append(f"{place}.name: {ck['name']} is already used")
                check_names.add(ck["name"])
            if "run" in ck:
                self.words(f"{place}.run", ck["run"])
                if not ck["run"]:
                    self.errors.append(f"{place}.run: must not be empty")
            for part in ("every", "timeout"):
                if part in ck and ck[part] < 1:
                    self.errors.append(f"{place}.{part}: must be 1 or more")

    def _meta(self, c):
        meta = {}
        if "meta" in c:
            meta = self.fields("meta", c["meta"], {"project": str, "lead": list},
                               {"repo": str, "lead_panes": dict, "lead_agents": dict, "tmux": str, "terminal": dict,
                                "shell_gate": list, "job_hosting": bool, "lead_models": dict, "model_defaults": dict,
                                "loop_pane": str})
            if "terminal" in meta or "tmux" in meta:
                try:
                    selection(c)
                except No as e:
                    self.errors.append(str(e))
            if "shell_gate" in meta:
                self.words("meta.shell_gate", meta["shell_gate"])
                if not meta["shell_gate"] or not str(meta["shell_gate"][0]).startswith("/"):
                    self.errors.append("meta.shell_gate: use an absolute wrapper path")
        for place, value in (("meta.lead", meta.get("lead", ["-"])), ("levels", c.get("levels", ["-"]))):
            self.words(place, value)
            if not value:
                self.errors.append(f"{place}: must not be empty")
        levels = [x for x in c.get("levels", []) if isinstance(x, str)]
        for name, kind in self.each("kinds", c.get("kinds", {}), {"level": str, "helper": str}, {}).items():
            if "level" in kind:
                self.check(f"kinds.{name}.level", kind["level"], str, levels)
        if "kinds" in c and "look" not in c["kinds"]:
            self.errors.append("kinds.look: is missing. AEM makes tasks of this kind")
        return meta

    def _members(self, c, meta):
        levels = [x for x in c.get("levels", []) if isinstance(x, str)]
        panes, called = {}, {}
        for i, name in enumerate(meta.get("lead", [])):
            if isinstance(name, str) and name in c.get("members", {}):
                self.errors.append(f"meta.lead[{i}]: {name} is also a member id")
        for name, pane in meta.get("lead_panes", {}).items():
            if self.check(f"meta.lead_panes.{name}", pane, str):
                if not PANE.fullmatch(pane):
                    self.errors.append(f"meta.lead_panes.{name}: must be the number of a tmux pane, like %7")
                if panes.setdefault(pane, name) != name:
                    self.errors.append(f"meta.lead_panes.{name}: {panes[pane]} has it too")
            if not PLAIN.fullmatch(name):
                self.errors.append(f"meta.lead_panes.{name}: invalid lead id")
            if name not in meta.get("lead", []):
                self.errors.append(f"meta.lead_panes.{name}: is not in meta.lead")
        for name, agent in meta.get("lead_agents", {}).items():
            if name not in meta.get("lead", []):
                self.errors.append(f"meta.lead_agents.{name}: is not in meta.lead")
            if not isinstance(agent, str) or agent not in PROFILES:
                *others, last = PROFILES
                self.errors.append(f"meta.lead_agents.{name}: expected {', '.join(others)} or {last}")
        for part, keys in (("lead_models", meta.get("lead", [])), ("model_defaults", PROFILES)):
            for key, model in meta.get(part, {}).items():
                place = f"meta.{part}.{key}"
                if key not in keys:
                    self.errors.append(f"{place}: unknown {'lead' if part == 'lead_models' else 'assistant'}")
                self._model(place, model)
        if "loop_pane" in meta:
            pane = meta["loop_pane"]
            if not PANE.fullmatch(pane):
                self.errors.append("meta.loop_pane: must be the number of a tmux pane, like %7")
            if pane in panes:
                self.errors.append(f"meta.loop_pane: {panes[pane]} has it too")
            panes[pane] = "the loop"
        self._member_options(c, panes, called, levels, meta)
        self._name_overrides(c.get("members", {}), meta)

    def _name_overrides(self, members, meta):
        """A chosen name may take a generated one: that member then gets another number."""
        members = {who: m for who, m in members.items() if isinstance(m, dict)}
        owners = {m["name"]: who for who, m in members.items() if "model" not in m and isinstance(m.get("name"), str)}
        for who, m in members.items():
            name, place = m.get("name_override"), f"members.{who}.name_override"
            if not isinstance(name, str) or not name.strip():
                continue                                    # _member_options reports it
            if "model" not in m:
                self.errors.append(f"{place}: needs model. Without a model, set name")
            if not PLAIN.fullmatch(name):
                self.errors.append(f"{place}: can have only letters, digits and ._-, at most 40")
            if name != who and name in [*members, *meta.get("lead", [])]:
                self.errors.append(f"{place}: {name} is the id of another member, or a lead")
            if owners.setdefault(name, who) != who:
                self.errors.append(f"{place}: {owners[name]} has it too")

    def _model_roles(self, vendors):
        for vendor, ranks in vendors.items():
            place = f"model_roles.{vendor}"
            if vendor not in VENDORS:
                self.errors.append(f"{place}: unknown vendor")
            elif self.check(place, ranks, dict):
                for family, rank in ranks.items():
                    field = f"{place}.{family}"
                    if not FAMILY_NAME.fullmatch(family):
                        self.errors.append(f"{field}: expected a family name")
                    self.check(field, rank, str, SENIORITY)

    def _model(self, place, model):
        if self.check(place, model, str):
            if not MODEL_ID.fullmatch(model):
                self.errors.append(f"{place}: expected a model ID")
            elif blocked(model):
                self.errors.append(f"{place}: {model} is reserved for automatic reviews")

    def _member_model(self, place, m):
        model = m.get("model")
        if model:
            self._model(f"{place}.model", model)
        ranks = (*SENIORITY, UNKNOWN)
        if "model_seniority" in m:
            self.check(f"{place}.model_seniority", m["model_seniority"], str, ranks)
        if "seniority" in m:
            allowed = ranks if m.get("model_seniority") == UNKNOWN else SENIORITY
            self.check(f"{place}.seniority", m["seniority"], str, allowed)
        if "model_observation" in m:
            at = f"{place}.model_observation"
            obs = self.fields(at, m["model_observation"], {"target": list, "model": str}, {})
            target = obs.get("target", [])
            if (len(target) != 3 or not isinstance(target[0], str) or target[0] not in PROFILES
                    or (target[1] is not None and (not isinstance(target[1], str) or not PANE.fullmatch(target[1])))
                    or not isinstance(target[2], str) or not MODEL_ID.fullmatch(target[2])):
                self.errors.append(f"{at}.target: invalid member configuration")
            if obs.get("model") and (len(obs["model"]) > 256 or not obs["model"].isprintable()):
                self.errors.append(f"{at}.model: expected a printable model label")

    def _member_options(self, c, panes, called, levels, meta):
        may = {"pane": str, "first": bool, "takes_first": list, "rest_minutes": int, "out": str, "state": list, "send": list, "answer_send": list, "restart": list,
               "context": int, "window": int, "waits_ok": bool, "free_ok": bool, "agent": str, "seniority": str,
               "manage_context": bool, "name": str, "name_override": str, "model": str, "model_seniority": str, "model_observation": dict}
        members = c.get("members", {})
        names = set(members) | {m[k] for m in members.values() if isinstance(m, dict) for k in ("name", "name_override") if isinstance(m.get(k), str)}
        for name, raw in members.items():
            must = {"group": str, "levels": list}
            if isinstance(raw, dict) and "model" not in raw:
                must["name"] = str
            m = self.fields(f"members.{name}", raw, must, may)
            if "agent" in m:
                self.check(f"members.{name}.agent", m["agent"], str, PROFILES)
            self._member_model(f"members.{name}", m)
            for place, text in ((f"members.{name}", name), (f"members.{name}.name", m.get("name", "x"))):
                if not PLAIN.fullmatch(text):
                    self.errors.append(f"{place}: can have only letters, digits and ._-, at most 40")
            if "name" in m and called.setdefault(m["name"], name) != name:
                self.errors.append(f"members.{name}.name: {called[m['name']]} has it too")
            if m.get("name") != name and m.get("name") in [*c["members"], *meta.get("lead", [])]:
                self.errors.append(f"members.{name}.name: {m['name']} is the id of another member, or a lead")
            if m.get("pane") and not PANE.fullmatch(m["pane"]):
                self.errors.append(f"members.{name}.pane: must be the number of a tmux pane, like %7")
            self.words(f"members.{name}.levels", m.get("levels", []), levels)
            self.words(f"members.{name}.takes_first", m.get("takes_first", []), levels)
            if "levels" in m and "takes_first" in m:
                for n, lv in enumerate(m["takes_first"]):
                    if lv in levels and lv not in m["levels"]:
                        self.errors.append(f"members.{name}.takes_first[{n}]: {lv} is not in its levels")
            if "rest_minutes" in m and m["rest_minutes"] < 1:
                self.errors.append(f"members.{name}.rest_minutes: must be 1 or more")
            self.words(f"members.{name}.state", m.get("state", []))
            self.words(f"members.{name}.send", m.get("send", []))
            if "send" in m and not m["send"]:
                self.errors.append(f"members.{name}.send: must not be empty")
            self.words(f"members.{name}.answer_send", m.get("answer_send", []))
            if "answer_send" in m and not (m["answer_send"] and m.get("send")):
                self.errors.append(f"members.{name}.answer_send: must not be empty, and needs send")
            external = PROFILES.get(m.get("agent"), profile()).external
            if m.get("manage_context") and (external or m.get("state") or m.get("send")) and not (m.get("send") and m.get("answer_send")):
                self.errors.append(f"members.{name}.manage_context: external members need send and answer_send")
            self.words(f"members.{name}.restart", m.get("restart", []))
            if "restart" in m and not m["restart"]:
                self.errors.append(f"members.{name}.restart: must not be empty")
            if m.get("group") in names:
                self.errors.append(f"members.{name}.group: {m['group']} is also the name of a member")
            if m.get("pane") and panes.setdefault(m["pane"], name) != name:
                self.errors.append(f"members.{name}.pane: {panes[m['pane']]} has it too")

    def _limits(self, c, meta):
        limits = self.fields("limits", c.get("limits", {}), {},
                        {"running_at_most": dict, "machine_groups": dict,
                         "free_wait_minutes": int, "free_again_minutes": int, "open_again_minutes": int,
                         "lead_summary_minutes": int, "shell_wait_minutes": int,
                         "prepare_minutes": int, "quiet": str, "nogo_now": list,
                         "cache_minutes": dict, "idle_context": dict, "idle_warning": dict,
                         "idle_context_percent": dict, "lead_compact_percent": dict, "lead_clear_tokens": dict})
        for who, tokens in limits.get("lead_clear_tokens", {}).items():
            place = f"limits.lead_clear_tokens.{who}"
            if who not in meta.get("lead", []):
                self.errors.append(f"{place}: is not in meta.lead")
            if self.check(place, tokens, int) and tokens < 1:
                self.errors.append(f"{place}: must be 1 or more")
        for who, percent in limits.get("lead_compact_percent", {}).items():
            place = f"limits.lead_compact_percent.{who}"
            if who not in meta.get("lead", []):
                self.errors.append(f"{place}: is not in meta.lead")
            if self.check(place, percent, int) and not 1 <= percent <= 20:
                self.errors.append(f"{place}: must be 1 to 20")
        for part in ("running_at_most", "machine_groups", "cache_minutes", "idle_context", "idle_warning", "idle_context_percent"):
            for k, v in limits.get(part, {}).items():
                if self.check(f"limits.{part}.{k}", v, int):
                    if part == "running_at_most" and k not in ("1", "2", "3"):
                        self.errors.append(f"limits.{part}.{k}: must be a priority, 1 to 3")
                    if part in ("cache_minutes", "idle_context", "idle_warning") and v < 1:
                        self.errors.append(f"limits.{part}.{k}: must be 1 or more")
                    if part == "idle_context_percent" and not 1 <= v <= 100:
                        self.errors.append(f"limits.{part}.{k}: must be 1 to 100")
        for part in ("free_wait_minutes", "free_again_minutes", "open_again_minutes", "lead_summary_minutes", "shell_wait_minutes"):
            if part in limits and limits[part] < 1:
                self.errors.append(f"limits.{part}: must be 1 or more")
        if "prepare_minutes" in limits and not 2 <= limits["prepare_minutes"] <= 5:
            self.errors.append("limits.prepare_minutes: must be 2 to 5")
        if "quiet" in limits:
            try:
                quiet_window(limits["quiet"])
            except No as e:
                self.errors.append(f"limits.quiet: {e}")
        self.words("limits.nogo_now", limits.get("nogo_now", []))
        for name, m in self.each("machines", c.get("machines", {}), {}, {"group": str}).items():
            if "group" in m:
                self.check(f"machines.{name}.group", m["group"], str, list(limits.get("machine_groups", {})))
