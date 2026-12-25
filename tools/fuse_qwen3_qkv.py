#!/usr/bin/env python3
"""Build a Qwen3 Q4_0 GGUF using its existing fused Q/K/V loader."""

import argparse
from pathlib import Path
import tempfile

import gguf
import numpy as np


def get_value(reader, key, default=None):
    field = reader.get_field(key)
    return default if field is None else field.contents()


def tensor_plan(reader):
    if get_value(reader, "general.architecture") != "qwen3":
        raise ValueError("Expected a Qwen3 GGUF")
    if get_value(reader, "split.count", 1) != 1:
        raise ValueError("Expected a single-file model")

    tensors = {tensor.name: tensor for tensor in reader.tensors}
    replacements, removed = {}, set()
    for layer in range(get_value(reader, "qwen3.block_count", 0)):
        prefix = f"blk.{layer}.attn_"
        names = [prefix + f"{p}.weight" for p in ("q", "k", "v")]
        fused = prefix + "qkv.weight"
        if fused in tensors or any(prefix + f"{p}.bias" in tensors for p in ("q", "k", "v", "qkv")):
            raise ValueError(f"Layer {layer} already has a fused projection or contains a bias")
        parts = tuple(tensors[n] for n in names)
        if any(p.tensor_type != gguf.GGMLQuantizationType.Q4_0 or p.data.ndim != 2 for p in parts):
            raise ValueError(f"Layer {layer} requires three Q4_0 matrices")
        if len({p.data.shape[1] for p in parts}) != 1 or any(p.data.shape[0] % 16 for p in parts):
            raise ValueError(f"Layer {layer} has an incompatible Q4_0 layout")
        replacements[names[0]] = (fused, parts)
        removed.update(names[1:])

    if not replacements:
        raise ValueError("No Q/K/V weights found")
    return [
        replacements.get(t.name, (t.name, (t,)))
        for t in reader.tensors
        if t.name not in removed
    ]


def write_fused(reader, plan, output):
    writer = gguf.GGUFWriter(output, "qwen3", endianess=reader.endianess)
    writer.data_alignment = reader.alignment
    try:
        for field in reader.fields.values():
            if field.name == "general.architecture" or field.name.startswith("GGUF."):
                continue
            value = field.contents()
            if value is not None:
                subtype = field.types[-1] if field.types[0] == gguf.GGUFValueType.ARRAY else None
                writer.add_key_value(field.name, value, field.types[0], sub_type=subtype)

        for name, parts in plan:
            first = parts[0]
            shape = first.data.shape if len(parts) == 1 else (
                sum(p.data.shape[0] for p in parts), first.data.shape[1]
            )
            writer.add_tensor_info(
                name, shape, first.data.dtype, sum(p.n_bytes for p in parts), first.tensor_type
            )
        writer.write_header_to_file()
        writer.write_kv_data_to_file()
        writer.write_ti_data_to_file()
        for _, parts in plan:
            data = parts[0].data if len(parts) == 1 else np.concatenate([p.data for p in parts], axis=0)
            writer.write_tensor_data(data, tensor_endianess=reader.endianess)
    finally:
        writer.close()


def verify_fused(reader, plan, output):
    fused = gguf.GGUFReader(output)
    source_fields = {k: f for k, f in reader.fields.items() if not k.startswith("GGUF.")}
    output_fields = {k: f for k, f in fused.fields.items() if not k.startswith("GGUF.")}
    if source_fields.keys() != output_fields.keys():
        raise ValueError("Metadata keys changed")
    for name, field in source_fields.items():
        other = output_fields[name]
        if field.types != other.types or field.contents() != other.contents():
            raise ValueError(f"Metadata value changed: {name}")

    if len(fused.tensors) != len(plan):
        raise ValueError("Unexpected tensor count")
    for (name, parts), tensor in zip(plan, fused.tensors):
        if name != tensor.name or tensor.tensor_type != parts[0].tensor_type:
            raise ValueError(f"Unexpected tensor metadata: {name}")
        if len(parts) == 1:
            if tensor.data.shape != parts[0].data.shape or not np.array_equal(tensor.data, parts[0].data):
                raise ValueError(f"Original tensor changed: {name}")
            continue
        row = 0
        for part in parts:
            end = row + part.data.shape[0]
            if not np.array_equal(tensor.data[row:end], part.data):
                raise ValueError(f"Q/K/V weight bytes changed: {part.name}")
            row = end
        if row != tensor.data.shape[0]:
            raise ValueError(f"Unexpected fused row count: {name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.output.exists() or args.output.is_symlink():
        parser.error(f"Output already exists: {args.output}")
    reader = gguf.GGUFReader(args.input)
    plan = tensor_plan(reader)
    with tempfile.TemporaryDirectory(prefix=".qkv-", dir=args.output.parent) as stage:
        temporary = Path(stage) / "derived.gguf"
        write_fused(reader, plan, temporary)
        verify_fused(reader, plan, temporary)
        args.output.hardlink_to(temporary)
    print(f"Verified {sum(len(sources) == 3 for _, sources in plan)} fused projections and all tensor bytes")


if __name__ == "__main__":
    main()
