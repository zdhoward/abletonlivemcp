"""Where a chain/pad load actually landed (read-only helper of ``dom_browser``).

``Placement`` records the device containers of the target's owner track before the load and
compares them, by object identity, on every tick. Its evidence is plain data in the tools' own
addressing (``track`` + ``path``) plus class names: never a Live object or user-written text.
A device seen elsewhere is an identity difference since the load began, not proof of who put it
there, so the outcome stays ``unknown`` and nothing is moved, deleted or loaded again.
"""

from .dom_common import _same, same_items

MAX_CONTAINERS = 128  # owner containers compared per tick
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


def _containers(owner):
    """``[(path, container, devices)]`` for the owner and its rack chains, breadth first."""
    out, queue = [], [([], owner)]
    while queue and len(out) < MAX_CONTAINERS:
        path, container = queue.pop(0)
        devices = tuple(container.devices)
        out.append((path, container, devices))
        for i, dev in enumerate(devices):
            if len(out) + len(queue) >= MAX_CONTAINERS:
                break
            if getattr(dev, "can_have_chains", False):
                queue += [(path + [i, c], chain) for c, chain in enumerate(dev.chains)]
    return out


class Placement:
    def __init__(self, song, ref, index):
        """``ref``: the resolved chain/pad target; ``index``: where the device must appear."""
        self.owner_kind, self.owner = ref.path[0][0], ref.path[0][1]
        self.target = ref.obj
        self.track = _track_selector(song, self.owner_kind, self.owner)
        self.expected = {
            "container": ref.path[-1][0],
            "track": self.track,
            "path": _device_path(ref.path),
            "device_index": index,
        }
        self.before = _containers(self.owner)

    def _is_target(self, container):
        if _same(container, self.target):
            return True
        if self.expected["container"] != "drum_pad":
            return False
        chains = self.target.chains
        return bool(len(chains)) and _same(container, chains[0])

    def _devices_before(self, slot, container):
        if slot < len(self.before) and _same(self.before[slot][1], container):
            return self.before[slot][2]
        for _path, old, devices in self.before:
            if _same(old, container):
                return devices
        return None  # not there before (the loaded item's own chains, for instance)

    def outside_change(self):
        """None while every other container of the owner is unchanged, else the ``unknown``
        task result: expected and observed locations. ``observed`` is empty when devices only
        disappeared or changed order."""
        changed, observed = False, []
        for slot, (path, container, devices) in enumerate(_containers(self.owner)):
            old = self._devices_before(slot, container)
            if old is None or same_items(devices, old) or self._is_target(container):
                continue
            changed = True
            for i, dev in enumerate(devices):
                if _position(old, dev) is None and len(observed) < MAX_OBSERVED:
                    observed.append(
                        {
                            "container": "chain" if path else self.owner_kind,
                            "track": self.track,
                            "path": path,
                            "device_index": i,
                            "class_name": str(dev.class_name),
                        }
                    )
        if not changed:
            return None
        return {
            "status": "unknown",
            "code": "landed_outside_target" if observed else "layout_changed",
            "expected": self.expected,
            "observed": observed,
        }
