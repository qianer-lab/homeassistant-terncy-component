"""Local capability history, not a state cache or control authorization."""
import hashlib
import json
import logging
import re

from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)
MAX_PROOFS = 1024
HEX = re.compile(r"[0-9a-f]{64}")


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


class LedProofs:
    """Only exact, previously explicitly verified identity may decode omitted zero.

    History contains hashes only; no credentials, live state, or entity names.
    It must never mark a key supported on load. A new, authenticated typed read
    is required in every connection, and normal per-key HA ownership still
    governs all writes.
    """

    def __init__(self, gateway, pin):
        self.gateway = gateway
        self.pin = pin
        self.rows = {}
        self.store = None
        self.dirty = False

    async def load(self, hass, entry_id):
        self.store = Store(hass, 1, f"terncy.led_proofs.{entry_id}", private=True, atomic_writes=True)
        raw = await self.store.async_load()
        if not isinstance(raw, dict):
            return
        rows = raw.get("proofs")
        if isinstance(rows, dict):
            self.rows = dict((k, v) for k, v in rows.items()
                             if isinstance(k, str) and isinstance(v, str)
                             and HEX.fullmatch(k) and HEX.fullmatch(v))
            if len(self.rows) > MAX_PROOFS:
                self.rows = {}

    def key(self, eid):
        return _digest(self.gateway, eid)

    def identity(self, eid, identity):
        if (not isinstance(identity, tuple) or len(identity) != 3
                or any(not isinstance(s, str) or not s.strip() or len(s) > 256 for s in identity)
                or identity[2] in ("None", "null")):
            return None
        return _digest(self.gateway, self.pin, eid, 2, 41, *identity)

    def proved(self, eid, identity):
        fingerprint = self.identity(eid, identity)
        return fingerprint is not None and self.rows.get(self.key(eid)) == fingerprint

    def _snapshot(self):
        return {"proofs": dict(self.rows)}

    def _changed(self):
        self.dirty = True
        if self.store is not None:
            try:
                self.store.async_delay_save(self._snapshot, 1)
            except Exception as exc:
                _LOGGER.warning("LED capability history scheduling unavailable (%s)", type(exc).__name__)

    def remember_explicit(self, eid, identity):
        fingerprint = self.identity(eid, identity)
        key = self.key(eid)
        if fingerprint is None or self.rows.get(key) == fingerprint:
            return
        if key not in self.rows and len(self.rows) >= MAX_PROOFS:
            return
        self.rows[key] = fingerprint
        self._changed()

    def forget(self, eid):
        if self.rows.pop(self.key(eid), None) is not None:
            self._changed()

    def forget_changed(self, eid, identity):
        key = self.key(eid)
        if key in self.rows and not self.proved(eid, identity):
            self.forget(eid)

    async def flush(self):
        if self.store is not None and self.dirty:
            await self.store.async_save(self._snapshot())
            self.dirty = False
