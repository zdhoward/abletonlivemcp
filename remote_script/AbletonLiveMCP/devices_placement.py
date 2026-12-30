"""Where a chain/pad/group load actually landed (read-only helper of ``dom_browser``).

``Placement`` records the device containers of the target's owner track (for a group load, of
every track, return and the master) before the load and compares them, by object identity, on
every tick. Its evidence is plain data in the tools' own
addressing (``track`` + ``path``) plus class names: never a Live object or user-written text.
A device seen elsewhere is an identity difference since the load began, not proof of who put it
there, so the outcome stays ``unknown`` and nothing is moved, deleted or loaded again.
"""

from .dom_common import _same, same_items

MAX_CONTAINERS = 128  # containers compared per tick (every watched track always is)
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


def _containers(roots):
    """``[(root, path, container, devices)]`` for the ``(kind, track)`` roots and their rack
    chains, breadth first: every root comes before any chain, so none is cut by the limit."""
    out, queue = [], [(root, [], root[1]) for root in roots]
    limit = max(MAX_CONTAINERS, len(queue))
    while queue and len(out) < limit:
        root, path, container = queue.pop(0)
        devices = tuple(container.devices)
        out.append((root, path, container, devices))
        for i, dev in enumerate(devices):
            if len(out) + len(queue) >= limit:
                break
            if getattr(dev, "can_have_chains", False):
                queue += [(root, path + [i, c], chain) for c, chain in enumerate(dev.chains)]
    return out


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
        self.before = _containers(self._roots())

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

    def _devices_before(self, slot, container, path):
        if slot < len(self.before) and _same(self.before[slot][2], container):
            return self.before[slot][3]
        for _root, _path, old, devices in self.before:
            if _same(old, container):
                return devices
        # not there before: a track created since held nothing; a chain may be the loaded item's
        return None if path else ()

    def outside_change(self):
        """None while every other container of the owner is unchanged and no other watched track
        gained a device, else the ``unknown`` task result: expected and observed locations.
        ``observed`` is empty when the owner's devices only disappeared or changed order."""
        changed, observed = False, []
        for slot, (root, path, container, devices) in enumerate(_containers(self._roots())):
            old = self._devices_before(slot, container, path)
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
        }
