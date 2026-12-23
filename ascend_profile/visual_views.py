"""Native msopprof views. Keep the original block and pointer for every measurement."""

from __future__ import annotations

import re

from .raw import pointer_part, reference
from .reports import core_matches
from .runtime import numeric
from .visual import TAGS, blocks

TABLE = {
    5: "BasicInfo",
    6: "ComputeLoad",
    7: "ComputeTable",
    8: "MemoryMap",
    9: "MemoryDetail",
    12: "Occupancy",
    13: "Roofline",
    14: "Cacheline",
    15: "Stall",
}


def matching_tags(pattern):
    return {tag for tag, tab in TABLE.items() if pattern.search(tab) or pattern.search(TAGS[tag])}


def _flatten(data, path, name="", core=None):
    if isinstance(data, dict):
        for key, value in data.items():
            yield from _flatten(
                value, path + "/" + pointer_part(key), name + "." + key if name else key, core
            )
    elif isinstance(data, list):
        for i, value in enumerate(data):
            yield from _flatten(value, path + f"/{i}", f"{name}[{i}]", core)
    else:
        yield name, data, path, core, None


def _detail_core(block, label):
    kind = re.search(r"(vector|cube|ub)\s*(?:core)?\s*(\d*)", label, re.IGNORECASE)
    if kind:
        unit = "cube" if kind[1].lower() == "cube" else "vector"
        return f"{block}/{unit}{kind[2] or '0'}"
    return str(block)


def _memory(data):
    for i, block in enumerate(data.get("table_per_block", [])):
        prefix = f"/table_per_block/{i}"
        for j, table in enumerate(block["table_detail"]):
            scope = table["table_name"]
            fields = table["header_name"]
            core = _detail_core(block["block_id"], scope)
            for k, row in enumerate(table["row"]):
                cells = row["value"]
                columns = fields[1:] if len(fields) == len(cells) + 1 else fields
                for idx, value in enumerate(cells):
                    title = columns[idx] if idx < len(columns) else str(idx)
                    name = f"{scope}.{row['name']}.{title}"
                    yield name, value, f"{prefix}/table_detail/{j}/row/{k}/value/{idx}", core, None
        if block.get("advice"):
            yield from _flatten(block["advice"], prefix + "/advice", "advice", str(block["block_id"]))


def _values(tag, data):
    if tag == 5:
        for name, value in data.items():
            if name in ("mix_block_detail", "block_detail") and isinstance(value, dict):
                for j, row in enumerate(value.get("row", [])):
                    vals = row["value"]
                    for k, label in enumerate(value["head_name"]):
                        if k and k < len(vals):
                            core = _detail_core(vals[0], label)
                            yield (
                                label,
                                vals[k],
                                f"/{name}/row/{j}/value/{k}",
                                core,
                                "us" if "μs" in label else None,
                            )
            elif name != "advice":
                yield from _flatten(value, "/" + pointer_part(name), name)
    elif tag in (6, 7):
        for i, item in enumerate(data.get("subblock_detail", [])):
            core = f"{item['block_id']}/{item['block_type']}"
            # Keep native unit codes when their interpretation is not established.
            unit = f"native:{item['unit']}" if "unit" in item else None
            yield item["name"], item["value"], f"/subblock_detail/{i}/value", core, unit
    elif tag == 8:
        for i, item in enumerate(data.get("core_memory_map", [])):
            yield from _flatten(item, f"/core_memory_map/{i}", core=str(item["core_no"]))
    elif tag == 9:
        yield from _memory(data)
    elif tag == 12:
        for i, item in enumerate(data.get("op_detail", [])):
            for j, part in enumerate(item["core_detail"]):
                core = f"{item['core_id']}/{part['subcore_type']}{part['subcore_id']}"
                for key, val in part.items():
                    if not key.startswith("subcore_"):
                        unit = "%" if key == "L2cache_hit_rate" else None
                        yield (
                            key,
                            val,
                            f"/op_detail/{i}/core_detail/{j}/{pointer_part(key)}",
                            core,
                            unit,
                        )
    elif tag == 13:
        for i, plane in enumerate(data.get("multiple_rooflines", [])):
            title = plane.get("title", str(i))
            for j, line in enumerate(plane.get("rooflines", [])):
                label = f"{title}.{line.get('bw_name', j)}.{line.get('computility_name', '')}"
                yield from _flatten(line, f"/multiple_rooflines/{i}/rooflines/{j}", label)
    elif tag == 14:
        for i, item in enumerate(data.get("Cacheline Records", [])):
            for field in ("Hit", "Miss"):
                values = item.get(field, {}).get("Value", [])
                for j, value in enumerate(values):
                    name = field + (".count" if j == 0 else ".fraction" if j == 1 else f".{j}")
                    unit = ("count", "fraction")[j] if j < 2 else None
                    yield name, value, f"/Cacheline Records/{i}/{field}/Value/{j}", None, unit
    else:
        yield from _flatten(data, "")
        return
    if data.get("advice"):
        yield from _flatten(data["advice"], "/advice", "advice")


