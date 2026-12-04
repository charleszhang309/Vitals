"""Resolve the primary HEIF canvas from bounded ISO BMFF metadata."""

MAX_ENTRIES = 4096
IMAGE_TYPES = {b"hvc1", b"av01", b"grid", b"iden"}
METADATA_TYPES = {b"Exif", b"mime", b"uri "}


def oriented_size(size, orientation):
    """Apply the axis change from an Exif or ImageIO orientation value."""
    return size[::-1] if orientation in (5, 6, 7, 8) else size


class Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, size):
        end = self.pos + size
        if end > len(self.data):
            raise ValueError("Truncated HEIF metadata")
        value = self.data[self.pos:end]
        self.pos = end
        return value

    def number(self, size):
        return int.from_bytes(self.take(size), "big")

    def count(self, size):
        count = self.number(size)
        if count > MAX_ENTRIES:
            raise ValueError("Too many HEIF entries")
        return count

    def fullbox(self, versions=(0,), allowed_flags=0):
        version, flags = self.number(1), self.number(3)
        if version not in versions or flags & ~allowed_flags:
            raise ValueError("Unsupported HEIF box version or flags")
        return version, flags

    def finish(self):
        if self.pos != len(self.data):
            raise ValueError("Unexpected HEIF box data")


def _boxes(reader, budget):
    while reader.pos < len(reader.data):
        budget[0] -= 1
        if budget[0] < 0:
            raise ValueError("Too many HEIF boxes")
        start = reader.pos
        size, kind = reader.number(4), bytes(reader.take(4))
        if size == 1:
            size = reader.number(8)
        elif size == 0:
            size = len(reader.data) - start
        if kind == b"uuid":
            reader.take(16)
        header_size = reader.pos - start
        if size < header_size:
            raise ValueError("Invalid HEIF box size")
        yield kind, Reader(reader.take(size - header_size))


def _select(reader, budget, wanted):
    selected = {}
    for kind, box in _boxes(reader, budget):
        if kind in wanted:
            if kind in selected:
                raise ValueError("Duplicate HEIF box")
            selected[kind] = box
    return selected


def _item_types(info, budget):
    version, _ = info.fullbox((0, 1))
    count = info.count(2 if version == 0 else 4)
    types = {}
    hidden = set()
    for kind, entry in _boxes(info, budget):
        if kind != b"infe" or count == 0:
            raise ValueError("Invalid HEIF item info")
        count -= 1
        version, flags = entry.fullbox((2, 3), allowed_flags=1)
        item = entry.number(2 if version == 2 else 4)
        protection = entry.number(2)
        item_type = bytes(entry.take(4))
        if not item or item in types or 0 not in entry.take(len(entry.data) - entry.pos):
            raise ValueError("Invalid HEIF item info")
        if protection:
            raise ValueError("Protected HEIF item")
        types[item] = item_type
        if flags & 1:
            hidden.add(item)
    if count:
        raise ValueError("Missing HEIF item info")
    return types, hidden


def _item_properties(properties, budget, check_dimensions):
    indexed = [None]  # Property indices are one-based, with zero meaning no association.
    associations = []
    for kind, box in _boxes(properties, budget):
        if kind == b"ipco":
            if len(indexed) != 1:
                raise ValueError("Duplicate HEIF property container")
            for kind, prop in _boxes(box, budget):
                value = None
                if kind == b"ispe":
                    prop.fullbox()
                    value = prop.number(4), prop.number(4)
                    prop.finish()
                    check_dimensions(*value)
                elif kind in (b"irot", b"imir"):
                    value = prop.number(1)
                    prop.finish()
                    if value > (3 if kind == b"irot" else 1):
                        raise ValueError("Invalid HEIF orientation property")
                indexed.append((kind, value) if value is not None else None)
            if len(indexed) == 1:
                raise ValueError("Empty HEIF property container")
        elif kind == b"ipma":
            associations.append(box)

    by_item = {}
    for box in associations:
        version, flags = box.fullbox((0, 1), allowed_flags=1)
        index_size = 2 if flags else 1
        index_mask = 0x7fff if flags else 0x7f
        for _ in range(box.count(4)):
            item = box.number(4 if version else 2)
            if not item or item in by_item or len(by_item) >= MAX_ENTRIES:
                raise ValueError("Invalid HEIF property association")
            item_properties = by_item[item] = {}
            for _ in range(box.number(1)):
                index = box.number(index_size) & index_mask
                if index >= len(indexed):
                    raise ValueError("Unknown HEIF property")
                prop = indexed[index]
                if prop is not None:
                    kind, value = prop
                    if kind in item_properties:
                        raise ValueError("Duplicate HEIF image property")
                    item_properties[kind] = value
        box.finish()
    return by_item


