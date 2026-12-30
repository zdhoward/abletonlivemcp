"""Where a chain/pad/group load actually landed (read-only helper of ``dom_browser``).

``Placement`` records the device containers of the target's owner track (for a group load, of
every track, return and the master) before the load and compares them, by object identity, on
every tick. Its evidence is plain data in the tools' own
addressing (``track`` + ``path``) plus class names: never a Live object or user-written text.
A device seen elsewhere is an identity difference since the load began, not proof of who put it
there, so the outcome stays ``unknown`` and nothing is moved, deleted or loaded again.
"""

from collections import deque

from .dom_common import _same, same_items

MAX_CHAINS = 512  # rack chains compared per tick, on top of every watched track
MAX_OBSERVED = 8


def _position(items, obj):
    for i in range(len(items)):
        if _same(items[i], obj):
            return i
    return None


def _track_selector(song, kind, track):
    """The TrackSel (index, ``return:N``, ``master``) that addresses ``track`` now."""
    if kind == "master":
        return "master"
    i = _position(song.return_tracks if kind == "return_track" else song.tracks, track)
    return f"return:{i}" if kind == "return_track" and i is not None else i


def _device_path(nodes):
    """Resolved nodes below the owner -> a DevicePath (a pad step hides its first chain)."""
    path, parent = [], nodes[0][1]
    for node in nodes[1:]:
        kind, obj = node[0], node[1]
        if kind == "device":
            path.append(_position(parent.devices, obj))
        elif kind == "drum_pad":
            path.append(f"pad:{obj.note}")
        elif not (path and isinstance(path[-1], str)):
            path.append(_position(parent.chains, obj))
        parent = obj
    return path


def _containers(roots, loaded=None):
    """``([(root, path, container, devices)], complete)`` for the ``(kind, track)`` roots and
    their rack chains. Every root comes first, then the first root's (the owner's) chains, then
    the others', breadth first; ``MAX_CHAINS`` bounds the chains only, so a Set with many tracks
    still has its racks watched. ``complete`` is False when that limit left a chain out.
    ``loaded(container)`` gives the index from which a container's devices are the load's own:
    their chains are not entered, so a loaded rack never displaces a watched chain."""
    out = [(root, [], root[1], tuple(root[1].devices)) for root in roots]
    room = MAX_CHAINS
    for first in (out[:1], out[1:]):
        queue = deque(first)
        while queue:
            root, path, container, devices = queue.popleft()
            for i, dev in enumerate(devices[: loaded(container) if loaded else None]):
                if not getattr(dev, "can_have_chains", False):
                    continue
                for c, chain in enumerate(dev.chains):
                    if not room:
                        return out, False
                    room -= 1
                    row = (root, path + [i, c], chain, tuple(chain.devices))
                    out.append(row)
                    queue.append(row)
    return out, True


class Placement:
    def __init__(self, song, ref, index, whole_set=False):
        """``ref``: the resolved target; ``index``: where the device must appear;
        ``whole_set``: watch every track, not only the target's owner."""
        self.song, self.whole_set = song, whole_set
        self.owner_kind, self.owner = ref.path[0][0], ref.path[0][1]
        self.target = ref.obj
        self.track = _track_selector(song, self.owner_kind, self.owner)
        self.expected = {
            "container": ref.path[-1][0],
            "track": self.track,
            "path": _device_path(ref.path),
            "device_index": index,
        }
        self.before, self.complete = _containers(self._roots())

    def coverage(self):
        """``{}`` when every container was compared, else a note for the load's result."""
        if self.complete:
            return {}
        return {"placement_check": {"complete": False, "chain_limit": MAX_CHAINS}}

    def _roots(self):
        roots = [(self.owner_kind, self.owner)]
        if self.whole_set:
            rows = [("track", t) for t in self.song.tracks]
            rows += [("return_track", t) for t in self.song.return_tracks]
            rows.append(("master", self.song.master_track))
            roots += [row for row in rows if not _same(row[1], self.owner)]
        return roots

    def _is_target(self, container):
        if _same(container, self.target):
            return True
        if self.expected["container"] != "drum_pad":
            return False
        chains = self.target.chains
        return bool(len(chains)) and _same(container, chains[0])

    def _loaded_from(self, container):
        return self.expected["device_index"] if self._is_target(container) else None

    def _devices_before(self, hint, container, path):
        """``(devices, slot)`` before the load; the search starts at ``hint`` and wraps, so a
        track or chain inserted since does not make every later lookup a full scan."""
        count = len(self.before)
        for k in range(count):
            slot = (hint + k) % count
            if _same(self.before[slot][2], container):
                return self.before[slot][3], slot
        # not there before: a track created since held nothing; a chain cannot be compared
        return (None if path else ()), None

    def outside_change(self):
        """None while every other container of the owner is unchanged and no other watched track
        gained a device, else the ``unknown`` task result: expected and observed locations.
        ``observed`` is empty when the owner's devices only disappeared or changed order."""
        changed, observed, hint = False, [], 0
        now, complete = _containers(self._roots(), self._loaded_from)
        self.complete = self.complete and complete
        for root, path, container, devices in now:
            old, slot = self._devices_before(hint, container, path)
            if slot is not None:
                hint = slot + 1
            if old is None or same_items(devices, old) or self._is_target(container):
                continue
            kind, track = root
            own = _same(track, self.owner)
            added = [i for i, dev in enumerate(devices) if _position(old, dev) is None]
            if not own and not added:
                continue  # a device removed from an unrelated track says nothing about the load
            changed = True
            selector = self.track if own else _track_selector(self.song, kind, track)
            for i in added:
                if len(observed) < MAX_OBSERVED:
                    observed.append(
                        {
                            "container": "chain" if path else kind,
                            "track": selector,
                            "path": path,
                            "device_index": i,
                            "class_name": str(devices[i].class_name),
                        }
                    )
        if not changed:
            return None
        return {
            "status": "unknown",
            "code": "landed_outside_target" if observed else "layout_changed",
            "expected": self.expected,
            "observed": observed,
            **self.coverage(),
        }