def _context(path, sections):
    basic = next((b.decode() for b in sections if b.tag == 5), {})
    folder = path.parent
    launch = folder.name if folder.name.isdecimal() else None
    domain = (
        "simulation" if any(b.tag == 2 for b in sections) or folder.name == "simulator" else "runtime"
    )
    scope = {
        "domain": domain,
        "capture": str(folder.parent if launch else path),
        "kernel": basic.get("name") or (folder.parent.name if launch else folder.name),
    }
    if launch:
        scope["launch"] = launch
    if basic.get("device_id") is not None:
        scope["device"] = str(basic["device_id"])
    return scope


def visual_values(path, tags):
    sections = list(blocks(path))
    if not any(b.tag in tags for b in sections):
        return
    scope = _context(path, sections)
    for block in sections:
        if block.tag in tags:
            for name, value, pointer, core, unit in _values(block.tag, block.decode()):
                yield scope, block, TABLE[block.tag], name, value, pointer, core, unit


def _source_items(data, by):
    if by == "source":
        for i, group in enumerate(data["Files"]):
            for j, line in enumerate(group["Lines"]):
                number = line.get("Line")
                location = f"{group['Source']}:{number}" if number else "<unresolved>"
                yield line, f"/Files/{i}/Lines/{j}", location
    else:
        for i, item in enumerate(data["Instructions"]):
            yield item, f"/Instructions/{i}", item.get("AscendC Inner Code")


def visual_hotspots(
    report, *, by="source", metric="Instructions Executed", core=None, pipe=None, source_filter=None
):
    """Rank native records without equating instruction counts with elapsed time."""
    if pipe and by == "source":
        raise ValueError("FILE_API has no pipeline. Use --by pc with --pipe.")
    tag = 3 if by == "source" else 4
    results = []
    available = set()
    for path in report.get("visual"):
        sections = list(blocks(path))
        scope = _context(path, sections)
        for block in sections:
            if block.tag != tag:
                continue
            data = block.decode()
            cores = data.get("Cores") or ["ALL"]
            for record, ptr, src in _source_items(data, by):
                if pipe and not re.search(pipe, record.get("Pipe", ""), re.IGNORECASE):
                    continue
                if source_filter and not re.search(source_filter, src or "", re.IGNORECASE):
                    continue
                available.update(record.keys())
                key = next((k for k in record if k.casefold() == metric.casefold()), None)
                if not key:
                    continue
                raw = record[key]
                values = raw if isinstance(raw, list) else [raw]
                for i, x in enumerate(values):
                    lane = (
                        str(cores[i])
                        if len(values) == len(cores)
                        else ("ALL" if len(values) == 1 else f"index:{i}")
                    )
                    if not core_matches(lane, core):
                        continue
                    value = numeric(x)
                    if value is None or value < 0:
                        continue
                    pointer = (
                        ptr + "/" + pointer_part(key) + (f"/{i}" if isinstance(raw, list) else "")
                    )
                    row = scope | {
                        "core": lane,
                        "metric": key,
                        "value": value,
                        "source": src or "<unresolved>",
                        "raw_ref": reference(block, pointer=pointer),
                    }
                    if by != "source":
                        row.update(
                            pc=record.get("Address"),
                            pipe=record.get("Pipe"),
                            instruction=record.get("Source"),
                        )
                    results.append(row)
    if not results and available and metric.lower() not in {k.lower() for k in available}:
        raise ValueError(f"No {metric} field. Native keys: {sorted(available)}")
    return sorted(results, key=lambda r: -r["value"])