def _references(box, budget, types):
    derived = {}
    non_display_items = set()
    auxiliaries = {}
    remaining = MAX_ENTRIES
    if box is not None:
        version, _ = box.fullbox((0, 1))
        id_size = 4 if version else 2
        for kind, entry in _boxes(box, budget):
            if kind not in (b"dimg", b"thmb", b"auxl"):
                continue
            item = entry.number(id_size)
            count = entry.count(2)
            remaining -= count
            if remaining < 0:
                raise ValueError("Too many HEIF item references")
            targets = [entry.number(id_size) for _ in range(count)]
            entry.finish()
            if kind == b"dimg":
                if item in derived:
                    raise ValueError("Duplicate HEIF derived-image reference")
                derived[item] = targets
            else:
                # Thumbnail and auxiliary items point to their master images.
                if not targets:
                    raise ValueError("Missing HEIF reference target")
                non_display_items.add(item)
                if kind == b"auxl":
                    if types.get(item) not in IMAGE_TYPES or any(types.get(target) not in IMAGE_TYPES for target in targets):
                        raise ValueError("Invalid HEIF auxiliary image reference")
                    for target in targets:
                        auxiliaries.setdefault(target, set()).add(item)
    return derived, non_display_items, auxiliaries


def _locations(box):
    locations = {}
    if box is None:
        return locations
    version, _ = box.fullbox((0, 1, 2))
    offset_length, base_index = box.number(1), box.number(1)
    offset_size, length_size = divmod(offset_length, 16)
    base_size, index_size = divmod(base_index, 16)
    if any(size not in (0, 4, 8) for size in (offset_size, length_size, base_size, index_size)):
        raise ValueError("Invalid HEIF location field size")
    if version == 0 and index_size:
        raise ValueError("Invalid HEIF extent index")
    remaining_extents = MAX_ENTRIES
    for _ in range(box.count(4 if version == 2 else 2)):
        item = box.number(4 if version == 2 else 2)
        method = box.number(2) if version else 0
        reference = box.number(2)
        base = box.number(base_size)
        count = box.count(2)
        remaining_extents -= count
        if item in locations or not item or method not in (0, 1, 2) or remaining_extents < 0:
            raise ValueError("Invalid HEIF item location")
        extents = []
        for _ in range(count):
            box.number(index_size)
            extents.append((base + box.number(offset_size), box.number(length_size)))
        locations[item] = method, reference, extents
    box.finish()
    return locations


def _grid(location, idat, media, data):
    method, reference, extents = location
    if reference or method not in (0, 1) or not extents:
        raise ValueError("Unsupported HEIF grid location")
    result = bytearray()
    for start, length in extents:
        if not length or len(result) + length > 12:
            raise ValueError("Invalid HEIF grid length")
        end = start + length
        if method == 1 and idat is not None and end <= len(idat.data):
            result.extend(idat.data[start:end])
        elif method == 0 and any(first <= start < end <= last for first, last in media):
            result.extend(data[start:end])
        else:
            raise ValueError("HEIF grid extent is outside the item data")
    box = Reader(result)
    version, flags = box.number(1), box.number(1)
    if version != 0 or flags not in (0, 1):
        raise ValueError("Unsupported HEIF grid version or flags")
    field_size = 4 if flags else 2
    tiles = (box.number(1) + 1) * (box.number(1) + 1)
    size = box.number(field_size), box.number(field_size)
    box.finish()
    return tiles, size


