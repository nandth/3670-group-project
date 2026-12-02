# this is where everyone elses components plug into my api
# the api does NOT keep its own copy of metrics, cache stats or settings. each component registers a
# function once at start up, and the api calls it when a request comes in:
#
#   nand (server.py):
#       HOOKS.set_server_start_time(time.monotonic())
#       HOOKS.register_setting("persistent_connections", bool, getter, setter)
#
#   rino (metrics):
#       HOOKS.register_metrics_provider(metrics.snapshot)
#
#   garrett (cache):
#       HOOKS.register_cache_stats_provider(cache.stats)
#       HOOKS.register_setting("cache_enabled", bool, cache.is_enabled, cache.set_enabled)
#       HOOKS.register_setting("cache_ttl_seconds", int, cache.get_ttl, cache.set_ttl, minimum=0, maximum=3600)
#
# every function registered here has to be thread safe on their side, and the providers have to return
# a NEW dict each time (a snapshot), not their live internal object

import threading
import time
from collections.abc import Mapping

# fallback if nands server never registers its start time. routes.py imports this when the server
# starts up so its pretty close to the real start time
# monotonic() is a clock that only ever goes forward. time.time() can jump backwards if the
# computer fixes its clock, and then uptime could come out negative
MODULE_LOADED_AT = time.monotonic()


class ComponentUnavailable(RuntimeError):
    pass  # a teammates component isnt registered or it crashed


class SettingValidationError(ValueError):
    pass  # a config value has the wrong type or is out of range


class Setting:
    # one setting that lives in someone elses component

    def __init__(self, name: str, kind, getter, setter, minimum: int = None, maximum: int = None):
        self.name = name
        self.kind = kind  # bool or int
        self.getter = getter
        self.setter = setter
        self.minimum = minimum
        self.maximum = maximum

    def validate(self, value):
        if self.kind == bool:
            if not isinstance(value, bool):
                raise SettingValidationError("'" + self.name + "' must be a boolean")
            return value

        # has to be an int. bool counts as an int in python, so true has to be rejected
        # on purpose or "cache_ttl_seconds": true would mean 1 second
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingValidationError("'" + self.name + "' must be an integer")

        if self.minimum is not None and value < self.minimum:
            raise SettingValidationError("'" + self.name + "' must be at least " + str(self.minimum))
        if self.maximum is not None and value > self.maximum:
            raise SettingValidationError("'" + self.name + "' must be at most " + str(self.maximum))

        return value


class IntegrationHooks:

    def __init__(self):
        self.lock = threading.Lock()
        # second lock just for config so two PUTs cant mix together, and a GET waits for a PUT
        # thats halfway done instead of seeing half of it
        self.config_lock = threading.Lock()
        # 2 locks instead of 1 cuz an update holds config_lock the whole time its calling teammates
        # setters, and we dont want that to block someone just reading the stats

        self.start_time = None
        self.metrics_provider = None
        self.cache_stats_provider = None
        self.settings = {}

    # ---- called by teammates

    def set_server_start_time(self, monotonic_time: float):
        with self.lock:
            self.start_time = monotonic_time

    def register_metrics_provider(self, provider):
        with self.lock:
            self.metrics_provider = provider

    def register_cache_stats_provider(self, provider):
        with self.lock:
            self.cache_stats_provider = provider

    def register_setting(self, name: str, kind, getter, setter, minimum: int = None, maximum: int = None):
        if kind != bool and kind != int:
            raise TypeError("Settings must be bool or int")

        with self.lock:
            self.settings[name] = Setting(name, kind, getter, setter, minimum, maximum)

    def reset(self):
        # forget everything that was registered (for tests)
        with self.lock:
            self.start_time = None
            self.metrics_provider = None
            self.cache_stats_provider = None
            self.settings = {}

    # ---- called by the api

    def get_uptime(self) -> float:
        with self.lock:
            start = self.start_time

        if start is None:
            start = MODULE_LOADED_AT

        uptime = time.monotonic() - start
        if uptime < 0:
            uptime = 0.0
        return uptime

    def get_metrics(self) -> dict:
        with self.lock:
            provider = self.metrics_provider  # grab it and let go of the lock before calling it
        # calling it outside the lock matters, if rinos function is slow (or uses its own lock)
        # we dont want every other request stuck waiting on our lock the whole time
        return call_provider(provider, "Metrics")

    def get_cache_stats(self) -> dict:
        with self.lock:
            provider = self.cache_stats_provider
        return call_provider(provider, "Cache")

    def copy_settings(self) -> list:
        # copy into a new list so we can loop over it later without holding the lock
        # (someone registering a setting at the same time cant change our copy)
        with self.lock:
            return list(self.settings.values())

    def get_config(self) -> dict:
        with self.config_lock:  # waits if a PUT is in the middle of applying
            return self.read_config()

    def read_config(self) -> dict:
        # ONLY call this while already holding config_lock (get_config and update_config do)
        # config_lock is a normal Lock so locking it again in here would deadlock
        settings = self.copy_settings()
        if len(settings) == 0:
            raise ComponentUnavailable("No configurable components are registered")

        config = {}
        try:
            for setting in settings:
                config[setting.name] = setting.getter()
        except Exception as error:  # teammates code might crash
            raise ComponentUnavailable("Configuration could not be read") from error

        return config

    def update_config(self, changes: dict) -> dict:
        # step 1: validate EVERY change before touching anything
        # step 2: apply them one by one. if a setter fails, put back everything we touched so far,
        #         including the one that failed (it might have changed its value and THEN crashed)
        # the rollback is best effort, if a setter also fails while putting the old value back
        # that one might stay changed

        settings = {}
        for setting in self.copy_settings():
            settings[setting.name] = setting

        if len(settings) == 0:
            raise ComponentUnavailable("No configurable components are registered")

        unknown = []
        for name in changes:
            if name not in settings:
                unknown.append(name)
        if len(unknown) > 0:
            unknown.sort()
            raise SettingValidationError("Unsupported setting: " + ", ".join(unknown))

        validated = {}
        for name in changes:
            validated[name] = settings[name].validate(changes[name])

        with self.config_lock:
            applied = []  # (setting, old value) so we can undo

            try:
                for name in validated:
                    setting = settings[name]
                    old_value = setting.getter()
                    applied.append((setting, old_value))  # save it BEFORE calling the setter
                    setting.setter(validated[name])

            except Exception as error:
                # undo in reverse order, last one changed gets put back first
                # range(start, stop, step) with step -1 counts down: len-1, len-2, ... 0
                for i in range(len(applied) - 1, -1, -1):
                    setting, old_value = applied[i]
                    try:
                        setting.setter(old_value)
                    except Exception:
                        pass  # best effort, nothing else we can do
                # "from error" keeps the teammates original error attached so it shows up in the log
                raise ComponentUnavailable("Configuration could not be applied") from error

            return self.read_config()


def call_provider(provider, label: str) -> dict:
    if provider is None:
        raise ComponentUnavailable(label + " component is not available")

    # catching Exception here on purpose: we cant know what teammates code might throw, and one
    # broken component should give a 503, not take down the whole request
    try:
        snapshot = provider()
    except Exception as error:
        raise ComponentUnavailable(label + " component failed to respond") from error

    # Mapping covers a normal dict AND any custom dict-like class a teammate might return
    if not isinstance(snapshot, Mapping):
        raise ComponentUnavailable(label + " component returned invalid data")

    return snapshot


HOOKS = IntegrationHooks()