def check_canvas(contents, check_dimensions, check_decode_pixels):
    """Return the oriented primary canvas and all oriented displayable item canvases."""
    data = memoryview(contents)
    budget = [MAX_ENTRIES]
    top = Reader(data)
    meta = None
    media = []
    for kind, box in _boxes(top, budget):
        if kind == b"meta":
            if meta is not None:
                raise ValueError("Duplicate HEIF metadata")
            meta = box
        elif kind == b"mdat":
            media.append((top.pos - len(box.data), top.pos))
        elif kind == b"moov":
            raise ValueError("HEIF tracks cannot be matched to image items")
    if meta is None:
        raise ValueError("Missing HEIF metadata")
    meta.fullbox()
    boxes = _select(meta, budget, {b"pitm", b"iinf", b"iprp", b"iloc", b"idat", b"iref"})
    if not boxes.keys() >= {b"pitm", b"iinf", b"iprp"}:
        raise ValueError("Missing primary HEIF metadata")
    primary = boxes[b"pitm"]
    version, _ = primary.fullbox((0, 1))
    primary_id = primary.number(4 if version else 2)
    primary.finish()
    types, hidden = _item_types(boxes[b"iinf"], budget)
    references, non_display_items, auxiliaries = _references(boxes.get(b"iref"), budget, types)
    non_display_items.update(hidden)
    if primary_id in non_display_items:
        raise ValueError("Non-display HEIF primary item")
    properties = _item_properties(boxes[b"iprp"], budget, check_dimensions)
    locations = _locations(boxes.get(b"iloc"))
    resolved = {}

    def resolve(item, path):
        if item in path or len(path) >= 16:
            raise ValueError("Invalid HEIF derivation chain")
        if item in resolved:
            return resolved[item]
        item_properties = properties.get(item, {})
        kind, size = types.get(item), item_properties.get(b"ispe")
        if kind not in IMAGE_TYPES or size is None:
            raise ValueError("Missing HEIF image type or spatial extent")
        if kind in (b"grid", b"iden"):
            inputs = references.get(item, [])
            path = (*path, item)
            if kind == b"grid":
                if item not in locations:
                    raise ValueError("Missing HEIF grid location")
                tiles, canvas = _grid(locations[item], boxes.get(b"idat"), media, data)
                check_dimensions(*canvas)
                if size != canvas or len(inputs) != tiles:
                    raise ValueError("Inconsistent HEIF grid metadata")
                for source in inputs:
                    resolve(source, path)
            elif len(inputs) != 1 or resolve(inputs[0], path) != size:
                raise ValueError("Inconsistent HEIF identity image")
        # Convert irot's counterclockwise quarter-turns to Exif orientation.
        # An imir reflection preserves the axes of the rotated canvas.
        orientation = (1, 8, 3, 6)[item_properties.get(b"irot", 0)]
        size = oriented_size(size, orientation)
        resolved[item] = size
        return size

    primary_size = resolve(primary_id, ())
    for item, kind in types.items():
        if kind in IMAGE_TYPES:
            resolve(item, ())

    # Follow derived inputs as well, since they can have attached auxiliaries.
    primary_and_auxiliaries = {primary_id}
    visited = set()
    pending = [primary_id]
    while pending:
        item = pending.pop()
        if item in visited:
            continue
        visited.add(item)
        if types[item] in (b"grid", b"iden"):
            pending.extend(references[item])
        attached = auxiliaries.get(item, ())
        primary_and_auxiliaries.update(attached)
        pending.extend(attached)
    decode_sizes = (resolved[item] for item in primary_and_auxiliaries)
    check_decode_pixels(sum(width * height for width, height in decode_sizes))

    # ImageIO exposes indices without item IDs. A unique canvas lets us match
    # the primary item even when ImageIO enumerates the images in another order.
    canvases = [resolve(item, ()) for item, kind in types.items()
                if item not in non_display_items and kind not in METADATA_TYPES]
    if canvases.count(primary_size) != 1:
        raise ValueError("Ambiguous HEIF primary canvas")
    return primary_size, canvases
